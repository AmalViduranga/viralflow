"""Deterministic regression tests for VF-042A reliability, isolation & lease safety hardening."""

from __future__ import annotations

from collections.abc import Generator
import multiprocessing
import os
from pathlib import Path
import threading
import time
from typing import Any
from unittest.mock import patch
import uuid

import pytest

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
    PicklableCrashHandler,
    PicklableDelayThenFinishHandler,
    PicklableEchoHandler,
    PicklableEnvProbeHandler,
    PicklableHangingHandler,
    PicklableLargeOutputHandler,
    TrackingWorkerDatabaseManager,
    ample_disk,
    create_sqlite_worker_engine,
    install_sqlite_array_shim,
    restore_sqlite_array_shim,
    seed_owner_and_channel,
)
from worker.config import WorkerAppEnvironment, WorkerRunMode, WorkerSettings
from worker.context import ExecutionContext
from worker.executor import JobExecutor
from worker.registry import JobHandlerRegistry
from worker.runner import EXIT_HUNG_HANDLER, WorkerRunner
from worker.workspace import AttemptWorkspaceManager


@pytest.fixture(autouse=True)
def _sqlite_array_shim() -> Generator[None]:
    orig_bind, orig_result = install_sqlite_array_shim()
    try:
        yield
    finally:
        restore_sqlite_array_shim(orig_bind, orig_result)


def _hardening_type_registry() -> JobTypeRegistry:
    specs = (
        JobTypeSpec("test_echo"),
        JobTypeSpec("test_hang"),
        JobTypeSpec("test_env_probe"),
        JobTypeSpec("test_large_output"),
        JobTypeSpec("test_crash"),
        JobTypeSpec("test_near_deadline"),
        JobTypeSpec("test_custom"),
    )
    return JobTypeRegistry({s.job_type: s for s in specs})


def _setup_hardening_env(
    tmp_path: Path,
    *,
    clock: FakeClock,
    lease_seconds: int = 60,
    heartbeat_interval: int = 15,
    safety_margin: int = 10,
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
        app_env=WorkerAppEnvironment.DEVELOPMENT,
        database_url="postgresql+psycopg://w:SyntheticPw@127.0.0.1:5432/viralflow",
        worker_name="vf-harden",
        worker_temp_dir=tmp_path / "ws",
        worker_lease_seconds=lease_seconds,
        worker_heartbeat_interval_seconds=heartbeat_interval,
        worker_lease_safety_margin_seconds=safety_margin,
    )
    engine = create_sqlite_worker_engine(tmp_path)
    db_mgr = TrackingWorkerDatabaseManager(cfg, engine)
    policy = QueuePolicyConfig(
        default_lease_seconds=cfg.worker_lease_seconds,
        app_env=cfg.app_env.value,
        enable_mock_jobs=cfg.mock_handlers_allowed,
    )
    treg = _hardening_type_registry()
    repo = JobQueueRepository(policy=policy, now_fn=clock.utc_now, registry=treg)
    svc = JobLifecycleService(
        policy=policy,
        now_fn=clock.utc_now,
        jitter_fn=lambda _a, _b: 1.0,
        registry=treg,
    )
    ws_mgr = AttemptWorkspaceManager(cfg.worker_temp_dir, disk_usage_fn=ample_disk)
    with db_mgr.session_scope() as db:
        user, ch = seed_owner_and_channel(db, now=clock.utc_now())
        db.commit()
        actor = QueueActorContext(owner_id=user.id)
        channel_id = ch.id
    return cfg, db_mgr, repo, svc, ws_mgr, actor, channel_id


# ---------------------------------------------------------------------------
# Phase 2 — Blocked Heartbeat (failures == 0) & Lease Safety
# ---------------------------------------------------------------------------


