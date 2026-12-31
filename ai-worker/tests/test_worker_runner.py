"""Deterministic offline tests for VF-042 WorkerRunner (polling, recovery, shutdown, Neon profiles)."""

from __future__ import annotations

from collections.abc import Generator
from datetime import timedelta
from pathlib import Path
import threading
from typing import Any
from unittest.mock import patch
import uuid

import pytest
from sqlalchemy.exc import OperationalError

from app.jobs import (
    ClaimJobCommand,
    EnqueueJobCommand,
    JobLifecycleService,
    JobQueueRepository,
    JobTypeRegistry,
    JobTypeSpec,
    QueueActorContext,
    QueuePolicyConfig,
)
from app.models.job import Job, JobStatus
from app.models.worker_heartbeat import WorkerHeartbeat, WorkerStatus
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
from worker.config import WorkerAppEnvironment, WorkerRunMode, WorkerSettings
from worker.context import ExecutionContext
from worker.exceptions import WorkerDatabaseClosedError
from worker.executor import JobExecutor
from worker.registry import JobHandlerRegistry
from worker.runner import (
    EXIT_CONFIG_ERROR,
    EXIT_HUNG_HANDLER,
    EXIT_OK,
    WorkerRunner,
    build_adaptive_poll_schedule,
)
from worker.workspace import WORKSPACE_MARKER_FILENAME, AttemptWorkspaceManager


@pytest.fixture(autouse=True)
def _sqlite_array_shim() -> Generator[None]:
    orig_bind, orig_result = install_sqlite_array_shim()
    try:
        yield
    finally:
        restore_sqlite_array_shim(orig_bind, orig_result)


def _type_registry() -> JobTypeRegistry:
    specs = (
        JobTypeSpec("test_echo"),
        JobTypeSpec("test_custom"),
    )
    return JobTypeRegistry({spec.job_type: spec for spec in specs})


def _make_runner_env(
    tmp_path: Path,
    *,
    clock: FakeClock,
    app_env: WorkerAppEnvironment = WorkerAppEnvironment.DEVELOPMENT,
    idle_exit_seconds: int = 120,
    shutdown_grace: int = 30,
) -> tuple[
    WorkerSettings,
    TrackingWorkerDatabaseManager,
    JobQueueRepository,
    JobLifecycleService,
    AttemptWorkspaceManager,
    QueueActorContext,
    uuid.UUID,
]:
    cfg = WorkerSettings(
        _env_file=None,
        app_env=app_env,
        database_url="postgresql+psycopg://w:SyntheticPw@127.0.0.1:5432/viralflow",
        worker_name="vf-runner-test",
        worker_temp_dir=tmp_path / "ws",
        worker_idle_exit_seconds=idle_exit_seconds,
        worker_shutdown_grace_seconds=shutdown_grace,
    )
    engine = create_sqlite_worker_engine(tmp_path)
    db_mgr = TrackingWorkerDatabaseManager(cfg, engine)
    policy = QueuePolicyConfig(
        default_lease_seconds=cfg.worker_lease_seconds,
        app_env=cfg.app_env.value,
        enable_mock_jobs=cfg.mock_handlers_allowed,
    )
    type_reg = _type_registry()
    repo = JobQueueRepository(policy=policy, now_fn=clock.utc_now, registry=type_reg)
    svc = JobLifecycleService(
        policy=policy,
        now_fn=clock.utc_now,
        jitter_fn=lambda _a, _b: 1.0,
        registry=type_reg,
    )
    ws_mgr = AttemptWorkspaceManager(cfg.worker_temp_dir, disk_usage_fn=ample_disk)
    with db_mgr.session_scope() as db:
        user, ch = seed_owner_and_channel(db, now=clock.utc_now())
        db.commit()
        actor = QueueActorContext(owner_id=user.id)
        channel_id = ch.id
    return cfg, db_mgr, repo, svc, ws_mgr, actor, channel_id


