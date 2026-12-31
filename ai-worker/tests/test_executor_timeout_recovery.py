"""Targeted regression tests for JobExecutor deadline timeout & immediate recovery (VF-045A).

Covers all seven safety & correctness edge cases:
1. Timeout classification with active heartbeats (subprocess & in-process thread modes,
   including when the heartbeat thread exits at hard_execution_deadline_mono first).
2. Genuine external lease loss remains distinguishable (lease_lost, zero DB overwrite).
3. Late results cannot overwrite a recovered attempt.
4. Deadline recovery cannot finalize another worker's attempt.
5. Concurrent recovery remains safe and idempotent.
6. Bounded recovery sweep containing other expired jobs does not falsely report success
   for the target attempt when outside the bounded batch.
7. Cancellation + timeout race preserves lifecycle rules (never auto-retries cancelled jobs).
"""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import time
from typing import Any
from unittest.mock import patch
import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, sessionmaker

from app.jobs import (
    CancelJobCommand,
    ClaimJobCommand,
    CompleteJobCommand,
    EnqueueJobCommand,
    JobLeaseLostError,
    JobLifecycleService,
    JobQueueRepository,
    QueueActorContext,
    WorkerLeaseProof,
)
from app.models.audit_log import AuditLog
from app.models.channel import Channel, ChannelStatus
from app.models.job import Job, JobStatus
from app.models.job_attempt import JobAttempt, JobAttemptStatus
from worker.__main__ import build_default_registry
from worker.config import WorkerAppEnvironment, WorkerSettings
from worker.executor import JobExecutor
from worker.workspace import AttemptWorkspaceManager

from tests.test_mock_worker_e2e import _SqliteWorkerDbManager, _build_sqlite_env


@pytest.fixture(autouse=True)
def _sqlite_pg_array_shim() -> Generator[None, None, None]:
    orig_bind = postgresql.ARRAY.bind_processor
    orig_result = postgresql.ARRAY.result_processor

    def _patched_bind(self: postgresql.ARRAY[Any], dialect: Any) -> Any:
        if getattr(dialect, "name", "") == "sqlite":
            return lambda value: json.dumps(list(value)) if value is not None else None
        return orig_bind(self, dialect)

    def _patched_result(self: postgresql.ARRAY[Any], dialect: Any, coltype: Any) -> Any:
        if getattr(dialect, "name", "") == "sqlite":
            return lambda value: json.loads(value) if isinstance(value, str) else value
        return orig_result(self, dialect, coltype)

    with (
        patch.object(postgresql.ARRAY, "bind_processor", _patched_bind),
        patch.object(postgresql.ARRAY, "result_processor", _patched_result),
    ):
        yield


@pytest.fixture
def sqlite_env() -> Generator[tuple[sessionmaker[Session], uuid.UUID, uuid.UUID], None, None]:
    factory, engine, user_id, channel_id = _build_sqlite_env()
    try:
        yield factory, user_id, channel_id
    finally:
        engine.dispose()


def _make_dev_settings(tmp_path: Path) -> WorkerSettings:
    return WorkerSettings(
        _env_file=None,
        app_env=WorkerAppEnvironment.DEVELOPMENT,
        enable_mock_handlers=True,
        worker_name="vf-timeout-worker",
        worker_temp_dir=tmp_path,
        worker_min_free_disk_mib=64,
        worker_lease_seconds=30,
        worker_heartbeat_interval_seconds=5,
        worker_lease_safety_margin_seconds=5,
    )


