"""Comprehensive offline unit and integration tests for VF-040 job lifecycle.

Covers:
- Explicit 7-state transition matrix (every valid and invalid pair + terminal immutability).
- Strictly fenced worker mutations (renew_job_lease, update_job_progress, complete_job,
  fail_job, finalize_cancelled_job) with 5-point ownership checks and hard deadlines.
- Failure classification (transient, permanent, timeout), bounded exponential backoff
  with injectable jitter, retry exhaustion, and expiry-aware retry cutoff.
- Owner-scoped admin cancellation (immediate, cooperative, idempotent, version conflict,
  foreign owner 404, cancellation-vs-completion race, no auto-retry on cancelled jobs).
- Idempotent manual retry (default & explicit keys, replay, conflict, active-child guard,
  archived channel block, production mock lockout, non-terminal block).
- Bounded crash recovery (recover_stale_leases) and overdue expiration (expire_overdue_jobs).
- Channel archive integration preserving paused semantics.
- Error, cancel-reason, and progress-message sanitization (secrets/DSNs/tracebacks/500-char cap).
- Transaction rollback atomicity on storage failures.
- Explicit opt-in leaf-first retention cleanup preserving retry chains and audit logs.

Note: Real multi-connection PostgreSQL 17 locking, SKIP LOCKED recovery races,
and clock_timestamp() concurrency are verified separately against PostgreSQL 17.
"""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
import json
from unittest.mock import patch
import uuid

import pytest
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.channels.schemas import ChannelLifecycleActionRequest
from app.channels.service import transition_channel_lifecycle
from app.jobs import (
    ALLOWED_JOB_TRANSITIONS,
    ActiveRetryAlreadyExistsError,
    CancelJobCommand,
    ClaimJobCommand,
    CompleteJobCommand,
    EnqueueJobCommand,
    FailJobCommand,
    FailureKind,
    FinalizeCancelledJobCommand,
    InvalidJobStateTransitionError,
    JobChannelArchivedError,
    JobIdempotencyConflictError,
    JobLeaseLostError,
    JobLifecycleService,
    JobNotFoundError,
    JobQueueRepository,
    JobQueueStorageUnavailableError,
    JobValidationError,
    JobVersionConflictError,
    MockJobsDisabledError,
    QueueActorContext,
    QueuePolicyConfig,
    RenewJobLeaseCommand,
    RetryBackoffPolicy,
    RetryJobCommand,
    TERMINAL_JOB_STATUSES,
    UpdateJobProgressCommand,
    UpsertWorkerHeartbeatCommand,
    WorkerLeaseProof,
    can_transition_job_status,
    sanitize_cancel_reason,
    sanitize_error_code,
    sanitize_error_message,
    sanitize_progress_message,
    validate_job_transition,
)
from app.models.audit_log import AuditLog
from app.models.channel import Channel, ChannelStatus
from app.models.channel_settings import ChannelSettings
from app.models.job import Job, JobStatus
from app.models.job_attempt import JobAttempt, JobAttemptStatus
from app.models.user import User
from app.models.worker_heartbeat import WorkerHeartbeat, WorkerStatus


@pytest.fixture(autouse=True)
def _sqlite_pg_array_shim() -> Generator[None, None, None]:
    """Serialize PostgreSQL ARRAY(Text) columns as JSON on in-memory SQLite engines."""
    orig_bind = postgresql.ARRAY.bind_processor
    orig_result = postgresql.ARRAY.result_processor

    def _patched_bind(self: postgresql.ARRAY[object], dialect: object) -> object:
        if getattr(dialect, "name", "") == "sqlite":
            return lambda value: json.dumps(list(value)) if value is not None else None
        return orig_bind(self, dialect)

    def _patched_result(
        self: postgresql.ARRAY[object], dialect: object, coltype: object
    ) -> object:
        if getattr(dialect, "name", "") == "sqlite":
            return lambda value: json.loads(value) if isinstance(value, str) else value
        return orig_result(self, dialect, coltype)

    with (
        patch.object(postgresql.ARRAY, "bind_processor", _patched_bind),
        patch.object(postgresql.ARRAY, "result_processor", _patched_result),
    ):
        yield


