"""Standalone AI Worker orchestration loop, adaptive polling, recovery & shutdown (VF-042).

Responsibilities:
- Initializes validated ``WorkerSettings``, unique ``worker_id``, lazy
  ``WorkerDatabaseManager``, and ``AttemptWorkspaceManager``.
- Cleans confirmed orphaned attempt workspaces on startup.
- Registers liveness in ``worker_heartbeats`` (``idle``) and marks ``offline``
  with ``current_job_id = None`` before permanent DB disposal on shutdown.
- Adaptive empty-queue polling backoff (default ``2s -> 5s -> 10s -> 30s``),
  resetting to minimum immediately after claiming work.
- Bounded transient database reconnect backoff without crashing daemon loops.
- Periodic bounded maintenance sweeps (``recover_stale_leases(limit=20)`` and
  ``expire_overdue_jobs(limit=50)`` every ~60s) with overlap prevention; NEVER
  runs automatic terminal-job retention or heartbeat deletion.
- Neon-safe development execution: defaults to bounded ``idle_exit`` (120s) or
  explicit ``--once``; internal heartbeats and recovery sweeps NEVER reset the
  idle-exit clock; on exit, disposes engine permanently so zero DB activity occurs.
- Graceful ``SIGINT`` (Windows + Linux) and ``SIGTERM`` (Linux) handling.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import logging
import platform
import signal
import sys
import threading
import time
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from app.jobs import (
    JobLifecycleService,
    JobQueueRepository,
    JobQueueStorageUnavailableError,
    UpsertWorkerHeartbeatCommand,
)
from app.models.worker_heartbeat import WorkerStatus
from worker import __version__
from worker.config import WorkerRunMode, WorkerSettings
from worker.database import WorkerDatabaseManager
from worker.exceptions import (
    WorkerDatabaseClosedError,
    WorkerDatabaseNotConfiguredError,
)
from worker.executor import ExecutionMode, JobExecutionResult, JobExecutor
from worker.logging import log_worker_event
from worker.registry import JobHandlerRegistry
from worker.workspace import AttemptWorkspaceManager

# Documented deterministic CLI / runner exit codes.
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIG_ERROR = 2
EXIT_HUNG_HANDLER = 4

_CANONICAL_BACKOFF_STEPS: tuple[int, ...] = (2, 5, 10, 30)


def build_adaptive_poll_schedule(min_seconds: int, max_seconds: int) -> tuple[int, ...]:
    """Construct bounded monotonic polling schedule starting at ``min`` and capping at ``max``."""
    low = max(1, min_seconds)
    high = max(low, max_seconds)
    if low == high:
        return (low,)
    steps: list[int] = [low]
    for candidate in _CANONICAL_BACKOFF_STEPS:
        if low < candidate < high:
            steps.append(candidate)
    if len(steps) == 1:
        # Custom range outside canonical steps: double smoothly up to max.
        cur = low * 2
        while cur < high:
            steps.append(cur)
            cur *= 2
    steps.append(high)
    return tuple(steps)


@dataclass(frozen=True, slots=True)
class RunnerStats:
    """Observable execution statistics for diagnostics and deterministic tests."""

    worker_id: str
    run_mode: WorkerRunMode
    exit_code: int
    jobs_claimed: int
    jobs_completed: int
    jobs_failed: int
    maintenance_sweeps: int
    orphans_cleaned: int
    db_errors_recovered: int
    shutdown_reason: str
    last_job_result: JobExecutionResult | None = None


class WorkerRunner:
    """Coordinates polling, liveness, bounded recovery sweeps, execution, and graceful shutdown."""

    def __init__(
        self,
        *,
        settings: WorkerSettings,
        registry: JobHandlerRegistry,
        db_manager: WorkerDatabaseManager | None = None,
        workspace_manager: AttemptWorkspaceManager | None = None,
        repository: JobQueueRepository | None = None,
        lifecycle_service: JobLifecycleService | None = None,
        executor: JobExecutor | None = None,
        worker_id: str | None = None,
        run_mode: WorkerRunMode | None = None,
        idle_exit_seconds: int | None = None,
        logger: logging.Logger | None = None,
        monotonic_fn: Callable[[], float] | None = None,
        utc_now_fn: Callable[[], datetime] | None = None,
        wait_fn: Callable[[float], bool] | None = None,
        stop_event: threading.Event | None = None,
        install_signals: bool = True,
        execution_mode: ExecutionMode = "subprocess",
        recovery_interval_seconds: float | None = None,
        idle_heartbeat_interval_seconds: float | None = None,
        recovery_stale_limit: int = 20,
        expiry_sweep_limit: int = 50,
    ) -> None:
        self._settings = settings
        self._registry = registry
        self._db_manager = db_manager or WorkerDatabaseManager(settings)
        self._workspace_manager = workspace_manager or AttemptWorkspaceManager(
            settings.worker_temp_dir,
            min_free_disk_mib=settings.worker_min_free_disk_mib,
        )
        self._worker_id = worker_id or settings.build_worker_id()
        self._policy = settings.to_queue_policy_config()
        self._repository = repository or JobQueueRepository(policy=self._policy)
        self._lifecycle = lifecycle_service or JobLifecycleService(policy=self._policy)
        self._logger = logger or logging.getLogger("worker")
        self._monotonic = monotonic_fn or time.monotonic
        self._utc_now = utc_now_fn or (lambda: datetime.now(UTC))
        self._stop_event = stop_event or threading.Event()
        self._wait_fn = wait_fn or self._default_wait
        self._install_signals = install_signals

        resolved_mode, resolved_idle = settings.resolve_run_mode(
            once=run_mode is WorkerRunMode.ONCE,
            idle_exit_seconds=(
                idle_exit_seconds
                if run_mode is WorkerRunMode.IDLE_EXIT
                else None
            ),
            daemon=run_mode is WorkerRunMode.DAEMON,
        )
        if run_mode is not None:
            resolved_mode = run_mode
            if run_mode is WorkerRunMode.IDLE_EXIT and idle_exit_seconds is not None:
                resolved_idle = idle_exit_seconds
            elif run_mode is not WorkerRunMode.IDLE_EXIT:
                resolved_idle = 0
        elif idle_exit_seconds is not None:
            resolved_mode = WorkerRunMode.IDLE_EXIT
            resolved_idle = idle_exit_seconds

        self._run_mode = resolved_mode
        self._idle_exit_seconds = max(0, resolved_idle)
        self._poll_schedule = build_adaptive_poll_schedule(
            settings.worker_poll_min_seconds,
            settings.worker_poll_max_seconds,
        )
        self._recovery_interval = (
            recovery_interval_seconds
            if recovery_interval_seconds is not None
            else float(settings.worker_recovery_interval_seconds)
        )
        self._idle_heartbeat_interval = (
            idle_heartbeat_interval_seconds
            if idle_heartbeat_interval_seconds is not None
            else float(settings.worker_heartbeat_interval_seconds)
        )
        self._recovery_stale_limit = max(1, recovery_stale_limit)
        self._expiry_sweep_limit = max(1, expiry_sweep_limit)

        self._executor = executor or JobExecutor(
            settings=settings,
            db_manager=self._db_manager,
            registry=registry,
            workspace_manager=self._workspace_manager,
            worker_id=self._worker_id,
            repository=self._repository,
            lifecycle_service=self._lifecycle,
            logger=self._logger,
            monotonic_fn=self._monotonic,
            utc_now_fn=self._utc_now,
            execution_mode=execution_mode,
        )

        self._shutdown_lock = threading.Lock()
        self._shutdown_requested = False
        self._shutdown_requested_mono: float | None = None
        self._shutdown_reason = "completed"
        self._maintenance_lock = threading.Lock()
        self._last_stats: RunnerStats | None = None

    @property
    def worker_id(self) -> str:
        return self._worker_id

    @property
    def run_mode(self) -> WorkerRunMode:
        return self._run_mode

    @property
    def idle_exit_seconds(self) -> int:
        return self._idle_exit_seconds

    @property
    def poll_schedule(self) -> tuple[int, ...]:
        return self._poll_schedule

    @property
    def last_stats(self) -> RunnerStats | None:
        return self._last_stats

    def _default_wait(self, seconds: float) -> bool:
        if seconds <= 0:
            return self._stop_event.is_set()
        return self._stop_event.wait(timeout=seconds)

    def _runtime_metadata(self) -> dict[str, Any]:
        """Return sanitized runtime metadata (never includes secrets, paths, or host IPs)."""
        return {
            "worker_version": __version__,
            "python_version": platform.python_version(),
            "platform": sys.platform,
            "architecture": platform.machine() or "unknown",
            "run_mode": self._run_mode.value,
            "app_env": self._settings.app_env.value,
        }

    def request_shutdown(self, reason: str = "requested") -> None:
        """Idempotently request graceful shutdown (safe to call from signal handlers)."""
        with self._shutdown_lock:
            if not self._shutdown_requested:
                self._shutdown_requested = True
                self._shutdown_requested_mono = self._monotonic()
                self._shutdown_reason = reason
            self._stop_event.set()

    def _install_signal_handlers(self) -> dict[int, Any]:
        if not self._install_signals:
            return {}
        if threading.current_thread() is not threading.main_thread():
            return {}

        previous: dict[int, Any] = {}
        handled_signals: list[int] = [signal.SIGINT]
        sigterm = getattr(signal, "SIGTERM", None)
        if isinstance(sigterm, int):
            handled_signals.append(sigterm)

        def _handle(signum: int, _frame: Any) -> None:
            sig_name = signal.Signals(signum).name if signum in signal.Signals._value2member_map_ else str(signum)
            self.request_shutdown(f"signal:{sig_name}")

        for sig in handled_signals:
            try:
                previous[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle)
            except (OSError, ValueError):
                pass
        return previous

    def _restore_signal_handlers(self, previous: dict[int, Any]) -> None:
        for sig, handler in previous.items():
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError):
                pass

    def _upsert_heartbeat(
        self,
        *,
        status: str,
        supported_job_types: tuple[str, ...],
        started_at: datetime,
        statement_timeout_seconds: int | None = None,
    ) -> None:
        with self._db_manager.session_scope(
            statement_timeout_seconds=statement_timeout_seconds
        ) as db:
            self._repository.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id=self._worker_id,
                    worker_name=self._settings.worker_name,
                    status=status,
                    current_job_id=None,
                    concurrency_limit=self._settings.worker_max_concurrency,
                    supported_job_types=supported_job_types,
                    runtime_metadata=self._runtime_metadata(),
                    started_at=started_at,
                ),
            )
            db.commit()

    def run_maintenance_sweep(self) -> tuple[int, int]:
        """Run one bounded non-overlapping recovery & expiry sweep (never runs retention)."""
        if not self._maintenance_lock.acquire(blocking=False):
            return 0, 0
        try:
            with self._db_manager.session_scope() as db:
                recovered = self._lifecycle.recover_stale_leases(
                    db, limit=self._recovery_stale_limit
                )
                expired = self._lifecycle.expire_overdue_jobs(
                    db, limit=self._expiry_sweep_limit
                )
                db.commit()
            if recovered.recovered_count > 0 or expired.expired_count > 0:
                log_worker_event(
                    self._logger,
                    logging.INFO,
                    "worker.maintenance_sweep_completed",
                    "Completed bounded stale-lease recovery and overdue job expiration sweep.",
                    worker_name=self._settings.worker_name,
                    extra={
                        "recovered_leases": recovered.recovered_count,
                        "expired_jobs": expired.expired_count,
                    },
                )
            return recovered.recovered_count, expired.expired_count
        finally:
            self._maintenance_lock.release()

    def _finalize_offline_and_close(
        self,
        *,
        supported_job_types: tuple[str, ...],
        started_at: datetime,
        reason: str,
    ) -> None:
        """Write one final offline heartbeat (bounded timeout) and permanently dispose DB."""
        if not self._db_manager.is_closed and self._db_manager.is_configured:
            try:
                self._upsert_heartbeat(
                    status=WorkerStatus.OFFLINE.value,
                    supported_job_types=supported_job_types,
                    started_at=started_at,
                    statement_timeout_seconds=min(5, self._settings.worker_db_statement_timeout),
                )
            except (
                SQLAlchemyError,
                JobQueueStorageUnavailableError,
                WorkerDatabaseClosedError,
                WorkerDatabaseNotConfiguredError,
                OSError,
            ) as exc:
                log_worker_event(
                    self._logger,
                    logging.WARNING,
                    "worker.offline_heartbeat_failed",
                    f"Final offline heartbeat skipped due to DB error ({type(exc).__name__}).",
                    worker_name=self._settings.worker_name,
                )
        self._db_manager.close()
        log_worker_event(
            self._logger,
            logging.INFO,
            "worker.shutdown_complete",
            "Worker marked offline and database engine permanently disposed.",
            worker_name=self._settings.worker_name,
            extra={"shutdown_reason": reason},
        )

    def run(self) -> int:
        """Run the worker lifecycle and return a deterministic exit code."""
        if not self._db_manager.is_configured:
            log_worker_event(
                self._logger,
                logging.ERROR,
                "worker.database_unconfigured",
                "Cannot start worker runtime without DATABASE_URL configured.",
                worker_name=self._settings.worker_name,
            )
            self._last_stats = RunnerStats(
                worker_id=self._worker_id,
                run_mode=self._run_mode,
                exit_code=EXIT_CONFIG_ERROR,
                jobs_claimed=0,
                jobs_completed=0,
                jobs_failed=0,
                maintenance_sweeps=0,
                orphans_cleaned=0,
                db_errors_recovered=0,
                shutdown_reason="database_unconfigured",
            )
            return EXIT_CONFIG_ERROR

        previous_signals = self._install_signal_handlers()
        started_at = self._utc_now()
        supported_types = self._registry.supported_job_types()
        metadata = self._runtime_metadata()

        jobs_claimed = 0
        jobs_completed = 0
        jobs_failed = 0
        maintenance_sweeps = 0
        db_errors_recovered = 0
        orphans_cleaned = 0
        exit_code = EXIT_OK
        last_job_result: JobExecutionResult | None = None

        try:
            # 1. Startup orphan temp cleanup.
            try:
                orphans_cleaned = self._workspace_manager.cleanup_orphaned_workspaces()
            except OSError as exc:
                log_worker_event(
                    self._logger,
                    logging.WARNING,
                    "worker.orphan_cleanup_failed",
                    f"Startup orphan cleanup encountered an OS error ({type(exc).__name__}).",
                    worker_name=self._settings.worker_name,
                )

            if not supported_types:
                log_worker_event(
                    self._logger,
                    logging.WARNING,
                    "worker.empty_registry",
                    (
                        "No job handlers are registered; worker will not claim jobs "
                        "(concrete handlers arrive in VF-045+)."
                    ),
                    worker_name=self._settings.worker_name,
                    extra={"run_mode": self._run_mode.value},
                )

            log_worker_event(
                self._logger,
                logging.INFO,
                "worker.starting",
                "Starting ViralFlow AI worker loop.",
                worker_name=self._settings.worker_name,
                extra={
                    "run_mode": self._run_mode.value,
                    "idle_exit_seconds": self._idle_exit_seconds,
                    "supported_job_types_count": len(supported_types),
                    "orphans_cleaned": orphans_cleaned,
                    "poll_schedule": list(self._poll_schedule),
                },
            )

            # 2. Initial liveness registration (best-effort with reconnect backoff if DB briefly down).
            now_mono = self._monotonic()
            idle_since_mono = now_mono
            last_idle_hb_mono = now_mono
            last_maintenance_mono = now_mono - self._recovery_interval
            poll_backoff_idx = 0
            db_error_backoff_idx = 0
            registered_once = False

            while not self._stop_event.is_set():
                loop_mono = self._monotonic()

                # Attempt initial registration or periodic idle heartbeat.
                try:
                    if not registered_once:
                        self._upsert_heartbeat(
                            status=WorkerStatus.IDLE.value,
                            supported_job_types=supported_types,
                            started_at=started_at,
                        )
                        registered_once = True
                        last_idle_hb_mono = self._monotonic()
                        db_error_backoff_idx = 0
                    elif (loop_mono - last_idle_hb_mono) >= self._idle_heartbeat_interval:
                        self._upsert_heartbeat(
                            status=WorkerStatus.IDLE.value,
                            supported_job_types=supported_types,
                            started_at=started_at,
                        )
                        last_idle_hb_mono = self._monotonic()
                        db_error_backoff_idx = 0

                    # Periodic bounded maintenance sweep (NEVER resets idle_since_mono!).
                    if (self._monotonic() - last_maintenance_mono) >= self._recovery_interval:
                        self.run_maintenance_sweep()
                        maintenance_sweeps += 1
                        last_maintenance_mono = self._monotonic()
                        db_error_backoff_idx = 0

                    if self._stop_event.is_set():
                        break

                    # Attempt atomic job claim ONLY when compatible handlers exist.
                    claimed = None
                    if supported_types:
                        claimed = self._executor.claim_next_job(
                            supported_job_types=supported_types,
                            runtime_metadata=metadata,
                            worker_started_at=started_at,
                        )
                        db_error_backoff_idx = 0

                    if claimed is not None:
                        jobs_claimed += 1
                        poll_backoff_idx = 0
                        job_result = self._executor.execute_claimed_job(
                            claimed,
                            shutdown_event=self._stop_event,
                            shutdown_requested_mono_fn=lambda: self._shutdown_requested_mono,
                            supported_job_types=supported_types,
                            runtime_metadata=metadata,
                            worker_started_at=started_at,
                        )
                        last_job_result = job_result
                        if job_result.outcome == "completed":
                            jobs_completed += 1
                        elif job_result.outcome in ("failed", "retry_scheduled", "timed_out"):
                            jobs_failed += 1

                        # Reset idle timer and heartbeat anchor ONLY after real work.
                        post_work_mono = self._monotonic()
                        idle_since_mono = post_work_mono
                        last_idle_hb_mono = post_work_mono

                        if job_result.requires_process_exit:
                            exit_code = EXIT_HUNG_HANDLER
                            containment_reason = (
                                "heartbeat_supervisor_unresponsive"
                                if job_result.outcome == "supervisor_stuck"
                                else "hung_handler_containment"
                            )
                            self.request_shutdown(containment_reason)
                            # If heartbeat supervisor is still stuck, immediately close DB
                            # manager so no late heartbeat update can corrupt offline state.
                            if job_result.outcome == "supervisor_stuck":
                                self._db_manager.close()
                            break

                        if self._run_mode is WorkerRunMode.ONCE:
                            self._shutdown_reason = "once_completed"
                            break

                        continue

                    # No eligible work available.
                    if self._run_mode is WorkerRunMode.ONCE:
                        self._shutdown_reason = "once_empty"
                        break

                    if self._run_mode is WorkerRunMode.IDLE_EXIT:
                        idle_elapsed = self._monotonic() - idle_since_mono
                        if idle_elapsed >= self._idle_exit_seconds:
                            self._shutdown_reason = "idle_exit"
                            break

                    # Adaptive empty-queue backoff wait (clamped to idle-exit / maintenance / HB).
                    poll_delay = float(self._poll_schedule[poll_backoff_idx])
                    if poll_backoff_idx < len(self._poll_schedule) - 1:
                        poll_backoff_idx += 1

                    sleep_seconds = poll_delay
                    cur_mono = self._monotonic()
                    if self._run_mode is WorkerRunMode.IDLE_EXIT:
                        rem_idle = max(0.0, self._idle_exit_seconds - (cur_mono - idle_since_mono))
                        sleep_seconds = min(sleep_seconds, rem_idle)
                    rem_maint = max(
                        0.0, self._recovery_interval - (cur_mono - last_maintenance_mono)
                    )
                    rem_hb = max(
                        0.0, self._idle_heartbeat_interval - (cur_mono - last_idle_hb_mono)
                    )
                    sleep_seconds = min(sleep_seconds, max(0.01, rem_maint), max(0.01, rem_hb))

                    if self._wait_fn(sleep_seconds):
                        break

                except (
                    SQLAlchemyError,
                    JobQueueStorageUnavailableError,
                    OSError,
                ) as exc:
                    db_errors_recovered += 1
                    reconnect_delay = float(self._poll_schedule[db_error_backoff_idx])
                    if db_error_backoff_idx < len(self._poll_schedule) - 1:
                        db_error_backoff_idx += 1
                    log_worker_event(
                        self._logger,
                        logging.WARNING,
                        "worker.database_transient_error",
                        f"Transient database error ({type(exc).__name__}); backing off before retry.",
                        worker_name=self._settings.worker_name,
                        extra={"reconnect_backoff_seconds": reconnect_delay},
                    )
                    if self._run_mode is WorkerRunMode.ONCE:
                        exit_code = EXIT_ERROR
                        self._shutdown_reason = "database_error_once"
                        break
                    if self._run_mode is WorkerRunMode.IDLE_EXIT:
                        rem_idle = max(
                            0.0,
                            self._idle_exit_seconds - (self._monotonic() - idle_since_mono),
                        )
                        if rem_idle <= 0.0:
                            self._shutdown_reason = "idle_exit"
                            break
                        reconnect_delay = min(reconnect_delay, rem_idle)
                    if self._wait_fn(reconnect_delay):
                        break
                except WorkerDatabaseClosedError:
                    self._shutdown_reason = "database_closed"
                    break

            # Transition to draining briefly if interrupted externally while still open.
            if self._stop_event.is_set() and not self._db_manager.is_closed:
                try:
                    self._upsert_heartbeat(
                        status=WorkerStatus.DRAINING.value,
                        supported_job_types=supported_types,
                        started_at=started_at,
                        statement_timeout_seconds=min(
                            5, self._settings.worker_db_statement_timeout
                        ),
                    )
                except (
                    SQLAlchemyError,
                    JobQueueStorageUnavailableError,
                    WorkerDatabaseClosedError,
                    OSError,
                ):
                    pass

            return exit_code
        finally:
            self._finalize_offline_and_close(
                supported_job_types=supported_types,
                started_at=started_at,
                reason=self._shutdown_reason,
            )
            self._restore_signal_handlers(previous_signals)
            self._last_stats = RunnerStats(
                worker_id=self._worker_id,
                run_mode=self._run_mode,
                exit_code=exit_code,
                jobs_claimed=jobs_claimed,
                jobs_completed=jobs_completed,
                jobs_failed=jobs_failed,
                maintenance_sweeps=maintenance_sweeps,
                orphans_cleaned=orphans_cleaned,
                db_errors_recovered=db_errors_recovered,
                shutdown_reason=self._shutdown_reason,
                last_job_result=last_job_result,
            )
