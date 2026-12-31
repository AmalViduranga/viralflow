"""Shared picklable test-only handlers and SQLite test harness for VF-042 worker tests."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shutil
import threading
import time
from typing import Any, Never
import uuid

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, sessionmaker

from app.models.channel import Channel, ChannelStatus
from app.models.channel_settings import ChannelSettings
from app.models.user import User
from worker.config import WorkerSettings
from worker.context import ExecutionContext
from worker.database import WorkerDatabaseManager
from worker.exceptions import PermanentHandlerError, RetryableHandlerError


class EchoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str = "ok"
    steps: int = 1
    write_temp_file: bool = True


class EchoOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    echoed: str
    temp_dir_exists: bool = True


class PicklableEchoHandler:
    """Fast, stateless top-level handler registered via static allowlisted test factory."""

    job_type = "test_echo"
    handler_factory_id = "test_echo"
    input_model = EchoInput
    output_model = EchoOutput
    is_simulated = False

    def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
        context.check_cancelled()
        if payload.write_temp_file:
            (context.temp_dir / "work.txt").write_text(payload.value, encoding="utf-8")
        for idx in range(1, payload.steps + 1):
            pct = min(99, int((idx * 100) / (payload.steps + 1)))
            context.report_progress(pct, f"step {idx}/{payload.steps}")
            context.check_cancelled()
        return EchoOutput(echoed=payload.value, temp_dir_exists=context.temp_dir.is_dir())


class PicklableHangingHandler:
    """Non-cooperative handler that ignores ``cancel_event`` to prove OS process termination."""

    job_type = "test_hang"
    handler_factory_id = "test_hang"
    input_model = EchoInput
    output_model = EchoOutput
    is_simulated = False

    def execute(self, payload: EchoInput, context: ExecutionContext) -> Never:
        marker = context.temp_dir / "started.flag"
        marker.write_text("running", encoding="utf-8")
        context.report_progress(15, "hanging intentionally")
        # Deliberately ignore context.cancel_event to prove subprocess kill enforcement.
        while True:
            time.sleep(0.05)


class PicklableCooperativeCancelHandler:
    """Cooperative handler that reports progress and waits until cancelled."""

    job_type = "test_coop_cancel"
    handler_factory_id = "test_coop_cancel"
    input_model = EchoInput
    output_model = EchoOutput
    is_simulated = False

    def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
        (context.temp_dir / "coop.flag").write_text("running", encoding="utf-8")
        context.report_progress(25, "waiting for cancel")
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            context.check_cancelled()
            time.sleep(0.02)
        return EchoOutput(echoed="never-cancelled")


class PicklableRetryableHandler:
    job_type = "test_retryable"
    input_model = EchoInput
    output_model = EchoOutput
    is_simulated = False

    def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
        raise RetryableHandlerError(
            "Transient upstream timeout https://user:secret@api.example/v1",
            error_code="upstream_timeout",
        )


class PicklablePermanentHandler:
    job_type = "test_permanent"
    input_model = EchoInput
    output_model = EchoOutput
    is_simulated = False

    def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
        raise PermanentHandlerError(
            "Invalid render profile",
            error_code="invalid_profile",
        )


class PicklableBadOutputHandler:
    job_type = "test_bad_output"
    input_model = EchoInput
    output_model = EchoOutput
    is_simulated = False

    def execute(self, payload: EchoInput, context: ExecutionContext) -> Any:
        return {"unexpected_field": "bad", "echoed": "x"}


class EnvProbeOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    saw_database_url: bool
    saw_synthetic_secret: bool
    saw_auth_secret: bool
    saw_oauth_secret: bool
    cwd_matches_temp_dir: bool


class PicklableEnvProbeHandler:
    """Checks whether sensitive parent environment variables leaked into the child process."""

    job_type = "test_env_probe"
    handler_factory_id = "test_env_probe"
    input_model = EchoInput
    output_model = EnvProbeOutput
    is_simulated = False

    def execute(self, payload: EchoInput, context: ExecutionContext) -> EnvProbeOutput:
        return EnvProbeOutput(
            saw_database_url="DATABASE_URL" in os.environ,
            saw_synthetic_secret="VF_TEST_SYNTHETIC_SECRET" in os.environ,
            saw_auth_secret="AUTH_CSRF_SECRET" in os.environ,
            saw_oauth_secret="YOUTUBE_OAUTH_CLIENT_SECRET" in os.environ,
            cwd_matches_temp_dir=Path.cwd().resolve() == context.temp_dir.resolve(),
        )


class LargeOutputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    blob: str
    progress_count: int = 0


class PicklableLargeOutputHandler:
    """Emits a valid ~24 KiB payload (larger than OS pipe buffers) + optional progress flood."""

    job_type = "test_large_output"
    handler_factory_id = "test_large_output"
    input_model = EchoInput
    output_model = LargeOutputModel
    is_simulated = False

    def execute(self, payload: EchoInput, context: ExecutionContext) -> LargeOutputModel:
        # payload.steps controls progress flood count; payload.value encodes desired KiB size.
        size_bytes = int(payload.value) if payload.value.isdigit() else 24_000
        for idx in range(payload.steps):
            pct = min(99, idx % 100)
            context.report_progress(pct, f"flood-{idx}")
        return LargeOutputModel(blob="A" * size_bytes, progress_count=payload.steps)


class PicklableCrashHandler:
    """Terminates the child process abruptly before emitting any IPC result."""

    job_type = "test_crash"
    handler_factory_id = "test_crash"
    input_model = EchoInput
    output_model = EchoOutput
    is_simulated = False

    def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
        os._exit(99)


class PicklableDelayThenFinishHandler:
    """Waits briefly (honoring cancel) then returns valid output near deadline."""

    job_type = "test_near_deadline"
    handler_factory_id = "test_near_deadline"
    input_model = EchoInput
    output_model = EchoOutput
    is_simulated = False

    def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
        delay_ms = int(payload.value) if payload.value.isdigit() else 100
        deadline = time.monotonic() + (delay_ms / 1000.0)
        while time.monotonic() < deadline:
            context.check_cancelled()
            time.sleep(0.01)
        return EchoOutput(echoed=f"done-{delay_ms}")


# Closed static test-only child-side handler factory allowlist (zero pickle over IPC).
TEST_HANDLER_FACTORIES: dict[str, Any] = {
    "test_echo": PicklableEchoHandler,
    "test_hang": PicklableHangingHandler,
    "test_coop_cancel": PicklableCooperativeCancelHandler,
    "test_env_probe": PicklableEnvProbeHandler,
    "test_large_output": PicklableLargeOutputHandler,
    "test_crash": PicklableCrashHandler,
    "test_near_deadline": PicklableDelayThenFinishHandler,
}


class FakeClock:
    """Thread-safe injectable monotonic & UTC clock for deterministic tests."""

    def __init__(self, start_mono: float = 1000.0, start_utc: datetime | None = None) -> None:
        self._lock = threading.Lock()
        self._mono = start_mono
        self._utc = start_utc or datetime(2026, 12, 31, 6, 0, 0, tzinfo=UTC)

    def monotonic(self) -> float:
        with self._lock:
            return self._mono

    def utc_now(self) -> datetime:
        with self._lock:
            return self._utc

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._mono += seconds
            self._utc = datetime.fromtimestamp(self._utc.timestamp() + seconds, tz=UTC)


def ample_disk(_path: Path) -> shutil._ntuple_diskusage:
    return shutil._ntuple_diskusage(
        total=10 * 1024**3,
        used=2 * 1024**3,
        free=8 * 1024**3,
    )


def low_disk(_path: Path) -> shutil._ntuple_diskusage:
    return shutil._ntuple_diskusage(
        total=10 * 1024**3,
        used=9 * 1024**3 + 800 * 1024**2,
        free=100 * 1024**2,
    )


def install_sqlite_array_shim() -> tuple[Any, Any]:
    """Patch PostgreSQL ARRAY bind/result processors for in-memory SQLite test engines."""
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

    postgresql.ARRAY.bind_processor = _patched_bind  # type: ignore[method-assign]
    postgresql.ARRAY.result_processor = _patched_result  # type: ignore[method-assign]
    return orig_bind, orig_result


def restore_sqlite_array_shim(orig_bind: Any, orig_result: Any) -> None:
    postgresql.ARRAY.bind_processor = orig_bind  # type: ignore[method-assign]
    postgresql.ARRAY.result_processor = orig_result  # type: ignore[method-assign]


def create_sqlite_worker_engine(tmp_path: Path) -> Engine:
    """Create a file-backed SQLite DB safe for multi-threaded executor/heartbeat tests."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    db_file = tmp_path / f"worker_test_{uuid.uuid4().hex[:8]}.sqlite3"
    engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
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
    return engine