def _create_sqlite_lifecycle_factory() -> tuple[object, sessionmaker[Session]]:
    engine = create_engine("sqlite:///:memory:")
    event.listen(
        engine,
        "connect",
        lambda dbapi_conn, _record: dbapi_conn.execute("PRAGMA foreign_keys = ON"),
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE users (
                    id CHAR(32) PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    is_active BOOLEAN NOT NULL DEFAULT 1,
                    last_login_at DATETIME,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE channels (
                    id CHAR(32) PRIMARY KEY,
                    owner_id CHAR(32) NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                    slug TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'draft',
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    description TEXT,
                    branding_config JSON NOT NULL DEFAULT '{}',
                    activated_at DATETIME,
                    paused_at DATETIME,
                    archived_at DATETIME,
                    version INTEGER NOT NULL DEFAULT 1
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE channel_settings (
                    channel_id CHAR(32) PRIMARY KEY REFERENCES channels(id) ON DELETE RESTRICT,
                    language TEXT NOT NULL DEFAULT 'en',
                    timezone TEXT NOT NULL DEFAULT 'Asia/Colombo',
                    categories JSON NOT NULL,
                    daily_target INTEGER NOT NULL DEFAULT 2,
                    time_windows JSON NOT NULL DEFAULT '[]',
                    retention_hours INTEGER NOT NULL DEFAULT 24,
                    auto_publish BOOLEAN NOT NULL DEFAULT 0,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    target_regions JSON NOT NULL DEFAULT '["US"]',
                    custom_niches JSON NOT NULL DEFAULT '[]',
                    automation_mode TEXT NOT NULL DEFAULT 'manual',
                    auto_generate BOOLEAN NOT NULL DEFAULT 0,
                    require_manual_review BOOLEAN NOT NULL DEFAULT 1,
                    daily_generation_limit INTEGER NOT NULL DEFAULT 3,
                    min_duration_seconds INTEGER NOT NULL DEFAULT 20,
                    target_duration_seconds INTEGER NOT NULL DEFAULT 35,
                    max_duration_seconds INTEGER NOT NULL DEFAULT 55,
                    schedule_optimization_enabled BOOLEAN NOT NULL DEFAULT 0,
                    content_preferences JSON NOT NULL DEFAULT '{}',
                    media_preferences JSON NOT NULL DEFAULT '{}',
                    version INTEGER NOT NULL DEFAULT 1
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE channel_schedule_slots (
                    id CHAR(32) PRIMARY KEY,
                    channel_id CHAR(32) NOT NULL REFERENCES channels(id) ON DELETE RESTRICT,
                    day_of_week INTEGER NOT NULL,
                    local_time TEXT NOT NULL,
                    is_enabled BOOLEAN NOT NULL DEFAULT 1,
                    source TEXT NOT NULL DEFAULT 'manual',
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE social_accounts (
                    id CHAR(32) PRIMARY KEY,
                    channel_id CHAR(32) NOT NULL REFERENCES channels(id) ON DELETE RESTRICT,
                    platform TEXT NOT NULL,
                    external_account_id TEXT,
                    display_name TEXT NOT NULL,
                    credential_ref TEXT,
                    token_expires_at DATETIME,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    external_handle TEXT,
                    platform_config JSON NOT NULL DEFAULT '{}',
                    daily_publish_limit INTEGER NOT NULL DEFAULT 2,
                    last_verified_at DATETIME,
                    last_error_code TEXT,
                    version INTEGER NOT NULL DEFAULT 1
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE audit_logs (
                    id CHAR(32) PRIMARY KEY,
                    actor_id CHAR(32) REFERENCES users(id) ON DELETE RESTRICT,
                    channel_id CHAR(32) REFERENCES channels(id) ON DELETE RESTRICT,
                    action TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_id CHAR(32),
                    details JSON NOT NULL DEFAULT '{}',
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE jobs (
                    id CHAR(32) PRIMARY KEY,
                    channel_id CHAR(32) NOT NULL REFERENCES channels(id) ON DELETE RESTRICT,
                    created_by_user_id CHAR(32) REFERENCES users(id) ON DELETE RESTRICT,
                    retried_from_job_id CHAR(32),
                    job_type TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    priority INTEGER NOT NULL DEFAULT 50,
                    idempotency_key TEXT NOT NULL,
                    request_fingerprint TEXT NOT NULL,
                    input_payload JSON NOT NULL DEFAULT '{}',
                    result_payload JSON,
                    progress_percent INTEGER NOT NULL DEFAULT 0,
                    progress_message TEXT,
                    scheduled_for DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    expires_at DATETIME,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    timeout_seconds INTEGER NOT NULL DEFAULT 300,
                    locked_by TEXT,
                    lease_token CHAR(32),
                    lease_expires_at DATETIME,
                    execution_deadline_at DATETIME,
                    last_heartbeat_at DATETIME,
                    last_error_code TEXT,
                    last_error_message TEXT,
                    cancel_requested_at DATETIME,
                    cancel_requested_by CHAR(32) REFERENCES users(id) ON DELETE RESTRICT,
                    cancel_reason TEXT,
                    started_at DATETIME,
                    completed_at DATETIME,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    version INTEGER NOT NULL DEFAULT 1,
                    UNIQUE (channel_id, id),
                    UNIQUE (channel_id, idempotency_key),
                    FOREIGN KEY (channel_id, retried_from_job_id)
                        REFERENCES jobs(channel_id, id) ON DELETE RESTRICT
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE job_attempts (
                    id CHAR(32) PRIMARY KEY,
                    job_id CHAR(32) NOT NULL,
                    channel_id CHAR(32) NOT NULL,
                    attempt_number INTEGER NOT NULL,
                    worker_id TEXT NOT NULL,
                    worker_name TEXT NOT NULL,
                    lease_token CHAR(32) NOT NULL,
                    status TEXT NOT NULL DEFAULT 'running',
                    started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    finished_at DATETIME,
                    duration_ms INTEGER,
                    error_code TEXT,
                    error_message TEXT,
                    retryable BOOLEAN,
                    result_summary JSON,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (job_id, attempt_number),
                    UNIQUE (job_id, lease_token),
                    FOREIGN KEY (channel_id, job_id)
                        REFERENCES jobs(channel_id, id) ON DELETE RESTRICT
                )
                """
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX ux_job_attempts_one_running_per_job "
                "ON job_attempts (job_id) WHERE status = 'running'"
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE worker_heartbeats (
                    worker_id TEXT PRIMARY KEY,
                    worker_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'idle',
                    current_job_id CHAR(32) REFERENCES jobs(id) ON DELETE SET NULL,
                    concurrency_limit INTEGER NOT NULL DEFAULT 1,
                    supported_job_types JSON NOT NULL DEFAULT '[]',
                    runtime_metadata JSON NOT NULL DEFAULT '{}',
                    started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    last_heartbeat_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE content_ideas (
                    id CHAR(32) PRIMARY KEY,
                    channel_id CHAR(32) NOT NULL REFERENCES channels(id) ON DELETE RESTRICT,
                    source_job_id CHAR(32),
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (channel_id, source_job_id)
                        REFERENCES jobs(channel_id, id) ON DELETE RESTRICT
                )
                """
            )
        )
    return engine, sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _seed_owner_channel(
    db: Session,
    *,
    now: datetime,
    email: str = "admin@example.invalid",
    slug: str = "twistloop",
    status: str = ChannelStatus.ACTIVE.value,
) -> tuple[User, Channel]:
    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is None:
        user = User(
            id=uuid.uuid4(),
            email=email,
            password_hash="synthetic-hash",
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        db.add(user)
        db.flush()

    channel = Channel(
        id=uuid.uuid4(),
        owner_id=user.id,
        slug=slug,
        display_name="TwistLoop",
        status=status,
        activated_at=now if status == ChannelStatus.ACTIVE.value else None,
        paused_at=now if status == ChannelStatus.PAUSED.value else None,
        archived_at=now if status == ChannelStatus.ARCHIVED.value else None,
        created_at=now,
        updated_at=now,
        version=1,
    )
    db.add(channel)
    db.flush()
    db.add(ChannelSettings(channel_id=channel.id, categories=["comedy_memes"]))
    db.flush()
    return user, channel


# ---------------------------------------------------------------------------
# A. Explicit 7-State Transition Matrix, Backoff & Sanitization
# ---------------------------------------------------------------------------


def test_seven_state_transition_matrix_is_exhaustive_and_terminal_immutable() -> None:
    """Every valid and invalid (from, to) pair across all 7 states matches ADR-0004."""
    all_states = [s.value for s in JobStatus]
    assert set(ALLOWED_JOB_TRANSITIONS.keys()) == set(all_states)

    for src in all_states:
        expected_targets = ALLOWED_JOB_TRANSITIONS[src]
        if src in TERMINAL_JOB_STATUSES:
            assert expected_targets == frozenset()
        for dst in all_states:
            if dst in expected_targets:
                assert can_transition_job_status(src, dst) is True
                validate_job_transition(src, dst)
            else:
                assert can_transition_job_status(src, dst) is False
                with pytest.raises(InvalidJobStateTransitionError):
                    validate_job_transition(src, dst)

    assert can_transition_job_status("unknown", "queued") is False


def test_retry_backoff_policy_exponential_cap_and_injectable_jitter() -> None:
    """Exponential backoff grows 30 -> 60 -> 120 -> ... capped at 900s with deterministic jitter."""
    policy = RetryBackoffPolicy(
        base_delay_seconds=30.0,
        max_delay_seconds=900.0,
        jitter_min_factor=0.8,
        jitter_max_factor=1.2,
    )
    # Neutral jitter (1.0): exact powers of two capped at 900s.
    assert policy.compute_delay_seconds(attempt_number=1, jitter_fn=lambda a, b: 1.0) == 30.0
    assert policy.compute_delay_seconds(attempt_number=2, jitter_fn=lambda a, b: 1.0) == 60.0
    assert policy.compute_delay_seconds(attempt_number=3, jitter_fn=lambda a, b: 1.0) == 120.0
    assert policy.compute_delay_seconds(attempt_number=6, jitter_fn=lambda a, b: 1.0) == 900.0
    assert policy.compute_delay_seconds(attempt_number=10, jitter_fn=lambda a, b: 1.0) == 900.0

    # Min/max jitter boundaries + ceiling clamp at max_delay_seconds.
    assert policy.compute_delay_seconds(attempt_number=1, jitter_fn=lambda a, b: a) == 24.0
    assert policy.compute_delay_seconds(attempt_number=1, jitter_fn=lambda a, b: b) == 36.0
    assert policy.compute_delay_seconds(attempt_number=6, jitter_fn=lambda a, b: b) == 900.0

    with pytest.raises(JobValidationError):
        policy.compute_delay_seconds(attempt_number=0)


def test_error_and_text_sanitization_redacts_secrets_urls_tracebacks_and_truncates() -> None:
    """Error messages strip stack traces, credentials, tokens, URLs and enforce <= 500 chars."""
    raw_secret_err = (
        "Failed calling https://admin:superpass@db.example.com/neondb "
        "Authorization=Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature123 "
        "api_key=sk-secret123456\nTraceback (most recent call last):\n"
        '  File "/app/secret.py", line 42, in run\n    raise RuntimeError("boom")'
    )
    sanitized = sanitize_error_message(raw_secret_err)
    assert sanitized is not None
    assert "superpass" not in sanitized
    assert "sk-secret123456" not in sanitized
    assert "eyJhbGciOiJIUzI1NiJ9" not in sanitized
    assert "/app/secret.py" not in sanitized
    assert len(sanitized) <= 500

    # Length truncation strictly respects 500-char DB CHECK limit.
    long_msg = sanitize_error_message("x" * 700)
    assert long_msg is not None and len(long_msg) == 500 and long_msg.endswith("...")

    # Error code, cancel reason, and progress message validation.
    assert sanitize_error_code("provider_timeout_504") == "provider_timeout_504"
    with pytest.raises(JobValidationError):
        sanitize_error_code("bad error code with spaces")
    assert sanitize_cancel_reason("  Operator\trequested   stop ") == "Operator requested stop"
    with pytest.raises(JobValidationError):
        sanitize_cancel_reason("a" * 201)
    assert sanitize_progress_message("Step 1 of 4") == "Step 1 of 4"
    assert len(sanitize_progress_message("p" * 250) or "") == 200


# ---------------------------------------------------------------------------
# B. 5-Point Lease Fencing, Renewal, Progress, Completion & Hard Deadlines
# ---------------------------------------------------------------------------


def test_fenced_worker_renewal_progress_completion_and_lease_loss_rejection() -> None:
    """Validates all 5 lease ownership points, deadline clamping, and stale-worker rejection."""
    engine, factory = _create_sqlite_lifecycle_factory()
    t0 = datetime(2026, 12, 31, 5, 0, 0, tzinfo=UTC)
    clock = [t0]
    policy = QueuePolicyConfig(app_env="development", enable_mock_jobs=True)
    repo = JobQueueRepository(policy=policy, now_fn=lambda: clock[0])
    svc = JobLifecycleService(
        policy=policy, now_fn=lambda: clock[0], jitter_fn=lambda a, b: 1.0
    )
    try:
        with factory() as db:
            user, ch = _seed_owner_channel(db, now=t0)
            enq = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=user.id),
                    channel_id=ch.id,
                    job_type="mock_noop",
                    idempotency_key="fence-job-1",
                    timeout_seconds=120,
                ),
            )
            claimed = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="w-1",
                    worker_name="worker-1",
                    supported_job_types=("mock_noop",),
                    lease_seconds=90,
                ),
            )
            assert claimed is not None
            db.commit()

            proof = WorkerLeaseProof(
                job_id=claimed.job_id,
                attempt_id=claimed.attempt_id,
                lease_token=claimed.lease_token,
            )
            # Repr must redact lease_token.
            assert str(claimed.lease_token) not in repr(proof)

            # Wrong lease_token / wrong job_id / wrong attempt_id all fail with JobLeaseLostError.
            with pytest.raises(JobLeaseLostError):
                svc.renew_job_lease(
                    db,
                    RenewJobLeaseCommand(
                        lease=WorkerLeaseProof(claimed.job_id, claimed.attempt_id, uuid.uuid4())
                    ),
                )
            with pytest.raises(JobLeaseLostError):
                svc.renew_job_lease(
                    db,
                    RenewJobLeaseCommand(
                        lease=WorkerLeaseProof(uuid.uuid4(), claimed.attempt_id, claimed.lease_token)
                    ),
                )
            with pytest.raises(JobLeaseLostError):
                svc.update_job_progress(
                    db,
                    UpdateJobProgressCommand(
                        lease=WorkerLeaseProof(claimed.job_id, uuid.uuid4(), claimed.lease_token),
                        progress_percent=25,
                    ),
                )

            # Valid progress update at t0 + 20s preserves lease_expires_at.
            clock[0] = t0 + timedelta(seconds=20)
            prog = svc.update_job_progress(
                db,
                UpdateJobProgressCommand(
                    lease=proof, progress_percent=40, progress_message="Halfway"
                ),
            )
            db.commit()
            assert prog.progress_percent == 40
            assert prog.progress_message == "Halfway"
            assert prog.lease_expires_at == t0 + timedelta(seconds=90)
            assert prog.cancel_requested is False

            # Lease renewal at t0 + 60s with 90s requested clamps strictly to execution_deadline_at (t0 + 120s).
            clock[0] = t0 + timedelta(seconds=60)
            renewed = svc.renew_job_lease(
                db,
                RenewJobLeaseCommand(lease=proof, lease_seconds=90, progress_percent=75),
            )
            db.commit()
            assert renewed.lease_expires_at == t0 + timedelta(seconds=120)
            assert renewed.execution_deadline_at == t0 + timedelta(seconds=120)
            assert renewed.progress_percent == 75

            # At exact hard deadline (t0 + 120s), renewal and completion MUST fail BEFORE recovery runs!
            clock[0] = t0 + timedelta(seconds=120)
            with pytest.raises(JobLeaseLostError):
                svc.renew_job_lease(db, RenewJobLeaseCommand(lease=proof))
            with pytest.raises(JobLeaseLostError):
                svc.complete_job(
                    db, CompleteJobCommand(lease=proof, result_payload={"ok": True})
                )

            # Step clock back inside lease (t0 + 100s) and verify clean completion.
            clock[0] = t0 + timedelta(seconds=100)
            done = svc.complete_job(
                db,
                CompleteJobCommand(
                    lease=proof,
                    result_payload={"simulated": True},
                    result_summary={"steps": 4},
                ),
            )
            db.commit()
            assert done.status == JobStatus.COMPLETED.value
            assert done.progress_percent == 100
            assert done.completed_at == t0 + timedelta(seconds=100)

            job_row = db.get(Job, enq.job.id)
            att_row = db.get(JobAttempt, claimed.attempt_id)
            assert job_row is not None and job_row.lease_token is None
            assert att_row is not None and att_row.status == JobAttemptStatus.SUCCEEDED.value
            assert att_row.duration_ms == 100_000
    finally:
        engine.dispose()


def test_expired_lease_rejected_before_recovery_and_stale_worker_after_reclaim() -> None:
    """Expired worker fails before recovery sweep and cannot touch job after Worker B reclaims."""
    engine, factory = _create_sqlite_lifecycle_factory()
    t0 = datetime(2026, 12, 31, 5, 0, 0, tzinfo=UTC)
    clock = [t0]
    policy = QueuePolicyConfig(app_env="development", enable_mock_jobs=True)
    repo = JobQueueRepository(policy=policy, now_fn=lambda: clock[0])
    svc = JobLifecycleService(
        policy=policy, now_fn=lambda: clock[0], jitter_fn=lambda a, b: 1.0
    )
    try:
        with factory() as db:
            user, ch = _seed_owner_channel(db, now=t0)
            repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=user.id),
                    channel_id=ch.id,
                    job_type="mock_noop",
                    idempotency_key="stale-reclaim-1",
                    timeout_seconds=300,
                ),
            )
            c1 = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="w-old",
                    worker_name="worker-old",
                    supported_job_types=("mock_noop",),
                    lease_seconds=60,
                ),
            )
            assert c1 is not None
            db.commit()
            old_proof = WorkerLeaseProof(c1.job_id, c1.attempt_id, c1.lease_token)

            # Lease expires at t0 + 60s; BEFORE recovery runs, Worker A is already rejected!
            clock[0] = t0 + timedelta(seconds=61)
            with pytest.raises(JobLeaseLostError):
                svc.renew_job_lease(db, RenewJobLeaseCommand(lease=old_proof))
            with pytest.raises(JobLeaseLostError):
                svc.complete_job(db, CompleteJobCommand(lease=old_proof, result_payload={"late": True}))

            # Recovery sweep reclaims stale lease -> retry_scheduled (backoff 30s -> t0 + 91s).
            rec = svc.recover_stale_leases(db, limit=20)
            db.commit()
            assert rec.recovered_count == 1
            assert rec.items[0].new_status == JobStatus.RETRY_SCHEDULED.value
            assert rec.items[0].attempt_outcome == JobAttemptStatus.LEASE_EXPIRED.value

            # Worker B reclaims at t0 + 92s with brand-new lease_token and attempt #2.
            clock[0] = t0 + timedelta(seconds=92)
            c2 = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="w-new",
                    worker_name="worker-new",
                    supported_job_types=("mock_noop",),
                    lease_seconds=60,
                ),
            )
            assert c2 is not None and c2.attempt_number == 2
            db.commit()

            # Old Worker A attempts late completion/failure -> JobLeaseLostError; Worker B untouched!
            with pytest.raises(JobLeaseLostError):
                svc.complete_job(db, CompleteJobCommand(lease=old_proof, result_payload={"stale": 1}))
            with pytest.raises(JobLeaseLostError):
                svc.fail_job(
                    db,
                    FailJobCommand(
                        lease=old_proof,
                        error_code="stale_err",
                        error_message="stale",
                        failure_kind=FailureKind.PERMANENT.value,
                    ),
                )

            # Worker B completes cleanly.
            done = svc.complete_job(
                db,
                CompleteJobCommand(
                    lease=WorkerLeaseProof(c2.job_id, c2.attempt_id, c2.lease_token),
                    result_payload={"winner": "worker-new"},
                ),
            )
            db.commit()
            assert done.status == JobStatus.COMPLETED.value
            assert done.attempt_count == 2
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# C. Failure Classification, Retry Exhaustion, Cancellation & Races
# ---------------------------------------------------------------------------