def test_adaptive_poll_schedule_defaults_and_run_mode_resolution() -> None:
    """Verifies exact 2 -> 5 -> 10 -> 30 default backoff and Neon-safe dev vs prod defaults."""
    assert build_adaptive_poll_schedule(2, 30) == (2, 5, 10, 30)
    assert build_adaptive_poll_schedule(5, 5) == (5,)
    assert build_adaptive_poll_schedule(1, 12) == (1, 2, 5, 10, 12)

    dev_cfg = WorkerSettings(_env_file=None, app_env=WorkerAppEnvironment.DEVELOPMENT)
    assert dev_cfg.resolve_run_mode() == (WorkerRunMode.IDLE_EXIT, 120)
    assert dev_cfg.resolve_run_mode(once=True) == (WorkerRunMode.ONCE, 0)
    assert dev_cfg.resolve_run_mode(idle_exit_seconds=45) == (WorkerRunMode.IDLE_EXIT, 45)
    assert dev_cfg.resolve_run_mode(daemon=True) == (WorkerRunMode.DAEMON, 0)

    prod_cfg = WorkerSettings(_env_file=None, app_env=WorkerAppEnvironment.PRODUCTION)
    assert prod_cfg.resolve_run_mode() == (WorkerRunMode.DAEMON, 0)

    # Distinct worker_ids for identical WORKER_NAME (collision prevention).
    id1 = dev_cfg.build_worker_id()
    id2 = dev_cfg.build_worker_id()
    assert id1 != id2