def test_timeout_classification_with_active_heartbeats_subprocess_and_thread(
    tmp_path: Path,
    sqlite_env: tuple[sessionmaker[Session], uuid.UUID, uuid.UUID],
) -> None:
    """Scenario 1: Active heartbeats hitting hard_execution_deadline_mono classify as timed_out, not lease_lost."""
    factory, user_id, channel_id = sqlite_env
    settings = _make_dev_settings(tmp_path)
    policy = settings.to_queue_policy_config()
    repo = JobQueueRepository(policy=policy)
    lifecycle = JobLifecycleService(policy=policy)
    registry = build_default_registry(settings)

    # 1A. Subprocess mode: heartbeat runs actively, hits clamped execution_deadline_at,
    #     exits cleanly at hard_deadline, and supervisor MUST classify as timed_out!
    db_mgr = _SqliteWorkerDbManager(settings, factory)
    executor_sub = JobExecutor(
        settings=settings,
        db_manager=db_mgr,
        registry=registry,
        workspace_manager=AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1),
        worker_id="vf-timeout-sub-1",
        repository=repo,
        lifecycle_service=lifecycle,
        execution_mode="subprocess",
        heartbeat_interval_seconds=0.25,
        supervision_poll_seconds=0.02,
        terminate_grace_seconds=0.2,
    )
    with factory() as db:
        job_sub = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                channel_id=channel_id,
                job_type="mock_pipeline_simulation",
                idempotency_key="vf045a-timeout-sub-1",
                input_payload={"scenario": "timeout", "step_delay_ms": 50},
                max_attempts=1,
                timeout_seconds=10,
            ),
        ).job
        db.commit()

    claimed_sub = executor_sub.claim_next_job(
        supported_job_types=("mock_pipeline_simulation",),
    )
    assert claimed_sub is not None
    # Shorten execution_deadline_at & lease_expires_at in DB + claimed snapshot to ~1.2s so test stays fast.
    short_deadline = claimed_sub.claimed_at + timedelta(seconds=1.2)
    with factory() as db:
        row = db.execute(select(Job).where(Job.id == job_sub.id)).scalar_one()
        row.execution_deadline_at = short_deadline
        row.lease_expires_at = short_deadline
        db.commit()
    claimed_short = replace(
        claimed_sub,
        execution_deadline_at=short_deadline,
        lease_expires_at=short_deadline,
    )

    res_sub = executor_sub.execute_claimed_job(claimed_short)
    assert res_sub.outcome == "timed_out"
    assert res_sub.final_job_status == JobStatus.FAILED.value
    assert res_sub.process_terminated is True
    with factory() as db:
        attempt = db.execute(
            select(JobAttempt).where(JobAttempt.id == claimed_sub.attempt_id)
        ).scalar_one()
        assert attempt.status == JobAttemptStatus.TIMED_OUT.value

    # 1B. In-process thread mode: same deadline behavior when hb_thread exits at deadline before supervisor ticks.
    executor_thr = JobExecutor(
        settings=settings,
        db_manager=db_mgr,
        registry=registry,
        workspace_manager=AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1),
        worker_id="vf-timeout-thr-1",
        repository=repo,
        lifecycle_service=lifecycle,
        execution_mode="in_process",
        heartbeat_interval_seconds=0.2,
        supervision_poll_seconds=0.05,
        terminate_grace_seconds=0.2,
    )
    with factory() as db:
        job_thr = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                channel_id=channel_id,
                job_type="mock_pipeline_simulation",
                idempotency_key="vf045a-timeout-thr-1",
                input_payload={"scenario": "timeout", "step_delay_ms": 50},
                max_attempts=1,
                timeout_seconds=10,
            ),
        ).job
        db.commit()

    claimed_thr = executor_thr.claim_next_job(
        supported_job_types=("mock_pipeline_simulation",),
    )
    assert claimed_thr is not None
    short_deadline_thr = claimed_thr.claimed_at + timedelta(seconds=1.0)
    with factory() as db:
        row = db.execute(select(Job).where(Job.id == job_thr.id)).scalar_one()
        row.execution_deadline_at = short_deadline_thr
        row.lease_expires_at = short_deadline_thr
        db.commit()
    claimed_thr_short = replace(
        claimed_thr,
        execution_deadline_at=short_deadline_thr,
        lease_expires_at=short_deadline_thr,
    )

    res_thr = executor_thr.execute_claimed_job(claimed_thr_short)
    assert res_thr.outcome == "timed_out"
    assert res_thr.final_job_status == JobStatus.FAILED.value