def test_failure_classification_retry_exhaustion_and_expiry_cutoff() -> None:
    """Transient/timeout retries advance backoff until max_attempts; permanent & expiry cutoff fail immediately."""
    engine, factory = _create_sqlite_lifecycle_factory()
    t0 = datetime(2026, 12, 31, 5, 0, 0, tzinfo=UTC)
    clock = [t0]
    policy = QueuePolicyConfig(app_env="development", enable_mock_jobs=True)
    repo = JobQueueRepository(policy=policy, now_fn=lambda: clock[0])
    svc = JobLifecycleService(
        policy=policy, now_fn=lambda: clock[0], jitter_fn=lambda a, b: 1.0
    )
    try:
        with factory() as db:
            user, ch = _seed_owner_channel(db, now=t0)
            actor = QueueActorContext(owner_id=user.id)

            # 1. max_attempts=2: attempt 1 transient -> retry_scheduled (+30s); attempt 2 timeout -> failed!
            repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor,
                    channel_id=ch.id,
                    job_type="mock_noop",
                    idempotency_key="retry-exhaust",
                    max_attempts=2,
                ),
            )
            c1 = repo.claim_next_job(
                db, ClaimJobCommand("w1", "w1", ("mock_noop",), lease_seconds=60)
            )
            assert c1 is not None
            clock[0] = t0 + timedelta(seconds=5)
            f1 = svc.fail_job(
                db,
                FailJobCommand(
                    lease=WorkerLeaseProof(c1.job_id, c1.attempt_id, c1.lease_token),
                    error_code="rate_limited",
                    error_message="429 from https://user:pw@api.example/v1",
                    failure_kind=FailureKind.TRANSIENT.value,
                ),
            )
            db.commit()
            assert f1.status == JobStatus.RETRY_SCHEDULED.value
            assert f1.scheduled_for == t0 + timedelta(seconds=35)
            assert f1.last_error_message is not None and "pw" not in f1.last_error_message

            clock[0] = t0 + timedelta(seconds=36)
            c2 = repo.claim_next_job(
                db, ClaimJobCommand("w1", "w1", ("mock_noop",), lease_seconds=60)
            )
            assert c2 is not None and c2.attempt_number == 2
            f2 = svc.fail_job(
                db,
                FailJobCommand(
                    lease=WorkerLeaseProof(c2.job_id, c2.attempt_id, c2.lease_token),
                    error_code="handler_timeout",
                    error_message="Exceeded timeout",
                    failure_kind=FailureKind.TIMEOUT.value,
                ),
            )
            db.commit()
            assert f2.status == JobStatus.FAILED.value
            assert f2.completed_at is not None
            att2 = db.get(JobAttempt, c2.attempt_id)
            assert att2 is not None and att2.status == JobAttemptStatus.TIMED_OUT.value

            # 2. Retry window exceeding job.expires_at fails immediately rather than scheduling unclaimable retry.
            clock[0] = t0 + timedelta(minutes=5)
            repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor,
                    channel_id=ch.id,
                    job_type="mock_noop",
                    idempotency_key="retry-expiry-cutoff",
                    max_attempts=3,
                    expires_at=clock[0] + timedelta(seconds=20),
                ),
            )
            c3 = repo.claim_next_job(
                db, ClaimJobCommand("w1", "w1", ("mock_noop",), lease_seconds=60)
            )
            assert c3 is not None
            f3 = svc.fail_job(
                db,
                FailJobCommand(
                    lease=WorkerLeaseProof(c3.job_id, c3.attempt_id, c3.lease_token),
                    error_code="transient_err",
                    error_message="Temporary error",
                    failure_kind=FailureKind.TRANSIENT.value,
                ),
            )
            db.commit()
            assert f3.status == JobStatus.FAILED.value
    finally:
        engine.dispose()