class TrackingWorkerDatabaseManager(WorkerDatabaseManager):
    """Test subclass backed by a pre-created SQLite engine that tracks active sessions."""

    def __init__(self, settings: WorkerSettings, engine: Engine) -> None:
        super().__init__(settings)
        self._engine = engine
        self._session_factory = sessionmaker(
            bind=engine,
            class_=Session,
            autoflush=False,
            expire_on_commit=False,
        )
        self.active_sessions = 0
        self.max_concurrent_sessions = 0
        self._counter_lock = threading.Lock()

    @contextmanager
    def session_scope(
        self, *, statement_timeout_seconds: int | None = None
    ) -> Generator[Any]:
        with super().session_scope(
            statement_timeout_seconds=statement_timeout_seconds
        ) as sess:
            with self._counter_lock:
                self.active_sessions += 1
                self.max_concurrent_sessions = max(
                    self.max_concurrent_sessions, self.active_sessions
                )
            try:
                yield sess
            finally:
                with self._counter_lock:
                    self.active_sessions -= 1


def seed_owner_and_channel(db: Session, *, now: datetime) -> tuple[User, Channel]:
    user = User(
        id=uuid.uuid4(),
        email=f"admin-{uuid.uuid4().hex[:8]}@example.invalid",
        password_hash="argon2id-test-hash",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    ch = Channel(
        id=uuid.uuid4(),
        owner_id=user.id,
        slug=f"ch-{uuid.uuid4().hex[:8]}",
        display_name="Test Channel",
        status=ChannelStatus.ACTIVE.value,
        activated_at=now,
        created_at=now,
        updated_at=now,
        version=1,
    )
    settings_row = ChannelSettings(
        channel_id=ch.id,
        categories=["comedy_memes"],
        created_at=now,
        updated_at=now,
    )
    db.add_all([user, ch, settings_row])
    db.flush()
    return user, ch