def test_genuine_external_lease_loss_stays_distinguishable_and_does_not_overwrite_db(
    tmp_path: Path,
    sqlite_env: tuple[sessionmaker[Session], uuid.UUID, uuid.UUID],
) -> None:
    """Scenario 2 & 3: External lease takeover before deadline yields lease_lost and blocks late results."""
    factory, user_id, channel_id = sqlite_env
    settings = _make_dev_settings(tmp_path)
    policy = settings.to_queue_policy_config()
    repo = JobQueueRepository(policy=policy)
    lifecycle = JobLifecycleService(policy=policy)
    registry = build_default_registry(settings)
    db_mgr = _SqliteWorkerDbManager(settings, factory)

    executor = JobExecutor(
        settings=settings,
        db_manager=db_mgr,
        registry=registry,
        workspace_manager=AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1),
        worker_id="vf-worker-a",
        repository=repo,
        lifecycle_service=lifecycle,
        execution_mode="subprocess",
        heartbeat_interval_seconds=0.15,
        supervision_poll_seconds=0.02,
        terminate_grace_seconds=0.2,
    )

    with factory() as db:
        job = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                channel_id=channel_id,
                job_type="mock_pipeline_simulation",
                idempotency_key="vf045a-ext-lease-loss-1",
                input_payload={"scenario": "slow_cancellable", "step_delay_ms": 500},
                max_attempts=3,
                timeout_seconds=60,
            ),
        ).job
        db.commit()

    claimed = executor.claim_next_job(supported_job_types=("mock_pipeline_simulation",))
    assert claimed is not None

    # Simulate external recovery + takeover by Worker B WELL BEFORE execution_deadline_at.
    worker_b_token = uuid.uuid4()
    with factory() as db:
        row = db.execute(select(Job).where(Job.id == job.id)).scalar_one()
        row.locked_by = "vf-worker-b"
        row.lease_token = worker_b_token
        row.version += 1
        att = db.execute(
            select(JobAttempt).where(JobAttempt.id == claimed.attempt_id)
        ).scalar_one()
        att.status = JobAttemptStatus.LEASE_EXPIRED.value
        att.finished_at = datetime.now(UTC)
        att.duration_ms = 50
        db.commit()

    # Worker A detects JobLeaseLostError on heartbeat -> MUST return lease_lost and NEVER overwrite Worker B!
    res = executor.execute_claimed_job(claimed)
    assert res.outcome == "lease_lost"
    assert res.error_code == "lease_lost"

    with factory() as db:
        row = db.execute(select(Job).where(Job.id == job.id)).scalar_one()
        assert row.locked_by == "vf-worker-b"
        assert row.lease_token == worker_b_token
        assert row.status == JobStatus.RUNNING.value

        # Scenario 3: Late completion attempt using Worker A's stale proof MUST raise JobLeaseLostError!
        stale_proof = WorkerLeaseProof(
            job_id=claimed.job_id,
            attempt_id=claimed.attempt_id,
            lease_token=claimed.lease_token,
        )
        with pytest.raises(JobLeaseLostError):
            lifecycle.complete_job(
                db,
                CompleteJobCommand(
                    lease=stale_proof,
                    result_payload={"simulated": True, "late": True},
                ),
            )