def test_cancellation_immediate_cooperative_races_and_owner_version_guards() -> None:
    """Tests immediate cancel, cooperative cancel, cancel-vs-complete race, and no auto-retry on cancel."""
    engine, factory = _create_sqlite_lifecycle_factory()
    t0 = datetime(2026, 12, 31, 5, 0, 0, tzinfo=UTC)
    clock = [t0]
    policy = QueuePolicyConfig(app_env="development", enable_mock_jobs=True)
    repo = JobQueueRepository(policy=policy, now_fn=lambda: clock[0])
    svc = JobLifecycleService(
        policy=policy, now_fn=lambda: clock[0], jitter_fn=lambda a, b: 1.0
    )
    try:
        with factory() as db:
            owner1, ch1 = _seed_owner_channel(db, now=t0, email="o1@example.invalid", slug="ch-o1")
            owner2, _ = _seed_owner_channel(db, now=t0, email="o2@example.invalid", slug="ch-o2")
            actor1 = QueueActorContext(owner_id=owner1.id)
            actor2 = QueueActorContext(owner_id=owner2.id)

            # 1. Immediate cancellation of queued job + foreign owner 404 + version conflict 409.
            j_q = repo.enqueue_job(
                db, EnqueueJobCommand(actor1, ch1.id, "mock_noop", "cancel-q")
            )
            db.commit()
            with pytest.raises(JobNotFoundError):
                svc.cancel_job(db, CancelJobCommand(actor2, j_q.job.id, expected_version=1))
            with pytest.raises(JobVersionConflictError):
                svc.cancel_job(db, CancelJobCommand(actor1, j_q.job.id, expected_version=99))

            c_res = svc.cancel_job(
                db, CancelJobCommand(actor1, j_q.job.id, expected_version=1, reason="Not needed")
            )
            db.commit()
            assert c_res.job.status == JobStatus.CANCELLED.value
            assert c_res.job.cancel_reason == "Not needed"
            assert c_res.already_cancel_requested is False

            # Terminal job cannot be cancelled again.
            with pytest.raises(InvalidJobStateTransitionError):
                svc.cancel_job(db, CancelJobCommand(actor1, j_q.job.id, expected_version=c_res.job.version))

            # 2. Cooperative cancellation on running job: renew detects cancel_requested, repeated cancel is idempotent, finalize_cancelled_job finishes.
            j_coop = repo.enqueue_job(
                db, EnqueueJobCommand(actor1, ch1.id, "mock_noop", "cancel-coop")
            )
            claimed = repo.claim_next_job(db, ClaimJobCommand("w1", "w1", ("mock_noop",)))
            assert claimed is not None
            db.commit()
            proof = WorkerLeaseProof(claimed.job_id, claimed.attempt_id, claimed.lease_token)

            req = svc.cancel_job(
                db, CancelJobCommand(actor1, j_coop.job.id, expected_version=claimed.version, reason="Stop now")
            )
            db.commit()
            assert req.job.status == JobStatus.CANCEL_REQUESTED.value
            assert req.already_cancel_requested is False

            # Repeated cancel with matching version returns idempotent already_cancel_requested=True.
            req_again = svc.cancel_job(
                db, CancelJobCommand(actor1, j_coop.job.id, expected_version=req.job.version)
            )
            assert req_again.already_cancel_requested is True

            # Worker heartbeat renewal returns cancel_requested=True.
            renewed = svc.renew_job_lease(db, RenewJobLeaseCommand(lease=proof))
            assert renewed.cancel_requested is True
            assert renewed.status == JobStatus.CANCEL_REQUESTED.value

            final_cancelled = svc.finalize_cancelled_job(db, FinalizeCancelledJobCommand(lease=proof))
            db.commit()
            assert final_cancelled.status == JobStatus.CANCELLED.value
            assert final_cancelled.cancel_reason == "Stop now"

            # 3. Cancel-vs-complete race: worker beats abort while still leased -> completed wins!
            j_race = repo.enqueue_job(
                db, EnqueueJobCommand(actor1, ch1.id, "mock_noop", "cancel-complete-race")
            )
            c_race = repo.claim_next_job(db, ClaimJobCommand("w1", "w1", ("mock_noop",)))
            assert c_race is not None
            svc.cancel_job(db, CancelJobCommand(actor1, j_race.job.id, expected_version=c_race.version))
            done_race = svc.complete_job(
                db,
                CompleteJobCommand(
                    lease=WorkerLeaseProof(c_race.job_id, c_race.attempt_id, c_race.lease_token),
                    result_payload={"beat_cancel": True},
                ),
            )
            db.commit()
            assert done_race.status == JobStatus.COMPLETED.value

            # 4. Transient failure on cancel_requested NEVER auto-retries -> transitions to cancelled!
            j_noretry = repo.enqueue_job(
                db, EnqueueJobCommand(actor1, ch1.id, "mock_noop", "cancel-no-retry", max_attempts=3)
            )
            c_nr = repo.claim_next_job(db, ClaimJobCommand("w1", "w1", ("mock_noop",)))
            assert c_nr is not None
            svc.cancel_job(db, CancelJobCommand(actor1, j_noretry.job.id, expected_version=c_nr.version))
            f_nr = svc.fail_job(
                db,
                FailJobCommand(
                    lease=WorkerLeaseProof(c_nr.job_id, c_nr.attempt_id, c_nr.lease_token),
                    error_code="transient_network",
                    error_message="Connection dropped",
                    failure_kind=FailureKind.TRANSIENT.value,
                ),
            )
            db.commit()
            assert f_nr.status == JobStatus.CANCELLED.value
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# D. Manual Retry Idempotency, Active-Child Guard, Archival & Production Block
# ---------------------------------------------------------------------------


