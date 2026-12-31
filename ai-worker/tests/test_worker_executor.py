"""Deterministic offline tests for VF-042 JobExecutor (lease fencing, heartbeats, cancellation, timeouts)."""

from __future__ import annotations

from collections.abc import Generator
from datetime import timedelta
import multiprocessing
from pathlib import Path
import threading
import time
from typing import Any
from unittest.mock import patch
import uuid

import pytest
from sqlalchemy.exc import OperationalError

from app.jobs import (
    CancelJobCommand,
    ClaimedJob,
    EnqueueJobCommand,
    JobLifecycleService,
    JobQueueRepository,
    JobTypeRegistry,
    JobTypeSpec,
    QueueActorContext,
    QueuePolicyConfig,
    WorkerLeaseProof,
)
from app.models.job import Job, JobStatus
from app.models.job_attempt import JobAttempt, JobAttemptStatus
from app.models.worker_heartbeat import WorkerHeartbeat, WorkerStatus
from tests.fake_handlers import (
    EchoInput,
    EchoOutput,
    FakeClock,
    PicklableBadOutputHandler,
    PicklableCooperativeCancelHandler,
    PicklableEchoHandler,
    PicklableHangingHandler,
    PicklablePermanentHandler,
    PicklableRetryableHandler,
    TrackingWorkerDatabaseManager,
    ample_disk,
    create_sqlite_worker_engine,
    install_sqlite_array_shim,
    low_disk,
    restore_sqlite_array_shim,
    seed_owner_and_channel,
)
from worker.config import WorkerAppEnvironment, WorkerSettings
from worker.context import ExecutionContext
from worker.exceptions import HandlerCancelledError
from worker.executor import JobExecutor
from worker.registry import JobHandlerRegistry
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
        JobTypeSpec("test_hang"),
        JobTypeSpec("test_coop_cancel"),
        JobTypeSpec("test_retryable"),
        JobTypeSpec("test_permanent"),
        JobTypeSpec("test_bad_output"),
        JobTypeSpec("test_custom"),
        JobTypeSpec("mock_noop", is_simulated=True),
    )
    return JobTypeRegistry({spec.job_type: spec for spec in specs})


def _make_settings(
    tmp_path: Path,
    *,
    app_env: WorkerAppEnvironment = WorkerAppEnvironment.DEVELOPMENT,
    lease_seconds: int = 90,
    heartbeat_interval: int = 25,
    safety_margin: int = 10,
    shutdown_grace: int = 30,
) -> WorkerSettings:
    return WorkerSettings(
        _env_file=None,
        app_env=app_env,
        database_url="postgresql+psycopg://w:SyntheticPw@127.0.0.1:5432/viralflow",
        worker_name="vf-exec-test",
        worker_temp_dir=tmp_path / "ws",
        worker_lease_seconds=lease_seconds,
        worker_heartbeat_interval_seconds=heartbeat_interval,
        worker_lease_safety_margin_seconds=safety_margin,
        worker_shutdown_grace_seconds=shutdown_grace,
    )


def _setup_env(
    tmp_path: Path,
    *,
    clock: FakeClock,
    settings: WorkerSettings | None = None,
    disk_fn: Any = ample_disk,
) -> tuple[
    WorkerSettings,
    TrackingWorkerDatabaseManager,
    JobQueueRepository,
    JobLifecycleService,
    AttemptWorkspaceManager,
    QueueActorContext,
    uuid.UUID,
]:
    cfg = settings or _make_settings(tmp_path)
    engine = create_sqlite_worker_engine(tmp_path)
    db_mgr = TrackingWorkerDatabaseManager(cfg, engine)
    policy = QueuePolicyConfig(
        default_lease_seconds=cfg.worker_lease_seconds,
        app_env=cfg.app_env.value,
        enable_mock_jobs=cfg.mock_handlers_allowed,
    )
    type_reg = _test_type_registry()
    repo = JobQueueRepository(policy=policy, now_fn=clock.utc_now, registry=type_reg)
    svc = JobLifecycleService(
        policy=policy,
        now_fn=clock.utc_now,
        jitter_fn=lambda _a, _b: 1.0,
        registry=type_reg,
    )
    ws_mgr = AttemptWorkspaceManager(
        cfg.worker_temp_dir,
        min_free_disk_mib=cfg.worker_min_free_disk_mib,
        disk_usage_fn=disk_fn,
    )
    with db_mgr.session_scope() as db:
        user, ch = seed_owner_and_channel(db, now=clock.utc_now())
        db.commit()
        actor = QueueActorContext(owner_id=user.id)
        channel_id = ch.id
    return cfg, db_mgr, repo, svc, ws_mgr, actor, channel_id


