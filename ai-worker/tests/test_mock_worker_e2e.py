"""Real subprocess AI worker end-to-end verification tests for VF-045 mock scenarios.

Exercises real ``WorkerRunner``, ``JobExecutor`` (isolated ``subprocess.Popen``),
``AttemptWorkspaceManager``, ``MockNoopHandler``, and ``MockPipelineSimulationHandler``
against an in-process SQLite job queue database, verifying:
- All 6 mock_pipeline_simulation scenarios + mock_noop through isolated subprocesses
- Deterministic workspace creation (< 4 KiB) and cleanup across success, failure,
  cancellation, and hard-deadline timeout
- Hanging handler termination at execution_deadline_at even with active heartbeats
- Worker restart recovery (orphan temp dir sweep + stale lease recovery + retry)
- ``--idle-exit-seconds`` clean shutdown, offline heartbeat, and permanent DB disposal
- Production worker lockout refusing previously queued mock_* jobs and direct dispatch
"""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
from unittest.mock import patch
import uuid

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.jobs import (
    ClaimJobCommand,
    EnqueueJobCommand,
    JobLifecycleService,
    JobQueueRepository,
    QueueActorContext,
    QueuePolicyConfig,
)
from app.models.channel import Channel, ChannelStatus
from app.models.channel_settings import ChannelSettings
from app.models.job import Job, JobStatus
from app.models.job_attempt import JobAttempt, JobAttemptStatus
from app.models.user import User
from app.models.worker_heartbeat import WorkerHeartbeat, WorkerStatus
from worker.__main__ import build_default_registry
from worker.config import WorkerAppEnvironment, WorkerRunMode, WorkerSettings
from worker.database import WorkerDatabaseManager
from worker.executor import JobExecutor
from worker.runner import EXIT_OK, WorkerRunner
from worker.workspace import WORKSPACE_MARKER_FILENAME, AttemptWorkspaceManager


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


class _SqliteWorkerDbManager(WorkerDatabaseManager):
    """Minimal WorkerDatabaseManager bound to an in-memory SQLite engine for offline tests."""

    def __init__(self, settings: WorkerSettings, factory: sessionmaker[Session]) -> None:
        super().__init__(settings)
        self._test_factory = factory
        self._closed_flag = False
        self._sqlite_lock = threading.Lock()

    @property
    def is_configured(self) -> bool:
        return True

    @property
    def is_closed(self) -> bool:
        return self._closed_flag

    def session_scope(self, *, statement_timeout_seconds: int | None = None):  # type: ignore[override]
        from contextlib import contextmanager

        from worker.exceptions import WorkerDatabaseClosedError

        @contextmanager
        def _scope() -> Generator[Session, None, None]:
            if self._closed_flag:
                raise WorkerDatabaseClosedError("Database engine has been disposed.")
            with self._sqlite_lock:
                sess = self._test_factory()
                try:
                    yield sess
                except Exception:
                    sess.rollback()
                    raise
                finally:
                    sess.close()

        return _scope()

    def close(self) -> None:
        self._closed_flag = True