def test_manual_retry_idempotency_guards_and_production_mock_block() -> None:
    """Tests retry_job idempotent replay, conflict, active-child 409, archived 409, and prod mock 403."""
    engine, factory = _create_sqlite_lifecycle_factory()
    t0 = datetime(2026, 12, 31, 5, 0, 0, tzinfo=UTC)
    clock = [t0]
    dev_policy = QueuePolicyConfig(app_env="development", enable_mock_jobs=True)
    prod_policy = QueuePolicyConfig(app_env="production", enable_mock_jobs=False)
    repo = JobQueueRepository(policy=dev_policy, now_fn=lambda: clock[0])
    svc = JobLifecycleService(policy=dev_policy, now_fn=lambda: clock[0])
    prod_svc = JobLifecycleService(policy=prod_policy, now_fn=lambda: clock[0])
    try:
        with factory() as db:
            owner, ch = _seed_owner_channel(db, now=t0)
            actor = QueueActorContext(owner_id=owner.id)

            enq = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor,
                    channel_id=ch.id,
                    job_type="mock_noop",
                    idempotency_key="orig-retry-job",
                    input_payload={"label": "v1"},
                ),
            )
            # Queued (non-terminal) job cannot be retried.
            with pytest.raises(InvalidJobStateTransitionError):
                svc.retry_job(db, RetryJobCommand(actor, enq.job.id, expected_version=1))

            # Cancel original -> now terminal cancelled.
            cancelled = svc.cancel_job(db, CancelJobCommand(actor, enq.job.id, expected_version=1))
            db.commit()

            # Production service blocks retrying previously created mock_* job!
            with pytest.raises(MockJobsDisabledError):
                prod_svc.retry_job(
                    db, RetryJobCommand(actor, enq.job.id, expected_version=cancelled.job.version)
                )

            # First retry creates child job #1 with deterministic default idempotency key.
            r1 = svc.retry_job(
                db, RetryJobCommand(actor, enq.job.id, expected_version=cancelled.job.version)
            )
            db.commit()
            assert r1.idempotent_replay is False
            assert r1.job.id != enq.job.id
            assert r1.job.retried_from_job_id == enq.job.id
            assert r1.job.attempt_count == 0
            assert r1.job.status == JobStatus.QUEUED.value

            # Identical retry replays child job #1 with zero duplicate creation.
            r2 = svc.retry_job(
                db, RetryJobCommand(actor, enq.job.id, expected_version=cancelled.job.version)
            )
            assert r2.idempotent_replay is True
            assert r2.job.id == r1.job.id

            # Different idempotency key while child #1 is non-terminal -> ActiveRetryAlreadyExistsError!
            with pytest.raises(ActiveRetryAlreadyExistsError) as exc_info:
                svc.retry_job(
                    db,
                    RetryJobCommand(
                        actor,
                        enq.job.id,
                        expected_version=cancelled.job.version,
                        idempotency_key="second-key-while-active",
                    ),
                )
            assert exc_info.value.details["existing_retry_job_id"] == str(r1.job.id)

            # Reusing existing unrelated key with different fingerprint -> JobIdempotencyConflictError!
            with pytest.raises(JobIdempotencyConflictError):
                svc.retry_job(
                    db,
                    RetryJobCommand(
                        actor,
                        enq.job.id,
                        expected_version=cancelled.job.version,
                        idempotency_key="orig-retry-job",
                    ),
                )

            # Once child #1 reaches terminal cancelled, a fresh retry with a new key succeeds!
            svc.cancel_job(db, CancelJobCommand(actor, r1.job.id, expected_version=1))
            r3 = svc.retry_job(
                db,
                RetryJobCommand(
                    actor,
                    enq.job.id,
                    expected_version=cancelled.job.version,
                    idempotency_key="retry-after-child-cancelled",
                ),
            )
            db.commit()
            assert r3.idempotent_replay is False and r3.job.id != r1.job.id

            # Archiving channel blocks further manual retries (409 channel_archived) and cancels child #2!
            transition_channel_lifecycle(
                db,
                owner_id=owner.id,
                channel_id=ch.id,
                action="archive",
                payload=ChannelLifecycleActionRequest(version=1),
                now=clock[0],
            )
            db.commit()
            child2 = db.get(Job, r3.job.id)
            assert child2 is not None and child2.status == JobStatus.CANCELLED.value
            assert child2.cancel_reason == "channel_archived"

            with pytest.raises(JobChannelArchivedError):
                svc.retry_job(
                    db,
                    RetryJobCommand(
                        actor,
                        enq.job.id,
                        expected_version=cancelled.job.version,
                        idempotency_key="retry-on-archived",
                    ),
                )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# E. Expiration, Paused Preservation, Rollback Atomicity & Opt-In Retention