def test_executor_success_subprocess_zero_open_tx_and_workspace_cleanup(
    tmp_path: Path,
) -> None:
    """Claims, commits, runs in isolated spawn subprocess with zero open DB tx, and cleans workspace."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, channel_id = _setup_env(tmp_path, clock=clock)
    reg = JobHandlerRegistry(app_env=cfg.app_env, enable_mock_handlers=False)
    reg.register(PicklableEchoHandler())

    try:
        with db_mgr.session_scope() as db:
            enq = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor,
                    channel_id=channel_id,
                    job_type="test_echo",
                    idempotency_key="exec-subprocess-ok",
                    input_payload={"value": "hello-spawn", "steps": 2},
                ),
            )
            db.commit()

        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-exec-sub-1",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="subprocess",
        )
        claimed = executor.claim_next_job(supported_job_types=reg.supported_job_types())
        assert claimed is not None
        assert db_mgr.active_sessions == 0  # Released immediately after claim commit.

        result = executor.execute_claimed_job(claimed)
        assert result.outcome == "completed"
        assert result.final_job_status == JobStatus.COMPLETED.value
        assert db_mgr.active_sessions == 0
        assert not (cfg.worker_temp_dir / str(enq.job.id)).exists()
        assert not multiprocessing.active_children()

        with db_mgr.session_scope() as db:
            job = db.get(Job, enq.job.id)
            assert job is not None
            assert job.status == JobStatus.COMPLETED.value
            assert job.result_payload == {"echoed": "hello-spawn", "temp_dir_exists": True}
            hb = db.get(WorkerHeartbeat, "vf-exec-sub-1")
            assert hb is not None and hb.status == WorkerStatus.IDLE.value
            assert hb.current_job_id is None
    finally:
        db_mgr.close()


def test_executor_zero_open_transaction_during_handler_and_progress_coalescing(
    tmp_path: Path,
) -> None:
    """Proves active_sessions == 0 inside handler execution and verifies heartbeat/progress renewal."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, channel_id = _setup_env(tmp_path, clock=clock)
    observed_active_sessions: list[int] = []
    hb_saw_progress = threading.Event()
    allow_finish = threading.Event()

    class _ProbeHandler:
        job_type = "test_custom"
        input_model = EchoInput
        output_model = EchoOutput
        is_simulated = False

        def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
            observed_active_sessions.append(db_mgr.active_sessions)
            # Burst 25 progress updates; coalescer should batch them cleanly.
            for pct in range(10, 61, 2):
                context.report_progress(pct, f"burst-{pct}")
            clock.advance(26.0)
            allow_finish.wait(timeout=5.0)
            return EchoOutput(echoed=payload.value)

    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(_ProbeHandler())

    orig_renew = svc.renew_job_lease
    renewal_calls = 0

    def _spy_renew(db: Any, command: Any) -> Any:
        nonlocal renewal_calls
        renewal_calls += 1
        res = orig_renew(db, command)
        if command.progress_percent == 60:
            hb_saw_progress.set()
            allow_finish.set()
        return res

    try:
        with db_mgr.session_scope() as db:
            enq = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor,
                    channel_id=channel_id,
                    job_type="test_custom",
                    idempotency_key="exec-progress-coalesce",
                    input_payload={"value": "coalesced"},
                ),
            )
            db.commit()

        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-exec-hb-1",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="in_process",
            heartbeat_interval_seconds=25.0,
            progress_coalesce_seconds=0.05,
            supervision_poll_seconds=0.01,
        )
        claimed = executor.claim_next_job(supported_job_types=reg.supported_job_types())
        assert claimed is not None

        with patch.object(svc, "renew_job_lease", side_effect=_spy_renew):
            res = executor.execute_claimed_job(claimed)

        assert res.outcome == "completed"
        assert observed_active_sessions == [0]
        assert hb_saw_progress.is_set()
        assert 1 <= renewal_calls <= 5  # Coalesced 26 updates into minimal DB writes.

        with db_mgr.session_scope() as db:
            job = db.get(Job, enq.job.id)
            assert job is not None and job.status == JobStatus.COMPLETED.value
            assert job.progress_percent == 100
    finally:
        db_mgr.close()