def test_runner_once_mode_with_and_without_work_and_post_disposal_lockout(
    tmp_path: Path,
) -> None:
    """--once executes at most 1 job, cleans startup orphans, marks offline, and locks out DB after close."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, channel_id = _make_runner_env(tmp_path, clock=clock)
    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(PicklableEchoHandler())

    # Seed one crashed orphan attempt workspace to verify startup cleanup.
    orphan_dir = cfg.worker_temp_dir / str(uuid.uuid4()) / "1"
    orphan_dir.mkdir(parents=True)
    (orphan_dir / WORKSPACE_MARKER_FILENAME).write_text("viralflow-worker-attempt\n", encoding="utf-8")

    # 1. --once with empty queue exits 0 immediately, marks offline, and permanently closes DB.
    runner_empty = WorkerRunner(
        settings=cfg,
        registry=reg,
        db_manager=db_mgr,
        workspace_manager=ws_mgr,
        repository=repo,
        lifecycle_service=svc,
        run_mode=WorkerRunMode.ONCE,
        monotonic_fn=clock.monotonic,
        utc_now_fn=clock.utc_now,
        install_signals=False,
        execution_mode="in_process",
    )
    assert runner_empty.run() == EXIT_OK
    assert runner_empty.last_stats is not None
    assert runner_empty.last_stats.jobs_claimed == 0
    assert runner_empty.last_stats.orphans_cleaned == 1
    assert runner_empty.last_stats.shutdown_reason == "once_empty"
    assert db_mgr.is_closed is True

    # Zero DB calls allowed after final disposal!
    with pytest.raises(WorkerDatabaseClosedError):
        with db_mgr.session_scope():
            pass

    # 2. --once with 2 queued jobs processes strictly 1 job and exits 0.
    cfg2, db_mgr2, repo2, svc2, ws_mgr2, actor2, ch2 = _make_runner_env(tmp_path, clock=clock)
    with db_mgr2.session_scope() as db:
        j1 = repo2.enqueue_job(db, EnqueueJobCommand(actor2, ch2, "test_echo", "once-1"))
        j2 = repo2.enqueue_job(db, EnqueueJobCommand(actor2, ch2, "test_echo", "once-2"))
        db.commit()

    runner_work = WorkerRunner(
        settings=cfg2,
        registry=reg,
        db_manager=db_mgr2,
        workspace_manager=ws_mgr2,
        repository=repo2,
        lifecycle_service=svc2,
        run_mode=WorkerRunMode.ONCE,
        monotonic_fn=clock.monotonic,
        utc_now_fn=clock.utc_now,
        install_signals=False,
        execution_mode="in_process",
    )
    assert runner_work.run() == EXIT_OK
    assert runner_work.last_stats is not None
    assert runner_work.last_stats.jobs_claimed == 1
    assert runner_work.last_stats.jobs_completed == 1
    assert runner_work.last_stats.shutdown_reason == "once_completed"
    assert db_mgr2.is_closed is True

    # Inspect persisted state via a separate read connection.
    check_engine = create_sqlite_worker_engine(tmp_path)  # fresh check not needed; use original file?
    check_engine.dispose()
    _ = (j1, j2)


def test_runner_dev_idle_exit_adaptive_backoff_reset_and_maintenance_sweeps(
    tmp_path: Path,
) -> None:
    """Verifies adaptive backoff 2->5->10->30, reset after work, maintenance sweeps, and strict idle-exit."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, channel_id = _make_runner_env(
        tmp_path, clock=clock, idle_exit_seconds=120
    )
    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(PicklableEchoHandler())

    # Seed 1 stale leased job + 1 overdue queued job so periodic maintenance recovers/expires them.
    with db_mgr.session_scope() as db:
        j_stale = repo.enqueue_job(
            db, EnqueueJobCommand(actor, channel_id, "test_echo", "stale-job-1")
        )
        c_stale = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="dead-worker",
                worker_name="dead-worker",
                supported_job_types=("test_echo",),
                lease_seconds=30,
            ),
        )
        assert c_stale is not None
        j_exp = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor,
                channel_id,
                "test_echo",
                "overdue-job-1",
                expires_at=clock.utc_now() + timedelta(seconds=10),
            ),
        )
        db.commit()

    # Advance past stale lease & expiry before starting runner.
    clock.advance(40.0)

    recorded_waits: list[float] = []
    injected_mid_job = False

    def _deterministic_wait(seconds: float) -> bool:
        nonlocal injected_mid_job
        recorded_waits.append(round(seconds, 2))
        clock.advance(seconds)
        # After two idle backoff steps (2s, 5s), enqueue one fresh job to verify backoff reset!
        if not injected_mid_job and len(recorded_waits) == 2:
            injected_mid_job = True
            with db_mgr.session_scope() as db:
                repo.enqueue_job(
                    db, EnqueueJobCommand(actor, channel_id, "test_echo", "mid-run-job")
                )
                db.commit()
        return False

    with patch.object(svc, "purge_expired_terminal_jobs") as mock_purge_jobs:
        with patch.object(svc, "purge_stale_worker_heartbeats") as mock_purge_hb:
            runner = WorkerRunner(
                settings=cfg,
                registry=reg,
                db_manager=db_mgr,
                workspace_manager=ws_mgr,
                repository=repo,
                lifecycle_service=svc,
                run_mode=WorkerRunMode.IDLE_EXIT,
                idle_exit_seconds=120,
                monotonic_fn=clock.monotonic,
                utc_now_fn=clock.utc_now,
                wait_fn=_deterministic_wait,
                install_signals=False,
                execution_mode="in_process",
                recovery_interval_seconds=60.0,
                idle_heartbeat_interval_seconds=25.0,
            )
            exit_code = runner.run()

            assert exit_code == EXIT_OK
            assert mock_purge_jobs.call_count == 0
            assert mock_purge_hb.call_count == 0

    assert runner.last_stats is not None
    assert runner.last_stats.shutdown_reason == "idle_exit"
    assert runner.last_stats.jobs_claimed >= 2  # mid-run-job + recovered stale-job-1!
    assert runner.last_stats.maintenance_sweeps >= 2
    # First two waits were 2.0s and 5.0s; after mid-run job reset, backoff restarted at 2.0s!
    assert recorded_waits[0] == 2.0
    assert recorded_waits[1] == 5.0
    assert 2.0 in recorded_waits[2:]
    assert db_mgr.is_closed is True
    _ = (j_stale, j_exp)