# ---------------------------------------------------------------------------


def test_expire_overdue_jobs_paused_preservation_and_rollback_atomicity() -> None:
    """Tests expire_overdue_jobs, paused channel preservation, and rollback on flush error."""
    engine, factory = _create_sqlite_lifecycle_factory()
    t0 = datetime(2026, 12, 31, 5, 0, 0, tzinfo=UTC)
    clock = [t0]
    policy = QueuePolicyConfig(app_env="development", enable_mock_jobs=True)
    repo = JobQueueRepository(policy=policy, now_fn=lambda: clock[0])
    svc = JobLifecycleService(policy=policy, now_fn=lambda: clock[0])
    try:
        with factory() as db:
            owner, ch = _seed_owner_channel(db, now=t0)
            actor = QueueActorContext(owner_id=owner.id)

            j_exp = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor,
                    ch.id,
                    "mock_noop",
                    "exp-job",
                    expires_at=t0 + timedelta(minutes=10),
                ),
            )
            j_keep = repo.enqueue_job(
                db, EnqueueJobCommand(actor, ch.id, "mock_noop", "keep-job")
            )
            db.commit()

            # Pausing channel preserves queued jobs (does NOT cancel them) and blocks claiming.
            transition_channel_lifecycle(
                db,
                owner_id=owner.id,
                channel_id=ch.id,
                action="pause",
                payload=ChannelLifecycleActionRequest(version=1),
                now=t0,
            )
            db.commit()
            assert db.get(Job, j_keep.job.id).status == JobStatus.QUEUED.value  # type: ignore[union-attr]
            assert repo.claim_next_job(db, ClaimJobCommand("w1", "w1", ("mock_noop",))) is None

            # Advance past expires_at -> expire_overdue_jobs cancels ONLY j_exp.
            clock[0] = t0 + timedelta(minutes=15)
            exp_res = svc.expire_overdue_jobs(db, limit=50)
            db.commit()
            assert exp_res.expired_count == 1
            assert exp_res.expired_job_ids == (j_exp.job.id,)
            exp_row = db.get(Job, j_exp.job.id)
            assert exp_row is not None and exp_row.cancel_reason == "job_expired"
            assert db.get(Job, j_keep.job.id).status == JobStatus.QUEUED.value  # type: ignore[union-attr]

            # Forced flush error during cancel rolls back cleanly with zero partial mutation.
            with patch.object(
                db, "flush", side_effect=OperationalError("UPDATE", {}, Exception("db down"))
            ):
                with pytest.raises(JobQueueStorageUnavailableError):
                    svc.cancel_job(db, CancelJobCommand(actor, j_keep.job.id, expected_version=1))
            db.rollback()
            keep_after = db.get(Job, j_keep.job.id)
            assert keep_after is not None and keep_after.status == JobStatus.QUEUED.value
            assert keep_after.version == 1
    finally:
        engine.dispose()