def test_executor_retryable_permanent_input_output_and_disk_failures(
    tmp_path: Path,
) -> None:
    """Classifies retryable, permanent, invalid input/output, and insufficient disk failures."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, channel_id = _setup_env(tmp_path, clock=clock)
    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(PicklableRetryableHandler())
    reg.register(PicklablePermanentHandler())
    reg.register(PicklableBadOutputHandler())
    reg.register(PicklableEchoHandler())

    try:
        with db_mgr.session_scope() as db:
            j_retry = repo.enqueue_job(
                db, EnqueueJobCommand(actor, channel_id, "test_retryable", "k-retry", max_attempts=3)
            )
            j_perm = repo.enqueue_job(
                db, EnqueueJobCommand(actor, channel_id, "test_permanent", "k-perm", max_attempts=3)
            )
            j_bad_in = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor,
                    channel_id,
                    "test_echo",
                    "k-bad-in",
                    input_payload={"unknown_extra": 123},
                ),
            )
            j_bad_out = repo.enqueue_job(
                db, EnqueueJobCommand(actor, channel_id, "test_bad_output", "k-bad-out")
            )
            db.commit()

        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-exec-err",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="in_process",
        )

        # 1. Retryable error -> retry_scheduled + secret redacted.
        c1 = executor.claim_next_job(supported_job_types=("test_retryable",))
        assert c1 is not None
        r1 = executor.execute_claimed_job(c1)
        assert r1.outcome == "retry_scheduled"
        with db_mgr.session_scope() as db:
            row1 = db.get(Job, j_retry.job.id)
            assert row1 is not None and row1.status == JobStatus.RETRY_SCHEDULED.value
            assert row1.last_error_message is not None and "secret" not in row1.last_error_message

        # 2. Permanent error -> immediate failed.
        c2 = executor.claim_next_job(supported_job_types=("test_permanent",))
        assert c2 is not None
        r2 = executor.execute_claimed_job(c2)
        assert r2.outcome == "failed" and r2.final_job_status == JobStatus.FAILED.value

        # 3. Invalid input schema -> immediate permanent failed (no workspace left behind).
        c3 = executor.claim_next_job(supported_job_types=("test_echo",))
        assert c3 is not None
        r3 = executor.execute_claimed_job(c3)
        assert r3.outcome == "failed" and r3.error_code == "invalid_job_input"
        assert not (cfg.worker_temp_dir / str(j_bad_in.job.id)).exists()

        # 4. Invalid output schema -> immediate permanent failed + workspace cleaned.
        c4 = executor.claim_next_job(supported_job_types=("test_bad_output",))
        assert c4 is not None
        r4 = executor.execute_claimed_job(c4)
        assert r4.outcome == "failed" and r4.error_code == "invalid_job_output"
        assert not (cfg.worker_temp_dir / str(j_bad_out.job.id)).exists()

        # 5. Insufficient disk space -> retryable failure without running handler.
        low_ws = AttemptWorkspaceManager(cfg.worker_temp_dir, min_free_disk_mib=512, disk_usage_fn=low_disk)
        low_exec = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=low_ws,
            worker_id="vf-exec-disk",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="in_process",
        )
        with db_mgr.session_scope() as db:
            repo.enqueue_job(
                db, EnqueueJobCommand(actor, channel_id, "test_echo", "k-low-disk", max_attempts=3)
            )
            db.commit()
        c5 = low_exec.claim_next_job(supported_job_types=("test_echo",))
        assert c5 is not None
        r5 = low_exec.execute_claimed_job(c5)
        assert r5.outcome == "retry_scheduled" and r5.error_code == "insufficient_disk_space"
    finally:
        db_mgr.close()


def test_executor_cooperative_cancellation_and_cancel_vs_completion_race(
    tmp_path: Path,
) -> None:
    """Observes cancel_requested on renewal, finalizes cancelled, and preserves cancel-vs-complete race."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, channel_id = _setup_env(tmp_path, clock=clock)
    started = threading.Event()
    proceed = threading.Event()

    class _CoopCancelHandler:
        job_type = "test_coop_cancel"
        input_model = EchoInput
        output_model = EchoOutput
        is_simulated = False

        def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
            started.set()
            assert context.cancel_event.wait(timeout=5.0)
            raise HandlerCancelledError("Observed cancel_requested")

    class _BeatCancelHandler:
        job_type = "test_custom"
        input_model = EchoInput
        output_model = EchoOutput
        is_simulated = False

        def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
            started.set()
            proceed.wait(timeout=5.0)
            return EchoOutput(echoed="won-race")

    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(_CoopCancelHandler())
    reg.register(_BeatCancelHandler())

    try:
        # Part A: Cooperative cancellation -> cancelled (no auto-retry).
        with db_mgr.session_scope() as db:
            j_cancel = repo.enqueue_job(
                db, EnqueueJobCommand(actor, channel_id, "test_coop_cancel", "k-coop-cancel", max_attempts=3)
            )
            db.commit()

        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-exec-cancel",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="in_process",
            heartbeat_interval_seconds=10.0,
            supervision_poll_seconds=0.01,
        )
        c1 = executor.claim_next_job(supported_job_types=("test_coop_cancel",))
        assert c1 is not None

        def _trigger_cancel() -> None:
            assert started.wait(timeout=5.0)
            with db_mgr.session_scope() as db:
                svc.cancel_job(
                    db,
                    CancelJobCommand(actor, j_cancel.job.id, expected_version=c1.version, reason="stop"),
                )
                db.commit()
            clock.advance(11.0)

        t = threading.Thread(target=_trigger_cancel, daemon=True)
        t.start()
        r1 = executor.execute_claimed_job(c1)
        t.join(timeout=5.0)

        assert r1.outcome == "cancelled" and r1.final_job_status == JobStatus.CANCELLED.value
        with db_mgr.session_scope() as db:
            row = db.get(Job, j_cancel.job.id)
            assert row is not None and row.status == JobStatus.CANCELLED.value

        # Part B: Cancel arrives just before handler returns result -> completed wins deterministically.
        started.clear()
        with db_mgr.session_scope() as db:
            j_race = repo.enqueue_job(
                db, EnqueueJobCommand(actor, channel_id, "test_custom", "k-cancel-vs-complete")
            )
            db.commit()
        c2 = executor.claim_next_job(supported_job_types=("test_custom",))
        assert c2 is not None

        def _cancel_then_release() -> None:
            assert started.wait(timeout=5.0)
            with db_mgr.session_scope() as db:
                svc.cancel_job(db, CancelJobCommand(actor, j_race.job.id, expected_version=c2.version))
                db.commit()
            proceed.set()

        t2 = threading.Thread(target=_cancel_then_release, daemon=True)
        t2.start()
        r2 = executor.execute_claimed_job(c2)
        t2.join(timeout=5.0)
        assert r2.outcome == "completed" and r2.final_job_status == JobStatus.COMPLETED.value
    finally:
        db_mgr.close()