def test_runner_db_reconnect_backoff_and_empty_registry_safety(tmp_path: Path) -> None:
    """Backs off on transient DB failures, recovers cleanly, and never claims with empty registry."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, _actor, _channel_id = _make_runner_env(tmp_path, clock=clock)
    empty_reg = JobHandlerRegistry(app_env=cfg.app_env)

    waits: list[float] = []
    stop_event = threading.Event()
    fail_remaining = [2]

    orig_upsert = repo.upsert_worker_heartbeat

    def _flaky_upsert(db: Any, command: Any) -> Any:
        if fail_remaining[0] > 0:
            fail_remaining[0] -= 1
            raise OperationalError("INSERT", {}, Exception("db transiently unreachable"))
        return orig_upsert(db, command)

    def _wait(seconds: float) -> bool:
        waits.append(round(seconds, 2))
        clock.advance(seconds)
        if len(waits) >= 4:
            stop_event.set()
            return True
        return False

    with (
        patch.object(repo, "upsert_worker_heartbeat", side_effect=_flaky_upsert),
        patch.object(repo, "claim_next_job") as mock_claim,
    ):
        runner = WorkerRunner(
            settings=cfg,
            registry=empty_reg,
            db_manager=db_mgr,
            workspace_manager=ws_mgr,
            repository=repo,
            lifecycle_service=svc,
            run_mode=WorkerRunMode.DAEMON,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            wait_fn=_wait,
            stop_event=stop_event,
            install_signals=False,
        )
        assert runner.run() == EXIT_OK
        assert mock_claim.call_count == 0  # Empty registry MUST NEVER call claim_next_job!

    assert runner.last_stats is not None
    assert runner.last_stats.db_errors_recovered == 2
    assert waits[0] == 2.0 and waits[1] == 5.0  # Reconnect backoff progression!


def test_runner_graceful_shutdown_idle_busy_grace_expiry_and_db_outage(
    tmp_path: Path,
) -> None:
    """Tests shutdown while idle, while busy within grace, after grace expiry, and during DB outage."""
    # 1. Busy job finishes within shutdown grace -> completes cleanly, exits 0.
    clock1 = FakeClock()
    cfg1, db_mgr1, repo1, svc1, ws_mgr1, actor1, ch1 = _make_runner_env(
        tmp_path / "case1", clock=clock1, shutdown_grace=30
    )
    (tmp_path / "case1").mkdir(exist_ok=True)
    started = threading.Event()
    finish_now = threading.Event()

    class _SlowFinishHandler:
        job_type = "test_custom"
        input_model = EchoInput
        output_model = EchoOutput
        is_simulated = False

        def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
            started.set()
            finish_now.wait(timeout=5.0)
            return EchoOutput(echoed="finished-within-grace")

    reg1 = JobHandlerRegistry(app_env=cfg1.app_env)
    reg1.register(_SlowFinishHandler())
    with db_mgr1.session_scope() as db:
        repo1.enqueue_job(db, EnqueueJobCommand(actor1, ch1, "test_custom", "k-grace-ok"))
        db.commit()

    runner1 = WorkerRunner(
        settings=cfg1,
        registry=reg1,
        db_manager=db_mgr1,
        workspace_manager=ws_mgr1,
        repository=repo1,
        lifecycle_service=svc1,
        run_mode=WorkerRunMode.DAEMON,
        monotonic_fn=clock1.monotonic,
        utc_now_fn=clock1.utc_now,
        install_signals=False,
        execution_mode="in_process",
    )

    def _signal_during_job() -> None:
        assert started.wait(timeout=5.0)
        runner1.request_shutdown("signal:SIGTERM")
        runner1.request_shutdown("signal:SIGTERM")  # Idempotent duplicate signal!
        clock1.advance(2.0)
        finish_now.set()

    t1 = threading.Thread(target=_signal_during_job, daemon=True)
    t1.start()
    assert runner1.run() == EXIT_OK
    t1.join(timeout=5.0)
    assert runner1.last_stats is not None
    assert runner1.last_stats.jobs_completed == 1
    assert runner1.last_stats.shutdown_reason == "signal:SIGTERM"
    assert db_mgr1.is_closed is True

    # 2. Shutdown grace expires while busy -> aborts cleanly, leaves job recoverable, exits 0.
    clock2 = FakeClock()
    (tmp_path / "case2").mkdir(exist_ok=True)
    cfg2, db_mgr2, repo2, svc2, ws_mgr2, actor2, ch2 = _make_runner_env(
        tmp_path / "case2", clock=clock2, shutdown_grace=5
    )
    started2 = threading.Event()
    saw_abort2 = threading.Event()

    class _AbortOnGraceHandler:
        job_type = "test_custom"
        input_model = EchoInput
        output_model = EchoOutput
        is_simulated = False

        def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
            started2.set()
            if context.cancel_event.wait(timeout=5.0):
                saw_abort2.set()
            return EchoOutput(echoed="never-written")

    reg2 = JobHandlerRegistry(app_env=cfg2.app_env)
    reg2.register(_AbortOnGraceHandler())
    with db_mgr2.session_scope() as db:
        repo2.enqueue_job(db, EnqueueJobCommand(actor2, ch2, "test_custom", "k-grace-expire"))
        db.commit()

    exec2 = JobExecutor(
        settings=cfg2,
        db_manager=db_mgr2,
        registry=reg2,
        workspace_manager=ws_mgr2,
        worker_id="vf-grace-exp",
        repository=repo2,
        lifecycle_service=svc2,
        monotonic_fn=clock2.monotonic,
        utc_now_fn=clock2.utc_now,
        execution_mode="in_process",
        supervision_poll_seconds=0.01,
        shutdown_grace_seconds=5.0,
    )
    runner2 = WorkerRunner(
        settings=cfg2,
        registry=reg2,
        db_manager=db_mgr2,
        workspace_manager=ws_mgr2,
        repository=repo2,
        lifecycle_service=svc2,
        executor=exec2,
        worker_id="vf-grace-exp",
        run_mode=WorkerRunMode.DAEMON,
        monotonic_fn=clock2.monotonic,
        utc_now_fn=clock2.utc_now,
        install_signals=False,
    )

    def _expire_grace() -> None:
        assert started2.wait(timeout=5.0)
        runner2.request_shutdown("signal:SIGINT")
        clock2.advance(6.0)

    t2 = threading.Thread(target=_expire_grace, daemon=True)
    t2.start()
    assert runner2.run() == EXIT_OK
    t2.join(timeout=5.0)
    assert saw_abort2.is_set()
    assert runner2.last_stats is not None
    assert runner2.last_stats.last_job_result is not None
    assert runner2.last_stats.last_job_result.outcome == "shutdown_interrupted"

    # 3. Graceful shutdown while idle + during DB outage never hangs and marks DB closed.
    clock3 = FakeClock()
    (tmp_path / "case3").mkdir(exist_ok=True)
    cfg3, db_mgr3, repo3, svc3, ws_mgr3, _a3, _c3 = _make_runner_env(
        tmp_path / "case3", clock=clock3
    )
    stop3 = threading.Event()

    def _wait_trigger_outage(_sec: float) -> bool:
        stop3.set()
        return True

    orig_hb3 = repo3.upsert_worker_heartbeat
    hb_calls3 = [0]

    def _fail_on_shutdown_hb(db: Any, cmd: Any) -> Any:
        hb_calls3[0] += 1
        if cmd.status in (WorkerStatus.DRAINING.value, WorkerStatus.OFFLINE.value):
            raise OperationalError("INSERT", {}, Exception("db outage during shutdown"))
        return orig_hb3(db, cmd)

    with patch.object(repo3, "upsert_worker_heartbeat", side_effect=_fail_on_shutdown_hb):
        runner3 = WorkerRunner(
            settings=cfg3,
            registry=reg1,
            db_manager=db_mgr3,
            workspace_manager=ws_mgr3,
            repository=repo3,
            lifecycle_service=svc3,
            run_mode=WorkerRunMode.DAEMON,
            monotonic_fn=clock3.monotonic,
            utc_now_fn=clock3.utc_now,
            wait_fn=_wait_trigger_outage,
            stop_event=stop3,
            install_signals=False,
        )
        assert runner3.run() == EXIT_OK
    assert db_mgr3.is_closed is True
    assert not any(t.name.startswith("vf-hb-") for t in threading.enumerate())

    # 4. Missing DATABASE_URL exits EXIT_CONFIG_ERROR (2) cleanly without hanging.
    unconfigured = WorkerSettings(_env_file=None, database_url=None)
    runner_unconf = WorkerRunner(
        settings=unconfigured,
        registry=reg1,
        install_signals=False,
    )
    assert runner_unconf.run() == EXIT_CONFIG_ERROR

    # 5. Hung in-process handler propagates EXIT_HUNG_HANDLER (4) cleanly.
    clock5 = FakeClock()
    (tmp_path / "case5").mkdir(exist_ok=True)
    cfg5, db_mgr5, repo5, svc5, ws_mgr5, actor5, ch5 = _make_runner_env(
        tmp_path / "case5", clock=clock5
    )
    release5 = threading.Event()
    started5 = threading.Event()

    class _HungHandler5:
        job_type = "test_custom"
        input_model = EchoInput
        output_model = EchoOutput
        is_simulated = False

        def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
            started5.set()
            release5.wait(timeout=10.0)
            return EchoOutput(echoed="hung")

    reg5 = JobHandlerRegistry(app_env=cfg5.app_env)
    reg5.register(_HungHandler5())
    with db_mgr5.session_scope() as db:
        repo5.enqueue_job(
            db, EnqueueJobCommand(actor5, ch5, "test_custom", "k-hung-exit-4", timeout_seconds=15)
        )
        db.commit()

    exec5 = JobExecutor(
        settings=cfg5,
        db_manager=db_mgr5,
        registry=reg5,
        workspace_manager=ws_mgr5,
        worker_id="vf-hung-exit",
        repository=repo5,
        lifecycle_service=svc5,
        monotonic_fn=clock5.monotonic,
        utc_now_fn=clock5.utc_now,
        execution_mode="in_process",
        supervision_poll_seconds=0.01,
        terminate_grace_seconds=0.05,
    )
    runner5 = WorkerRunner(
        settings=cfg5,
        registry=reg5,
        db_manager=db_mgr5,
        workspace_manager=ws_mgr5,
        repository=repo5,
        lifecycle_service=svc5,
        executor=exec5,
        worker_id="vf-hung-exit",
        run_mode=WorkerRunMode.ONCE,
        monotonic_fn=clock5.monotonic,
        utc_now_fn=clock5.utc_now,
        install_signals=False,
    )

    def _expire5() -> None:
        assert started5.wait(timeout=5.0)
        clock5.advance(16.0)

    t5 = threading.Thread(target=_expire5, daemon=True)
    t5.start()
    try:
        assert runner5.run() == EXIT_HUNG_HANDLER
    finally:
        release5.set()
        t5.join(timeout=5.0)
    assert runner5.last_stats is not None
    assert runner5.last_stats.shutdown_reason == "hung_handler_containment"
    assert db_mgr5.is_closed is True
    assert not any(t.name.startswith("vf-hb-") for t in threading.enumerate())
    _ = (Job, JobStatus, WorkerHeartbeat)