def test_opt_in_retention_helpers_preserve_retry_chains_audit_logs_and_busy_workers() -> None:
    """Leaf-first 30-day terminal cleanup preserves active/recent chains and permanent audit_logs."""
    engine, factory = _create_sqlite_lifecycle_factory()
    now = datetime(2026, 12, 31, 5, 0, 0, tzinfo=UTC)
    old_ts = now - timedelta(days=45)
    recent_ts = now - timedelta(days=5)
    clock = [old_ts]
    policy = QueuePolicyConfig(app_env="development", enable_mock_jobs=True)
    repo = JobQueueRepository(policy=policy, now_fn=lambda: clock[0])
    svc = JobLifecycleService(policy=policy, now_fn=lambda: clock[0])
    try:
        with factory() as db:
            owner, ch = _seed_owner_channel(db, now=old_ts)
            actor = QueueActorContext(owner_id=owner.id)

            # Chain A (fully expired 45d ago): root_a (failed w/ 1 attempt) <- child_a (completed w/ 1 attempt).
            root_a = repo.enqueue_job(db, EnqueueJobCommand(actor, ch.id, "mock_noop", "ret-root-a"))
            c_ra = repo.claim_next_job(db, ClaimJobCommand("w1", "w1", ("mock_noop",)))
            assert c_ra is not None
            svc.fail_job(
                db,
                FailJobCommand(
                    WorkerLeaseProof(c_ra.job_id, c_ra.attempt_id, c_ra.lease_token),
                    "perm_err",
                    "Failed permanently",
                    FailureKind.PERMANENT.value,
                ),
            )
            child_a = svc.retry_job(
                db, RetryJobCommand(actor, root_a.job.id, expected_version=db.get(Job, root_a.job.id).version)  # type: ignore[union-attr]
            )
            c_ca = repo.claim_next_job(db, ClaimJobCommand("w1", "w1", ("mock_noop",)))
            assert c_ca is not None
            svc.complete_job(
                db,
                CompleteJobCommand(
                    WorkerLeaseProof(c_ca.job_id, c_ca.attempt_id, c_ca.lease_token),
                    {"done": True},
                ),
            )

            # Chain B (old parent 45d ago referenced by RECENT child 5d ago -> BOTH must be preserved!).
            root_b = repo.enqueue_job(db, EnqueueJobCommand(actor, ch.id, "mock_noop", "ret-root-b"))
            svc.cancel_job(db, CancelJobCommand(actor, root_b.job.id, expected_version=1))
            clock[0] = recent_ts
            child_b = svc.retry_job(
                db, RetryJobCommand(actor, root_b.job.id, expected_version=db.get(Job, root_b.job.id).version)  # type: ignore[union-attr]
            )
            svc.cancel_job(db, CancelJobCommand(actor, child_b.job.id, expected_version=1))

            # Worker heartbeats: 1 old offline (10d ago -> delete), 1 old busy w/ job_id (preserve), 1 recent (preserve).
            clock[0] = now - timedelta(days=10)
            repo.upsert_worker_heartbeat(
                db, UpsertWorkerHeartbeatCommand("w-old-off", "old-off", WorkerStatus.OFFLINE.value)
            )
            repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    "w-old-busy", "old-busy", WorkerStatus.BUSY.value, current_job_id=child_b.job.id
                ),
            )
            clock[0] = now - timedelta(days=1)
            repo.upsert_worker_heartbeat(
                db, UpsertWorkerHeartbeatCommand("w-recent", "recent", WorkerStatus.IDLE.value)
            )
            db.commit()

            audit_count_before = int(db.execute(select(func.count(AuditLog.id))).scalar_one())
            assert audit_count_before > 0

            # Pass 1 at `now`: deletes ONLY leaf `child_a` (and its attempt), preserving root_a, root_b, child_b!
            clock[0] = now
            p1 = svc.purge_expired_terminal_jobs(db, retention_days=30, batch_size=100)
            db.commit()
            assert p1.deleted_jobs_count == 1
            assert p1.deleted_attempts_count == 1
            assert db.get(Job, child_a.job.id) is None
            assert db.get(Job, root_a.job.id) is not None
            assert db.get(Job, root_b.job.id) is not None and db.get(Job, child_b.job.id) is not None

            # Pass 2: now `root_a` is an expired leaf -> deletes `root_a` (and its attempt); Chain B STILL preserved!
            p2 = svc.purge_expired_terminal_jobs(db, retention_days=30, batch_size=100)
            db.commit()
            assert p2.deleted_jobs_count == 1
            assert p2.deleted_attempts_count == 1
            assert db.get(Job, root_a.job.id) is None
            assert db.get(Job, root_b.job.id) is not None and db.get(Job, child_b.job.id) is not None

            # Pass 3: nothing left eligible -> 0 deleted; audit_logs 100% preserved!
            p3 = svc.purge_expired_terminal_jobs(db, retention_days=30, batch_size=100)
            assert p3.deleted_jobs_count == 0 and p3.deleted_attempts_count == 0
            assert int(db.execute(select(func.count(AuditLog.id))).scalar_one()) == audit_count_before

            # Stale worker heartbeat cleanup removes ONLY w-old-off.
            hb_res = svc.purge_stale_worker_heartbeats(db, stale_days=7)
            db.commit()
            assert hb_res.deleted_heartbeats_count == 1
            assert db.get(WorkerHeartbeat, "w-old-off") is None
            assert db.get(WorkerHeartbeat, "w-old-busy") is not None
            assert db.get(WorkerHeartbeat, "w-recent") is not None
    finally:
        engine.dispose()