def test_deadline_recovery_cannot_finalize_another_workers_attempt(
    tmp_path: Path,
    sqlite_env: tuple[sessionmaker[Session], uuid.UUID, uuid.UUID],
) -> None:
    """Scenario 4: _recover_timed_out_job_immediately never finalizes or claims success for Worker B's attempt."""
    factory, user_id, channel_id = sqlite_env
    settings = _make_dev_settings(tmp_path)
    policy = settings.to_queue_policy_config()
    repo = JobQueueRepository(policy=policy)
    lifecycle = JobLifecycleService(policy=policy)
    registry = build_default_registry(settings)
    db_mgr = _SqliteWorkerDbManager(settings, factory)

    executor_a = JobExecutor(
        settings=settings,
        db_manager=db_mgr,
        registry=registry,
        workspace_manager=AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1),
        worker_id="vf-worker-a",
        repository=repo,
        lifecycle_service=lifecycle,
    )

    with factory() as db:
        job = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                channel_id=channel_id,
                job_type="mock_noop",
                idempotency_key="vf045a-other-worker-1",
                input_payload={},
                max_attempts=3,
                timeout_seconds=30,
            ),
        ).job
        db.commit()

    claimed_a = executor_a.claim_next_job(supported_job_types=("mock_noop",))
    assert claimed_a is not None

    # Expire & recover attempt 1, make retry immediately due, and have Worker B claim attempt 2!
    with factory() as db:
        row = db.execute(select(Job).where(Job.id == job.id)).scalar_one()
        past = datetime.now(UTC) - timedelta(seconds=5)
        row.lease_expires_at = past
        row.execution_deadline_at = past
        db.commit()

    with factory() as db:
        sweep = lifecycle.recover_stale_leases(db, limit=20)
        assert sweep.recovered_count == 1
        row = db.execute(select(Job).where(Job.id == job.id)).scalar_one()
        row.scheduled_for = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()

    with factory() as db:
        claimed_b = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="vf-worker-b",
                worker_name="vf-worker-b",
                supported_job_types=("mock_noop",),
                lease_seconds=60,
            ),
        )
        assert claimed_b is not None
        assert claimed_b.attempt_id != claimed_a.attempt_id
        db.commit()

    # Worker A invokes immediate recovery for its stale claimed_a:
    # MUST return None and leave Worker B's active attempt completely untouched!
    recovered_for_a = executor_a._recover_timed_out_job_immediately(claimed_a)
    assert recovered_for_a is None

    with factory() as db:
        row = db.execute(select(Job).where(Job.id == job.id)).scalar_one()
        assert row.status == JobStatus.RUNNING.value
        assert row.locked_by == "vf-worker-b"
        att_b = db.execute(
            select(JobAttempt).where(JobAttempt.id == claimed_b.attempt_id)
        ).scalar_one()
        assert att_b.status == JobAttemptStatus.RUNNING.value


def test_concurrent_recovery_remains_safe_and_idempotent(
    tmp_path: Path,
    sqlite_env: tuple[sessionmaker[Session], uuid.UUID, uuid.UUID],
) -> None:
    """Scenario 5: Concurrent recovery sweeps process an expired attempt at most once with zero duplicate audits."""
    factory, user_id, channel_id = sqlite_env
    settings = _make_dev_settings(tmp_path)
    policy = settings.to_queue_policy_config()
    repo = JobQueueRepository(policy=policy)
    lifecycle = JobLifecycleService(policy=policy)
    registry = build_default_registry(settings)
    db_mgr = _SqliteWorkerDbManager(settings, factory)

    executor = JobExecutor(
        settings=settings,
        db_manager=db_mgr,
        registry=registry,
        workspace_manager=AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1),
        worker_id="vf-worker-conc",
        repository=repo,
        lifecycle_service=lifecycle,
    )

    with factory() as db:
        job = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                channel_id=channel_id,
                job_type="mock_noop",
                idempotency_key="vf045a-conc-rec-1",
                input_payload={},
                max_attempts=2,
                timeout_seconds=10,
            ),
        ).job
        db.commit()

    claimed = executor.claim_next_job(supported_job_types=("mock_noop",))
    assert claimed is not None

    with factory() as db:
        row = db.execute(select(Job).where(Job.id == job.id)).scalar_one()
        past = datetime.now(UTC) - timedelta(seconds=2)
        row.lease_expires_at = past
        row.execution_deadline_at = past
        db.commit()

    # Sweep 1 succeeds; concurrent Sweep 2 (and Worker immediate recovery) are idempotent no-ops.
    first = executor._recover_timed_out_job_immediately(claimed)
    second = executor._recover_timed_out_job_immediately(claimed)

    assert first is not None
    assert first.outcome == "timed_out"
    assert first.final_job_status == JobStatus.RETRY_SCHEDULED.value
    assert second is None

    with factory() as db:
        audit_count = db.execute(
            select(func.count(AuditLog.id)).where(
                AuditLog.entity_id == job.id,
                AuditLog.action == "job.lease_recovered",
            )
        ).scalar_one()
        assert audit_count == 1