def test_first_heartbeat_blocked_without_exception_triggers_local_self_abort(
    tmp_path: Path,
) -> None:
    """Even when the FIRST renewal blocks indefinitely (failures == 0), supervisor self-aborts."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, ch_id = _setup_hardening_env(
        tmp_path, clock=clock, lease_seconds=60, heartbeat_interval=15, safety_margin=10
    )
    handler_started = threading.Event()
    saw_cancel = threading.Event()
    hb_entered = threading.Event()
    unblock_hb = threading.Event()

    class _BlockWaitHandler:
        job_type = "test_custom"
        input_model = EchoInput
        output_model = EchoOutput
        is_simulated = False

        def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
            handler_started.set()
            if context.cancel_event.wait(timeout=4.0):
                saw_cancel.set()
            return EchoOutput(echoed="must-not-write")

    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(_BlockWaitHandler())

    def _blocking_renew(_db: Any, _cmd: Any) -> Any:
        hb_entered.set()
        unblock_hb.wait(timeout=10.0)
        raise RuntimeError("unblocked after test")

    try:
        with db_mgr.session_scope() as db:
            enq = repo.enqueue_job(
                db, EnqueueJobCommand(actor, ch_id, "test_custom", "k-blocked-first-hb", timeout_seconds=300)
            )
            db.commit()

        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-blocked-hb-1",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="in_process",
            heartbeat_interval_seconds=15.0,
            lease_safety_margin_seconds=10.0,
            supervision_poll_seconds=0.01,
            hb_join_timeout_seconds=0.15,
        )
        claimed = executor.claim_next_job(supported_job_types=("test_custom",))
        assert claimed is not None

        def _drive() -> None:
            assert handler_started.wait(timeout=3.0)
            clock.advance(16.0)  # First renewal starts and blocks with failures == 0!
            assert hb_entered.wait(timeout=3.0)
            clock.advance(36.0)  # Elapsed = 52s -> remaining confirmed lease = 8s <= 10s safety margin!

        with patch.object(svc, "renew_job_lease", side_effect=_blocking_renew):
            t = threading.Thread(target=_drive, daemon=True)
            t.start()
            res = executor.execute_claimed_job(claimed)
            t.join(timeout=5.0)

        assert saw_cancel.is_set(), "Supervisor failed to self-abort on blocked first heartbeat!"
        assert res.outcome in ("lease_lost", "supervisor_stuck")
        assert res.requires_process_exit is True  # Heartbeat thread still blocked!
        with db_mgr.session_scope() as db:
            row = db.get(Job, enq.job.id)
            assert row is not None and row.status == JobStatus.RUNNING.value
            assert row.result_payload is None
    finally:
        unblock_hb.set()
        db_mgr.close()


def test_blocked_renewal_after_success_and_late_renewal_cannot_undo_local_abort(
    tmp_path: Path,
) -> None:
    """After one successful renewal, a blocked second renewal self-aborts and late success cannot write."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, ch_id = _setup_hardening_env(
        tmp_path, clock=clock, lease_seconds=60, heartbeat_interval=15, safety_margin=10
    )
    handler_started = threading.Event()
    saw_cancel = threading.Event()
    second_hb_entered = threading.Event()
    release_second_hb = threading.Event()

    class _WaitHandler:
        job_type = "test_custom"
        input_model = EchoInput
        output_model = EchoOutput
        is_simulated = False

        def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
            handler_started.set()
            if context.cancel_event.wait(timeout=4.0):
                saw_cancel.set()
            return EchoOutput(echoed="must-not-write")

    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(_WaitHandler())

    orig_renew = svc.renew_job_lease
    calls = [0]
    first_hb_committed = threading.Event()
    orig_upsert = repo.upsert_worker_heartbeat

    def _second_blocks(db: Any, cmd: Any) -> Any:
        calls[0] += 1
        if calls[0] == 1:
            return orig_renew(db, cmd)
        second_hb_entered.set()
        release_second_hb.wait(timeout=10.0)
        return orig_renew(db, cmd)

    def _spy_upsert(db: Any, cmd: Any) -> Any:
        res = orig_upsert(db, cmd)
        if calls[0] >= 1 and cmd.status == WorkerStatus.BUSY.value:
            first_hb_committed.set()
        return res

    try:
        with db_mgr.session_scope() as db:
            enq = repo.enqueue_job(
                db, EnqueueJobCommand(actor, ch_id, "test_custom", "k-second-hb-block", timeout_seconds=300)
            )
            db.commit()

        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-blocked-hb-2",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="in_process",
            heartbeat_interval_seconds=15.0,
            lease_safety_margin_seconds=10.0,
            supervision_poll_seconds=0.01,
            hb_join_timeout_seconds=0.25,
        )
        claimed = executor.claim_next_job(supported_job_types=("test_custom",))
        assert claimed is not None

        def _drive() -> None:
            assert handler_started.wait(timeout=3.0)
            clock.advance(16.0)  # Renewal #1 succeeds -> confirmed lease extended to 16+60=76s.
            assert first_hb_committed.wait(timeout=3.0)
            time.sleep(0.05)  # Allow HB loop to record last_renewal_mono = 1016.0.
            clock.advance(16.0)  # t=32s -> Renewal #2 starts and blocks!
            assert second_hb_entered.wait(timeout=3.0)
            clock.advance(36.0)  # t=68s -> remaining confirmed lease = 76-68 = 8s <= 10s -> abort!
            assert saw_cancel.wait(timeout=3.0)
            release_second_hb.set()  # Late renewal unblocks after abort!

        with (
            patch.object(svc, "renew_job_lease", side_effect=_second_blocks),
            patch.object(repo, "upsert_worker_heartbeat", side_effect=_spy_upsert),
        ):
            t = threading.Thread(target=_drive, daemon=True)
            t.start()
            res = executor.execute_claimed_job(claimed)
            t.join(timeout=5.0)

        assert saw_cancel.is_set()
        assert res.outcome == "lease_lost"
        with db_mgr.session_scope() as db:
            row = db.get(Job, enq.job.id)
            assert row is not None and row.result_payload is None
    finally:
        release_second_hb.set()
        db_mgr.close()