def test_executor_lease_loss_and_db_disconnect_self_abort(tmp_path: Path) -> None:
    """Aborts immediately on JobLeaseLostError or DB disconnects nearing lease safety margin without corrupting DB."""
    clock = FakeClock()
    cfg = _make_settings(tmp_path, lease_seconds=60, heartbeat_interval=15, safety_margin=10)
    cfg, db_mgr, repo, svc, ws_mgr, actor, channel_id = _setup_env(
        tmp_path, clock=clock, settings=cfg
    )

    started = threading.Event()
    saw_cancel = threading.Event()

    class _WaitForAbortHandler:
        job_type = "test_custom"
        input_model = EchoInput
        output_model = EchoOutput
        is_simulated = False

        def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
            started.set()
            if context.cancel_event.wait(timeout=5.0):
                saw_cancel.set()
            return EchoOutput(echoed="late-output-must-not-persist")

    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(_WaitForAbortHandler())

    try:
        # 1. Lost lease (reclaimed by Worker B) -> Worker A aborts & skips completion write.
        with db_mgr.session_scope() as db:
            j_lost = repo.enqueue_job(
                db, EnqueueJobCommand(actor, channel_id, "test_custom", "k-lease-lost")
            )
            db.commit()

        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-worker-a",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="in_process",
            heartbeat_interval_seconds=15.0,
            lease_safety_margin_seconds=10.0,
            supervision_poll_seconds=0.01,
        )
        c1 = executor.claim_next_job(supported_job_types=("test_custom",))
        assert c1 is not None

        def _steal_lease() -> None:
            assert started.wait(timeout=5.0)
            # Advance past lease expiry so recovery reclaims & Worker B claims attempt #2.
            clock.advance(65.0)
            with db_mgr.session_scope() as db:
                rec = svc.recover_stale_leases(db, limit=10)
                assert rec.recovered_count == 1
                db.commit()
            clock.advance(35.0)
            with db_mgr.session_scope() as db:
                c2 = repo.claim_next_job(
                    db,
                    command=__import__("app.jobs", fromlist=["ClaimJobCommand"]).ClaimJobCommand(
                        worker_id="vf-worker-b",
                        worker_name="worker-b",
                        supported_job_types=("test_custom",),
                    ),
                )
                assert c2 is not None and c2.attempt_number == 2
                db.commit()

        t_steal = threading.Thread(target=_steal_lease, daemon=True)
        t_steal.start()
        r_lost = executor.execute_claimed_job(c1)
        t_steal.join(timeout=5.0)

        assert r_lost.outcome == "lease_lost"
        assert saw_cancel.is_set()
        # Worker B's replacement attempt must remain completely intact!
        with db_mgr.session_scope() as db:
            job_row = db.get(Job, j_lost.job.id)
            assert job_row is not None and job_row.status == JobStatus.RUNNING.value
            assert job_row.locked_by == "vf-worker-b"
            assert job_row.result_payload is None

        # 2. Repeated heartbeat DB disconnections approaching safety margin -> local self-abort!
        # Use a second active channel because channel_id still has Worker B's active job (cap=1).
        started.clear()
        saw_cancel.clear()
        with db_mgr.session_scope() as db:
            user2, ch2 = seed_owner_and_channel(db, now=clock.utc_now())
            j_disc = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    QueueActorContext(owner_id=user2.id), ch2.id, "test_custom", "k-db-disconnect"
                ),
            )
            db.commit()
        c_disc = executor.claim_next_job(supported_job_types=("test_custom",))
        assert c_disc is not None

        def _advance_during_outage() -> None:
            assert started.wait(timeout=5.0)
            clock.advance(20.0)  # First renewal attempt fails (rem=40s > 10s).
            time.sleep(0.08)
            clock.advance(32.0)  # Remaining confirmed lease = 8s <= 10s safety margin -> self-abort!

        with patch.object(
            svc,
            "renew_job_lease",
            side_effect=OperationalError("SELECT", {}, Exception("connection reset")),
        ):
            t_out = threading.Thread(target=_advance_during_outage, daemon=True)
            t_out.start()
            r_disc = executor.execute_claimed_job(c_disc)
            t_out.join(timeout=5.0)

        assert r_disc.outcome == "lease_lost"
        assert saw_cancel.is_set()
        with db_mgr.session_scope() as db:
            row_disc = db.get(Job, j_disc.job.id)
            assert row_disc is not None and row_disc.status == JobStatus.RUNNING.value
            assert row_disc.result_payload is None
    finally:
        db_mgr.close()