def test_bounded_recovery_sweep_with_other_expired_jobs_does_not_falsely_report_success(
    tmp_path: Path,
    sqlite_env: tuple[sessionmaker[Session], uuid.UUID, uuid.UUID],
) -> None:
    """Scenario 6: If >20 older expired jobs fill the bounded sweep batch, target returns None (never false timed_out)."""
    factory, user_id, channel_id = sqlite_env
    settings = _make_dev_settings(tmp_path)
    policy = settings.to_queue_policy_config()
    repo = JobQueueRepository(policy=policy)
    lifecycle = JobLifecycleService(policy=policy)
    registry = build_default_registry(settings)
    db_mgr = _SqliteWorkerDbManager(settings, factory)

    executor = JobExecutor(
        settings=settings,
        db_manager=db_mgr,
        registry=registry,
        workspace_manager=AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1),
        worker_id="vf-worker-batch",
        repository=repo,
        lifecycle_service=lifecycle,
    )

    now = datetime.now(UTC)
    # Create 22 older expired running jobs (lease_expires_at earlier than our target job).
    with factory() as db:
        for idx in range(22):
            other_channel_id = uuid.uuid4()
            db.add(
                Channel(
                    id=other_channel_id,
                    owner_id=user_id,
                    slug=f"other-ch-{idx}",
                    display_name=f"Other {idx}",
                    status=ChannelStatus.ACTIVE.value,
                    branding_config={},
                    activated_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            other_job_id = uuid.uuid4()
            tok = uuid.uuid4()
            expired_ts = now - timedelta(minutes=10 - idx * 0.1)
            db.add(
                Job(
                    id=other_job_id,
                    channel_id=other_channel_id,
                    created_by_user_id=user_id,
                    job_type="mock_noop",
                    status=JobStatus.RUNNING.value,
                    priority=50,
                    idempotency_key=f"older-exp-{idx}",
                    request_fingerprint=f"fp-{idx}",
                    input_payload={},
                    progress_percent=0,
                    scheduled_for=expired_ts - timedelta(seconds=30),
                    attempt_count=1,
                    max_attempts=1,
                    timeout_seconds=10,
                    locked_by=f"other-worker-{idx}",
                    lease_token=tok,
                    lease_expires_at=expired_ts,
                    execution_deadline_at=expired_ts,
                    started_at=expired_ts - timedelta(seconds=10),
                    created_at=expired_ts - timedelta(seconds=30),
                    updated_at=expired_ts,
                    version=2,
                )
            )
            db.add(
                JobAttempt(
                    id=uuid.uuid4(),
                    job_id=other_job_id,
                    channel_id=other_channel_id,
                    attempt_number=1,
                    worker_id=f"other-worker-{idx}",
                    worker_name=f"other-worker-{idx}",
                    lease_token=tok,
                    status=JobAttemptStatus.RUNNING.value,
                    started_at=expired_ts - timedelta(seconds=10),
                    created_at=expired_ts - timedelta(seconds=10),
                )
            )
        db.commit()

    # Now enqueue and claim our target job with a newer expired lease (so it sorts AFTER the 22 older jobs).
    with factory() as db:
        target_job = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                channel_id=channel_id,
                job_type="mock_noop",
                idempotency_key="vf045a-target-beyond-batch",
                input_payload={},
                max_attempts=1,
                timeout_seconds=10,
            ),
        ).job
        db.commit()

    claimed_target = executor.claim_next_job(supported_job_types=("mock_noop",))
    assert claimed_target is not None

    with factory() as db:
        row = db.execute(select(Job).where(Job.id == target_job.id)).scalar_one()
        slightly_past = now - timedelta(seconds=1)
        row.lease_expires_at = slightly_past
        row.execution_deadline_at = slightly_past
        db.commit()

    # First bounded sweep (limit=20) recovers 20 older jobs; target_job is NOT in that batch!
    # _recover_timed_out_job_immediately MUST return None instead of falsely reporting timed_out!
    first_res = executor._recover_timed_out_job_immediately(claimed_target)
    assert first_res is None

    with factory() as db:
        still_running = db.execute(select(Job).where(Job.id == target_job.id)).scalar_one()
        assert still_running.status == JobStatus.RUNNING.value

    # Subsequent sweep recovers the remaining 2 older jobs + target_job truthfully.
    second_res = executor._recover_timed_out_job_immediately(claimed_target)
    assert second_res is not None
    assert second_res.outcome == "timed_out"
    assert second_res.final_job_status == JobStatus.FAILED.value