def test_unexpected_heartbeat_thread_crash_aborts_before_lease_expiry_and_short_job_not_aborted(
    tmp_path: Path,
) -> None:
    """HB thread crash triggers unsafe-lease abort; healthy short-timeout job capped by deadline finishes cleanly."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, ch_id = _setup_hardening_env(
        tmp_path, clock=clock, lease_seconds=60, heartbeat_interval=15, safety_margin=10
    )

    # Part A: Healthy short job (timeout=12s <= lease=60s -> lease capped by deadline).
    # Advancing clock to 9s (3s remaining < 10s safety_margin) MUST NOT prematurely abort!
    short_started = threading.Event()
    short_finish = threading.Event()

    class _ShortHealthyHandler:
        job_type = "test_custom"
        input_model = EchoInput
        output_model = EchoOutput
        is_simulated = False

        def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
            short_started.set()
            short_finish.wait(timeout=4.0)
            assert not context.is_cancelled(), "Healthy short job was prematurely aborted!"
            return EchoOutput(echoed="short-healthy-ok")

    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(_ShortHealthyHandler())

    try:
        with db_mgr.session_scope() as db:
            j_short = repo.enqueue_job(
                db, EnqueueJobCommand(actor, ch_id, "test_custom", "k-short-healthy", timeout_seconds=12)
            )
            db.commit()

        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-short-ok",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="in_process",
            heartbeat_interval_seconds=15.0,
            lease_safety_margin_seconds=10.0,
            supervision_poll_seconds=0.01,
        )
        c_short = executor.claim_next_job(supported_job_types=("test_custom",))
        assert c_short is not None

        def _drive_short() -> None:
            assert short_started.wait(timeout=3.0)
            clock.advance(9.0)  # 3s remaining (< 10s safety margin, but lease is capped by deadline!)
            time.sleep(0.05)
            short_finish.set()

        ts = threading.Thread(target=_drive_short, daemon=True)
        ts.start()
        r_short = executor.execute_claimed_job(c_short)
        ts.join(timeout=5.0)
        assert r_short.outcome == "completed"
        with db_mgr.session_scope() as db:
            row = db.get(Job, j_short.job.id)
            assert row is not None and row.status == JobStatus.COMPLETED.value

        # Part B: Heartbeat thread crashes unexpectedly on a long job -> supervisor aborts before expiry!
        crash_started = threading.Event()
        crash_cancelled = threading.Event()

        class _LongHandler:
            job_type = "test_echo"
            input_model = EchoInput
            output_model = EchoOutput
            is_simulated = False

            def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
                crash_started.set()
                if context.cancel_event.wait(timeout=4.0):
                    crash_cancelled.set()
                return EchoOutput(echoed="never")

        reg.register(_LongHandler())
        with db_mgr.session_scope() as db:
            repo.enqueue_job(
                db, EnqueueJobCommand(actor, ch_id, "test_echo", "k-hb-crash", timeout_seconds=300)
            )
            db.commit()
        c_long = executor.claim_next_job(supported_job_types=("test_echo",))
        assert c_long is not None

        def _drive_crash() -> None:
            assert crash_started.wait(timeout=3.0)
            clock.advance(16.0)  # Triggers HB thread which crashes with unexpected ValueError!
            time.sleep(0.08)
            clock.advance(36.0)  # Remaining confirmed lease <= 10s -> abort!

        with patch.object(svc, "renew_job_lease", side_effect=ValueError("unexpected bug")):
            tc = threading.Thread(target=_drive_crash, daemon=True)
            tc.start()
            r_crash = executor.execute_claimed_job(c_long)
            tc.join(timeout=5.0)

        assert crash_cancelled.is_set()
        assert r_crash.outcome == "lease_lost"
    finally:
        db_mgr.close()


# ---------------------------------------------------------------------------
# Phase 3 — Initial Deadline Accuracy (Pre-Claim Monotonic Anchor)
# ---------------------------------------------------------------------------


def test_initial_deadline_accounts_for_claim_validation_and_workspace_delays(
    tmp_path: Path,
) -> None:
    """Delays during claim/validation/workspace consume lease budget; handler never starts if already unsafe."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, ch_id = _setup_hardening_env(
        tmp_path, clock=clock, lease_seconds=30, heartbeat_interval=10, safety_margin=8
    )
    handler_invoked = threading.Event()

    class _ShouldNotRunHandler:
        job_type = "test_custom"
        input_model = EchoInput
        output_model = EchoOutput
        is_simulated = False

        def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
            handler_invoked.set()
            return EchoOutput(echoed="should-not-run")

    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(_ShouldNotRunHandler())

    try:
        with db_mgr.session_scope() as db:
            repo.enqueue_job(
                db, EnqueueJobCommand(actor, ch_id, "test_custom", "k-delay-claim", timeout_seconds=300)
            )
            db.commit()

        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-anchor-test",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="in_process",
            lease_safety_margin_seconds=8.0,
        )

        # Simulate 25s delay between claim start and workspace completion (30s lease -> only 5s left <= 8s margin!).
        claimed = executor.claim_next_job(supported_job_types=("test_custom",))
        assert claimed is not None

        orig_acquire = ws_mgr.acquire_attempt_workspace

        def _slow_workspace(job_id: Any, attempt_number: int) -> tuple[Path, Path]:
            clock.advance(25.0)
            return orig_acquire(job_id, attempt_number)

        with patch.object(ws_mgr, "acquire_attempt_workspace", side_effect=_slow_workspace):
            res = executor.execute_claimed_job(claimed)

        assert not handler_invoked.is_set(), "Handler started even though lease window was already unsafe!"
        assert res.outcome == "lease_lost"
    finally:
        db_mgr.close()