def test_executor_hanging_subprocess_killed_despite_healthy_heartbeats(
    tmp_path: Path,
) -> None:
    """Non-cooperative hanging subprocess is killed at hard deadline even while heartbeats succeed."""
    clock = FakeClock()
    cfg = _make_settings(tmp_path, lease_seconds=30, heartbeat_interval=5, safety_margin=5)
    cfg, db_mgr, repo, svc, ws_mgr, actor, channel_id = _setup_env(
        tmp_path, clock=clock, settings=cfg
    )
    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(PicklableHangingHandler())

    try:
        with db_mgr.session_scope() as db:
            # timeout_seconds=15 (< lease_seconds=30) so execution_deadline_at is 15s from claim.
            enq = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor,
                    channel_id=channel_id,
                    job_type="test_hang",
                    idempotency_key="k-hang-subproc",
                    timeout_seconds=15,
                    max_attempts=2,
                ),
            )
            db.commit()

        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-exec-hang",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="subprocess",
            heartbeat_interval_seconds=5.0,
            supervision_poll_seconds=0.02,
            terminate_grace_seconds=0.2,
        )
        claimed = executor.claim_next_job(supported_job_types=("test_hang",))
        assert claimed is not None

        def _drive_clock_to_deadline() -> None:
            # Wait for subprocess to actually boot & write started.flag inside attempt dir.
            flag = cfg.worker_temp_dir / str(enq.job.id) / "1" / "started.flag"
            wait_until = time.monotonic() + 15.0
            while not flag.exists() and time.monotonic() < wait_until:
                time.sleep(0.05)
            assert flag.exists(), "Hanging subprocess did not start inside attempt workspace."
            # Advance monotonic clock in steps: first 6s triggers a healthy renewal,
            # then past 15s triggers independent hard execution deadline termination!
            clock.advance(6.0)
            time.sleep(0.15)
            # Advance ONLY monotonic clock to 15.5s while keeping DB clock at 14.5s
            # so fenced fail_job(..., failure_kind="timeout") succeeds deterministically!
            with clock._lock:
                clock._mono += 9.5
                clock._utc = clock._utc + timedelta(seconds=8.0)

        t_clk = threading.Thread(target=_drive_clock_to_deadline, daemon=True)
        t_clk.start()
        res = executor.execute_claimed_job(claimed)
        t_clk.join(timeout=20.0)

        assert res.process_terminated is True
        assert res.requires_process_exit is False
        assert res.outcome == "timed_out"
        assert res.final_job_status == JobStatus.RETRY_SCHEDULED.value
        # Child process is dead AND workspace was cleaned up strictly AFTER process exit!
        assert not multiprocessing.active_children()
        assert not (cfg.worker_temp_dir / str(enq.job.id)).exists()

        with db_mgr.session_scope() as db:
            att = db.get(JobAttempt, claimed.attempt_id)
            assert att is not None and att.status == JobAttemptStatus.TIMED_OUT.value
    finally:
        db_mgr.close()


