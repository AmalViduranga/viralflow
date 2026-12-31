"""Targeted offline regression tests for VF-042B:
1. Disposable PostgreSQL 17 verifier strict target & ownership safeguards.
2. Non-blocking async subprocess stdin initialization & supervision safety.
3. Static allowlisted child-side handler factories & deep sensitive-state inspection.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any
from unittest.mock import patch
import uuid

from pydantic import SecretStr
import pytest
from sqlalchemy import create_engine

from app.jobs import (
    EnqueueJobCommand,
    JobLeaseLostError,
    JobLifecycleService,
    JobQueueRepository,
    JobTypeRegistry,
    JobTypeSpec,
    QueueActorContext,
    QueuePolicyConfig,
    WorkerLeaseProof,
)
from app.models.job import Job, JobStatus
from scripts.verify_worker_pg17 import (
    DISPOSABLE_DB_OWNERSHIP_MARKER,
    _generate_unique_restricted_role,
    _validate_disposable_url,
    run_all_scenarios,
    verify_disposable_target,
)
from tests.fake_handlers import (
    EchoInput,
    EchoOutput,
    FakeClock,
    PicklableEchoHandler,
    TrackingWorkerDatabaseManager,
    ample_disk,
    create_sqlite_worker_engine,
    install_sqlite_array_shim,
    restore_sqlite_array_shim,
    seed_owner_and_channel,
)
from worker.config import WorkerAppEnvironment, WorkerSettings
from worker.context import ExecutionContext
from worker.exceptions import PermanentHandlerError, UnsupportedJobTypeError
from worker.executor import (
    JobExecutor,
    _prepare_isolated_handler_spec,
    _validate_handler_has_no_sensitive_state,
)
from worker.registry import JobHandlerRegistry
from worker.subprocess_entry import (
    TRUSTED_HANDLER_FACTORIES,
    build_isolated_subprocess_env,
    resolve_trusted_handler_factory,
)
from worker.workspace import AttemptWorkspaceManager


@pytest.fixture(autouse=True)
def _sqlite_array_shim() -> Generator[None]:
    orig_bind, orig_result = install_sqlite_array_shim()
    try:
        yield
    finally:
        restore_sqlite_array_shim(orig_bind, orig_result)


def _test_type_registry() -> JobTypeRegistry:
    specs = (
        JobTypeSpec("test_echo"),
        JobTypeSpec("test_non_factory"),
        JobTypeSpec("test_prod_factory"),
    )
    return JobTypeRegistry({spec.job_type: spec for spec in specs})


def _make_settings(
    tmp_path: Path,
    *,
    app_env: WorkerAppEnvironment = WorkerAppEnvironment.DEVELOPMENT,
    lease_seconds: int = 30,
    heartbeat_interval: int = 5,
    safety_margin: int = 5,
    shutdown_grace: int = 5,
) -> WorkerSettings:
    return WorkerSettings(
        _env_file=None,
        app_env=app_env,
        database_url="postgresql+psycopg://w:SyntheticPw@127.0.0.1:5432/viralflow",
        worker_name="vf042b-test",
        worker_temp_dir=tmp_path / "ws",
        worker_lease_seconds=lease_seconds,
        worker_heartbeat_interval_seconds=heartbeat_interval,
        worker_lease_safety_margin_seconds=safety_margin,
        worker_shutdown_grace_seconds=shutdown_grace,
    )


# ---------------------------------------------------------------------------
# 1. Disposable PostgreSQL 17 verifier target & ownership safety (offline)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "sqlite:///tmp/viralflow_tmp_pg17_x.db",
        # Substring trap: 'social' contains 'ci' — MUST be rejected!
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_social",
        # Ambiguous / real-like database names
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_dev",
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_prod",
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_tmp",
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_ci",
        "postgresql+psycopg://u:p@127.0.0.1:5432/neondb",
        "postgresql+psycopg://u:p@127.0.0.1:5432/postgres",
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_tmp_pg17_UPPER",
        # Non-loopback hosts
        "postgresql+psycopg://u:p@ep-example.us-east-2.aws.neon.tech:5432/viralflow_tmp_pg17_x",
        "postgresql+psycopg://u:p@10.0.0.5:5432/viralflow_tmp_pg17_x",
        "postgresql+psycopg://u:p@db.internal:5432/viralflow_ci_pg17_x",
        # Connection-redirecting / override query parameters
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_tmp_pg17_x?host=prod.neon.tech",
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_tmp_pg17_x?hostaddr=198.51.100.10",
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_tmp_pg17_x?service=prod_pg",
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_tmp_pg17_x?pgservice=prod_pg",
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_tmp_pg17_x?options=-csearch_path=evil",
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_tmp_pg17_x?dbname=neondb",
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_tmp_pg17_x?target_session_attrs=read-write",
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_tmp_pg17_x?passfile=/etc/pgpass",
        # Duplicate query parameters
        "postgresql+psycopg://u:p@127.0.0.1:5432/viralflow_tmp_pg17_x?sslmode=disable&sslmode=require",
    ],
)
def test_disposable_pg17_url_rejects_unsafe_targets(bad_url: str) -> None:
    with pytest.raises(RuntimeError):
        _validate_disposable_url(bad_url)


@pytest.mark.parametrize(
    "good_url",
    [
        "postgresql+psycopg://postgres:pw@127.0.0.1:55444/viralflow_tmp_pg17_vf042b",
        "postgresql://postgres:pw@localhost:5432/viralflow_ci_pg17_worker",
        "postgresql+psycopg://postgres:pw@[::1]:5432/viralflow_tmp_pg17_run_1?sslmode=disable",
    ],
)
def test_disposable_pg17_url_accepts_strict_disposable_targets(good_url: str) -> None:
    assert _validate_disposable_url(good_url) == good_url


class _FakeResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one(self) -> Any:
        return self._value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _RecordingFakeEngine:
    """Offline fake SQLAlchemy Engine recording every SQL statement executed."""

    def __init__(
        self,
        *,
        db_name: str = "viralflow_tmp_pg17_vf042b",
        schema: str = "public",
        version_num: str = "170004",
        marker: str | None = DISPOSABLE_DB_OWNERSHIP_MARKER,
    ) -> None:
        self.db_name = db_name
        self.schema = schema
        self.version_num = version_num
        self.marker = marker
        self.statements: list[str] = []
        self.disposed = False

    def _exec(self, stmt: Any) -> _FakeResult:
        sql = str(stmt)
        self.statements.append(sql)
        if "current_database()" in sql and "shobj_description" not in sql:
            return _FakeResult(self.db_name)
        if "current_schema()" in sql:
            return _FakeResult(self.schema)
        if "server_version_num" in sql:
            return _FakeResult(self.version_num)
        if "shobj_description" in sql:
            return _FakeResult(self.marker)
        return _FakeResult(None)

    @contextmanager
    def connect(self) -> Generator[Any]:
        class _Conn:
            def __init__(self, outer: _RecordingFakeEngine) -> None:
                self._outer = outer

            def execute(self, stmt: Any, *_args: Any, **_kwargs: Any) -> _FakeResult:
                return self._outer._exec(stmt)

        yield _Conn(self)

    @contextmanager
    def begin(self) -> Generator[Any]:
        with self.connect() as conn:
            yield conn

    def dispose(self) -> None:
        self.disposed = True


@pytest.mark.parametrize(
    ("kwargs", "expected_fragment"),
    [
        ({"marker": None}, "ownership marker"),
        ({"marker": "wrong-marker"}, "ownership marker"),
        ({"db_name": "viralflow_social"}, "does not match expected"),
        ({"schema": "other_schema"}, "does not match expected 'public'"),
        ({"version_num": "160004"}, "Expected PostgreSQL 17"),
        ({"version_num": "180000"}, "Expected PostgreSQL 17"),
    ],
)
def test_verify_disposable_target_rejects_and_runs_zero_destructive_sql(
    kwargs: dict[str, Any], expected_fragment: str
) -> None:
    fake_engine = _RecordingFakeEngine(**kwargs)
    url = "postgresql+psycopg://postgres:pw@127.0.0.1:55444/viralflow_tmp_pg17_vf042b"

    with (
        patch("scripts.verify_worker_pg17.create_engine", return_value=fake_engine),
        patch("scripts.verify_worker_pg17.sessionmaker", return_value=lambda: None),
        pytest.raises(RuntimeError, match=expected_fragment),
    ):
        run_all_scenarios(url, 1)

    assert fake_engine.disposed is True
    for sql in fake_engine.statements:
        upper = sql.upper()
        assert "TRUNCATE" not in upper
        assert "CREATE ROLE" not in upper
        assert "DROP ROLE" not in upper
        assert "REVOKE" not in upper


def test_verify_disposable_target_accepts_valid_pg17_marker() -> None:
    fake_engine: Any = _RecordingFakeEngine()
    verify_disposable_target(fake_engine, expected_database="viralflow_tmp_pg17_vf042b")
    assert len(fake_engine.statements) == 4


def test_generate_unique_restricted_role_produces_distinct_validated_names() -> None:
    r1, p1 = _generate_unique_restricted_role()
    r2, p2 = _generate_unique_restricted_role()
    assert r1 != r2
    assert p1 != p2
    assert r1.startswith("vf_tmp_worker_")
    assert len(p1) == 48


def test_disposable_verifier_preserves_original_error_without_dropping_uncreated_role() -> None:
    """If an authorized run fails before creating a role, cleanup truncates but drops zero roles."""
    fake_engine = _RecordingFakeEngine()
    url = "postgresql+psycopg://postgres:pw@127.0.0.1:55444/viralflow_tmp_pg17_vf042b"

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise ValueError("synthetic mid-run failure")

    with (
        patch("scripts.verify_worker_pg17.create_engine", return_value=fake_engine),
        patch("scripts.verify_worker_pg17.sessionmaker", side_effect=lambda **_kw: _boom),
        pytest.raises(ValueError, match="synthetic mid-run failure"),
    ):
        run_all_scenarios(url, 1)

    assert fake_engine.disposed is True
    assert any("TRUNCATE TABLE" in s for s in fake_engine.statements)
    assert all("DROP ROLE" not in s for s in fake_engine.statements)


# ---------------------------------------------------------------------------
# 2. Subprocess startup & non-blocking stdin IPC supervision safety
# ---------------------------------------------------------------------------


_REAL_POPEN = subprocess.Popen


def _spawn_non_reading_child(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
    """Replacement Popen that launches a real child process which NEVER reads stdin."""
    return _REAL_POPEN(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=kwargs.get("stdin"),
        stdout=kwargs.get("stdout"),
        stderr=kwargs.get("stderr"),
        cwd=kwargs.get("cwd"),
        env=kwargs.get("env"),
    )


def _spawn_immediate_crash_child(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
    """Replacement Popen that launches a real child process which crashes during init."""
    return _REAL_POPEN(
        [sys.executable, "-c", "import sys; sys.exit(42)"],
        stdin=kwargs.get("stdin"),
        stdout=kwargs.get("stdout"),
        stderr=kwargs.get("stderr"),
        cwd=kwargs.get("cwd"),
        env=kwargs.get("env"),
    )


def _build_executor_fixture(
    tmp_path: Path,
    *,
    lease_seconds: int = 30,
    heartbeat_interval: int = 5,
    safety_margin: int = 5,
    shutdown_grace: int = 5,
    timeout_seconds: int = 10,
    input_value: str = "ok",
    hb_interval_override: float = 0.08,
) -> tuple[
    TrackingWorkerDatabaseManager,
    JobExecutor,
    Any,
    AttemptWorkspaceManager,
    Any,
    Any,
]:
    engine = create_sqlite_worker_engine(tmp_path)
    settings = _make_settings(
        tmp_path,
        lease_seconds=lease_seconds,
        heartbeat_interval=heartbeat_interval,
        safety_margin=safety_margin,
        shutdown_grace=shutdown_grace,
    )
    dbm = TrackingWorkerDatabaseManager(settings, engine)
    policy = QueuePolicyConfig(
        default_lease_seconds=lease_seconds,
        app_env="development",
        enable_mock_jobs=False,
    )
    treg = _test_type_registry()
    repo = JobQueueRepository(policy=policy, registry=treg)
    svc = JobLifecycleService(policy=policy, registry=treg)

    with dbm.session_scope() as session:
        user, ch = seed_owner_and_channel(session, now=datetime.now(UTC))
        enq = repo.enqueue_job(
            session,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=user.id),
                channel_id=ch.id,
                job_type="test_echo",
                idempotency_key=f"vf042b-{ch.id.hex[:8]}-{time.monotonic_ns()}",
                input_payload={"value": input_value, "steps": 1},
                timeout_seconds=timeout_seconds,
            ),
        )
        session.commit()

    registry = JobHandlerRegistry(app_env=settings.app_env)
    registry.register(PicklableEchoHandler())
    ws = AttemptWorkspaceManager(settings.worker_temp_dir, disk_usage_fn=ample_disk)
    executor = JobExecutor(
        settings=settings,
        db_manager=dbm,
        registry=registry,
        workspace_manager=ws,
        worker_id="vf042b-worker-1",
        repository=repo,
        lifecycle_service=svc,
        execution_mode="subprocess",
        heartbeat_interval_seconds=hb_interval_override,
        supervision_poll_seconds=0.05,
        terminate_grace_seconds=0.3,
        shutdown_grace_seconds=0.3,
        hb_join_timeout_seconds=2.0,
    )
    return dbm, executor, enq.job.id, ws, repo, svc


def test_subprocess_large_init_payload_exceeding_pipe_buffer_completes_cleanly(
    tmp_path: Path,
) -> None:
    """A 12 KiB input payload (exceeding Windows 4 KiB pipe buffer) completes cleanly."""
    large_value = "A" * 12_000
    dbm, executor, job_id, ws, _repo, _svc = _build_executor_fixture(
        tmp_path,
        input_value=large_value,
        timeout_seconds=15,
    )
    try:
        claimed = executor.claim_next_job(supported_job_types=("test_echo",))
        assert claimed is not None
        res = executor.execute_claimed_job(claimed)
        assert res.outcome == "completed"
        with dbm.session_scope() as session:
            row = session.get(Job, job_id)
            assert row is not None and row.status == JobStatus.COMPLETED.value
            assert row.result_payload == {"echoed": large_value, "temp_dir_exists": True}
        assert not (ws.base_dir / str(job_id)).exists()
    finally:
        dbm.close()


def test_subprocess_non_reading_child_with_large_init_aborts_on_deadline(
    tmp_path: Path,
) -> None:
    """Child that never reads stdin + 12 KiB init payload NEVER blocks supervision deadline."""
    large_value = "B" * 12_000
    clock = FakeClock()
    engine = create_sqlite_worker_engine(tmp_path)
    settings = _make_settings(
        tmp_path,
        lease_seconds=30,
        heartbeat_interval=5,
        safety_margin=5,
        shutdown_grace=5,
    )
    dbm = TrackingWorkerDatabaseManager(settings, engine)
    policy = QueuePolicyConfig(
        default_lease_seconds=30,
        app_env="development",
        enable_mock_jobs=False,
    )
    treg = _test_type_registry()
    repo = JobQueueRepository(policy=policy, registry=treg, now_fn=clock.utc_now)
    svc = JobLifecycleService(policy=policy, registry=treg, now_fn=clock.utc_now)
    try:
        with dbm.session_scope() as session:
            user, ch = seed_owner_and_channel(session, now=clock.utc_now())
            enq = repo.enqueue_job(
                session,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=user.id),
                    channel_id=ch.id,
                    job_type="test_echo",
                    idempotency_key=f"vf042b-deadline-{time.monotonic_ns()}",
                    input_payload={"value": large_value, "steps": 1},
                    timeout_seconds=10,
                ),
            )
            session.commit()

        registry = JobHandlerRegistry(app_env=settings.app_env)
        registry.register(PicklableEchoHandler())
        ws = AttemptWorkspaceManager(settings.worker_temp_dir, disk_usage_fn=ample_disk)
        executor = JobExecutor(
            settings=settings,
            db_manager=dbm,
            registry=registry,
            workspace_manager=ws,
            worker_id="vf042b-worker-deadline",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="subprocess",
            heartbeat_interval_seconds=5.0,
            supervision_poll_seconds=0.02,
            terminate_grace_seconds=0.2,
            shutdown_grace_seconds=0.3,
            hb_join_timeout_seconds=2.0,
        )

        claimed = executor.claim_next_job(supported_job_types=("test_echo",))
        assert claimed is not None

        def _trip_deadline() -> None:
            # Give the non-reading child time to spawn and stdin_writer_thread to hit pipe backpressure.
            time.sleep(0.25)
            with clock._lock:
                clock._mono += 10.5
                clock._utc = clock._utc + timedelta(seconds=9.0)

        t_clk = threading.Thread(target=_trip_deadline, daemon=True)
        t_clk.start()
        t0 = time.monotonic()
        with patch("worker.executor.subprocess.Popen", side_effect=_spawn_non_reading_child):
            res = executor.execute_claimed_job(claimed)
        elapsed = time.monotonic() - t0
        t_clk.join(timeout=2.0)

        assert elapsed < 5.0, f"Supervision hung during stdin write ({elapsed:.2f}s)"
        assert res.outcome == "timed_out"
        assert res.error_code == "handler_timeout"
        assert res.process_terminated is True
        assert res.requires_process_exit is False
        assert not (ws.base_dir / str(enq.job.id)).exists()
    finally:
        dbm.close()


def test_subprocess_non_reading_child_aborts_promptly_on_shutdown(tmp_path: Path) -> None:
    """Shutdown requested while stdin init write is blocked aborts and kills child cleanly."""
    large_value = "C" * 12_000
    dbm, executor, job_id, ws, _repo, _svc = _build_executor_fixture(
        tmp_path,
        input_value=large_value,
        timeout_seconds=30,
    )
    shutdown_event = threading.Event()
    shutdown_req_time: list[float] = []

    def _trigger_shutdown() -> None:
        time.sleep(0.15)
        shutdown_req_time.append(time.monotonic())
        shutdown_event.set()

    try:
        claimed = executor.claim_next_job(supported_job_types=("test_echo",))
        assert claimed is not None
        trigger = threading.Thread(target=_trigger_shutdown, daemon=True)
        trigger.start()
        t0 = time.monotonic()
        with patch("worker.executor.subprocess.Popen", side_effect=_spawn_non_reading_child):
            res = executor.execute_claimed_job(
                claimed,
                shutdown_event=shutdown_event,
                shutdown_requested_mono_fn=lambda: shutdown_req_time[0] if shutdown_req_time else None,
            )
        elapsed = time.monotonic() - t0
        trigger.join(timeout=1.0)

        assert elapsed < 5.0, f"Shutdown supervision hung during stdin init ({elapsed:.2f}s)"
        assert res.outcome == "shutdown_interrupted"
        assert res.process_terminated is True
        assert not (ws.base_dir / str(job_id)).exists()
    finally:
        dbm.close()


def test_subprocess_non_reading_child_aborts_promptly_on_lease_loss(tmp_path: Path) -> None:
    """Lease loss while stdin init write is blocked kills child and skips terminal DB write."""
    large_value = "D" * 12_000
    dbm, executor, job_id, ws, _repo, svc = _build_executor_fixture(
        tmp_path,
        input_value=large_value,
        timeout_seconds=30,
        hb_interval_override=0.05,
    )

    def _raise_lease_lost(*_args: Any, **_kwargs: Any) -> Any:
        raise JobLeaseLostError("Lease lost during init.")

    try:
        claimed = executor.claim_next_job(supported_job_types=("test_echo",))
        assert claimed is not None
        t0 = time.monotonic()
        with (
            patch("worker.executor.subprocess.Popen", side_effect=_spawn_non_reading_child),
            patch.object(svc, "renew_job_lease", side_effect=_raise_lease_lost),
        ):
            res = executor.execute_claimed_job(claimed)
        elapsed = time.monotonic() - t0

        assert elapsed < 5.0, f"Lease loss supervision hung during stdin init ({elapsed:.2f}s)"
        assert res.outcome == "lease_lost"
        assert res.process_terminated is True
        with dbm.session_scope() as session:
            row = session.get(Job, job_id)
            assert row is not None and row.status == JobStatus.RUNNING.value
        assert not (ws.base_dir / str(job_id)).exists()
    finally:
        dbm.close()


def test_subprocess_crash_during_init_returns_controlled_transient_failure(
    tmp_path: Path,
) -> None:
    """Child exiting immediately before reading stdin produces controlled transient failure."""
    large_value = "E" * 12_000
    dbm, executor, job_id, ws, _repo, _svc = _build_executor_fixture(
        tmp_path,
        input_value=large_value,
        timeout_seconds=15,
    )
    try:
        claimed = executor.claim_next_job(supported_job_types=("test_echo",))
        assert claimed is not None
        with patch("worker.executor.subprocess.Popen", side_effect=_spawn_immediate_crash_child):
            res = executor.execute_claimed_job(claimed)

        assert res.outcome in {"retry_scheduled", "failed"}
        assert res.error_code == "worker_subprocess_crashed"
        assert res.requires_process_exit is False
        assert not (ws.base_dir / str(job_id)).exists()
    finally:
        dbm.close()


# ---------------------------------------------------------------------------
# 3. Handler serialization safety, deep state inspection & static factories
# ---------------------------------------------------------------------------


class _NestedCfg:
    def __init__(self, payload: Any) -> None:
        self.inner = payload


class _SlottedSecretHolder:
    __slots__ = ("nested_item",)

    def __init__(self, nested_item: Any) -> None:
        self.nested_item = nested_item


class _PlainNonFactoryHandler:
    job_type = "test_non_factory"
    input_model = EchoInput
    output_model = EchoOutput
    is_simulated = False

    def __init__(self, state: Any = None) -> None:
        self.state = state

    def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
        return EchoOutput(echoed=payload.value)


class _ProdFactoryHandler:
    job_type = "test_prod_factory"
    handler_factory_id = "builtin_vf042b_prod_test"
    input_model = EchoInput
    output_model = EchoOutput
    is_simulated = False

    def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
        return EchoOutput(echoed=payload.value)


def test_deep_sensitive_state_inspection_rejects_nested_secrets_settings_db_and_closures(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    engine = create_engine("sqlite:///:memory:")
    proof = WorkerLeaseProof(
        job_id=uuid.uuid4(),
        attempt_id=uuid.uuid4(),
        lease_token=uuid.uuid4(),
    )
    try:
        # Closure capturing a SecretStr
        captured_secret = SecretStr("SyntheticClosureSecret")

        def _leaky_closure() -> str:
            return captured_secret.get_secret_value()

        leaky_cases: list[Any] = [
            _PlainNonFactoryHandler(_NestedCfg(settings)),
            _PlainNonFactoryHandler(_NestedCfg(SecretStr("SyntheticNestedSecret"))),
            _PlainNonFactoryHandler({"nested": {"engine": engine}}),
            _PlainNonFactoryHandler([_NestedCfg(proof)]),
            _PlainNonFactoryHandler({"config": {"database_url": "postgresql://u:p@127.0.0.1/db"}}),
            _PlainNonFactoryHandler({"nested": {"api_key": "SyntheticKeyValue"}}),
            _PlainNonFactoryHandler({"nested": {"oauth_token": "SyntheticOAuthTok"}}),
            _PlainNonFactoryHandler({"nested": {"plain_field": "postgresql+psycopg://u:p@h/db"}}),
            _PlainNonFactoryHandler(_SlottedSecretHolder(SecretStr("SyntheticSlottedSecret"))),
            _PlainNonFactoryHandler(_leaky_closure),
        ]
        for idx, leaky_handler in enumerate(leaky_cases):
            with pytest.raises(PermanentHandlerError) as exc_info:
                _validate_handler_has_no_sensitive_state(leaky_handler)
            assert exc_info.value.error_code == "handler_not_isolatable", f"Case {idx} failed"
    finally:
        engine.dispose()


def test_deep_sensitive_state_inspection_handles_cyclic_graphs_safely() -> None:
    cyclic: dict[str, Any] = {"safe": "value"}
    cyclic["self_ref"] = cyclic
    handler = _PlainNonFactoryHandler(cyclic)
    # Must NOT raise RecursionError; benign cyclic state passes cleanly.
    _validate_handler_has_no_sensitive_state(handler)


def test_production_isolated_execution_forbids_pickled_handlers_and_requires_static_factory() -> None:
    # Non-factory handler MUST be rejected in production (zero pickle!).
    with pytest.raises(PermanentHandlerError) as exc_info:
        _prepare_isolated_handler_spec(_PlainNonFactoryHandler(), is_production=True)
    assert exc_info.value.error_code == "handler_not_isolatable"

    # Test-module factory MUST also be rejected in production!
    with pytest.raises(PermanentHandlerError) as exc_info2:
        _prepare_isolated_handler_spec(PicklableEchoHandler(), is_production=True)
    assert exc_info2.value.error_code == "handler_not_isolatable"

    # Allowlisted built-in TRUSTED_HANDLER_FACTORIES handler succeeds with ZERO pickle!
    with patch.dict(TRUSTED_HANDLER_FACTORIES, {"builtin_vf042b_prod_test": _ProdFactoryHandler}):
        spec = _prepare_isolated_handler_spec(_ProdFactoryHandler(), is_production=True)
        assert spec.handler_factory_id == "builtin_vf042b_prod_test"
        assert spec.handler_b64 is None
        assert spec.test_factory_module is None


def test_static_test_factory_avoids_pickle_and_rejects_untrusted_modules(tmp_path: Path) -> None:
    spec = _prepare_isolated_handler_spec(PicklableEchoHandler(), is_production=False)
    assert spec.handler_factory_id == "test_echo"
    assert spec.test_factory_module == "tests.fake_handlers"
    assert spec.handler_b64 is None

    # Untrusted module path MUST be rejected fail-closed.
    with pytest.raises(UnsupportedJobTypeError):
        resolve_trusted_handler_factory("test_echo", test_factory_module="os")
    with pytest.raises(UnsupportedJobTypeError):
        resolve_trusted_handler_factory("nonexistent_factory", test_factory_module="tests.fake_handlers")

    # Isolated env omits VIRALFLOW_ALLOW_PICKLED_HANDLER when using a static factory.
    env = build_isolated_subprocess_env(
        attempt_dir=tmp_path,
        worker_root_dir=tmp_path,
        allow_pickled_handler=False,
        test_factory_module="tests.fake_handlers",
    )
    assert "VIRALFLOW_ALLOW_PICKLED_HANDLER" not in env
    assert env["VIRALFLOW_TEST_FACTORY_MODULE"] == "tests.fake_handlers"

    # Arbitrary untrusted test_factory_module is never forwarded into child env.
    env_untrusted = build_isolated_subprocess_env(
        attempt_dir=tmp_path,
        worker_root_dir=tmp_path,
        allow_pickled_handler=False,
        test_factory_module="evil.module",
    )
    assert "VIRALFLOW_TEST_FACTORY_MODULE" not in env_untrusted


def test_subprocess_entry_rejects_pickled_payload_when_flag_unset(tmp_path: Path) -> None:
    """Child subprocess refuses handler_b64 when VIRALFLOW_ALLOW_PICKLED_HANDLER is unset."""
    env = build_isolated_subprocess_env(
        attempt_dir=tmp_path,
        worker_root_dir=Path(__file__).resolve().parents[1],
        allow_pickled_handler=False,
    )
    init_frame = json.dumps(
        {
            "handler_b64": "gASVAAAAAAAAAC4=",
            "validated_input_dict": {},
            "job_id": "00000000-0000-0000-0000-000000000001",
            "channel_id": "00000000-0000-0000-0000-000000000002",
            "attempt_id": "00000000-0000-0000-0000-000000000003",
            "attempt_number": 1,
            "job_type": "test_echo",
            "temp_dir_str": str(tmp_path),
            "execution_deadline_at": "2099-01-01T00:00:00+00:00",
        }
    )
    completed = subprocess.run(
        [sys.executable, "-m", "worker.subprocess_entry"],
        input=(init_frame + "\n").encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=str(tmp_path),
        timeout=10,
        check=False,
    )
    assert completed.returncode == 2
    lines = [line for line in completed.stdout.decode("utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    frame = json.loads(lines[0])
    assert frame["type"] == "result"
    assert frame["kind"] == "error"
    assert frame["error_code"] == "handler_not_isolatable"