def test_cancellation_and_timeout_race_preserves_cancelled_lifecycle_and_never_retries(
    tmp_path: Path,
    sqlite_env: tuple[sessionmaker[Session], uuid.UUID, uuid.UUID],
) -> None:
    """Scenario 7: cancel_requested + hard_deadline race transitions to cancelled (NEVER retry_scheduled)."""
    factory, user_id, channel_id = sqlite_env
    settings = _make_dev_settings(tmp_path)
    policy = settings.to_queue_policy_config()
    repo = JobQueueRepository(policy=policy)
    lifecycle = JobLifecycleService(policy=policy)
    registry = build_default_registry(settings)
    db_mgr = _SqliteWorkerDbManager(settings, factory)

    executor = JobExecutor(
        settings=settings,
        db_manager=db_mgr,
        registry=registry,
        workspace_manager=AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1),
        worker_id="vf-worker-cancel-race",
        repository=repo,
        lifecycle_service=lifecycle,
    )

    with factory() as db:
        job = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                channel_id=channel_id,
                job_type="mock_pipeline_simulation",
                idempotency_key="vf045a-cancel-timeout-race",
                input_payload={"scenario": "timeout", "step_delay_ms": 50},
                max_attempts=3,
                timeout_seconds=10,
            ),
        ).job
        db.commit()

    claimed = executor.claim_next_job(supported_job_types=("mock_pipeline_simulation",))
    assert claimed is not None

    # Admin requests cancellation while running (status -> cancel_requested).
    with factory() as db:
        row = db.execute(select(Job).where(Job.id == job.id)).scalar_one()
        cancel_res = lifecycle.cancel_job(
            db,
            CancelJobCommand(
                actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                job_id=job.id,
                expected_version=row.version,
                reason="Operator stopped hanging job",
            ),
        )
        assert cancel_res.job.status == JobStatus.CANCEL_REQUESTED.value
        # Simultaneously expire execution_deadline_at + lease_expires_at.
        past = datetime.now(UTC) - timedelta(seconds=1)
        row.lease_expires_at = past
        row.execution_deadline_at = past
        db.commit()

    # Immediate recovery MUST classify as cancelled (NEVER timed_out or retry_scheduled!).
    res = executor._recover_timed_out_job_immediately(claimed)
    assert res is not None
    assert res.outcome == "cancelled"
    assert res.final_job_status == JobStatus.CANCELLED.value
    assert res.error_code == "lease_expired_during_cancel"

    with factory() as db:
        row = db.execute(select(Job).where(Job.id == job.id)).scalar_one()
        assert row.status == JobStatus.CANCELLED.value
        assert row.status != JobStatus.RETRY_SCHEDULED.value
        assert row.completed_at is not None
        assert time.monotonic() > 0