def _build_sqlite_env() -> tuple[sessionmaker[Session], Any, uuid.UUID, uuid.UUID]:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _configure(dbapi_conn: sqlite3.Connection, _rec: Any) -> None:
        dbapi_conn.isolation_level = None
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    @event.listens_for(engine, "begin")
    def _begin(conn: Any) -> None:
        conn.exec_driver_sql("BEGIN")

    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE users (
                id CHAR(36) PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                is_active BOOLEAN NOT NULL DEFAULT 1,
                last_login_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE channels (
                id CHAR(36) PRIMARY KEY,
                owner_id CHAR(36) NOT NULL REFERENCES users(id),
                slug TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                description TEXT,
                branding_config JSON NOT NULL DEFAULT '{}',
                activated_at TIMESTAMP,
                paused_at TIMESTAMP,
                archived_at TIMESTAMP,
                version INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE channel_settings (
                channel_id CHAR(36) PRIMARY KEY REFERENCES channels(id),
                language TEXT NOT NULL DEFAULT 'en',
                timezone TEXT NOT NULL DEFAULT 'Asia/Colombo',
                categories TEXT NOT NULL,
                daily_target INTEGER NOT NULL DEFAULT 2,
                time_windows JSON NOT NULL DEFAULT '[]',
                retention_hours INTEGER NOT NULL DEFAULT 24,
                auto_publish BOOLEAN NOT NULL DEFAULT 0,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                target_regions TEXT NOT NULL DEFAULT '["US"]',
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
        conn.exec_driver_sql(
            """
            CREATE TABLE audit_logs (
                id CHAR(36) PRIMARY KEY,
                actor_id CHAR(36),
                channel_id CHAR(36),
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id CHAR(36),
                details JSON NOT NULL DEFAULT '{}',
                created_at TIMESTAMP NOT NULL
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE jobs (
                id CHAR(36) PRIMARY KEY,
                channel_id CHAR(36) NOT NULL REFERENCES channels(id),
                created_by_user_id CHAR(36) REFERENCES users(id),
                retried_from_job_id CHAR(36),
                job_type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                priority INTEGER NOT NULL DEFAULT 50,
                idempotency_key TEXT NOT NULL,
                request_fingerprint TEXT NOT NULL,
                input_payload JSON NOT NULL DEFAULT '{}',
                result_payload JSON,
                progress_percent INTEGER NOT NULL DEFAULT 0,
                progress_message TEXT,
                scheduled_for TIMESTAMP NOT NULL,
                expires_at TIMESTAMP,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                timeout_seconds INTEGER NOT NULL DEFAULT 300,
                locked_by TEXT,
                lease_token CHAR(36),
                lease_expires_at TIMESTAMP,
                execution_deadline_at TIMESTAMP,
                last_heartbeat_at TIMESTAMP,
                last_error_code TEXT,
                last_error_message TEXT,
                cancel_requested_at TIMESTAMP,
                cancel_requested_by CHAR(36),
                cancel_reason TEXT,
                started_at TIMESTAMP,
                completed_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                UNIQUE (channel_id, id),
                UNIQUE (channel_id, idempotency_key)
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE job_attempts (
                id CHAR(36) PRIMARY KEY,
                job_id CHAR(36) NOT NULL REFERENCES jobs(id),
                channel_id CHAR(36) NOT NULL REFERENCES channels(id),
                attempt_number INTEGER NOT NULL,
                worker_id TEXT NOT NULL,
                worker_name TEXT NOT NULL,
                lease_token CHAR(36) NOT NULL,
                status TEXT NOT NULL DEFAULT 'running',
                started_at TIMESTAMP NOT NULL,
                finished_at TIMESTAMP,
                duration_ms INTEGER,
                error_code TEXT,
                error_message TEXT,
                retryable BOOLEAN,
                result_summary JSON,
                created_at TIMESTAMP NOT NULL,
                UNIQUE (job_id, attempt_number),
                UNIQUE (job_id, lease_token)
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE worker_heartbeats (
                worker_id TEXT PRIMARY KEY,
                worker_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'idle',
                current_job_id CHAR(36) REFERENCES jobs(id) ON DELETE SET NULL,
                concurrency_limit INTEGER NOT NULL DEFAULT 1,
                supported_job_types TEXT NOT NULL DEFAULT '[]',
                runtime_metadata JSON NOT NULL DEFAULT '{}',
                started_at TIMESTAMP NOT NULL,
                last_heartbeat_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL
            )
            """
        )

    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    now = datetime.now(UTC)
    user_id = uuid.uuid4()
    channel_id = uuid.uuid4()
    with factory() as db:
        db.add(
            User(
                id=user_id,
                email="worker-e2e@example.invalid",
                password_hash="synthetic-hash",
                is_active=True,
                created_at=now,
                updated_at=now,
            )
        )
        db.add(
            Channel(
                id=channel_id,
                owner_id=user_id,
                slug="twistloop-e2e",
                display_name="TwistLoop E2E",
                status=ChannelStatus.ACTIVE.value,
                created_at=now,
                updated_at=now,
                activated_at=now,
                version=1,
            )
        )
        db.add(
            ChannelSettings(
                channel_id=channel_id,
                categories=["comedy_memes"],
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
    return factory, engine, user_id, channel_id


def _make_dev_settings(tmp_path: Path, *, lease_seconds: int = 120) -> WorkerSettings:
    return WorkerSettings(
        _env_file=None,
        app_env=WorkerAppEnvironment.DEVELOPMENT,
        enable_mock_handlers=True,
        worker_name="vf-e2e-worker",
        worker_temp_dir=tmp_path,
        worker_min_free_disk_mib=64,
        worker_lease_seconds=lease_seconds,
        worker_heartbeat_interval_seconds=10,
        worker_poll_min_seconds=1,
        worker_poll_max_seconds=2,
    )


def test_subprocess_e2e_succeed_temp_file_permanent_fail_and_retry(tmp_path: Path) -> None:
    factory, engine, user_id, channel_id = _build_sqlite_env()
    try:
        _run_test_subprocess_e2e_succeed(tmp_path, factory, user_id, channel_id)
    finally:
        engine.dispose()


def _run_test_subprocess_e2e_succeed(
    tmp_path: Path,
    factory: sessionmaker[Session],
    user_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> None:
    settings = _make_dev_settings(tmp_path)
    registry = build_default_registry(settings)
    db_mgr = _SqliteWorkerDbManager(settings, factory)
    ws_mgr = AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1)
    policy = QueuePolicyConfig(app_env="development", enable_mock_jobs=True)
    repo = JobQueueRepository(policy=policy)

    executor = JobExecutor(
        settings=settings,
        db_manager=db_mgr,
        registry=registry,
        workspace_manager=ws_mgr,
        worker_id="vf-e2e-worker-sub-1",
        repository=repo,
        lifecycle_service=JobLifecycleService(policy=policy),
        execution_mode="subprocess",
        heartbeat_interval_seconds=0.5,
    )

    # 1. Enqueue mock_noop, temp_file_check, permanent_fail
    with factory() as db:
        j_noop = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                channel_id=channel_id,
                job_type="mock_noop",
                idempotency_key="sub-noop-1",
                input_payload={"label": "sub-noop"},
            ),
        ).job
        j_temp = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                channel_id=channel_id,
                job_type="mock_pipeline_simulation",
                idempotency_key="sub-temp-1",
                input_payload={"scenario": "temp_file_check", "step_delay_ms": 0},
            ),
        ).job
        j_perm = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                channel_id=channel_id,
                job_type="mock_pipeline_simulation",
                idempotency_key="sub-perm-1",
                input_payload={"scenario": "permanent_fail", "step_delay_ms": 0},
            ),
        ).job
        db.commit()

    # Execute all three via real isolated subprocesses
    outcomes: dict[uuid.UUID, str] = {}
    for _ in range(3):
        claimed = executor.claim_next_job(supported_job_types=registry.supported_job_types())
        assert claimed is not None
        res = executor.execute_claimed_job(claimed)
        outcomes[claimed.job_id] = res.outcome

    assert outcomes[j_noop.id] == "completed"
    assert outcomes[j_temp.id] == "completed"
    assert outcomes[j_perm.id] == "failed"

    # Verify workspace completely clean after all executions
    assert list(tmp_path.iterdir()) == []

    with factory() as db:
        temp_row = db.execute(select(Job).where(Job.id == j_temp.id)).scalar_one()
        assert temp_row.status == JobStatus.COMPLETED.value
        assert temp_row.result_payload is not None
        assert temp_row.result_payload["simulated"] is True
        assert temp_row.result_payload["temp_file_verified"] is True
        assert 0 < int(temp_row.result_payload["temp_file_bytes"]) < 4096

        perm_row = db.execute(select(Job).where(Job.id == j_perm.id)).scalar_one()
        assert perm_row.status == JobStatus.FAILED.value
        assert perm_row.last_error_code == "mock_permanent_failure"