# ---------------------------------------------------------------------------
# Phase 4 — Subprocess Environment Credential Isolation
# ---------------------------------------------------------------------------


def test_subprocess_does_not_inherit_parent_credentials_or_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parent retains synthetic secrets; isolated child sees NONE of them and executes in attempt_dir."""
    synthetic_db = "postgresql+psycopg://admin:SyntheticParentSecret999@127.0.0.1:5432/viralflow"
    monkeypatch.setenv("DATABASE_URL", synthetic_db)
    monkeypatch.setenv("VF_TEST_SYNTHETIC_SECRET", "SuperSecretSyntheticMarker_ABC123")
    monkeypatch.setenv("AUTH_CSRF_SECRET", "SyntheticCsrfSecret_XYZ789")
    monkeypatch.setenv("YOUTUBE_OAUTH_CLIENT_SECRET", "SyntheticOAuthSecret_456")

    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, ch_id = _setup_hardening_env(tmp_path, clock=clock)
    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(PicklableEnvProbeHandler())

    try:
        with db_mgr.session_scope() as db:
            enq = repo.enqueue_job(
                db, EnqueueJobCommand(actor, ch_id, "test_env_probe", "k-env-iso")
            )
            db.commit()

        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-env-iso",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="subprocess",
        )
        claimed = executor.claim_next_job(supported_job_types=("test_env_probe",))
        assert claimed is not None
        res = executor.execute_claimed_job(claimed)
        assert res.outcome == "completed"

        # Parent os.environ untouched!
        assert os.environ["DATABASE_URL"] == synthetic_db
        assert os.environ["VF_TEST_SYNTHETIC_SECRET"] == "SuperSecretSyntheticMarker_ABC123"

        with db_mgr.session_scope() as db:
            row = db.get(Job, enq.job.id)
            assert row is not None and row.result_payload == {
                "saw_database_url": False,
                "saw_synthetic_secret": False,
                "saw_auth_secret": False,
                "saw_oauth_secret": False,
                "cwd_matches_temp_dir": True,
            }
    finally:
        db_mgr.close()


# ---------------------------------------------------------------------------
# Phase 5 — Deadlock-Free Bounded IPC (Large Output, 1 MiB Oversized, Flood, Crash)
# ---------------------------------------------------------------------------


def test_subprocess_ipc_large_output_oversized_1mib_progress_flood_and_crash(
    tmp_path: Path,
) -> None:
    """Verifies deadlock-free 24 KiB output, 1 MiB rejection, progress flood, near-deadline, and crash."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, ch_id = _setup_hardening_env(tmp_path, clock=clock)
    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(PicklableLargeOutputHandler())
    reg.register(PicklableCrashHandler())
    reg.register(PicklableDelayThenFinishHandler())

    try:
        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-ipc-test",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="subprocess",
        )

        # 1. Valid 24 KiB output (> Windows 4 KiB OS pipe buffer) + 300 progress floods -> completes cleanly!
        with db_mgr.session_scope() as db:
            j_big = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor,
                    ch_id,
                    "test_large_output",
                    "k-ipc-24k-flood",
                    input_payload={"value": "24000", "steps": 300},
                ),
            )
            db.commit()
        c_big = executor.claim_next_job(supported_job_types=("test_large_output",))
        assert c_big is not None
        r_big = executor.execute_claimed_job(c_big)
        assert r_big.outcome == "completed"
        with db_mgr.session_scope() as db:
            row_big = db.get(Job, j_big.job.id)
            assert row_big is not None and row_big.result_payload is not None
            assert len(row_big.result_payload["blob"]) == 24_000
            assert row_big.result_payload["progress_count"] == 300

        # 2. Oversized 1 MiB output -> rejected with bounded permanent invalid_job_output (no hang!).
        with db_mgr.session_scope() as db:
            repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor,
                    ch_id,
                    "test_large_output",
                    "k-ipc-1mib",
                    input_payload={"value": str(1024 * 1024), "steps": 5},
                ),
            )
            db.commit()
        c_over = executor.claim_next_job(supported_job_types=("test_large_output",))
        assert c_over is not None
        r_over = executor.execute_claimed_job(c_over)
        assert r_over.outcome == "failed" and r_over.error_code == "invalid_job_output"

        # 3. Child abrupt crash before sending result -> controlled transient failure (no hang!).
        with db_mgr.session_scope() as db:
            repo.enqueue_job(
                db, EnqueueJobCommand(actor, ch_id, "test_crash", "k-ipc-crash", max_attempts=2)
            )
            db.commit()
        c_crash = executor.claim_next_job(supported_job_types=("test_crash",))
        assert c_crash is not None
        r_crash = executor.execute_claimed_job(c_crash)
        assert r_crash.outcome == "retry_scheduled"
        assert r_crash.error_code == "worker_subprocess_crashed"

        # 4. Near-deadline valid completion succeeds cleanly without hang.
        with db_mgr.session_scope() as db:
            repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor,
                    ch_id,
                    "test_near_deadline",
                    "k-ipc-near-dl",
                    input_payload={"value": "120"},
                    timeout_seconds=15,
                ),
            )
            db.commit()
        c_near = executor.claim_next_job(supported_job_types=("test_near_deadline",))
        assert c_near is not None
        r_near = executor.execute_claimed_job(c_near)
        assert r_near.outcome == "completed"
        assert not multiprocessing.active_children()
    finally:
        db_mgr.close()


