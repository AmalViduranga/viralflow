"""Disposable PostgreSQL 17 job queue integration and concurrency verifier for CI.

Safety & isolation guarantees:
- Reuses ``verify_ci_migrations.build_ci_database_url()`` and
  ``verify_target_identity()`` so execution FAILS CLOSED unless
  ``GITHUB_ACTIONS=true``, ``VIRALFLOW_ALLOW_CI_MIGRATION_TEST=1``, no inherited
  ``DATABASE_URL`` is present, and the target is strictly the loopback
  PostgreSQL 17 disposable database ``viralflow_ci_test`` migrated to head.
- Lives outside ``backend/tests/`` so the local offline ``pytest`` suite never
  requires PostgreSQL or Docker and never touches live databases.
- Uses independent pooled PostgreSQL connections, deterministic synchronization
  (``threading.Barrier``, ``threading.Event``), real PostgreSQL ``clock_timestamp()``,
  bounded statement/lock/thread timeouts, and explicit assertions.
- Authorizes table truncation ONLY after verifying target identity and empty
  initial application tables, and always disposes the engine on exit.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import sys
import threading
import time
import uuid

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine, create_engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.channels.schemas import ChannelLifecycleActionRequest
from app.channels.service import transition_channel_lifecycle
from app.jobs.contracts import (
    CancelJobCommand,
    ClaimJobCommand,
    CompleteJobCommand,
    EnqueueJobCommand,
    FailJobCommand,
    FinalizeCancelledJobCommand,
    QueueActorContext,
    QueuePolicyConfig,
    RenewJobLeaseCommand,
    RetryJobCommand,
    UpdateJobProgressCommand,
    UpsertWorkerHeartbeatCommand,
    WorkerJobTransitionResult,
    WorkerLeaseProof,
)
from app.jobs.exceptions import (
    ActiveRetryAlreadyExistsError,
    ChannelQueueLimitReachedError,
    GlobalQueueCapacityExceededError,
    InvalidJobStateTransitionError,
    JobIdempotencyConflictError,
    JobLeaseLostError,
    JobQueueStorageUnavailableError,
    JobVersionConflictError,
    MockJobsDisabledError,
)
from app.jobs.lifecycle import FailureKind
from app.jobs.policies import (
    DEFAULT_JOB_TYPE_REGISTRY,
    JobTypeRegistry,
    JobTypeSpec,
)
from app.jobs.repository import JobQueueRepository
from app.jobs.service import JobLifecycleService
from app.models.audit_log import AuditLog
from app.models.channel import Channel, ChannelStatus
from app.models.channel_settings import ChannelSettings
from app.models.job import Job, JobStatus
from app.models.job_attempt import JobAttempt, JobAttemptStatus
from app.models.user import User
from app.models.worker_heartbeat import WorkerHeartbeat, WorkerStatus
from scripts.verify_ci_migrations import (
    EXPECTED_HEAD_APP_TABLES,
    EXPECTED_HEAD_UPGRADED_TABLES,
    SafetyGuardError,
    VerificationError,
    build_ci_database_url,
    verify_target_identity,
)

_CI_ADMIN_EMAIL = "ci-queue-admin@example.invalid"
_CI_SYNTHETIC_PASSWORD_HASH = "$argon2id$v=19$m=19456,t=2,p=1$c3ludGhldGlj$c3ludGhldGlj"
_BARRIER_TIMEOUT_SECONDS = 10.0
_THREAD_TIMEOUT_SECONDS = 15.0

_TRUNCATE_TABLES_SQL = "TRUNCATE TABLE " + ", ".join(reversed(EXPECTED_HEAD_APP_TABLES))


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise VerificationError(message)


def _truncate_app_tables(engine: Engine) -> None:
    """Reset all registered head application tables while preserving alembic_version."""
    with engine.begin() as conn:
        conn.execute(text(_TRUNCATE_TABLES_SQL))


def _verify_all_app_tables_empty(engine: Engine) -> None:
    with engine.connect() as conn:
        for table_name in EXPECTED_HEAD_APP_TABLES:
            count = conn.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar_one()
            _assert(
                int(count) == 0,
                f"Expected 0 rows in '{table_name}', found {count}.",
            )


def _db_clock_now(engine: Engine) -> datetime:
    with engine.connect() as conn:
        raw = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
        return raw.astimezone(UTC) if raw.tzinfo is not None else raw.replace(tzinfo=UTC)


def _seed_owner_and_channels(
    factory: sessionmaker[Session],
    *,
    slugs: tuple[str, ...],
    status: str = ChannelStatus.ACTIVE.value,
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    now = datetime.now(UTC)
    with factory() as db:
        owner = User(
            id=uuid.uuid4(),
            email=_CI_ADMIN_EMAIL,
            password_hash=_CI_SYNTHETIC_PASSWORD_HASH,
            is_active=True,
            created_at=now - timedelta(days=1),
            updated_at=now - timedelta(days=1),
        )
        db.add(owner)
        channel_ids: list[uuid.UUID] = []
        for idx, slug in enumerate(slugs):
            ch = Channel(
                id=uuid.uuid4(),
                owner_id=owner.id,
                slug=slug,
                display_name=f"CI Channel {idx + 1}",
                status=status,
                activated_at=now - timedelta(hours=1)
                if status == ChannelStatus.ACTIVE.value
                else None,
                created_at=now - timedelta(hours=2),
                updated_at=now - timedelta(hours=1),
            )
            db.add(ch)
            db.flush()
            db.add(
                ChannelSettings(
                    channel_id=ch.id,
                    categories=["comedy_memes"],
                )
            )
            channel_ids.append(ch.id)
        db.commit()
        return owner.id, channel_ids


class _CiNonMockPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    topic: str = Field(default="ci-test", min_length=1, max_length=64)


def _build_production_test_registry() -> JobTypeRegistry:
    """Build a test JobTypeRegistry adding one non-mock registered job type."""
    return JobTypeRegistry(
        {
            **DEFAULT_JOB_TYPE_REGISTRY.all_specs(),
            "content_plan_v1": JobTypeSpec(
                job_type="content_plan_v1",
                payload_model=_CiNonMockPayload,
                is_simulated=False,
                counts_toward_daily_generation_quota=False,
                max_attempts_cap=3,
                max_timeout_seconds_cap=300,
            ),
        }
    )


def _make_dev_repo(**policy_overrides: object) -> JobQueueRepository:
    params: dict[str, object] = {
        "app_env": "development",
        "enable_mock_jobs": True,
    }
    params.update(policy_overrides)
    return JobQueueRepository(policy=QueuePolicyConfig(**params))  # type: ignore[arg-type]


def _make_dev_lifecycle_service(**policy_overrides: object) -> JobLifecycleService:
    params: dict[str, object] = {
        "app_env": "development",
        "enable_mock_jobs": True,
    }
    params.update(policy_overrides)
    return JobLifecycleService(
        policy=QueuePolicyConfig(**params),  # type: ignore[arg-type]
        jitter_fn=lambda _a, _b: 1.0,
    )


# ---------------------------------------------------------------------------
# Scenario 1: Two independent workers race to claim one job
# ---------------------------------------------------------------------------


def scenario_concurrent_claim_single_job_two_workers(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s1-ch",))
    repo = _make_dev_repo()

    with factory() as db:
        enq = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch_id,
                job_type="mock_noop",
                idempotency_key="s1-single-job",
            ),
        )
        db.commit()

    barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _worker(idx: int) -> uuid.UUID | None:
        with factory() as db:
            barrier.wait()
            claimed = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id=f"ci-s1-worker-{idx}",
                    worker_name=f"worker-{idx}",
                    supported_job_types=("mock_noop",),
                ),
            )
            db.commit()
            return claimed.job_id if claimed is not None else None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in (pool.submit(_worker, 1), pool.submit(_worker, 2))
        ]

    winners = [r for r in results if r is not None]
    _assert(len(winners) == 1, f"Expected exactly 1 winner, got {results!r}.")
    _assert(winners[0] == enq.job.id, "Winner claimed unexpected job_id.")

    with factory() as db:
        job = db.execute(select(Job).where(Job.id == enq.job.id)).scalar_one()
        attempts = db.execute(select(JobAttempt).where(JobAttempt.job_id == enq.job.id)).scalars().all()
        _assert(job.status == JobStatus.RUNNING.value, f"Unexpected status {job.status!r}.")
        _assert(job.attempt_count == 1, f"Expected attempt_count=1, got {job.attempt_count}.")
        _assert(len(attempts) == 1, f"Expected 1 attempt row, got {len(attempts)}.")


# ---------------------------------------------------------------------------
# Scenario 2: Multiple workers race to claim multiple independent jobs
# ---------------------------------------------------------------------------


def scenario_concurrent_claim_multiple_jobs_multiple_workers(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, ch_ids = _seed_owner_and_channels(
        factory, slugs=("ci-s2-ch1", "ci-s2-ch2", "ci-s2-ch3")
    )
    repo = _make_dev_repo()

    expected_ids: set[uuid.UUID] = set()
    with factory() as db:
        for idx, cid in enumerate(ch_ids):
            res = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner_id),
                    channel_id=cid,
                    job_type="mock_noop",
                    idempotency_key=f"s2-job-{idx}",
                ),
            )
            expected_ids.add(res.job.id)
        db.commit()

    barrier = threading.Barrier(3, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _worker(idx: int) -> uuid.UUID | None:
        with factory() as db:
            barrier.wait()
            claimed = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id=f"ci-s2-worker-{idx}",
                    worker_name=f"worker-{idx}",
                    supported_job_types=("mock_noop",),
                ),
            )
            db.commit()
            return claimed.job_id if claimed is not None else None

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in (pool.submit(_worker, 1), pool.submit(_worker, 2), pool.submit(_worker, 3))
        ]

    claimed_ids = [r for r in results if r is not None]
    _assert(len(claimed_ids) == 3, f"Expected all 3 workers to claim distinct jobs, got {results!r}.")
    _assert(set(claimed_ids) == expected_ids, "Claimed job set did not match enqueued jobs.")

    with factory() as db:
        attempt_count = int(db.execute(select(func.count(JobAttempt.id))).scalar_one())
        _assert(attempt_count == 3, f"Expected 3 attempt rows, found {attempt_count}.")


# ---------------------------------------------------------------------------
# Scenario 3: Concurrent identical enqueue requests persist one logical job
# ---------------------------------------------------------------------------


def scenario_concurrent_identical_enqueue_idempotency(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s3-ch",))
    repo = _make_dev_repo()
    barrier = threading.Barrier(3, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _submit() -> tuple[uuid.UUID, bool]:
        with factory() as db:
            barrier.wait()
            res = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner_id),
                    channel_id=ch_id,
                    job_type="mock_noop",
                    idempotency_key="s3-same-key",
                    input_payload={"label": "identical"},
                    priority=60,
                ),
            )
            db.commit()
            return res.job.id, res.idempotent_replay

    with ThreadPoolExecutor(max_workers=3) as pool:
        outcomes = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in (pool.submit(_submit), pool.submit(_submit), pool.submit(_submit))
        ]

    unique_job_ids = {jid for jid, _ in outcomes}
    created_count = sum(1 for _, replay in outcomes if not replay)
    replay_count = sum(1 for _, replay in outcomes if replay)

    _assert(len(unique_job_ids) == 1, f"Expected 1 unique job ID, got {unique_job_ids!r}.")
    _assert(created_count == 1 and replay_count == 2, f"Expected 1 create + 2 replays, got {outcomes!r}.")

    with factory() as db:
        job_rows = int(db.execute(select(func.count(Job.id))).scalar_one())
        audit_rows = int(
            db.execute(
                select(func.count(AuditLog.id)).where(AuditLog.action == "job.enqueued")
            ).scalar_one()
        )
        _assert(job_rows == 1, f"Expected 1 job row, found {job_rows}.")
        _assert(audit_rows == 1, f"Expected 1 job.enqueued audit row, found {audit_rows}.")


# ---------------------------------------------------------------------------
# Scenario 4: Concurrent conflicting payloads with same idempotency key
# ---------------------------------------------------------------------------


def scenario_concurrent_conflicting_enqueue_idempotency(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s4-ch",))
    repo = _make_dev_repo()
    barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _submit(label: str) -> str:
        with factory() as db:
            barrier.wait()
            try:
                res = repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=QueueActorContext(owner_id=owner_id),
                        channel_id=ch_id,
                        job_type="mock_noop",
                        idempotency_key="s4-conflict-key",
                        input_payload={"label": label},
                    ),
                )
                db.commit()
                _assert(not res.idempotent_replay, "Unexpected replay for conflicting payloads.")
                return "created"
            except JobIdempotencyConflictError:
                db.rollback()
                return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in (pool.submit(_submit, "payload-a"), pool.submit(_submit, "payload-b"))
        )

    _assert(outcomes == ["conflict", "created"], f"Expected ['conflict', 'created'], got {outcomes!r}.")
    with factory() as db:
        job_rows = int(db.execute(select(func.count(Job.id))).scalar_one())
        _assert(job_rows == 1, f"Expected exactly 1 persisted job, found {job_rows}.")


# ---------------------------------------------------------------------------
# Scenario 5: Concurrent submissions at per-channel queued capacity boundary
# ---------------------------------------------------------------------------


def scenario_concurrent_enqueue_per_channel_capacity_boundary(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s5-ch",))
    repo = _make_dev_repo(max_queued_per_channel=5, max_queued_global=50)
    barrier = threading.Barrier(8, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _submit(idx: int) -> str:
        with factory() as db:
            barrier.wait()
            try:
                repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=QueueActorContext(owner_id=owner_id),
                        channel_id=ch_id,
                        job_type="mock_noop",
                        idempotency_key=f"s5-cap-{idx}",
                    ),
                )
                db.commit()
                return "created"
            except ChannelQueueLimitReachedError:
                db.rollback()
                return "channel_full"

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in [pool.submit(_submit, i) for i in range(8)]
        ]

    _assert(
        outcomes.count("created") == 5 and outcomes.count("channel_full") == 3,
        f"Expected 5 created + 3 channel_full, got {outcomes!r}.",
    )
    with factory() as db:
        job_rows = int(db.execute(select(func.count(Job.id))).scalar_one())
        _assert(job_rows == 5, f"Expected 5 queued jobs, found {job_rows}.")


# ---------------------------------------------------------------------------
# Scenario 6: Concurrent submissions across channels at global capacity boundary
# ---------------------------------------------------------------------------


def scenario_concurrent_enqueue_global_capacity_boundary(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, ch_ids = _seed_owner_and_channels(
        factory, slugs=("ci-s6-ch1", "ci-s6-ch2", "ci-s6-ch3")
    )
    # 10 submissions distributed round-robin across 3 channels (max 4 per channel < 5),
    # so per-channel limit is never hit and global limit (6) is strictly exercised.
    repo = _make_dev_repo(max_queued_per_channel=5, max_queued_global=6)
    barrier = threading.Barrier(10, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _submit(idx: int) -> str:
        with factory() as db:
            barrier.wait()
            try:
                repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=QueueActorContext(owner_id=owner_id),
                        channel_id=ch_ids[idx % len(ch_ids)],
                        job_type="mock_noop",
                        idempotency_key=f"s6-global-{idx}",
                    ),
                )
                db.commit()
                return "created"
            except GlobalQueueCapacityExceededError:
                db.rollback()
                return "global_full"

    with ThreadPoolExecutor(max_workers=10) as pool:
        outcomes = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in [pool.submit(_submit, i) for i in range(10)]
        ]

    _assert(
        outcomes.count("created") == 6 and outcomes.count("global_full") == 4,
        f"Expected 6 created + 4 global_full, got {outcomes!r}.",
    )
    with factory() as db:
        job_rows = int(db.execute(select(func.count(Job.id))).scalar_one())
        _assert(job_rows == 6, f"Expected 6 queued jobs, found {job_rows}.")


# ---------------------------------------------------------------------------
# Scenario 7: Concurrent claims for the same channel obey max_active_per_channel=1
# ---------------------------------------------------------------------------


def scenario_concurrent_claim_per_channel_active_cap(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s7-ch",))
    repo = _make_dev_repo(max_active_per_channel=1)

    with factory() as db:
        for i in range(2):
            repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner_id),
                    channel_id=ch_id,
                    job_type="mock_noop",
                    idempotency_key=f"s7-same-ch-{i}",
                ),
            )
        db.commit()

    barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _worker(idx: int) -> uuid.UUID | None:
        with factory() as db:
            barrier.wait()
            claimed = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id=f"ci-s7-worker-{idx}",
                    worker_name=f"worker-{idx}",
                    supported_job_types=("mock_noop",),
                ),
            )
            db.commit()
            return claimed.job_id if claimed is not None else None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in (pool.submit(_worker, 1), pool.submit(_worker, 2))
        ]

    winners = [r for r in results if r is not None]
    _assert(len(winners) == 1, f"Expected at most 1 active job per channel, got {results!r}.")

    with factory() as db:
        running = int(
            db.execute(
                select(func.count(Job.id)).where(Job.status == JobStatus.RUNNING.value)
            ).scalar_one()
        )
        queued = int(
            db.execute(
                select(func.count(Job.id)).where(Job.status == JobStatus.QUEUED.value)
            ).scalar_one()
        )
        _assert(running == 1 and queued == 1, f"Expected 1 running + 1 queued, got {running}/{queued}.")


# ---------------------------------------------------------------------------
# Scenario 8: Locked candidate row does not block claiming another channel's job
# ---------------------------------------------------------------------------


def scenario_locked_candidate_row_does_not_block_other_channel(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch1_id, ch2_id) = _seed_owner_and_channels(
        factory, slugs=("ci-s8-ch1", "ci-s8-ch2")
    )
    repo = _make_dev_repo()

    with factory() as db:
        j1 = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch1_id,
                job_type="mock_noop",
                idempotency_key="s8-high-ch1",
                priority=90,
            ),
        )
        j2 = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch2_id,
                job_type="mock_noop",
                idempotency_key="s8-low-ch2",
                priority=20,
            ),
        )
        db.commit()

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def _holder() -> None:
        with factory() as db:
            locked = db.execute(
                select(Job.id).where(Job.id == j1.job.id).with_for_update()
            ).scalar_one()
            _assert(locked == j1.job.id, "Holder failed to lock j1.")
            lock_acquired.set()
            _assert(
                release_lock.wait(timeout=_THREAD_TIMEOUT_SECONDS),
                "Timed out waiting to release row lock on j1.",
            )
            db.rollback()

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder_fut = pool.submit(_holder)
        _assert(
            lock_acquired.wait(timeout=_THREAD_TIMEOUT_SECONDS),
            "Timed out waiting for row lock on j1.",
        )
        try:
            with factory() as db_worker:
                claimed = repo.claim_next_job(
                    db_worker,
                    ClaimJobCommand(
                        worker_id="ci-s8-worker",
                        worker_name="worker-s8",
                        supported_job_types=("mock_noop",),
                    ),
                )
                db_worker.commit()
                _assert(
                    claimed is not None and claimed.job_id == j2.job.id,
                    f"Expected worker to skip locked j1 and claim j2 ({j2.job.id}), got {claimed!r}.",
                )
        finally:
            release_lock.set()
            holder_fut.result(timeout=_THREAD_TIMEOUT_SECONDS)


# ---------------------------------------------------------------------------
# Scenario 9: Channel pause and archive racing with job claim
# ---------------------------------------------------------------------------


def scenario_channel_pause_and_archive_racing_with_claim(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_pause_id, ch_archive_id) = _seed_owner_and_channels(
        factory, slugs=("ci-s9-pause", "ci-s9-archive")
    )
    repo = _make_dev_repo()

    with factory() as db:
        repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch_pause_id,
                job_type="mock_noop",
                idempotency_key="s9-pause-job",
                priority=90,
            ),
        )
        repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch_archive_id,
                job_type="mock_noop",
                idempotency_key="s9-archive-job",
                priority=20,
            ),
        )
        db.commit()

    # Exercise both pause and archive races using the real channel lifecycle service.
    for target_ch_id, other_ch_id, action in (
        (ch_pause_id, ch_archive_id, "pause"),
        (ch_archive_id, None, "archive"),
    ):
        tx_locked = threading.Event()
        allow_commit = threading.Event()

        def _lifecycle_actor(cid: uuid.UUID = target_ch_id, act: str = action) -> None:
            with factory() as db:
                transition_channel_lifecycle(
                    db,
                    owner_id=owner_id,
                    channel_id=cid,
                    action=act,
                    payload=ChannelLifecycleActionRequest(version=1),
                )
                # Transaction holds channels FOR UPDATE + channel_settings FOR UPDATE +
                # channel_claim_lock_key(cid) and is not yet committed.
                tx_locked.set()
                _assert(
                    allow_commit.wait(timeout=_THREAD_TIMEOUT_SECONDS),
                    f"Timed out waiting to commit {act}.",
                )
                db.commit()

        with ThreadPoolExecutor(max_workers=1) as pool:
            actor_fut = pool.submit(_lifecycle_actor)
            _assert(
                tx_locked.wait(timeout=_THREAD_TIMEOUT_SECONDS),
                f"Timed out waiting for {action} transaction lock.",
            )
            try:
                with factory() as db_worker:
                    claimed = repo.claim_next_job(
                        db_worker,
                        ClaimJobCommand(
                            worker_id=f"ci-s9-worker-{action}",
                            worker_name=f"worker-{action}",
                            supported_job_types=("mock_noop",),
                        ),
                    )
                    db_worker.rollback()
                    if other_ch_id is not None:
                        # ch_pause is locked by uncommitted pause; worker must skip it (never deadlock)
                        # and may only see the other still-active channel (rolled back above).
                        _assert(
                            claimed is not None and claimed.channel_id == other_ch_id,
                            f"Expected worker to skip locked pausing channel and pick {other_ch_id}, got {claimed!r}.",
                        )
                    else:
                        # ch_pause is already paused and ch_archive is locked by uncommitted archive.
                        _assert(
                            claimed is None,
                            f"Expected None while archive holds per-channel advisory lock, got {claimed!r}.",
                        )
            finally:
                allow_commit.set()
                actor_fut.result(timeout=_THREAD_TIMEOUT_SECONDS)

    # After both pause and archive have committed, neither channel may be claimed.
    with factory() as db:
        post_claim = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="ci-s9-worker-post",
                worker_name="worker-post",
                supported_job_types=("mock_noop",),
            ),
        )
        db.commit()
        _assert(post_claim is None, f"Expected None after pause/archive commit, got {post_claim!r}.")


# ---------------------------------------------------------------------------
# Scenario 10: Job expiring during lock contention cannot be claimed via stale now()
# ---------------------------------------------------------------------------


def scenario_job_expiring_during_lock_contention_not_claimed(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s10-ch",))
    # Uses real PostgreSQL clock_timestamp() (no now_fn injection).
    repo = _make_dev_repo()

    base_clock = _db_clock_now(engine)
    expires_at = base_clock + timedelta(milliseconds=1000)

    with factory() as db:
        enq = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch_id,
                job_type="mock_noop",
                idempotency_key="s10-expiring-job",
                expires_at=expires_at,
            ),
        )
        db.commit()

    # Open worker transaction strictly BEFORE expires_at so transaction-start now() < expires_at.
    with factory() as db_worker:
        tx_start_now = db_worker.execute(text("SELECT now()")).scalar_one()
        tx_start_utc = (
            tx_start_now.astimezone(UTC)
            if tx_start_now.tzinfo is not None
            else tx_start_now.replace(tzinfo=UTC)
        )
        _assert(
            tx_start_utc < expires_at,
            f"Expected transaction-start now() ({tx_start_utc}) < expires_at ({expires_at}).",
        )

        # Wait deterministically until PostgreSQL clock_timestamp() advances strictly past expires_at.
        deadline = time.monotonic() + 5.0
        while _db_clock_now(engine) <= expires_at:
            _assert(time.monotonic() < deadline, "Timed out waiting for job expires_at to pass.")
            time.sleep(0.02)

        # Transaction-start now() is STILL before expires_at, proving stale now() would have misclaimed.
        stale_now_still_before = bool(
            db_worker.execute(
                text("SELECT now() < :exp"), {"exp": expires_at}
            ).scalar_one()
        )
        _assert(
            stale_now_still_before,
            "Transaction-start now() was expected to remain earlier than expires_at.",
        )

        claimed = repo.claim_next_job(
            db_worker,
            ClaimJobCommand(
                worker_id="ci-s10-worker",
                worker_name="worker-s10",
                supported_job_types=("mock_noop",),
            ),
        )
        db_worker.commit()
        _assert(
            claimed is None,
            f"Expired job {enq.job.id} must NOT be claimed using stale transaction-start now().",
        )

    with factory() as db:
        job = db.execute(select(Job).where(Job.id == enq.job.id)).scalar_one()
        _assert(job.status == JobStatus.QUEUED.value, f"Expected job to remain queued, got {job.status!r}.")
        _assert(job.attempt_count == 0, f"Expected attempt_count=0, got {job.attempt_count}.")


# ---------------------------------------------------------------------------
# Scenario 11: Failed attempt insertion rolls back logical claim cleanly
# ---------------------------------------------------------------------------


def scenario_failed_attempt_insert_rolls_back_claim(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s11-ch",))
    repo = _make_dev_repo()

    with factory() as db:
        enq = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch_id,
                job_type="mock_noop",
                idempotency_key="s11-rollback-job",
            ),
        )
        db.commit()

        # Pre-seed a historical failed attempt #1 while job.attempt_count remains 0 so
        # claim_next_job's INSERT INTO job_attempts (attempt_number=1) hits the real
        # PostgreSQL UNIQUE(job_id, attempt_number) constraint during flush.
        now = _db_clock_now(engine)
        db.add(
            JobAttempt(
                id=uuid.uuid4(),
                job_id=enq.job.id,
                channel_id=ch_id,
                attempt_number=1,
                worker_id="ci-preexisting",
                worker_name="ci-preexisting",
                lease_token=uuid.uuid4(),
                status=JobAttemptStatus.RETRYABLE_FAILED.value,
                started_at=now - timedelta(minutes=2),
                finished_at=now - timedelta(minutes=1),
                duration_ms=60000,
                error_code="SYNTHETIC_PREEXISTING",
                error_message="Synthetic attempt to force PG unique violation.",
                retryable=True,
                created_at=now - timedelta(minutes=2),
            )
        )
        db.commit()

    with factory() as db:
        raised = False
        try:
            repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="ci-s11-worker",
                    worker_name="worker-s11",
                    supported_job_types=("mock_noop",),
                ),
            )
        except JobQueueStorageUnavailableError:
            raised = True
            db.rollback()
        _assert(raised, "Expected JobQueueStorageUnavailableError on PG attempt unique violation.")

    with factory() as db:
        job = db.execute(select(Job).where(Job.id == enq.job.id)).scalar_one()
        running_attempts = int(
            db.execute(
                select(func.count(JobAttempt.id)).where(
                    JobAttempt.job_id == enq.job.id,
                    JobAttempt.status == JobAttemptStatus.RUNNING.value,
                )
            ).scalar_one()
        )
        _assert(job.status == JobStatus.QUEUED.value, f"Job should remain queued, got {job.status!r}.")
        _assert(job.attempt_count == 0, f"Expected attempt_count=0 after rollback, got {job.attempt_count}.")
        _assert(job.lease_token is None, "lease_token must remain NULL after rollback.")
        _assert(job.version == 1, f"Expected version=1 after rollback, got {job.version}.")
        _assert(running_attempts == 0, f"Expected 0 running attempts, found {running_attempts}.")


# ---------------------------------------------------------------------------
# Scenario 12: Short job timeout clamps lease_expires_at <= execution_deadline_at
# ---------------------------------------------------------------------------


def scenario_short_timeout_clamps_lease_expiry(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s12-ch",))
    repo = _make_dev_repo(default_lease_seconds=90)

    with factory() as db:
        repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch_id,
                job_type="mock_noop",
                idempotency_key="s12-short-timeout",
                timeout_seconds=15,
            ),
        )
        db.commit()

        claimed = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="ci-s12-worker",
                worker_name="worker-s12",
                supported_job_types=("mock_noop",),
                lease_seconds=90,
            ),
        )
        db.commit()
        _assert(claimed is not None, "Expected short-timeout job to be claimed.")
        expected_deadline = claimed.claimed_at + timedelta(seconds=15)
        _assert(
            claimed.execution_deadline_at == expected_deadline,
            f"Expected execution_deadline_at={expected_deadline}, got {claimed.execution_deadline_at}.",
        )
        _assert(
            claimed.lease_expires_at == expected_deadline,
            f"Expected clamped lease_expires_at={expected_deadline}, got {claimed.lease_expires_at}.",
        )

        row = db.execute(select(Job).where(Job.id == claimed.job_id)).scalar_one()
        _assert(
            row.lease_expires_at == row.execution_deadline_at == expected_deadline,
            "Persisted lease_expires_at / execution_deadline_at mismatch.",
        )

        # Tighten execution_deadline_at + lease_expires_at to ~700ms ahead so we can prove
        # active heartbeat renewals clamp to execution_deadline_at and reject once it passes.
        svc = _make_dev_lifecycle_service()
        short_deadline = _db_clock_now(engine) + timedelta(milliseconds=700)
        row.execution_deadline_at = short_deadline
        row.lease_expires_at = short_deadline
        db.commit()

        proof = WorkerLeaseProof(claimed.job_id, claimed.attempt_id, claimed.lease_token)
        renewed = svc.renew_job_lease(db, RenewJobLeaseCommand(lease=proof, lease_seconds=90))
        db.commit()
        _assert(
            renewed.lease_expires_at == short_deadline,
            f"Active heartbeat renewal must stay clamped to execution_deadline_at={short_deadline}, "
            f"got {renewed.lease_expires_at}.",
        )

        wait_limit = time.monotonic() + 5.0
        while _db_clock_now(engine) <= short_deadline:
            _assert(time.monotonic() < wait_limit, "Timed out waiting for execution_deadline_at.")
            time.sleep(0.02)

        deadline_rejected = False
        try:
            svc.renew_job_lease(db, RenewJobLeaseCommand(lease=proof, lease_seconds=90))
        except JobLeaseLostError:
            deadline_rejected = True
            db.rollback()
        _assert(
            deadline_rejected,
            "Heartbeat renewal must raise JobLeaseLostError once execution_deadline_at passes.",
        )


# ---------------------------------------------------------------------------
# Scenario 13: Production mode excludes previously queued mock_* jobs
# ---------------------------------------------------------------------------


def scenario_production_mode_excludes_previously_queued_mock_jobs(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s13-ch",))
    registry = _build_production_test_registry()
    dev_repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="development", enable_mock_jobs=True),
        registry=registry,
    )
    prod_repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="production", enable_mock_jobs=False),
        registry=registry,
    )

    with factory() as db:
        # Enqueue high-priority mock_noop under dev, plus lower-priority real job.
        mock_job = dev_repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch_id,
                job_type="mock_noop",
                idempotency_key="s13-mock-high",
                priority=95,
            ),
        )
        real_job = dev_repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch_id,
                job_type="content_plan_v1",
                idempotency_key="s13-real-job",
                input_payload={"topic": "prod-check"},
                priority=50,
            ),
        )
        db.commit()

        # Production enqueue of mock_* must fail closed.
        mock_blocked = False
        try:
            prod_repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner_id),
                    channel_id=ch_id,
                    job_type="mock_noop",
                    idempotency_key="s13-prod-mock-deny",
                ),
            )
        except MockJobsDisabledError:
            mock_blocked = True
            db.rollback()
        _assert(mock_blocked, "Expected MockJobsDisabledError in production mode.")

        # Production claim skips higher-priority mock_noop and claims content_plan_v1.
        c1 = prod_repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="ci-s13-prod-worker",
                worker_name="prod-worker",
                supported_job_types=("mock_noop", "content_plan_v1"),
            ),
        )
        db.commit()
        _assert(
            c1 is not None and c1.job_id == real_job.job.id,
            f"Expected production worker to claim real job {real_job.job.id}, got {c1!r}.",
        )

        # Even if mock_noop is the only remaining queued job, production claim returns None.
        c2 = prod_repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="ci-s13-prod-worker-2",
                worker_name="prod-worker-2",
                supported_job_types=("mock_noop", "content_plan_v1"),
            ),
        )
        db.commit()
        _assert(c2 is None, f"Expected None for remaining mock_noop in production, got {c2!r}.")

        mock_row = db.execute(select(Job).where(Job.id == mock_job.job.id)).scalar_one()
        _assert(mock_row.status == JobStatus.QUEUED.value, "mock_noop must remain unclaimed in production.")


# ---------------------------------------------------------------------------
# Scenario 14: Fairness, PostgreSQL priority aging, and deterministic tie-breaking
# ---------------------------------------------------------------------------


def scenario_fairness_priority_aging_and_deterministic_tie_breaking(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_old, ch_tie_a, ch_tie_b) = _seed_owner_and_channels(
        factory, slugs=("ci-s14-old", "ci-s14-tie-a", "ci-s14-tie-b")
    )
    repo = _make_dev_repo(priority_aging_step_seconds=300)
    base = _db_clock_now(engine)

    with factory() as db:
        # Aged low-priority job: priority 40 + floor(3600 / 300) = 52 effective priority.
        j_old = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch_old,
                job_type="mock_noop",
                idempotency_key="s14-old",
                priority=40,
                scheduled_for=base - timedelta(minutes=60),
            ),
        )
        # Two fresh priority-50 jobs with identical scheduled_for and created_at -> tie broken by id ASC.
        tie_ts = base - timedelta(seconds=1)
        j_a = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch_tie_a,
                job_type="mock_noop",
                idempotency_key="s14-tie-a",
                priority=50,
                scheduled_for=tie_ts,
            ),
        )
        j_b = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch_tie_b,
                job_type="mock_noop",
                idempotency_key="s14-tie-b",
                priority=50,
                scheduled_for=tie_ts,
            ),
        )
        # Align created_at identically on j_a and j_b to strictly exercise PostgreSQL id ASC tie-breaking.
        for jid in (j_a.job.id, j_b.job.id):
            row = db.execute(select(Job).where(Job.id == jid)).scalar_one()
            row.created_at = tie_ts
        db.commit()

        c1 = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="ci-s14-w1", worker_name="w1", supported_job_types=("mock_noop",)
            ),
        )
        db.commit()
        _assert(
            c1 is not None and c1.job_id == j_old.job.id,
            f"Expected aged job {j_old.job.id} (eff 52) first, got {c1!r}.",
        )

        c2 = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="ci-s14-w2", worker_name="w2", supported_job_types=("mock_noop",)
            ),
        )
        db.commit()
        expected_first_tie = min(j_a.job.id, j_b.job.id)
        expected_second_tie = max(j_a.job.id, j_b.job.id)
        _assert(
            c2 is not None and c2.job_id == expected_first_tie,
            f"Expected deterministic id ASC winner {expected_first_tie}, got {c2!r}.",
        )

        c3 = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="ci-s14-w3", worker_name="w3", supported_job_types=("mock_noop",)
            ),
        )
        db.commit()
        _assert(
            c3 is not None and c3.job_id == expected_second_tie,
            f"Expected remaining tie job {expected_second_tie}, got {c3!r}.",
        )


# ---------------------------------------------------------------------------
# Scenario 15: Worker heartbeat atomic upsert & stale worker threshold
# ---------------------------------------------------------------------------


def scenario_worker_heartbeat_atomic_upsert_and_stale_threshold(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s15-ch",))
    repo = _make_dev_repo(worker_stale_threshold_seconds=90)

    with factory() as db:
        enq = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch_id,
                job_type="mock_noop",
                idempotency_key="s15-hb-job",
            ),
        )
        db.commit()

    # 1. Concurrent atomic ON CONFLICT upserts for the same worker_id never race/fail.
    barrier = threading.Barrier(3, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _upsert_concurrent(idx: int) -> None:
        with factory() as db:
            barrier.wait()
            repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="ci-s15-worker-primary",
                    worker_name="worker-primary",
                    status=WorkerStatus.IDLE.value,
                    concurrency_limit=1,
                    supported_job_types=("mock_noop",),
                    runtime_metadata={"arch": "amd64", "seq": idx},
                ),
            )
            db.commit()

    with ThreadPoolExecutor(max_workers=3) as pool:
        for fut in (
            pool.submit(_upsert_concurrent, 1),
            pool.submit(_upsert_concurrent, 2),
            pool.submit(_upsert_concurrent, 3),
        ):
            fut.result(timeout=_THREAD_TIMEOUT_SECONDS)

    # 2. Transition primary worker to busy with real current_job_id, seed stale + offline peers.
    with factory() as db:
        primary_before = db.get(WorkerHeartbeat, "ci-s15-worker-primary")
        _assert(primary_before is not None, "Primary worker heartbeat missing after concurrent upsert.")
        original_started_at = primary_before.started_at

        busy_summary = repo.upsert_worker_heartbeat(
            db,
            UpsertWorkerHeartbeatCommand(
                worker_id="ci-s15-worker-primary",
                worker_name="worker-primary",
                status=WorkerStatus.BUSY.value,
                current_job_id=enq.job.id,
                concurrency_limit=1,
                supported_job_types=("mock_noop",),
                runtime_metadata={"arch": "amd64"},
            ),
        )
        _assert(
            busy_summary.is_online and not busy_summary.is_stale and busy_summary.current_job_id == enq.job.id,
            f"Unexpected busy worker summary: {busy_summary!r}.",
        )
        _assert(
            busy_summary.started_at == original_started_at,
            "Subsequent heartbeat upsert must preserve original started_at.",
        )
        db.commit()

    # 3. Real PostgreSQL lock-contention monotonicity: a writer that waits on a conflicting
    # heartbeat row lock evaluates clock_timestamp() post-lock and never regresses
    # last_heartbeat_at, updated_at, or started_at.
    lock_held = threading.Event()
    waiter_started = threading.Event()
    release_holder = threading.Event()
    holder_hb_at: list[datetime] = []

    def _lock_holder() -> None:
        with factory() as db_a:
            hb_a = repo.upsert_worker_heartbeat(
                db_a,
                UpsertWorkerHeartbeatCommand(
                    worker_id="ci-s15-worker-primary",
                    worker_name="worker-primary",
                    status=WorkerStatus.BUSY.value,
                    current_job_id=enq.job.id,
                    concurrency_limit=1,
                    supported_job_types=("mock_noop",),
                ),
            )
            holder_hb_at.append(hb_a.last_heartbeat_at)
            lock_held.set()
            _assert(
                release_holder.wait(timeout=_THREAD_TIMEOUT_SECONDS),
                "Timed out waiting to commit heartbeat holder.",
            )
            db_a.commit()

    def _lock_waiter() -> tuple[datetime, datetime, datetime]:
        _assert(
            lock_held.wait(timeout=_THREAD_TIMEOUT_SECONDS),
            "Timed out waiting for heartbeat row lock.",
        )
        with factory() as db_b:
            waiter_started.set()
            hb_b = repo.upsert_worker_heartbeat(
                db_b,
                UpsertWorkerHeartbeatCommand(
                    worker_id="ci-s15-worker-primary",
                    worker_name="worker-primary",
                    status=WorkerStatus.DRAINING.value,
                    current_job_id=enq.job.id,
                    concurrency_limit=1,
                    supported_job_types=("mock_noop",),
                ),
            )
            db_b.commit()
            return hb_b.started_at, hb_b.last_heartbeat_at, hb_b.updated_at

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(_lock_holder)
        fut_b = pool.submit(_lock_waiter)
        _assert(
            waiter_started.wait(timeout=_THREAD_TIMEOUT_SECONDS),
            "Timed out waiting for heartbeat waiter thread.",
        )
        # Wait deterministically until PostgreSQL reports waiter blocked on the row lock.
        wait_deadline = time.monotonic() + 5.0
        while time.monotonic() < wait_deadline:
            with engine.connect() as obs:
                blocked = int(
                    obs.execute(
                        text(
                            "SELECT COUNT(*) FROM pg_stat_activity "
                            "WHERE datname = current_database() "
                            "AND pid <> pg_backend_pid() "
                            "AND wait_event_type = 'Lock' "
                            "AND query ILIKE '%worker_heartbeats%'"
                        )
                    ).scalar_one()
                )
                if blocked >= 1:
                    break
            time.sleep(0.02)
        release_holder.set()
        fut_a.result(timeout=_THREAD_TIMEOUT_SECONDS)
        waiter_started_at, waiter_hb_at, waiter_updated_at = fut_b.result(
            timeout=_THREAD_TIMEOUT_SECONDS
        )

    _assert(
        waiter_started_at == original_started_at,
        f"Contended heartbeat upsert must preserve original started_at ({original_started_at}), got {waiter_started_at}.",
    )
    _assert(
        waiter_hb_at >= holder_hb_at[0] and waiter_updated_at >= holder_hb_at[0],
        f"Contended heartbeat regressed timestamp: waiter={waiter_hb_at}/{waiter_updated_at} < holder={holder_hb_at[0]}.",
    )

    # 4. Out-of-order older explicit timestamp cannot overwrite newer heartbeat row.
    stale_writer_ts = waiter_hb_at - timedelta(seconds=30)
    stale_clock_repo = JobQueueRepository(
        policy=QueuePolicyConfig(
            app_env="development",
            enable_mock_jobs=True,
            worker_stale_threshold_seconds=90,
        ),
        now_fn=lambda: stale_writer_ts,
    )
    with factory() as db:
        out_of_order = stale_clock_repo.upsert_worker_heartbeat(
            db,
            UpsertWorkerHeartbeatCommand(
                worker_id="ci-s15-worker-primary",
                worker_name="worker-primary",
                status=WorkerStatus.IDLE.value,
                current_job_id=None,
                concurrency_limit=1,
                supported_job_types=("mock_noop",),
            ),
        )
        db.commit()
        _assert(
            out_of_order.status == WorkerStatus.DRAINING.value
            and out_of_order.last_heartbeat_at == waiter_hb_at
            and out_of_order.started_at == original_started_at,
            f"Stale out-of-order upsert must not regress fresher row: {out_of_order!r}.",
        )

        # Restore primary worker to busy for fleet aggregate check.
        repo.upsert_worker_heartbeat(
            db,
            UpsertWorkerHeartbeatCommand(
                worker_id="ci-s15-worker-primary",
                worker_name="worker-primary",
                status=WorkerStatus.BUSY.value,
                current_job_id=enq.job.id,
                concurrency_limit=1,
                supported_job_types=("mock_noop",),
                runtime_metadata={"arch": "amd64"},
            ),
        )

        # Seed an offline worker and a stale worker (last_heartbeat_at 120s ago > 90s threshold).
        repo.upsert_worker_heartbeat(
            db,
            UpsertWorkerHeartbeatCommand(
                worker_id="ci-s15-worker-offline",
                worker_name="worker-offline",
                status=WorkerStatus.OFFLINE.value,
                supported_job_types=("mock_noop",),
            ),
        )
        now = _db_clock_now(engine)
        stale_ts = now - timedelta(seconds=120)
        db.add(
            WorkerHeartbeat(
                worker_id="ci-s15-worker-stale",
                worker_name="worker-stale",
                status=WorkerStatus.IDLE.value,
                current_job_id=None,
                concurrency_limit=1,
                supported_job_types=["mock_noop"],
                runtime_metadata={"arch": "arm64"},
                started_at=stale_ts - timedelta(minutes=5),
                last_heartbeat_at=stale_ts,
                updated_at=stale_ts,
            )
        )
        db.commit()

        fleet = repo.list_worker_heartbeats(db)
        _assert(fleet.online_count == 1, f"Expected 1 online worker, got {fleet.online_count}.")
        _assert(fleet.busy_count == 1, f"Expected 1 busy worker, got {fleet.busy_count}.")
        _assert(fleet.idle_count == 0, f"Expected 0 online idle workers, got {fleet.idle_count}.")
        _assert(fleet.offline_count == 1, f"Expected 1 offline worker, got {fleet.offline_count}.")
        _assert(fleet.stale_count == 1, f"Expected 1 stale worker, got {fleet.stale_count}.")
        _assert(len(fleet.items) == 3, f"Expected 3 fleet items, got {len(fleet.items)}.")


# ---------------------------------------------------------------------------
# Scenario 16 (VF-040): Stale-lease recovery vs late worker completion
# ---------------------------------------------------------------------------


def scenario_recovery_vs_late_worker_completion(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s16-ch",))
    repo = _make_dev_repo()
    svc = _make_dev_lifecycle_service(retry_base_delay_seconds=1.0, retry_max_delay_seconds=10.0)

    with factory() as db:
        repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch_id,
                job_type="mock_noop",
                idempotency_key="s16-recover-vs-late",
                timeout_seconds=120,
                max_attempts=3,
            ),
        )
        c1 = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="ci-s16-worker-a",
                worker_name="worker-a",
                supported_job_types=("mock_noop",),
                lease_seconds=30,
            ),
        )
        _assert(c1 is not None, "Expected Worker A to claim job.")
        # Backdate lease_expires_at strictly into the past so lease is expired on real PG17.
        job_row = db.get(Job, c1.job_id)
        _assert(job_row is not None, "Job row missing.")
        job_row.lease_expires_at = _db_clock_now(engine) - timedelta(seconds=5)
        db.commit()

    stale_proof = WorkerLeaseProof(c1.job_id, c1.attempt_id, c1.lease_token)
    barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _recovery_worker() -> int:
        with factory() as db:
            barrier.wait()
            res = svc.recover_stale_leases(db, limit=20)
            db.commit()
            return res.recovered_count

    def _late_worker() -> str:
        with factory() as db:
            barrier.wait()
            try:
                svc.complete_job(
                    db,
                    CompleteJobCommand(lease=stale_proof, result_payload={"late": True}),
                )
                db.commit()
                return "unexpected_success"
            except JobLeaseLostError:
                db.rollback()
                return "lease_lost"

    with ThreadPoolExecutor(max_workers=2) as pool:
        rec_fut = pool.submit(_recovery_worker)
        late_fut = pool.submit(_late_worker)
        recovered_count = rec_fut.result(timeout=_THREAD_TIMEOUT_SECONDS)
        late_outcome = late_fut.result(timeout=_THREAD_TIMEOUT_SECONDS)

    _assert(late_outcome == "lease_lost", f"Late worker must receive JobLeaseLostError, got {late_outcome!r}.")
    # If late_worker briefly held the row lock while evaluating JobLeaseLostError,
    # SKIP LOCKED skips the contended row cleanly without blocking; a follow-up sweep recovers it.
    if recovered_count == 0:
        with factory() as db:
            follow_up = svc.recover_stale_leases(db, limit=20)
            db.commit()
            recovered_count += follow_up.recovered_count
    _assert(recovered_count == 1, f"Expected exactly 1 recovered job, got {recovered_count}.")

    # Make retry immediately claimable, let Worker B reclaim & complete, and verify stale Worker A still fails.
    with factory() as db:
        job_row = db.get(Job, c1.job_id)
        _assert(job_row is not None and job_row.status == JobStatus.RETRY_SCHEDULED.value, "Expected retry_scheduled.")
        job_row.scheduled_for = _db_clock_now(engine) - timedelta(seconds=1)
        db.commit()

        c2 = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="ci-s16-worker-b",
                worker_name="worker-b",
                supported_job_types=("mock_noop",),
                lease_seconds=60,
            ),
        )
        _assert(c2 is not None and c2.attempt_number == 2, f"Expected Worker B attempt #2, got {c2!r}.")
        db.commit()

        stale_rejected = False
        try:
            svc.complete_job(db, CompleteJobCommand(lease=stale_proof, result_payload={"stale": 2}))
        except JobLeaseLostError:
            stale_rejected = True
            db.rollback()
        _assert(stale_rejected, "Stale Worker A must be rejected after Worker B reclaims.")

        done = svc.complete_job(
            db,
            CompleteJobCommand(
                lease=WorkerLeaseProof(c2.job_id, c2.attempt_id, c2.lease_token),
                result_payload={"winner": "worker-b"},
            ),
        )
        db.commit()
        _assert(done.status == JobStatus.COMPLETED.value, f"Expected completed, got {done.status!r}.")


# ---------------------------------------------------------------------------
# Scenario 17 (VF-040): Lease renewal vs lease/deadline expiration (post-lock clock_timestamp)
# ---------------------------------------------------------------------------


def scenario_renewal_vs_lease_expiration(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s17-ch",))
    repo = _make_dev_repo()
    svc = _make_dev_lifecycle_service()

    with factory() as db:
        repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=owner_id),
                channel_id=ch_id,
                job_type="mock_noop",
                idempotency_key="s17-renew-expire",
                timeout_seconds=60,
            ),
        )
        claimed = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="ci-s17-worker",
                worker_name="worker-s17",
                supported_job_types=("mock_noop",),
                lease_seconds=30,
            ),
        )
        _assert(claimed is not None, "Expected job claim.")
        # Set lease_expires_at to 900ms in the future so we can open tx before expiry and wait past it.
        expires_at = _db_clock_now(engine) + timedelta(milliseconds=900)
        job_row = db.get(Job, claimed.job_id)
        _assert(job_row is not None, "Job missing.")
        job_row.lease_expires_at = expires_at
        db.commit()

    proof = WorkerLeaseProof(claimed.job_id, claimed.attempt_id, claimed.lease_token)

    with factory() as db_worker:
        tx_now = db_worker.execute(text("SELECT now()")).scalar_one()
        tx_now_utc = tx_now.astimezone(UTC) if tx_now.tzinfo is not None else tx_now.replace(tzinfo=UTC)
        _assert(tx_now_utc < expires_at, f"Expected tx start now() {tx_now_utc} < {expires_at}.")

        deadline = time.monotonic() + 5.0
        while _db_clock_now(engine) <= expires_at:
            _assert(time.monotonic() < deadline, "Timed out waiting for lease expiration.")
            time.sleep(0.02)

        # Transaction-start now() is STILL < expires_at, yet renew_job_lease MUST reject via clock_timestamp().
        stale_now_check = bool(
            db_worker.execute(text("SELECT now() < :exp"), {"exp": expires_at}).scalar_one()
        )
        _assert(stale_now_check, "Expected transaction-start now() to remain before expires_at.")

        rejected = False
        try:
            svc.renew_job_lease(db_worker, RenewJobLeaseCommand(lease=proof, lease_seconds=30))
        except JobLeaseLostError:
            rejected = True
            db_worker.rollback()
        _assert(rejected, "Expected JobLeaseLostError on renew_job_lease when lease expired before recovery sweep.")

        # Progress update and completion MUST also fail closed BEFORE any recovery sweep runs.
        progress_rejected = False
        try:
            svc.update_job_progress(
                db_worker,
                UpdateJobProgressCommand(
                    lease=proof,
                    progress_percent=50,
                    progress_message="Late progress after expiry",
                ),
            )
        except JobLeaseLostError:
            progress_rejected = True
            db_worker.rollback()
        _assert(
            progress_rejected,
            "Expected JobLeaseLostError on update_job_progress when lease expired before recovery sweep.",
        )

        complete_rejected = False
        try:
            svc.complete_job(
                db_worker,
                CompleteJobCommand(lease=proof, result_payload={"late_pre_sweep": True}),
            )
        except JobLeaseLostError:
            complete_rejected = True
            db_worker.rollback()
        _assert(
            complete_rejected,
            "Expected JobLeaseLostError on complete_job when lease expired before recovery sweep.",
        )


# ---------------------------------------------------------------------------
# Scenario 18 (VF-040): Cancellation vs successful completion race
# ---------------------------------------------------------------------------


def scenario_cancellation_vs_successful_completion(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s18-ch",))
    repo = _make_dev_repo()
    svc = _make_dev_lifecycle_service()
    actor = QueueActorContext(owner_id=owner_id)

    # Path A: Concurrent cancel_job and complete_job race under Barrier(2).
    with factory() as db:
        repo.enqueue_job(
            db, EnqueueJobCommand(actor, ch_id, "mock_noop", "s18-race-a")
        )
        c1 = repo.claim_next_job(db, ClaimJobCommand("ci-s18-w1", "w1", ("mock_noop",)))
        _assert(c1 is not None, "Expected claim for Path A.")
        db.commit()

    barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _admin_cancel() -> str:
        with factory() as db:
            barrier.wait()
            try:
                res = svc.cancel_job(
                    db, CancelJobCommand(actor, c1.job_id, expected_version=c1.version, reason="Admin stop")
                )
                db.commit()
                return res.job.status
            except (JobVersionConflictError, InvalidJobStateTransitionError):
                db.rollback()
                return "conflict_or_terminal"

    def _worker_complete() -> str:
        with factory() as db:
            barrier.wait()
            res = svc.complete_job(
                db,
                CompleteJobCommand(
                    lease=WorkerLeaseProof(c1.job_id, c1.attempt_id, c1.lease_token),
                    result_payload={"ok": True},
                ),
            )
            db.commit()
            return res.status

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_cancel = pool.submit(_admin_cancel)
        f_comp = pool.submit(_worker_complete)
        cancel_out = f_cancel.result(timeout=_THREAD_TIMEOUT_SECONDS)
        comp_out = f_comp.result(timeout=_THREAD_TIMEOUT_SECONDS)

    _assert(comp_out == JobStatus.COMPLETED.value, f"Expected worker completion to succeed, got {comp_out!r}.")
    _assert(
        cancel_out in {JobStatus.CANCEL_REQUESTED.value, "conflict_or_terminal"},
        f"Unexpected admin cancel race result: {cancel_out!r}.",
    )

    with factory() as db:
        row = db.get(Job, c1.job_id)
        att = db.get(JobAttempt, c1.attempt_id)
        _assert(row is not None and row.status == JobStatus.COMPLETED.value and row.lease_token is None, "Path A final job state invalid.")
        _assert(att is not None and att.status == JobAttemptStatus.SUCCEEDED.value, "Path A attempt should be succeeded.")

    # Path B: Cooperative finalize_cancelled_job commits first -> subsequent complete_job gets JobLeaseLostError.
    with factory() as db:
        repo.enqueue_job(db, EnqueueJobCommand(actor, ch_id, "mock_noop", "s18-race-b"))
        c2 = repo.claim_next_job(db, ClaimJobCommand("ci-s18-w2", "w2", ("mock_noop",)))
        _assert(c2 is not None, "Expected claim for Path B.")
        svc.cancel_job(db, CancelJobCommand(actor, c2.job_id, expected_version=c2.version, reason="Stop B"))
        p2 = WorkerLeaseProof(c2.job_id, c2.attempt_id, c2.lease_token)
        fin = svc.finalize_cancelled_job(db, FinalizeCancelledJobCommand(lease=p2))
        db.commit()
        _assert(fin.status == JobStatus.CANCELLED.value, "Expected Path B cancelled.")

        late_comp_blocked = False
        try:
            svc.complete_job(db, CompleteJobCommand(lease=p2, result_payload={"late": True}))
        except JobLeaseLostError:
            late_comp_blocked = True
            db.rollback()
        _assert(late_comp_blocked, "Late completion after cooperative cancel must raise JobLeaseLostError.")


# ---------------------------------------------------------------------------
# Scenario 19 (VF-040): Concurrent identical and conflicting-key manual retries
# ---------------------------------------------------------------------------


def scenario_concurrent_identical_manual_retries(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s19-ch",))
    repo = _make_dev_repo()
    svc = _make_dev_lifecycle_service()
    actor = QueueActorContext(owner_id=owner_id)

    with factory() as db:
        orig1 = repo.enqueue_job(db, EnqueueJobCommand(actor, ch_id, "mock_noop", "s19-orig-1"))
        orig2 = repo.enqueue_job(db, EnqueueJobCommand(actor, ch_id, "mock_noop", "s19-orig-2"))
        c1 = svc.cancel_job(db, CancelJobCommand(actor, orig1.job.id, expected_version=1))
        c2 = svc.cancel_job(db, CancelJobCommand(actor, orig2.job.id, expected_version=1))
        db.commit()

    # A: 3 concurrent identical retries (default deterministic key) -> 1 created + 2 replays!
    b_same = threading.Barrier(3, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _retry_same() -> tuple[uuid.UUID, bool]:
        with factory() as db:
            b_same.wait()
            res = svc.retry_job(
                db, RetryJobCommand(actor, orig1.job.id, expected_version=c1.job.version)
            )
            db.commit()
            return res.job.id, res.idempotent_replay

    with ThreadPoolExecutor(max_workers=3) as pool:
        same_results = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in (pool.submit(_retry_same), pool.submit(_retry_same), pool.submit(_retry_same))
        ]

    unique_children = {jid for jid, _ in same_results}
    created = sum(1 for _, replay in same_results if not replay)
    replays = sum(1 for _, replay in same_results if replay)
    _assert(len(unique_children) == 1 and created == 1 and replays == 2, f"Unexpected same-key retry results: {same_results!r}.")

    # B: 2 concurrent retries with DIFFERENT keys on orig2 -> 1 created + 1 ActiveRetryAlreadyExistsError!
    b_diff = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _retry_diff(key: str) -> str:
        with factory() as db:
            b_diff.wait()
            try:
                svc.retry_job(
                    db,
                    RetryJobCommand(
                        actor, orig2.job.id, expected_version=c2.job.version, idempotency_key=key
                    ),
                )
                db.commit()
                return "created"
            except ActiveRetryAlreadyExistsError:
                db.rollback()
                return "active_retry_exists"

    with ThreadPoolExecutor(max_workers=2) as pool:
        diff_results = sorted(
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in (pool.submit(_retry_diff, "s19-diff-k1"), pool.submit(_retry_diff, "s19-diff-k2"))
        )
    _assert(
        diff_results == ["active_retry_exists", "created"],
        f"Expected ['active_retry_exists', 'created'], got {diff_results!r}.",
    )


# ---------------------------------------------------------------------------
# Scenario 20 (VF-040): Concurrent stale-lease recovery sweeps (no double recovery)
# ---------------------------------------------------------------------------


def scenario_concurrent_recovery_sweeps(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, ch_ids = _seed_owner_and_channels(
        factory, slugs=("ci-s20-ch1", "ci-s20-ch2", "ci-s20-ch3")
    )
    repo = _make_dev_repo()
    svc = _make_dev_lifecycle_service()
    actor = QueueActorContext(owner_id=owner_id)

    expected_ids: set[uuid.UUID] = set()
    with factory() as db:
        past_ts = _db_clock_now(engine) - timedelta(seconds=10)
        for idx, cid in enumerate(ch_ids):
            repo.enqueue_job(db, EnqueueJobCommand(actor, cid, "mock_noop", f"s20-job-{idx}"))
            claimed = repo.claim_next_job(
                db, ClaimJobCommand(f"ci-s20-w{idx}", f"w{idx}", ("mock_noop",))
            )
            _assert(claimed is not None, "Expected claim in s20.")
            row = db.get(Job, claimed.job_id)
            _assert(row is not None, "Job row missing.")
            row.lease_expires_at = past_ts
            expected_ids.add(claimed.job_id)
        db.commit()

    barrier = threading.Barrier(3, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _sweep() -> list[uuid.UUID]:
        with factory() as db:
            barrier.wait()
            res = svc.recover_stale_leases(db, limit=20)
            db.commit()
            return [item.job_id for item in res.items]

    with ThreadPoolExecutor(max_workers=3) as pool:
        per_worker = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in (pool.submit(_sweep), pool.submit(_sweep), pool.submit(_sweep))
        ]

    all_recovered = [jid for batch in per_worker for jid in batch]
    _assert(
        len(all_recovered) == 3 and set(all_recovered) == expected_ids,
        f"Expected each of 3 stale jobs recovered exactly once, got {per_worker!r}.",
    )

    with factory() as db:
        audits = int(
            db.execute(
                select(func.count(AuditLog.id)).where(AuditLog.action == "job.lease_recovered")
            ).scalar_one()
        )
        _assert(audits == 3, f"Expected 3 job.lease_recovered audit rows, found {audits}.")


# ---------------------------------------------------------------------------
# Scenario 21 (VF-040): Channel archive (with job cancellation) vs atomic job claiming
# ---------------------------------------------------------------------------


def scenario_archive_vs_atomic_job_claiming(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s21-ch",))
    repo = _make_dev_repo(max_active_per_channel=2)
    actor = QueueActorContext(owner_id=owner_id)

    with factory() as db:
        j_run = repo.enqueue_job(db, EnqueueJobCommand(actor, ch_id, "mock_noop", "s21-run"))
        j_q1 = repo.enqueue_job(db, EnqueueJobCommand(actor, ch_id, "mock_noop", "s21-q1"))
        j_q2 = repo.enqueue_job(db, EnqueueJobCommand(actor, ch_id, "mock_noop", "s21-q2"))
        c_run = repo.claim_next_job(db, ClaimJobCommand("ci-s21-w0", "w0", ("mock_noop",)))
        _assert(c_run is not None and c_run.job_id == j_run.job.id, "Expected j_run claimed.")
        db.commit()

    barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _archive_worker() -> None:
        with factory() as db:
            barrier.wait()
            transition_channel_lifecycle(
                db,
                owner_id=owner_id,
                channel_id=ch_id,
                action="archive",
                payload=ChannelLifecycleActionRequest(version=1),
            )
            db.commit()

    def _claim_worker() -> uuid.UUID | None:
        with factory() as db:
            barrier.wait()
            claimed = repo.claim_next_job(
                db, ClaimJobCommand("ci-s21-w1", "w1", ("mock_noop",))
            )
            db.commit()
            return claimed.job_id if claimed is not None else None

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_arch = pool.submit(_archive_worker)
        f_claim = pool.submit(_claim_worker)
        f_arch.result(timeout=_THREAD_TIMEOUT_SECONDS)
        claimed_during_race = f_claim.result(timeout=_THREAD_TIMEOUT_SECONDS)

    with factory() as db:
        ch_row = db.get(Channel, ch_id)
        _assert(ch_row is not None and ch_row.status == ChannelStatus.ARCHIVED.value, "Channel must be archived.")

        for jid in (j_run.job.id, j_q1.job.id, j_q2.job.id):
            row = db.get(Job, jid)
            _assert(row is not None, "Job row missing.")
            if jid == j_run.job.id or jid == claimed_during_race:
                # Any job that was already running (or claimed just before archive locked) must be cancel_requested.
                _assert(
                    row.status == JobStatus.CANCEL_REQUESTED.value
                    and row.cancel_reason == "channel_archived",
                    f"Running job {jid} should be cancel_requested/channel_archived, got {row.status!r}/{row.cancel_reason!r}.",
                )
            else:
                _assert(
                    row.status == JobStatus.CANCELLED.value
                    and row.cancel_reason == "channel_archived",
                    f"Queued job {jid} should be cancelled/channel_archived, got {row.status!r}/{row.cancel_reason!r}.",
                )

        # Post-archive claim must ALWAYS return None.
        _assert(
            repo.claim_next_job(db, ClaimJobCommand("ci-s21-w2", "w2", ("mock_noop",))) is None,
            "Archived channel must never yield claims.",
        )


# ---------------------------------------------------------------------------
# Scenario 22 (VF-040): Overdue expiration sweep under row lock contention
# ---------------------------------------------------------------------------


def scenario_expiration_during_lock_contention(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s22-ch",))
    repo = _make_dev_repo()
    svc = _make_dev_lifecycle_service()
    actor = QueueActorContext(owner_id=owner_id)

    expires_at = _db_clock_now(engine) + timedelta(milliseconds=800)
    with factory() as db:
        j_exp = repo.enqueue_job(
            db,
            EnqueueJobCommand(actor, ch_id, "mock_noop", "s22-exp", expires_at=expires_at),
        )
        db.commit()

    locked_ev = threading.Event()
    release_ev = threading.Event()

    def _holder() -> None:
        with factory() as db:
            db.execute(select(Job.id).where(Job.id == j_exp.job.id).with_for_update()).scalar_one()
            locked_ev.set()
            _assert(release_ev.wait(timeout=_THREAD_TIMEOUT_SECONDS), "Holder timeout.")
            db.rollback()

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder_fut = pool.submit(_holder)
        _assert(locked_ev.wait(timeout=_THREAD_TIMEOUT_SECONDS), "Lock wait timeout.")
        try:
            deadline = time.monotonic() + 5.0
            while _db_clock_now(engine) <= expires_at:
                _assert(time.monotonic() < deadline, "Timed out waiting for expiry.")
                time.sleep(0.02)

            # While locked, SKIP LOCKED expiry sweep skips cleanly without blocking.
            with factory() as db_sweep1:
                res1 = svc.expire_overdue_jobs(db_sweep1, limit=50)
                db_sweep1.commit()
                _assert(res1.expired_count == 0, f"Expected SKIP LOCKED to skip locked job, got {res1}.")
        finally:
            release_ev.set()
            holder_fut.result(timeout=_THREAD_TIMEOUT_SECONDS)

    # After lock release: claim refuses expired job, and expire_overdue_jobs cancels it cleanly.
    with factory() as db:
        _assert(
            repo.claim_next_job(db, ClaimJobCommand("ci-s22-w", "w", ("mock_noop",))) is None,
            "Expired job must not be claimed after lock release.",
        )
        res2 = svc.expire_overdue_jobs(db, limit=50)
        db.commit()
        _assert(res2.expired_count == 1 and res2.expired_job_ids == (j_exp.job.id,), f"Expected 1 expired job, got {res2}.")
        row = db.get(Job, j_exp.job.id)
        _assert(row is not None and row.status == JobStatus.CANCELLED.value and row.cancel_reason == "job_expired", "Expected cancelled/job_expired.")


# ---------------------------------------------------------------------------
# Scenario 23 (VF-040): Atomic job + attempt rollback on forced transaction failure
# ---------------------------------------------------------------------------


def scenario_job_and_attempt_rollback_on_forced_failure(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s23-ch",))
    repo = _make_dev_repo()
    svc = _make_dev_lifecycle_service()

    with factory() as db:
        repo.enqueue_job(
            db, EnqueueJobCommand(QueueActorContext(owner_id=owner_id), ch_id, "mock_noop", "s23-rb")
        )
        c1 = repo.claim_next_job(db, ClaimJobCommand("ci-s23-w", "w", ("mock_noop",)))
        _assert(c1 is not None, "Expected claim in s23.")
        db.commit()

    # Complete flushes both jobs & job_attempts, then caller forces a DB error & rollback before commit.
    with factory() as db:
        svc.complete_job(
            db,
            CompleteJobCommand(
                lease=WorkerLeaseProof(c1.job_id, c1.attempt_id, c1.lease_token),
                result_payload={"should_rollback": True},
            ),
        )
        db.rollback()

    with factory() as db:
        job = db.get(Job, c1.job_id)
        att = db.get(JobAttempt, c1.attempt_id)
        _assert(
            job is not None
            and job.status == JobStatus.RUNNING.value
            and job.lease_token == c1.lease_token
            and job.version == c1.version
            and job.result_payload is None,
            f"Expected job rolled back cleanly to running, got {job!r}.",
        )
        _assert(
            att is not None
            and att.status == JobAttemptStatus.RUNNING.value
            and att.finished_at is None,
            f"Expected attempt rolled back cleanly to running, got {att!r}.",
        )


# ---------------------------------------------------------------------------
# Scenario 24 (VF-040): Opt-in leaf-first retention cleanup with linked retry chains
# ---------------------------------------------------------------------------


def scenario_retention_cleanup_with_linked_retry_chains(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s24-ch",))
    repo = _make_dev_repo()
    svc = _make_dev_lifecycle_service()
    actor = QueueActorContext(owner_id=owner_id)

    now = _db_clock_now(engine)
    old_ts = now - timedelta(days=45)
    recent_ts = now - timedelta(days=5)

    with factory() as db:
        # Chain A (3-level chain, all terminal & aged 45d): root_a <- mid_a <- leaf_a (each with 1 attempt).
        root_a = repo.enqueue_job(db, EnqueueJobCommand(actor, ch_id, "mock_noop", "s24-root-a"))
        c_ra = repo.claim_next_job(db, ClaimJobCommand("ci-s24-w", "w", ("mock_noop",)))
        _assert(c_ra is not None, "Expected root_a claim.")
        svc.fail_job(
            db,
            FailJobCommand(
                WorkerLeaseProof(c_ra.job_id, c_ra.attempt_id, c_ra.lease_token),
                "perm_a",
                "Failed A",
                FailureKind.PERMANENT.value,
            ),
        )
        mid_a = svc.retry_job(db, RetryJobCommand(actor, root_a.job.id, expected_version=db.get(Job, root_a.job.id).version))  # type: ignore[union-attr]
        c_ma = repo.claim_next_job(db, ClaimJobCommand("ci-s24-w", "w", ("mock_noop",)))
        _assert(c_ma is not None, "Expected mid_a claim.")
        svc.fail_job(
            db,
            FailJobCommand(
                WorkerLeaseProof(c_ma.job_id, c_ma.attempt_id, c_ma.lease_token),
                "perm_m",
                "Failed M",
                FailureKind.PERMANENT.value,
            ),
        )
        leaf_a = svc.retry_job(db, RetryJobCommand(actor, mid_a.job.id, expected_version=db.get(Job, mid_a.job.id).version))  # type: ignore[union-attr]
        c_la = repo.claim_next_job(db, ClaimJobCommand("ci-s24-w", "w", ("mock_noop",)))
        _assert(c_la is not None, "Expected leaf_a claim.")
        svc.complete_job(
            db,
            CompleteJobCommand(
                WorkerLeaseProof(c_la.job_id, c_la.attempt_id, c_la.lease_token),
                {"done": True},
            ),
        )

        # Chain B (old parent 45d ago <- recent child 5d ago -> BOTH preserved).
        root_b = repo.enqueue_job(db, EnqueueJobCommand(actor, ch_id, "mock_noop", "s24-root-b"))
        svc.cancel_job(db, CancelJobCommand(actor, root_b.job.id, expected_version=1))
        child_b = svc.retry_job(db, RetryJobCommand(actor, root_b.job.id, expected_version=db.get(Job, root_b.job.id).version))  # type: ignore[union-attr]
        svc.cancel_job(db, CancelJobCommand(actor, child_b.job.id, expected_version=1))

        # Backdate created_at/started_at/completed_at cleanly respecting all PostgreSQL CHECK constraints.
        for jid in (root_a.job.id, mid_a.job.id, leaf_a.job.id, root_b.job.id):
            row = db.get(Job, jid)
            _assert(row is not None, "Chain job missing.")
            row.created_at = old_ts - timedelta(minutes=5)
            row.scheduled_for = old_ts - timedelta(minutes=5)
            if row.started_at is not None:
                row.started_at = old_ts - timedelta(minutes=4)
            if row.last_heartbeat_at is not None:
                row.last_heartbeat_at = old_ts - timedelta(minutes=3)
            if row.cancel_requested_at is not None:
                row.cancel_requested_at = old_ts - timedelta(minutes=2)
            row.completed_at = old_ts
            row.updated_at = old_ts

        rb_child = db.get(Job, child_b.job.id)
        _assert(rb_child is not None, "child_b missing.")
        rb_child.created_at = recent_ts - timedelta(minutes=5)
        rb_child.scheduled_for = recent_ts - timedelta(minutes=5)
        rb_child.cancel_requested_at = recent_ts - timedelta(minutes=1)
        rb_child.completed_at = recent_ts
        rb_child.updated_at = recent_ts

        # Stale offline worker heartbeat (10d ago) vs busy worker heartbeat (10d ago w/ current_job_id).
        hb_old = now - timedelta(days=10)
        db.add_all(
            [
                WorkerHeartbeat(
                    worker_id="ci-s24-hb-old-off",
                    worker_name="old-off",
                    status=WorkerStatus.OFFLINE.value,
                    current_job_id=None,
                    concurrency_limit=1,
                    supported_job_types=["mock_noop"],
                    runtime_metadata={},
                    started_at=hb_old - timedelta(hours=1),
                    last_heartbeat_at=hb_old,
                    updated_at=hb_old,
                ),
                WorkerHeartbeat(
                    worker_id="ci-s24-hb-old-busy",
                    worker_name="old-busy",
                    status=WorkerStatus.BUSY.value,
                    current_job_id=child_b.job.id,
                    concurrency_limit=1,
                    supported_job_types=["mock_noop"],
                    runtime_metadata={},
                    started_at=hb_old - timedelta(hours=1),
                    last_heartbeat_at=hb_old,
                    updated_at=hb_old,
                ),
            ]
        )
        db.commit()

        audits_before = int(db.execute(select(func.count(AuditLog.id))).scalar_one())

        # Leaf-first 3 passes purge leaf_a -> mid_a -> root_a with zero ON DELETE RESTRICT errors.
        p1 = svc.purge_expired_terminal_jobs(db, retention_days=30, batch_size=100)
        db.commit()
        _assert(p1.deleted_jobs_count == 1 and p1.deleted_attempts_count == 1, f"Pass 1 unexpected: {p1}.")
        _assert(db.get(Job, leaf_a.job.id) is None and db.get(Job, mid_a.job.id) is not None, "Pass 1 must delete leaf_a only.")

        p2 = svc.purge_expired_terminal_jobs(db, retention_days=30, batch_size=100)
        db.commit()
        _assert(p2.deleted_jobs_count == 1 and p2.deleted_attempts_count == 1, f"Pass 2 unexpected: {p2}.")
        _assert(db.get(Job, mid_a.job.id) is None and db.get(Job, root_a.job.id) is not None, "Pass 2 must delete mid_a only.")

        p3 = svc.purge_expired_terminal_jobs(db, retention_days=30, batch_size=100)
        db.commit()
        _assert(p3.deleted_jobs_count == 1 and p3.deleted_attempts_count == 1, f"Pass 3 unexpected: {p3}.")
        _assert(db.get(Job, root_a.job.id) is None, "Pass 3 must delete root_a.")

        p4 = svc.purge_expired_terminal_jobs(db, retention_days=30, batch_size=100)
        db.commit()
        _assert(p4.deleted_jobs_count == 0 and p4.deleted_attempts_count == 0, f"Pass 4 must delete 0, got {p4}.")

        # Chain B and all audit_logs must remain completely intact.
        _assert(db.get(Job, root_b.job.id) is not None and db.get(Job, child_b.job.id) is not None, "Chain B must be preserved.")
        audits_after = int(db.execute(select(func.count(AuditLog.id))).scalar_one())
        _assert(audits_after == audits_before, f"audit_logs must never be deleted ({audits_before} vs {audits_after}).")

        # Worker heartbeat retention removes only old row with current_job_id IS NULL.
        hb_purge = svc.purge_stale_worker_heartbeats(db, stale_days=7)
        db.commit()
        _assert(hb_purge.deleted_heartbeats_count == 1, f"Expected 1 purged heartbeat, got {hb_purge}.")
        _assert(db.get(WorkerHeartbeat, "ci-s24-hb-old-off") is None, "Old offline heartbeat should be deleted.")
        _assert(db.get(WorkerHeartbeat, "ci-s24-hb-old-busy") is not None, "Busy heartbeat with current_job_id must be preserved.")


# ---------------------------------------------------------------------------
# Scenario 25 (VF-041): SQLAlchemy identity-map freshness under FOR UPDATE
# ---------------------------------------------------------------------------


def scenario_identity_map_freshness_under_for_update(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    """Verify FOR UPDATE reads with populate_existing=True never use stale ORM cache."""
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s25-ch",))
    repo = _make_dev_repo()
    svc = _make_dev_lifecycle_service()
    actor = QueueActorContext(owner_id=owner_id)

    with factory() as db:
        repo.enqueue_job(db, EnqueueJobCommand(actor, ch_id, "mock_noop", "s25-fresh"))
        c1 = repo.claim_next_job(
            db, ClaimJobCommand("ci-s25-w1", "w1", ("mock_noop",), lease_seconds=60)
        )
        _assert(c1 is not None, "Expected initial claim in s25.")
        db.commit()

    proof = WorkerLeaseProof(c1.job_id, c1.attempt_id, c1.lease_token)

    # Part A: Session A loads & retains Job/JobAttempt in its identity map (status='running');
    # Session B cancels (status='cancel_requested', version+1) and commits;
    # Session A calls renew_job_lease WITHOUT expire_all() -> MUST observe cancel_requested=True!
    with factory() as db_a:
        cached_job = db_a.get(Job, c1.job_id)
        cached_attempt = db_a.get(JobAttempt, c1.attempt_id)
        _assert(
            cached_job is not None
            and cached_job.status == JobStatus.RUNNING.value
            and cached_attempt is not None
            and cached_attempt.status == JobAttemptStatus.RUNNING.value,
            "Session A failed to pre-populate ORM identity map.",
        )

        with factory() as db_b:
            svc.cancel_job(
                db_b,
                CancelJobCommand(actor, c1.job_id, expected_version=c1.version, reason="Cancel B"),
            )
            db_b.commit()

        # Without expire_all(), Session A still holds stale cached_job.status == 'running',
        # yet renew_job_lease's FOR UPDATE + populate_existing=True MUST observe 'cancel_requested'!
        renewed = svc.renew_job_lease(db_a, RenewJobLeaseCommand(lease=proof, lease_seconds=60))
        db_a.commit()
        _assert(
            renewed.cancel_requested is True
            and renewed.status == JobStatus.CANCEL_REQUESTED.value,
            f"Stale identity map hid concurrent cancel_requested: {renewed!r}.",
        )

    # Part B: Session A loads & retains Job/JobAttempt again; Session B completes cooperative cancel
    # (clearing lease_token and finishing attempt) and commits; Session A attempts complete_job ->
    # MUST observe authoritative DB state and raise JobLeaseLostError!
    with factory() as db_a2:
        _ = db_a2.get(Job, c1.job_id)
        _ = db_a2.get(JobAttempt, c1.attempt_id)

        with factory() as db_b2:
            fin = svc.finalize_cancelled_job(db_b2, FinalizeCancelledJobCommand(lease=proof))
            _assert(isinstance(fin, WorkerJobTransitionResult), "Expected WorkerJobTransitionResult.")
            db_b2.commit()

        rejected = False
        try:
            svc.complete_job(db_a2, CompleteJobCommand(lease=proof, result_payload={"stale": True}))
        except JobLeaseLostError:
            rejected = True
            db_a2.rollback()
        _assert(rejected, "Stale identity map allowed late complete_job after Session B cancelled.")


# ---------------------------------------------------------------------------
# Scenario 26 (VF-041): Least-privilege worker PostgreSQL role verification
# ---------------------------------------------------------------------------


def scenario_least_privilege_worker_role_verification(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    """Verify all worker-facing operations succeed under the exact least-privilege DB role."""
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s26-ch",))
    repo = _make_dev_repo()
    svc = _make_dev_lifecycle_service(retry_base_delay_seconds=1.0, retry_max_delay_seconds=10.0)
    actor = QueueActorContext(owner_id=owner_id)
    role_name = "viralflow_ci_restricted_worker"

    # Seed 4 jobs as control-plane owner before testing under restricted worker role.
    with factory() as db:
        j_complete = repo.enqueue_job(db, EnqueueJobCommand(actor, ch_id, "mock_noop", "s26-comp"))
        j_fail = repo.enqueue_job(db, EnqueueJobCommand(actor, ch_id, "mock_noop", "s26-fail", max_attempts=2))
        j_cancel = repo.enqueue_job(db, EnqueueJobCommand(actor, ch_id, "mock_noop", "s26-cancel"))
        j_expire = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor,
                ch_id,
                "mock_noop",
                "s26-expire",
                expires_at=_db_clock_now(engine) + timedelta(seconds=1),
            ),
        )
        db.commit()

    # Create temporary non-superuser restricted role inside disposable CI PostgreSQL ONLY.
    with engine.begin() as conn:
        conn.execute(text(f"DROP ROLE IF EXISTS {role_name}"))
        conn.execute(text(f"CREATE ROLE {role_name} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT"))
        conn.execute(text(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role_name}"))
        conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {role_name}"))
        conn.execute(text(f"GRANT SELECT (id, owner_id, status, version) ON TABLE channels TO {role_name}"))
        conn.execute(text(f"GRANT SELECT ON TABLE channel_settings TO {role_name}"))
        conn.execute(text(f"GRANT SELECT, INSERT, UPDATE ON TABLE jobs, job_attempts, worker_heartbeats TO {role_name}"))
        conn.execute(text(f"GRANT INSERT ON TABLE audit_logs TO {role_name}"))

    try:
        # 1. Worker heartbeats, claim, renewal, progress, and complete_job under restricted role.
        with factory() as db:
            db.execute(text(f"SET LOCAL ROLE {role_name}"))
            hb = repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="ci-s26-worker",
                    worker_name="worker-s26",
                    status=WorkerStatus.IDLE.value,
                    supported_job_types=("mock_noop",),
                ),
            )
            _assert(hb.is_online, "Restricted worker heartbeat failed.")

            c1 = repo.claim_next_job(db, ClaimJobCommand("ci-s26-worker", "worker-s26", ("mock_noop",)))
            _assert(c1 is not None and c1.job_id == j_complete.job.id, "Restricted worker claim 1 failed.")
            p1 = WorkerLeaseProof(c1.job_id, c1.attempt_id, c1.lease_token)
            svc.update_job_progress(db, UpdateJobProgressCommand(lease=p1, progress_percent=50, progress_message="Half"))
            svc.renew_job_lease(db, RenewJobLeaseCommand(lease=p1, lease_seconds=60))
            done = svc.complete_job(db, CompleteJobCommand(lease=p1, result_payload={"ok": True}))
            _assert(isinstance(done, WorkerJobTransitionResult) and done.status == JobStatus.COMPLETED.value, "Restricted complete_job failed.")
            db.commit()

        # 2. fail_job (transient -> retry_scheduled, permanent -> failed + audit_logs INSERT) under restricted role.
        with factory() as db:
            db.execute(text(f"SET LOCAL ROLE {role_name}"))
            c2 = repo.claim_next_job(db, ClaimJobCommand("ci-s26-worker", "worker-s26", ("mock_noop",)))
            _assert(c2 is not None and c2.job_id == j_fail.job.id, "Restricted worker claim 2 failed.")
            f2 = svc.fail_job(
                db,
                FailJobCommand(
                    lease=WorkerLeaseProof(c2.job_id, c2.attempt_id, c2.lease_token),
                    error_code="perm_err",
                    error_message="Permanent failure under restricted role",
                    failure_kind=FailureKind.PERMANENT.value,
                ),
            )
            _assert(f2.status == JobStatus.FAILED.value, "Restricted fail_job failed.")
            db.commit()

        # 3. Claim j_cancel under restricted role, admin requests cancel, restricted worker finalizes cancel.
        with factory() as db:
            db.execute(text(f"SET LOCAL ROLE {role_name}"))
            c3 = repo.claim_next_job(db, ClaimJobCommand("ci-s26-worker", "worker-s26", ("mock_noop",)))
            _assert(c3 is not None and c3.job_id == j_cancel.job.id, "Restricted worker claim 3 failed.")
            db.commit()

        with factory() as db_admin:
            svc.cancel_job(db_admin, CancelJobCommand(actor, c3.job_id, expected_version=c3.version))
            db_admin.commit()

        with factory() as db:
            db.execute(text(f"SET LOCAL ROLE {role_name}"))
            fin3 = svc.finalize_cancelled_job(
                db, FinalizeCancelledJobCommand(lease=WorkerLeaseProof(c3.job_id, c3.attempt_id, c3.lease_token))
            )
            _assert(fin3.status == JobStatus.CANCELLED.value, "Restricted finalize_cancelled_job failed.")
            db.commit()

        # 4. recover_stale_leases & expire_overdue_jobs under restricted role.
        deadline = time.monotonic() + 5.0
        while _db_clock_now(engine) <= j_expire.job.expires_at:  # type: ignore[operator]
            _assert(time.monotonic() < deadline, "Timed out waiting for j_expire.")
            time.sleep(0.02)

        with factory() as db:
            db.execute(text(f"SET LOCAL ROLE {role_name}"))
            exp_res = svc.expire_overdue_jobs(db, limit=50)
            rec_res = svc.recover_stale_leases(db, limit=20)
            _assert(exp_res.expired_count == 1 and rec_res.recovered_count == 0, f"Unexpected restricted sweeps: {exp_res}/{rec_res}.")
            db.commit()

        # 5. Negative privilege proofs: restricted role MUST fail on unauthorized columns/tables/DELETE!
        forbidden_queries = (
            "SELECT slug FROM channels LIMIT 1",
            "SELECT display_name FROM channels LIMIT 1",
            "SELECT id FROM users LIMIT 1",
            "SELECT id FROM auth_sessions LIMIT 1",
            "SELECT id FROM auth_totp_credentials LIMIT 1",
            "SELECT id FROM social_accounts LIMIT 1",
            "SELECT id FROM audit_logs LIMIT 1",
            "DELETE FROM jobs WHERE false",
        )
        for sql_stmt in forbidden_queries:
            with factory() as db:
                db.execute(text(f"SET LOCAL ROLE {role_name}"))
                denied = False
                try:
                    db.execute(text(sql_stmt))
                except Exception as exc:
                    orig = getattr(exc, "orig", None)
                    if getattr(orig, "sqlstate", None) == "42501":
                        denied = True
                    db.rollback()
                _assert(denied, f"Restricted worker role unexpectedly permitted: {sql_stmt}")
    finally:
        with engine.begin() as conn:
            conn.execute(text(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role_name}"))
            conn.execute(text(f"REVOKE ALL ON SCHEMA public FROM {role_name}"))
            conn.execute(text(f"DROP ROLE IF EXISTS {role_name}"))


# ---------------------------------------------------------------------------
# Scenario 27 (VF-046): Composite same-channel retry FK & self-retry rejection
# ---------------------------------------------------------------------------


def scenario_retry_lineage_composite_fk_and_self_retry_rejection(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_a, ch_b) = _seed_owner_and_channels(
        factory, slugs=("ci-s27-ch-a", "ci-s27-ch-b")
    )
    repo = _make_dev_repo()
    actor = QueueActorContext(owner_id=owner_id)

    with factory() as db:
        parent = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=actor,
                channel_id=ch_a,
                job_type="mock_noop",
                idempotency_key="s27-parent-a",
            ),
        ).job
        db.commit()

    # 1. Cross-channel retry lineage MUST be rejected by composite FK fk_jobs_retried_from_same_channel (23503).
    cross_channel_sqlstate: str | None = None
    with factory() as db:
        now = _db_clock_now(engine)
        db.add(
            Job(
                id=uuid.uuid4(),
                channel_id=ch_b,
                created_by_user_id=owner_id,
                retried_from_job_id=parent.id,
                job_type="mock_noop",
                status=JobStatus.QUEUED.value,
                priority=50,
                idempotency_key="s27-cross-channel-retry",
                request_fingerprint="a" * 64,
                input_payload={},
                scheduled_for=now,
                attempt_count=0,
                max_attempts=3,
                timeout_seconds=60,
                created_at=now,
                updated_at=now,
                version=1,
            )
        )
        try:
            db.flush()
        except Exception as exc:
            orig = getattr(exc, "orig", None)
            cross_channel_sqlstate = getattr(orig, "sqlstate", None)
            db.rollback()
    _assert(
        cross_channel_sqlstate == "23503",
        f"Expected SQLSTATE 23503 for cross-channel retry FK violation, got {cross_channel_sqlstate!r}.",
    )

    # 2. Self-referencing retry MUST be rejected by check constraint ck_jobs_no_self_retry (23514).
    self_retry_sqlstate: str | None = None
    with factory() as db:
        now = _db_clock_now(engine)
        self_id = uuid.uuid4()
        db.add(
            Job(
                id=self_id,
                channel_id=ch_a,
                created_by_user_id=owner_id,
                retried_from_job_id=self_id,
                job_type="mock_noop",
                status=JobStatus.QUEUED.value,
                priority=50,
                idempotency_key="s27-self-retry",
                request_fingerprint="b" * 64,
                input_payload={},
                scheduled_for=now,
                attempt_count=0,
                max_attempts=3,
                timeout_seconds=60,
                created_at=now,
                updated_at=now,
                version=1,
            )
        )
        try:
            db.flush()
        except Exception as exc:
            orig = getattr(exc, "orig", None)
            self_retry_sqlstate = getattr(orig, "sqlstate", None)
            db.rollback()
    _assert(
        self_retry_sqlstate == "23514",
        f"Expected SQLSTATE 23514 for self-referencing retry check violation, got {self_retry_sqlstate!r}.",
    )


# ---------------------------------------------------------------------------
# Scenario 28 (VF-046): Concurrent unique running-attempt enforcement (23505)
# ---------------------------------------------------------------------------


def scenario_concurrent_unique_running_attempt_enforcement(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    owner_id, (ch_id,) = _seed_owner_and_channels(factory, slugs=("ci-s28-ch",))
    repo = _make_dev_repo()
    actor = QueueActorContext(owner_id=owner_id)

    with factory() as db:
        job = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=actor,
                channel_id=ch_id,
                job_type="mock_noop",
                idempotency_key="s28-unique-running-attempt",
            ),
        ).job
        db.commit()

    barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _insert_running_attempt(attempt_num: int) -> str:
        with factory() as db:
            now = _db_clock_now(engine)
            db.add(
                JobAttempt(
                    id=uuid.uuid4(),
                    job_id=job.id,
                    channel_id=ch_id,
                    attempt_number=attempt_num,
                    worker_id=f"ci-s28-worker-{attempt_num}",
                    worker_name=f"worker-s28-{attempt_num}",
                    lease_token=uuid.uuid4(),
                    status=JobAttemptStatus.RUNNING.value,
                    started_at=now,
                    created_at=now,
                )
            )
            barrier.wait()
            try:
                db.commit()
                return "inserted"
            except Exception as exc:
                orig = getattr(exc, "orig", None)
                sqlstate = getattr(orig, "sqlstate", None)
                db.rollback()
                return f"error:{sqlstate}"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_insert_running_attempt, 1)
        f2 = pool.submit(_insert_running_attempt, 2)
        outcomes = sorted([f1.result(timeout=_THREAD_TIMEOUT_SECONDS), f2.result(timeout=_THREAD_TIMEOUT_SECONDS)])

    _assert(
        outcomes == ["error:23505", "inserted"],
        f"Expected exactly 1 inserted and 1 SQLSTATE 23505 from ux_job_attempts_one_running_per_job, got {outcomes!r}.",
    )

    with factory() as db:
        running_count = int(
            db.execute(
                select(func.count(JobAttempt.id)).where(
                    JobAttempt.job_id == job.id,
                    JobAttempt.status == JobAttemptStatus.RUNNING.value,
                )
            ).scalar_one()
        )
        _assert(running_count == 1, f"Expected strictly 1 running attempt row, found {running_count}.")


SCENARIOS: tuple[tuple[str, Callable[[Engine, sessionmaker[Session]], None]], ...] = (
    (
        "concurrent_claim_single_job_two_workers",
        scenario_concurrent_claim_single_job_two_workers,
    ),
    (
        "concurrent_claim_multiple_jobs_multiple_workers",
        scenario_concurrent_claim_multiple_jobs_multiple_workers,
    ),
    (
        "concurrent_identical_enqueue_idempotency",
        scenario_concurrent_identical_enqueue_idempotency,
    ),
    (
        "concurrent_conflicting_enqueue_idempotency",
        scenario_concurrent_conflicting_enqueue_idempotency,
    ),
    (
        "concurrent_enqueue_per_channel_capacity_boundary",
        scenario_concurrent_enqueue_per_channel_capacity_boundary,
    ),
    (
        "concurrent_enqueue_global_capacity_boundary",
        scenario_concurrent_enqueue_global_capacity_boundary,
    ),
    (
        "concurrent_claim_per_channel_active_cap",
        scenario_concurrent_claim_per_channel_active_cap,
    ),
    (
        "locked_candidate_row_does_not_block_other_channel",
        scenario_locked_candidate_row_does_not_block_other_channel,
    ),
    (
        "channel_pause_and_archive_racing_with_claim",
        scenario_channel_pause_and_archive_racing_with_claim,
    ),
    (
        "job_expiring_during_lock_contention_not_claimed",
        scenario_job_expiring_during_lock_contention_not_claimed,
    ),
    (
        "failed_attempt_insert_rolls_back_claim",
        scenario_failed_attempt_insert_rolls_back_claim,
    ),
    (
        "short_timeout_clamps_lease_expiry",
        scenario_short_timeout_clamps_lease_expiry,
    ),
    (
        "production_mode_excludes_previously_queued_mock_jobs",
        scenario_production_mode_excludes_previously_queued_mock_jobs,
    ),
    (
        "fairness_priority_aging_and_deterministic_tie_breaking",
        scenario_fairness_priority_aging_and_deterministic_tie_breaking,
    ),
    (
        "worker_heartbeat_atomic_upsert_and_stale_threshold",
        scenario_worker_heartbeat_atomic_upsert_and_stale_threshold,
    ),
    (
        "recovery_vs_late_worker_completion",
        scenario_recovery_vs_late_worker_completion,
    ),
    (
        "renewal_vs_lease_expiration",
        scenario_renewal_vs_lease_expiration,
    ),
    (
        "cancellation_vs_successful_completion",
        scenario_cancellation_vs_successful_completion,
    ),
    (
        "concurrent_identical_manual_retries",
        scenario_concurrent_identical_manual_retries,
    ),
    (
        "concurrent_recovery_sweeps",
        scenario_concurrent_recovery_sweeps,
    ),
    (
        "archive_vs_atomic_job_claiming",
        scenario_archive_vs_atomic_job_claiming,
    ),
    (
        "expiration_during_lock_contention",
        scenario_expiration_during_lock_contention,
    ),
    (
        "job_and_attempt_rollback_on_forced_failure",
        scenario_job_and_attempt_rollback_on_forced_failure,
    ),
    (
        "retention_cleanup_with_linked_retry_chains",
        scenario_retention_cleanup_with_linked_retry_chains,
    ),
    (
        "identity_map_freshness_under_for_update",
        scenario_identity_map_freshness_under_for_update,
    ),
    (
        "least_privilege_worker_role_verification",
        scenario_least_privilege_worker_role_verification,
    ),
    (
        "retry_lineage_composite_fk_and_self_retry_rejection",
        scenario_retry_lineage_composite_fk_and_self_retry_rejection,
    ),
    (
        "concurrent_unique_running_attempt_enforcement",
        scenario_concurrent_unique_running_attempt_enforcement,
    ),
)


def main() -> int:
    """Execute all PostgreSQL 17 job queue integration and concurrency scenarios in CI."""
    url = build_ci_database_url(os.environ)
    engine = create_engine(
        url,
        pool_size=12,
        max_overflow=6,
        pool_timeout=10,
        hide_parameters=True,
        connect_args={
            "connect_timeout": 10,
            "options": "-c statement_timeout=15000 -c lock_timeout=10000",
        },
    )
    factory = sessionmaker(
        bind=engine,
        class_=Session,
        autoflush=False,
        expire_on_commit=False,
    )
    executed = 0
    cleanup_authorized = False
    primary_error: BaseException | None = None
    try:
        with engine.connect() as conn:
            verify_target_identity(
                conn,
                require_empty_schema=False,
                allowed_tables=EXPECTED_HEAD_UPGRADED_TABLES,
            )
        _verify_all_app_tables_empty(engine)
        cleanup_authorized = True
        print(
            "OK: Verified migrated disposable PostgreSQL 17 CI target for job queue suite "
            f"(all {len(EXPECTED_HEAD_APP_TABLES)} tables empty)."
        )

        total = len(SCENARIOS)
        _assert(total > 0, "Scenario registry must not be empty.")

        for idx, (name, runner) in enumerate(SCENARIOS, start=1):
            _truncate_app_tables(engine)
            runner(engine, factory)
            executed += 1
            print(f"OK: [{idx}/{total}] {name}")
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        try:
            if cleanup_authorized:
                try:
                    _truncate_app_tables(engine)
                except Exception as cleanup_exc:
                    if primary_error is not None:
                        primary_error.add_note(
                            f"Post-run cleanup also failed: {type(cleanup_exc).__name__}"
                        )
                        print(
                            "ERROR: Post-run table cleanup failed after primary error "
                            f"({type(cleanup_exc).__name__}).",
                            file=sys.stderr,
                        )
                    else:
                        raise
        finally:
            engine.dispose()

    _assert(
        executed == len(SCENARIOS),
        f"Expected all {len(SCENARIOS)} scenarios to execute, ran {executed}.",
    )
    print(
        f"ALL {executed} POSTGRESQL 17 JOB QUEUE INTEGRATION & CONCURRENCY SCENARIOS PASSED."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