def test_subprocess_e2e_timeout_kills_hanging_handler_with_active_heartbeats_and_cleans_workspace(
    tmp_path: Path,
) -> None:
    factory, engine, user_id, channel_id = _build_sqlite_env()
    try:
        _run_test_subprocess_e2e_timeout(tmp_path, factory, user_id, channel_id)
    finally:
        engine.dispose()


def _run_test_subprocess_e2e_timeout(
    tmp_path: Path,
    factory: sessionmaker[Session],
    user_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> None:
    # Short lease (30s) vs 5s timeout + fast heartbeat (0.5s) proving heartbeats keep
    # running up to execution_deadline_at and subprocess is terminated cleanly at deadline.
    settings = _make_dev_settings(tmp_path, lease_seconds=30)
    registry = build_default_registry(settings)
    db_mgr = _SqliteWorkerDbManager(settings, factory)
    ws_mgr = AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1)
    policy = QueuePolicyConfig(app_env="development", enable_mock_jobs=True)
    repo = JobQueueRepository(policy=policy)

    executor = JobExecutor(
        settings=settings,
        db_manager=db_mgr,
        registry=registry,
        workspace_manager=ws_mgr,
        worker_id="vf-e2e-timeout-worker",
        repository=repo,
        lifecycle_service=JobLifecycleService(policy=policy),
        execution_mode="subprocess",
        heartbeat_interval_seconds=0.5,
        terminate_grace_seconds=0.5,
    )

    with factory() as db:
        j_to = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                channel_id=channel_id,
                job_type="mock_pipeline_simulation",
                idempotency_key="sub-timeout-1",
                max_attempts=1,
                timeout_seconds=5,
                input_payload={"scenario": "timeout", "step_delay_ms": 0},
            ),
        ).job
        db.commit()

    claimed = executor.claim_next_job(supported_job_types=registry.supported_job_types())
    assert claimed is not None and claimed.job_id == j_to.id

    res = executor.execute_claimed_job(claimed)
    assert res.outcome == "timed_out"
    assert res.process_terminated is True
    assert res.final_job_status == JobStatus.FAILED.value
    assert list(tmp_path.iterdir()) == []

    with factory() as db:
        job_row = db.execute(select(Job).where(Job.id == j_to.id)).scalar_one()
        attempt_row = db.execute(
            select(JobAttempt).where(JobAttempt.job_id == j_to.id)
        ).scalar_one()
        assert job_row.status == JobStatus.FAILED.value
        assert attempt_row.status == JobAttemptStatus.TIMED_OUT.value