# ---------------------------------------------------------------------------
# Phase 6 — Heartbeat Thread Finalization Race Protection
# ---------------------------------------------------------------------------


def test_blocked_heartbeat_prevents_concurrent_finalization_and_triggers_containment_exit(
    tmp_path: Path,
) -> None:
    """If HB thread is still alive after bounded join, executor skips finalization & runner exits 4."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, ch_id = _setup_hardening_env(
        tmp_path, clock=clock, lease_seconds=60, heartbeat_interval=10, safety_margin=10
    )
    hb_blocked = threading.Event()
    unblock_hb = threading.Event()
    handler_go = threading.Event()

    class _FinishWhileHbBlockedHandler:
        job_type = "test_custom"
        input_model = EchoInput
        output_model = EchoOutput
        is_simulated = False

        def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
            # Advance clock so heartbeat renewal enters and blocks, then finish handler cleanly!
            clock.advance(11.0)
            assert hb_blocked.wait(timeout=3.0)
            handler_go.set()
            return EchoOutput(echoed="should-not-race-complete")

    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(_FinishWhileHbBlockedHandler())

    def _stuck_renew(_db: Any, _cmd: Any) -> Any:
        hb_blocked.set()
        unblock_hb.wait(timeout=10.0)
        raise RuntimeError("released after check")

    try:
        with db_mgr.session_scope() as db:
            enq = repo.enqueue_job(
                db, EnqueueJobCommand(actor, ch_id, "test_custom", "k-hb-race-complete")
            )
            db.commit()

        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-hb-race",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="in_process",
            heartbeat_interval_seconds=10.0,
            supervision_poll_seconds=0.01,
            hb_join_timeout_seconds=0.15,
        )
        runner = WorkerRunner(
            settings=cfg,
            registry=reg,
            db_manager=db_mgr,
            workspace_manager=ws_mgr,
            repository=repo,
            lifecycle_service=svc,
            executor=executor,
            worker_id="vf-hb-race",
            run_mode=WorkerRunMode.ONCE,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            install_signals=False,
        )

        with patch.object(svc, "renew_job_lease", side_effect=_stuck_renew):
            exit_code = runner.run()

        assert handler_go.is_set()
        assert exit_code == EXIT_HUNG_HANDLER
        assert runner.last_stats is not None
        assert runner.last_stats.last_job_result is not None
        assert runner.last_stats.last_job_result.outcome == "supervisor_stuck"
        assert runner.last_stats.last_job_result.requires_process_exit is True
        assert db_mgr.is_closed is True
        _ = (enq, ClaimJobCommand, PicklableEchoHandler, PicklableHangingHandler, WorkerHeartbeat, WorkerStatus)
    finally:
        unblock_hb.set()
        db_mgr.close()


def test_subprocess_mode_refuses_non_isolatable_handler_and_handles_popen_oserror(
    tmp_path: Path,
) -> None:
    """Default subprocess mode never silently falls back to in-process and handles Popen OSError safely."""
    clock = FakeClock()
    cfg, db_mgr, repo, svc, ws_mgr, actor, ch_id = _setup_hardening_env(tmp_path, clock=clock)

    class _LeakyUnpicklableHandler:
        job_type = "test_custom"
        input_model = EchoInput
        output_model = EchoOutput
        is_simulated = False

        def __init__(self, secret_cfg: WorkerSettings) -> None:
            self.secret_cfg = secret_cfg

        def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
            return EchoOutput(echoed="should-never-run")

    reg = JobHandlerRegistry(app_env=cfg.app_env)
    reg.register(_LeakyUnpicklableHandler(cfg))
    reg.register(PicklableEchoHandler())

    try:
        executor = JobExecutor(
            settings=cfg,
            db_manager=db_mgr,
            registry=reg,
            workspace_manager=ws_mgr,
            worker_id="vf-iso-guard",
            repository=repo,
            lifecycle_service=svc,
            monotonic_fn=clock.monotonic,
            utc_now_fn=clock.utc_now,
            execution_mode="subprocess",
        )

        # 1. Handler holding WorkerSettings fails closed permanently without falling back to in-process!
        with db_mgr.session_scope() as db:
            repo.enqueue_job(
                db, EnqueueJobCommand(actor, ch_id, "test_custom", "k-non-isolatable")
            )
            db.commit()
        c1 = executor.claim_next_job(supported_job_types=("test_custom",))
        assert c1 is not None
        r1 = executor.execute_claimed_job(c1)
        assert r1.outcome == "failed" and r1.error_code == "handler_not_isolatable"

        # 2. Unexpected subprocess.Popen OSError produces clean transient failure (no worker crash).
        with db_mgr.session_scope() as db:
            repo.enqueue_job(
                db, EnqueueJobCommand(actor, ch_id, "test_echo", "k-popen-fail", max_attempts=2)
            )
            db.commit()
        c2 = executor.claim_next_job(supported_job_types=("test_echo",))
        assert c2 is not None
        with patch("worker.executor.subprocess.Popen", side_effect=OSError("resource limit")):
            r2 = executor.execute_claimed_job(c2)
        assert r2.outcome == "retry_scheduled"
        assert r2.error_code == "worker_subprocess_start_failed"
    finally:
        db_mgr.close()