def test_executor_in_process_hung_thread_preserves_workspace_and_signals_process_exit(
    tmp_path: Path,
) -> None:
    """In-process non-cooperative thread is never falsely marked stopped and never loses active workspace."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, channel_id = _setup_env(tmp_path, clock=clock)
    release_hung = threading.Event()
    started = threading.Event()

    class _UncooperativeThreadHandler:
        job_type = "test_custom"
        input_model = EchoInput
        output_model = EchoOutput
        is_simulated = False

        def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
            (context.temp_dir / "active.dat").write_text("in-use", encoding="utf-8")
            started.set()
            release_hung.wait(timeout=10.0)
            return EchoOutput(echoed="too-late")

    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(_UncooperativeThreadHandler())

    try:
        with db_mgr.session_scope() as db:
            enq = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor, channel_id, "test_custom", "k-hung-thread", timeout_seconds=15
                ),
            )
            db.commit()

        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-exec-hung-thr",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="in_process",
            supervision_poll_seconds=0.01,
            terminate_grace_seconds=0.08,
        )
        claimed = executor.claim_next_job(supported_job_types=("test_custom",))
        assert claimed is not None

        def _expire() -> None:
            assert started.wait(timeout=5.0)
            with clock._lock:
                clock._mono += 16.0
                clock._utc = clock._utc + timedelta(seconds=14.0)

        t = threading.Thread(target=_expire, daemon=True)
        t.start()
        res = executor.execute_claimed_job(claimed)
        t.join(timeout=5.0)

        assert res.outcome == "hung_handler"
        assert res.requires_process_exit is True
        # Active workspace MUST NOT be deleted while thread is still running!
        assert (cfg.worker_temp_dir / str(enq.job.id) / "1" / "active.dat").exists()
    finally:
        release_hung.set()
        db_mgr.close()


def test_executor_production_hard_blocks_mock_job_defense_in_depth(tmp_path: Path) -> None:
    """Even if a mock_* ClaimedJob reaches JobExecutor in production, it fails permanently."""
    clock = FakeClock()
    prod_cfg = _make_settings(tmp_path, app_env=WorkerAppEnvironment.PRODUCTION)
    dev_cfg = _make_settings(tmp_path, app_env=WorkerAppEnvironment.DEVELOPMENT)
    _, db_mgr, _, _, ws_mgr, actor, channel_id = _setup_env(
        tmp_path, clock=clock, settings=prod_cfg
    )
    type_reg = _test_type_registry()
    dev_policy = QueuePolicyConfig(app_env="development", enable_mock_jobs=True)
    prod_policy = QueuePolicyConfig(app_env="production", enable_mock_jobs=False)
    dev_repo = JobQueueRepository(policy=dev_policy, now_fn=clock.utc_now, registry=type_reg)
    prod_repo = JobQueueRepository(policy=prod_policy, now_fn=clock.utc_now, registry=type_reg)
    prod_svc = JobLifecycleService(policy=prod_policy, now_fn=clock.utc_now, registry=type_reg)
    prod_reg = JobHandlerRegistry(app_env=WorkerAppEnvironment.PRODUCTION, enable_mock_handlers=False)

    try:
        # Enqueue & claim a mock_noop job as if it pre-existed from a non-prod run.
        with db_mgr.session_scope() as db:
            enq = dev_repo.enqueue_job(
                db, EnqueueJobCommand(actor, channel_id, "mock_noop", "k-prod-mock-block")
            )
            claimed_mock = dev_repo.claim_next_job(
                db,
                command=__import__("app.jobs", fromlist=["ClaimJobCommand"]).ClaimJobCommand(
                    worker_id="vf-prod",
                    worker_name="vf-prod",
                    supported_job_types=("mock_noop",),
                ),
            )
            assert claimed_mock is not None
            db.commit()

        executor = JobExecutor(
            settings=prod_cfg,
            db_manager=db_mgr,
            registry=prod_reg,
            workspace_manager=ws_mgr,
            worker_id="vf-prod",
            repository=prod_repo,
            lifecycle_service=prod_svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
        )
        res = executor.execute_claimed_job(claimed_mock)
        assert res.outcome == "failed"
        assert res.final_job_status == JobStatus.FAILED.value
        assert res.error_code == "mock_disabled_in_production"

        with db_mgr.session_scope() as db:
            row = db.get(Job, enq.job.id)
            assert row is not None and row.status == JobStatus.FAILED.value
    finally:
        db_mgr.close()
        _ = (dev_cfg, PicklableCooperativeCancelHandler, WorkerLeaseProof, ClaimedJob)