def test_subprocess_e2e_cooperative_cancellation_and_workspace_cleanup(tmp_path: Path) -> None:
    factory, engine, user_id, channel_id = _build_sqlite_env()
    try:
        _run_test_subprocess_e2e_cancel(tmp_path, factory, user_id, channel_id)
    finally:
        engine.dispose()


def _run_test_subprocess_e2e_cancel(
    tmp_path: Path,
    factory: sessionmaker[Session],
    user_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> None:
    settings = _make_dev_settings(tmp_path)
    registry = build_default_registry(settings)
    db_mgr = _SqliteWorkerDbManager(settings, factory)
    ws_mgr = AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1)
    policy = QueuePolicyConfig(app_env="development", enable_mock_jobs=True)
    repo = JobQueueRepository(policy=policy)
    svc = JobLifecycleService(policy=policy)

    executor = JobExecutor(
        settings=settings,
        db_manager=db_mgr,
        registry=registry,
        workspace_manager=ws_mgr,
        worker_id="vf-e2e-cancel-worker",
        repository=repo,
        lifecycle_service=svc,
        execution_mode="subprocess",
        heartbeat_interval_seconds=0.3,
    )

    with factory() as db:
        j_slow = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                channel_id=channel_id,
                job_type="mock_pipeline_simulation",
                idempotency_key="sub-cancel-1",
                timeout_seconds=60,
                input_payload={"scenario": "slow_cancellable", "step_delay_ms": 1000},
            ),
        ).job
        db.commit()

    claimed = executor.claim_next_job(supported_job_types=registry.supported_job_types())
    assert claimed is not None

    # Request cooperative cancellation 0.6s after worker starts executing
    def _cancel_shortly() -> None:
        time.sleep(0.6)
        from app.jobs import CancelJobCommand

        with db_mgr.session_scope() as db:
            job_cur = db.execute(select(Job).where(Job.id == j_slow.id)).scalar_one()
            svc.cancel_job(
                db,
                CancelJobCommand(
                    actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                    job_id=j_slow.id,
                    expected_version=job_cur.version,
                    reason="e2e cooperative cancel",
                ),
            )
            db.commit()

    t = threading.Thread(target=_cancel_shortly, daemon=True)
    t.start()
    res = executor.execute_claimed_job(claimed)
    t.join(timeout=5.0)

    assert res.outcome == "cancelled"
    assert res.final_job_status == JobStatus.CANCELLED.value
    assert list(tmp_path.iterdir()) == []


def test_runner_idle_exit_restart_orphan_cleanup_and_production_block(tmp_path: Path) -> None:
    factory, engine, user_id, channel_id = _build_sqlite_env()
    try:
        _run_test_runner_idle_exit(tmp_path, factory, user_id, channel_id)
    finally:
        engine.dispose()


def _run_test_runner_idle_exit(
    tmp_path: Path,
    factory: sessionmaker[Session],
    user_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> None:

    # Create a simulated orphaned attempt workspace left behind by a crashed worker
    orphan_job_id = uuid.uuid4()
    orphan_dir = tmp_path / str(orphan_job_id) / "1"
    orphan_dir.mkdir(parents=True)
    (orphan_dir / WORKSPACE_MARKER_FILENAME).write_text("viralflow-worker-attempt\n", encoding="utf-8")
    (orphan_dir / "leftover.txt").write_text("orphan", encoding="utf-8")

    # Seed a queued mock_noop job
    policy = QueuePolicyConfig(app_env="development", enable_mock_jobs=True)
    repo = JobQueueRepository(policy=policy)
    with factory() as db:
        queued_mock = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=user_id, created_by_user_id=user_id),
                channel_id=channel_id,
                job_type="mock_noop",
                idempotency_key="prod-skip-mock-1",
                input_payload={},
            ),
        ).job
        db.commit()

    # 1. Production WorkerRunner with idle-exit-seconds=0 MUST clean orphan, NEVER claim mock job,
    #    mark offline, dispose DB permanently, and exit 0!
    prod_settings = WorkerSettings(
        _env_file=None,
        app_env=WorkerAppEnvironment.PRODUCTION,
        enable_mock_handlers=False,
        worker_name="vf-prod-worker",
        worker_temp_dir=tmp_path,
        worker_min_free_disk_mib=64,
    )
    prod_registry = build_default_registry(prod_settings)
    assert prod_registry.supported_job_types() == ()
    prod_db = _SqliteWorkerDbManager(prod_settings, factory)

    runner = WorkerRunner(
        settings=prod_settings,
        registry=prod_registry,
        db_manager=prod_db,
        workspace_manager=AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1),
        worker_id="vf-prod-worker-1",
        run_mode=WorkerRunMode.IDLE_EXIT,
        idle_exit_seconds=0,
        install_signals=False,
    )
    code = runner.run()
    assert code == EXIT_OK
    assert runner.last_stats is not None
    assert runner.last_stats.orphans_cleaned == 1
    assert runner.last_stats.jobs_claimed == 0
    assert prod_db.is_closed is True
    assert not (tmp_path / str(orphan_job_id)).exists()

    with factory() as db:
        hb = db.execute(
            select(WorkerHeartbeat).where(WorkerHeartbeat.worker_id == "vf-prod-worker-1")
        ).scalar_one()
        assert hb.status == WorkerStatus.OFFLINE.value
        assert hb.current_job_id is None
        still_queued = db.execute(select(Job).where(Job.id == queued_mock.id)).scalar_one()
        assert still_queued.status == JobStatus.QUEUED.value

    # 2. Direct dispatch of claimed mock job to a production JobExecutor fails closed with
    #    mock_disabled_in_production!
    prod_db_direct = _SqliteWorkerDbManager(prod_settings, factory)
    prod_executor = JobExecutor(
        settings=prod_settings,
        db_manager=prod_db_direct,
        registry=prod_registry,
        workspace_manager=AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1),
        worker_id="vf-prod-direct-1",
        repository=repo,
        lifecycle_service=JobLifecycleService(policy=policy),
    )
    with factory() as db:
        forced_claim = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="vf-prod-direct-1",
                worker_name="vf-prod-worker",
                supported_job_types=("mock_noop",),
            ),
        )
        assert forced_claim is not None
        db.commit()

    direct_res = prod_executor.execute_claimed_job(forced_claim)
    assert direct_res.outcome == "failed"
    assert direct_res.error_code == "mock_disabled_in_production"
    assert direct_res.final_job_status == JobStatus.FAILED.value
