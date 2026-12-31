"""Single-job execution engine with lease fencing, heartbeats, cancellation & hard deadlines (VF-042).

Concurrency, transaction, and security invariants:
- Claims jobs in a short committed transaction and releases the SQLAlchemy Session
  and database connection BEFORE handler validation, workspace setup, or execution.
- Never shares a SQLAlchemy ``Session`` between threads or passes DB engines,
  credentials, or ``lease_token`` values into handlers or handler subprocesses.
- Supervises leases with a dedicated background heartbeat thread using independent
  short-lived sessions, progress coalescing, and conservative monotonic lease-margin
  tracking immune to host wall-clock skew.
- Enforces an independent hard execution deadline matching ``execution_deadline_at``
  so a healthy heartbeat thread can never allow a hanging handler to run indefinitely.
- Uses ``multiprocessing.get_context("spawn")`` process isolation for picklable
  handlers (compatible with Windows and Linux ARM64) so hanging handlers are
  genuinely terminated (``terminate()`` -> ``kill()`` -> ``join()``) before
  cleaning up the attempt workspace.
- For unpicklable in-process test handlers that refuse to exit after timeout,
  never falsely claims termination and never deletes an active workspace while
  the handler thread is still alive; instead flags ``requires_process_exit=True``
  so ``WorkerRunner`` drains and exits non-zero for clean process-supervisor restart.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import logging
import multiprocessing
from pathlib import Path
import pickle
import queue
import threading
import time
from typing import Any, Literal
import uuid

from sqlalchemy.exc import SQLAlchemyError

from app.jobs import (
    ClaimJobCommand,
    ClaimedJob,
    CompleteJobCommand,
    FailJobCommand,
    FailureKind,
    FinalizeCancelledJobCommand,
    JobLeaseLostError,
    JobLifecycleService,
    JobQueueRepository,
    JobQueueStorageUnavailableError,
    RenewJobLeaseCommand,
    UpsertWorkerHeartbeatCommand,
    WorkerLeaseProof,
    is_mock_job_type,
    sanitize_error_code,
    sanitize_error_message,
)
from app.models.worker_heartbeat import WorkerStatus
from worker.config import WorkerSettings
from worker.context import ExecutionContext
from worker.database import WorkerDatabaseManager
from worker.exceptions import (
    HandlerCancelledError,
    HandlerInputValidationError,
    HandlerOutputValidationError,
    HandlerTimeoutError,
    InsufficientDiskSpaceError,
    MockHandlersDisabledError,
    PermanentHandlerError,
    RetryableHandlerError,
    UnsupportedJobTypeError,
    WorkerDatabaseClosedError,
    WorkerError,
    WorkerWorkspaceError,
)
from worker.logging import log_worker_event
from worker.registry import JobHandler, JobHandlerRegistry
from worker.subprocess_entry import run_handler_in_subprocess
from worker.workspace import AttemptWorkspaceManager

ExecutionMode = Literal["auto", "subprocess", "in_process"]


@dataclass(frozen=True, slots=True)
class JobExecutionResult:
    """Deterministic outcome returned by ``JobExecutor.execute_claimed_job``."""

    job_id: uuid.UUID
    attempt_id: uuid.UUID
    job_type: str
    outcome: Literal[
        "completed",
        "failed",
        "retry_scheduled",
        "cancelled",
        "timed_out",
        "lease_lost",
        "shutdown_interrupted",
        "hung_handler",
    ]
    final_job_status: str | None = None
    error_code: str | None = None
    process_terminated: bool = False
    requires_process_exit: bool = False


class _ProgressBuffer:
    """Thread-safe coalescing buffer for bounded progress updates."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._percent: int | None = None
        self._message: str | None = None
        self._dirty: bool = False

    def record(self, percent: int, message: str | None) -> None:
        with self._lock:
            self._percent = percent
            self._message = message
            self._dirty = True

    def peek(self) -> tuple[int | None, str | None, bool]:
        with self._lock:
            return self._percent, self._message, self._dirty

    def mark_flushed(self, percent: int | None, message: str | None) -> None:
        with self._lock:
            if self._percent == percent and self._message == message:
                self._dirty = False


@dataclass(slots=True)
class _SupervisionState:
    """Shared lock-protected supervision state between heartbeat thread and executor."""

    lock: threading.Lock
    confirmed_lease_deadline_mono: float
    hard_execution_deadline_mono: float
    cancel_requested_observed: bool = False
    lease_lost: bool = False
    self_aborted_lease_margin: bool = False
    consecutive_hb_failures: int = 0
    heartbeat_renewals: int = 0
    draining_notified: bool = False


@dataclass(slots=True)
class _HandlerOutcome:
    kind: Literal["ok", "cancelled", "error"]
    output: Any = None
    error_code: str | None = None
    error_message: str | None = None
    failure_kind: str = FailureKind.TRANSIENT.value


def _can_pickle_handler(handler: JobHandler) -> bool:
    try:
        pickle.dumps(handler)
        return True
    except Exception:
        return False


def _classify_exception(exc: Exception) -> _HandlerOutcome:
    if isinstance(exc, HandlerCancelledError):
        return _HandlerOutcome(
            kind="cancelled",
            error_code="handler_cancelled",
            error_message=sanitize_error_message(exc.message)
            or "Job execution was cancelled cooperatively.",
            failure_kind="cancelled",
        )
    if isinstance(exc, HandlerTimeoutError):
        return _HandlerOutcome(
            kind="error",
            error_code=sanitize_error_code(exc.error_code),
            error_message=sanitize_error_message(exc.message)
            or "Job execution exceeded its timeout.",
            failure_kind=FailureKind.TIMEOUT.value,
        )
    if isinstance(
        exc,
        (
            UnsupportedJobTypeError,
            MockHandlersDisabledError,
            HandlerInputValidationError,
            HandlerOutputValidationError,
            PermanentHandlerError,
        ),
    ):
        return _HandlerOutcome(
            kind="error",
            error_code=sanitize_error_code(exc.error_code),
            error_message=sanitize_error_message(exc.message)
            or "Job failed permanently.",
            failure_kind=FailureKind.PERMANENT.value,
        )
    if isinstance(exc, (RetryableHandlerError, InsufficientDiskSpaceError)):
        return _HandlerOutcome(
            kind="error",
            error_code=sanitize_error_code(exc.error_code),
            error_message=sanitize_error_message(exc.message)
            or "Transient execution failure.",
            failure_kind=FailureKind.TRANSIENT.value,
        )
    if isinstance(exc, WorkerWorkspaceError):
        return _HandlerOutcome(
            kind="error",
            error_code=sanitize_error_code(exc.error_code),
            error_message=sanitize_error_message(exc.message)
            or "Attempt workspace error.",
            failure_kind=FailureKind.TRANSIENT.value
            if exc.retryable
            else FailureKind.PERMANENT.value,
        )
    if isinstance(exc, WorkerError):
        return _HandlerOutcome(
            kind="error",
            error_code=sanitize_error_code(exc.error_code),
            error_message=sanitize_error_message(exc.message)
            or "Worker execution error.",
            failure_kind=FailureKind.TRANSIENT.value
            if exc.retryable
            else FailureKind.PERMANENT.value,
        )
    return _HandlerOutcome(
        kind="error",
        error_code="unhandled_handler_exception",
        error_message=sanitize_error_message(
            f"Unexpected handler exception ({type(exc).__name__}): {exc}"
        )
        or f"Unexpected handler exception ({type(exc).__name__}).",
        failure_kind=FailureKind.TRANSIENT.value,
    )


class JobExecutor:
    """Claims and executes one job at a time with strict lease fencing and isolation."""

    def __init__(
        self,
        *,
        settings: WorkerSettings,
        db_manager: WorkerDatabaseManager,
        registry: JobHandlerRegistry,
        workspace_manager: AttemptWorkspaceManager,
        worker_id: str,
        repository: JobQueueRepository | None = None,
        lifecycle_service: JobLifecycleService | None = None,
        logger: logging.Logger | None = None,
        monotonic_fn: Callable[[], float] | None = None,
        utc_now_fn: Callable[[], datetime] | None = None,
        execution_mode: ExecutionMode = "auto",
        heartbeat_interval_seconds: float | None = None,
        progress_coalesce_seconds: float = 2.0,
        supervision_poll_seconds: float = 0.05,
        terminate_grace_seconds: float = 2.0,
        lease_safety_margin_seconds: float | None = None,
        shutdown_grace_seconds: float | None = None,
    ) -> None:
        self._settings = settings
        self._db_manager = db_manager
        self._registry = registry
        self._workspace_manager = workspace_manager
        self._worker_id = worker_id
        self._policy = settings.to_queue_policy_config()
        self._repository = repository or JobQueueRepository(policy=self._policy)
        self._lifecycle = lifecycle_service or JobLifecycleService(policy=self._policy)
        self._logger = logger or logging.getLogger("worker")
        self._monotonic = monotonic_fn or time.monotonic
        self._utc_now = utc_now_fn or (lambda: datetime.now(UTC))
        self._execution_mode: ExecutionMode = execution_mode
        self._heartbeat_interval = (
            heartbeat_interval_seconds
            if heartbeat_interval_seconds is not None
            else float(settings.worker_heartbeat_interval_seconds)
        )
        self._progress_coalesce = max(0.01, progress_coalesce_seconds)
        self._supervision_poll = max(0.005, supervision_poll_seconds)
        self._terminate_grace = max(0.05, terminate_grace_seconds)
        self._lease_safety_margin = (
            lease_safety_margin_seconds
            if lease_safety_margin_seconds is not None
            else float(settings.worker_lease_safety_margin_seconds)
        )
        self._shutdown_grace = (
            shutdown_grace_seconds
            if shutdown_grace_seconds is not None
            else float(settings.worker_shutdown_grace_seconds)
        )

    @property
    def worker_id(self) -> str:
        return self._worker_id

    def claim_next_job(
        self,
        *,
        supported_job_types: tuple[str, ...],
        runtime_metadata: dict[str, Any] | None = None,
        worker_started_at: datetime | None = None,
    ) -> ClaimedJob | None:
        """Atomically claim one eligible job, mark worker busy, commit, and release DB session.

        If ``db.commit()`` fails or raises an ambiguous transport error, rolls back
        and re-raises so callers NEVER execute a handler for an uncommitted claim.
        """
        if not supported_job_types:
            return None

        with self._db_manager.session_scope() as db:
            claimed = self._repository.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id=self._worker_id,
                    worker_name=self._settings.worker_name,
                    supported_job_types=supported_job_types,
                    lease_seconds=self._settings.worker_lease_seconds,
                ),
            )
            if claimed is None:
                db.rollback()
                return None

            self._repository.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id=self._worker_id,
                    worker_name=self._settings.worker_name,
                    status=WorkerStatus.BUSY.value,
                    current_job_id=claimed.job_id,
                    concurrency_limit=self._settings.worker_max_concurrency,
                    supported_job_types=supported_job_types,
                    runtime_metadata=runtime_metadata or {},
                    started_at=worker_started_at,
                ),
            )
            db.commit()
            return claimed

    def _upsert_worker_status_best_effort(
        self,
        *,
        status: str,
        current_job_id: uuid.UUID | None,
        supported_job_types: tuple[str, ...],
        runtime_metadata: dict[str, Any] | None = None,
        worker_started_at: datetime | None = None,
        statement_timeout_seconds: int = 5,
    ) -> bool:
        if self._db_manager.is_closed:
            return False
        try:
            with self._db_manager.session_scope(
                statement_timeout_seconds=statement_timeout_seconds
            ) as db:
                self._repository.upsert_worker_heartbeat(
                    db,
                    UpsertWorkerHeartbeatCommand(
                        worker_id=self._worker_id,
                        worker_name=self._settings.worker_name,
                        status=status,
                        current_job_id=current_job_id,
                        concurrency_limit=self._settings.worker_max_concurrency,
                        supported_job_types=supported_job_types,
                        runtime_metadata=runtime_metadata or {},
                        started_at=worker_started_at,
                    ),
                )
                db.commit()
            return True
        except (
            SQLAlchemyError,
            JobQueueStorageUnavailableError,
            WorkerDatabaseClosedError,
            OSError,
        ) as exc:
            log_worker_event(
                self._logger,
                logging.WARNING,
                "worker.heartbeat_update_failed",
                f"Best-effort worker heartbeat update to '{status}' failed ({type(exc).__name__}).",
                worker_name=self._settings.worker_name,
                job_id=str(current_job_id) if current_job_id is not None else None,
            )
            return False

    def _finalize_failure(
        self,
        *,
        claimed: ClaimedJob,
        proof: WorkerLeaseProof,
        error_code: str,
        error_message: str,
        failure_kind: str,
    ) -> JobExecutionResult:
        try:
            with self._db_manager.session_scope() as db:
                res = self._lifecycle.fail_job(
                    db,
                    FailJobCommand(
                        lease=proof,
                        error_code=sanitize_error_code(error_code),
                        error_message=sanitize_error_message(error_message)
                        or "Job execution failed.",
                        failure_kind=failure_kind,
                    ),
                )
                db.commit()
            outcome_label: Literal["timed_out", "retry_scheduled", "failed", "cancelled"]
            if res.status == "cancelled":
                outcome_label = "cancelled"
            elif failure_kind == FailureKind.TIMEOUT.value:
                outcome_label = "timed_out"
            elif res.status == "retry_scheduled":
                outcome_label = "retry_scheduled"
            else:
                outcome_label = "failed"
            return JobExecutionResult(
                job_id=claimed.job_id,
                attempt_id=claimed.attempt_id,
                job_type=claimed.job_type,
                outcome=outcome_label,
                final_job_status=res.status,
                error_code=res.last_error_code or error_code,
            )
        except JobLeaseLostError:
            log_worker_event(
                self._logger,
                logging.WARNING,
                "worker.finalize_skipped_lease_lost",
                "Skipped failure finalization because job lease ownership was already lost.",
                worker_name=self._settings.worker_name,
                job_id=str(claimed.job_id),
                attempt_id=str(claimed.attempt_id),
                channel_id=str(claimed.channel_id),
                job_type=claimed.job_type,
            )
            return JobExecutionResult(
                job_id=claimed.job_id,
                attempt_id=claimed.attempt_id,
                job_type=claimed.job_type,
                outcome="lease_lost",
                error_code="lease_lost",
            )

    def _finalize_completion(
        self,
        *,
        claimed: ClaimedJob,
        proof: WorkerLeaseProof,
        validated_output: dict[str, Any],
    ) -> JobExecutionResult:
        try:
            with self._db_manager.session_scope() as db:
                res = self._lifecycle.complete_job(
                    db,
                    CompleteJobCommand(
                        lease=proof,
                        result_payload=validated_output,
                    ),
                )
                db.commit()
            return JobExecutionResult(
                job_id=claimed.job_id,
                attempt_id=claimed.attempt_id,
                job_type=claimed.job_type,
                outcome="completed",
                final_job_status=res.status,
            )
        except JobLeaseLostError:
            log_worker_event(
                self._logger,
                logging.WARNING,
                "worker.complete_skipped_lease_lost",
                "Skipped completion write because job lease ownership was lost.",
                worker_name=self._settings.worker_name,
                job_id=str(claimed.job_id),
                attempt_id=str(claimed.attempt_id),
                channel_id=str(claimed.channel_id),
                job_type=claimed.job_type,
            )
            return JobExecutionResult(
                job_id=claimed.job_id,
                attempt_id=claimed.attempt_id,
                job_type=claimed.job_type,
                outcome="lease_lost",
                error_code="lease_lost",
            )

    def _finalize_cancelled(
        self,
        *,
        claimed: ClaimedJob,
        proof: WorkerLeaseProof,
        reason: str | None = None,
    ) -> JobExecutionResult:
        try:
            with self._db_manager.session_scope() as db:
                res = self._lifecycle.finalize_cancelled_job(
                    db,
                    FinalizeCancelledJobCommand(lease=proof, reason=reason),
                )
                db.commit()
            return JobExecutionResult(
                job_id=claimed.job_id,
                attempt_id=claimed.attempt_id,
                job_type=claimed.job_type,
                outcome="cancelled",
                final_job_status=res.status,
            )
        except JobLeaseLostError:
            log_worker_event(
                self._logger,
                logging.WARNING,
                "worker.cancel_finalize_skipped_lease_lost",
                "Skipped cancellation finalization because job lease ownership was lost.",
                worker_name=self._settings.worker_name,
                job_id=str(claimed.job_id),
                attempt_id=str(claimed.attempt_id),
                channel_id=str(claimed.channel_id),
                job_type=claimed.job_type,
            )
            return JobExecutionResult(
                job_id=claimed.job_id,
                attempt_id=claimed.attempt_id,
                job_type=claimed.job_type,
                outcome="lease_lost",
                error_code="lease_lost",
            )

    def execute_claimed_job(
        self,
        claimed: ClaimedJob,
        *,
        shutdown_event: threading.Event | None = None,
        shutdown_requested_mono_fn: Callable[[], float | None] | None = None,
        supported_job_types: tuple[str, ...] = (),
        runtime_metadata: dict[str, Any] | None = None,
        worker_started_at: datetime | None = None,
    ) -> JobExecutionResult:
        """Execute one already-committed claimed job outside any open DB transaction."""
        proof = WorkerLeaseProof(
            job_id=claimed.job_id,
            attempt_id=claimed.attempt_id,
            lease_token=claimed.lease_token,
        )
        effective_shutdown = shutdown_event or threading.Event()
        effective_types = supported_job_types or self._registry.supported_job_types()

        log_worker_event(
            self._logger,
            logging.INFO,
            "worker.job_claimed_started",
            "Starting execution of committed claimed job outside DB transaction.",
            worker_name=self._settings.worker_name,
            job_id=str(claimed.job_id),
            attempt_id=str(claimed.attempt_id),
            channel_id=str(claimed.channel_id),
            job_type=claimed.job_type,
            extra={
                "attempt_number": claimed.attempt_number,
                "max_attempts": claimed.max_attempts,
                "timeout_seconds": claimed.timeout_seconds,
            },
        )

        # Defense-in-depth Layer 5: hard-reject mock_* jobs in production.
        if self._settings.is_production and is_mock_job_type(claimed.job_type):
            res = self._finalize_failure(
                claimed=claimed,
                proof=proof,
                error_code="mock_disabled_in_production",
                error_message="Mock job types are strictly forbidden in production.",
                failure_kind=FailureKind.PERMANENT.value,
            )
            self._return_worker_idle(
                effective_shutdown, effective_types, runtime_metadata, worker_started_at
            )
            return res

        # Step 5: Validate handler registration & strict input schema BEFORE allocating workspace.
        try:
            handler = self._registry.resolve(claimed.job_type)
            validated_input = self._registry.validate_input(
                claimed.job_type, claimed.input_payload
            )
        except WorkerError as exc:
            classified = _classify_exception(exc)
            res = self._finalize_failure(
                claimed=claimed,
                proof=proof,
                error_code=classified.error_code or exc.error_code,
                error_message=classified.error_message or exc.message,
                failure_kind=classified.failure_kind,
            )
            self._return_worker_idle(
                effective_shutdown, effective_types, runtime_metadata, worker_started_at
            )
            return res

        # Steps 6 & 7: Disk space guard & isolated attempt workspace creation.
        try:
            job_dir, attempt_dir = self._workspace_manager.acquire_attempt_workspace(
                claimed.job_id,
                claimed.attempt_number,
            )
        except WorkerError as exc:
            classified = _classify_exception(exc)
            res = self._finalize_failure(
                claimed=claimed,
                proof=proof,
                error_code=classified.error_code or exc.error_code,
                error_message=classified.error_message or exc.message,
                failure_kind=classified.failure_kind,
            )
            self._return_worker_idle(
                effective_shutdown, effective_types, runtime_metadata, worker_started_at
            )
            return res

        # Step 8: Initialize conservative monotonic lease & hard execution deadlines.
        anchor_mono = self._monotonic()
        initial_lease_ttl = max(
            0.0, (claimed.lease_expires_at - claimed.claimed_at).total_seconds()
        )
        initial_deadline_ttl = max(
            0.0, (claimed.execution_deadline_at - claimed.claimed_at).total_seconds()
        )
        state = _SupervisionState(
            lock=threading.Lock(),
            confirmed_lease_deadline_mono=anchor_mono + initial_lease_ttl,
            hard_execution_deadline_mono=anchor_mono + initial_deadline_ttl,
        )
        progress_buffer = _ProgressBuffer()
        stop_supervision = threading.Event()
        wake_heartbeat = threading.Event()
        wake_supervisor = threading.Event()

        use_subprocess = self._execution_mode == "subprocess" or (
            self._execution_mode == "auto" and _can_pickle_handler(handler)
        )

        mp_ctx = multiprocessing.get_context("spawn") if use_subprocess else None
        mp_cancel_event: Any = mp_ctx.Event() if mp_ctx is not None else None
        in_process_cancel = threading.Event()

        def _signal_cancel() -> None:
            in_process_cancel.set()
            if mp_cancel_event is not None:
                mp_cancel_event.set()
            wake_supervisor.set()

        # Step 9: Start lease renewal & worker heartbeat supervision thread.
        hb_thread = threading.Thread(
            target=self._heartbeat_supervision_loop,
            kwargs={
                "claimed": claimed,
                "proof": proof,
                "state": state,
                "progress_buffer": progress_buffer,
                "stop_supervision": stop_supervision,
                "wake_heartbeat": wake_heartbeat,
                "shutdown_event": effective_shutdown,
                "signal_cancel": _signal_cancel,
                "supported_job_types": effective_types,
                "runtime_metadata": runtime_metadata,
                "worker_started_at": worker_started_at,
            },
            name=f"vf-hb-{claimed.job_id.hex[:8]}",
            daemon=True,
        )
        hb_thread.start()

        execution_still_alive = False
        process_terminated = False
        timed_out = False
        shutdown_aborted = False
        handler_outcome: _HandlerOutcome | None = None

        try:
            # Step 10: Execute handler outside any DB transaction with independent supervision.
            if use_subprocess and mp_ctx is not None:
                (
                    handler_outcome,
                    timed_out,
                    shutdown_aborted,
                    process_terminated,
                    execution_still_alive,
                ) = self._run_supervised_subprocess(
                    mp_ctx=mp_ctx,
                    handler=handler,
                    validated_input_dict=validated_input.model_dump(mode="json"),
                    claimed=claimed,
                    attempt_dir=attempt_dir,
                    mp_cancel_event=mp_cancel_event,
                    state=state,
                    progress_buffer=progress_buffer,
                    wake_heartbeat=wake_heartbeat,
                    wake_supervisor=wake_supervisor,
                    shutdown_event=effective_shutdown,
                    shutdown_requested_mono_fn=shutdown_requested_mono_fn,
                    signal_cancel=_signal_cancel,
                    supported_job_types=effective_types,
                    runtime_metadata=runtime_metadata,
                    worker_started_at=worker_started_at,
                )
            else:
                (
                    handler_outcome,
                    timed_out,
                    shutdown_aborted,
                    execution_still_alive,
                ) = self._run_supervised_thread(
                    handler=handler,
                    validated_input=validated_input,
                    claimed=claimed,
                    attempt_dir=attempt_dir,
                    cancel_event=in_process_cancel,
                    state=state,
                    progress_buffer=progress_buffer,
                    wake_heartbeat=wake_heartbeat,
                    wake_supervisor=wake_supervisor,
                    shutdown_event=effective_shutdown,
                    shutdown_requested_mono_fn=shutdown_requested_mono_fn,
                    signal_cancel=_signal_cancel,
                    supported_job_types=effective_types,
                    runtime_metadata=runtime_metadata,
                    worker_started_at=worker_started_at,
                )

            # Step 13 (pre-finalization): Stop and join heartbeat thread completely
            # so heartbeat renewals can NEVER race against terminal job finalization.
            stop_supervision.set()
            wake_heartbeat.set()
            hb_thread.join(timeout=max(5.0, float(self._settings.worker_db_connect_timeout)))

            # Step 11 & 12: Strictly fenced, single-path finalization.
            with state.lock:
                lease_lost = state.lease_lost
                self_aborted = state.self_aborted_lease_margin
                cancel_observed = state.cancel_requested_observed

            if lease_lost or self_aborted:
                log_worker_event(
                    self._logger,
                    logging.WARNING,
                    "worker.job_aborted_lease_loss",
                    "Aborted job execution without DB write due to lease loss or unsafe lease margin.",
                    worker_name=self._settings.worker_name,
                    job_id=str(claimed.job_id),
                    attempt_id=str(claimed.attempt_id),
                    channel_id=str(claimed.channel_id),
                    job_type=claimed.job_type,
                    extra={
                        "lease_lost": lease_lost,
                        "self_aborted_lease_margin": self_aborted,
                        "process_terminated": process_terminated,
                    },
                )
                return JobExecutionResult(
                    job_id=claimed.job_id,
                    attempt_id=claimed.attempt_id,
                    job_type=claimed.job_type,
                    outcome="hung_handler" if execution_still_alive else "lease_lost",
                    error_code="lease_lost",
                    process_terminated=process_terminated,
                    requires_process_exit=execution_still_alive,
                )

            if shutdown_aborted and not cancel_observed:
                # Shutdown grace expired before completion: leave job recoverable
                # via stale-lease recovery without corrupting DB state or claiming success.
                log_worker_event(
                    self._logger,
                    logging.WARNING,
                    "worker.job_interrupted_by_shutdown_grace",
                    "Stopped active execution after shutdown grace expired; job remains recoverable.",
                    worker_name=self._settings.worker_name,
                    job_id=str(claimed.job_id),
                    attempt_id=str(claimed.attempt_id),
                    channel_id=str(claimed.channel_id),
                    job_type=claimed.job_type,
                    extra={"process_terminated": process_terminated},
                )
                return JobExecutionResult(
                    job_id=claimed.job_id,
                    attempt_id=claimed.attempt_id,
                    job_type=claimed.job_type,
                    outcome="hung_handler"
                    if execution_still_alive
                    else "shutdown_interrupted",
                    error_code="shutdown_grace_expired",
                    process_terminated=process_terminated,
                    requires_process_exit=execution_still_alive,
                )

            if timed_out:
                if execution_still_alive:
                    # Non-cooperative in-process thread refused to exit; attempt fenced
                    # timeout finalization (respecting lease fencing) AND signal caller
                    # to exit non-zero so process supervisor restarts a clean worker.
                    res = self._finalize_failure(
                        claimed=claimed,
                        proof=proof,
                        error_code="handler_timeout",
                        error_message=(
                            f"Job execution exceeded timeout of {claimed.timeout_seconds}s "
                            "and did not stop cooperatively."
                        ),
                        failure_kind=FailureKind.TIMEOUT.value,
                    )
                    return JobExecutionResult(
                        job_id=res.job_id,
                        attempt_id=res.attempt_id,
                        job_type=res.job_type,
                        outcome="hung_handler",
                        final_job_status=res.final_job_status,
                        error_code=res.error_code or "handler_timeout",
                        process_terminated=False,
                        requires_process_exit=True,
                    )

                res = self._finalize_failure(
                    claimed=claimed,
                    proof=proof,
                    error_code="handler_timeout",
                    error_message=f"Job execution exceeded timeout of {claimed.timeout_seconds}s.",
                    failure_kind=FailureKind.TIMEOUT.value,
                )
                return JobExecutionResult(
                    job_id=res.job_id,
                    attempt_id=res.attempt_id,
                    job_type=res.job_type,
                    outcome=res.outcome,
                    final_job_status=res.final_job_status,
                    error_code=res.error_code,
                    process_terminated=process_terminated,
                    requires_process_exit=False,
                )

            # Handler exited cleanly before deadline and lease loss.
            assert handler_outcome is not None
            if handler_outcome.kind == "ok":
                try:
                    validated_output = self._registry.validate_output(
                        claimed.job_type, handler_outcome.output
                    )
                except WorkerError as exc:
                    classified = _classify_exception(exc)
                    return self._finalize_failure(
                        claimed=claimed,
                        proof=proof,
                        error_code=classified.error_code or exc.error_code,
                        error_message=classified.error_message or exc.message,
                        failure_kind=classified.failure_kind,
                    )
                return self._finalize_completion(
                    claimed=claimed,
                    proof=proof,
                    validated_output=validated_output,
                )

            if handler_outcome.kind == "cancelled":
                if cancel_observed:
                    return self._finalize_cancelled(
                        claimed=claimed,
                        proof=proof,
                    )
                if effective_shutdown.is_set():
                    # Handler cooperatively aborted because worker shutdown requested drain.
                    return JobExecutionResult(
                        job_id=claimed.job_id,
                        attempt_id=claimed.attempt_id,
                        job_type=claimed.job_type,
                        outcome="shutdown_interrupted",
                        error_code="worker_shutdown",
                    )
                # Handler raised HandlerCancelledError spontaneously without cancel_requested.
                return self._finalize_failure(
                    claimed=claimed,
                    proof=proof,
                    error_code="handler_cancelled",
                    error_message=handler_outcome.error_message
                    or "Handler aborted with cancellation error.",
                    failure_kind=FailureKind.TRANSIENT.value,
                )

            # Error outcome (transient, permanent, or timeout raised directly by handler).
            return self._finalize_failure(
                claimed=claimed,
                proof=proof,
                error_code=handler_outcome.error_code or "handler_error",
                error_message=handler_outcome.error_message or "Job execution failed.",
                failure_kind=handler_outcome.failure_kind,
            )
        finally:
            stop_supervision.set()
            wake_heartbeat.set()
            if hb_thread.is_alive():
                hb_thread.join(timeout=5.0)
            # Step 14: Clean attempt workspace ONLY if handler execution has genuinely stopped.
            self._workspace_manager.release_attempt_workspace(
                job_dir,
                attempt_dir,
                cleanup=not execution_still_alive,
            )
            # Step 15: Return worker liveness to idle/draining unless DB is closed.
            self._return_worker_idle(
                effective_shutdown, effective_types, runtime_metadata, worker_started_at
            )

    def _return_worker_idle(
        self,
        shutdown_event: threading.Event,
        supported_job_types: tuple[str, ...],
        runtime_metadata: dict[str, Any] | None,
        worker_started_at: datetime | None,
    ) -> None:
        target_status = (
            WorkerStatus.DRAINING.value
            if shutdown_event.is_set()
            else WorkerStatus.IDLE.value
        )
        self._upsert_worker_status_best_effort(
            status=target_status,
            current_job_id=None,
            supported_job_types=supported_job_types,
            runtime_metadata=runtime_metadata,
            worker_started_at=worker_started_at,
        )

    def _heartbeat_supervision_loop(
        self,
        *,
        claimed: ClaimedJob,
        proof: WorkerLeaseProof,
        state: _SupervisionState,
        progress_buffer: _ProgressBuffer,
        stop_supervision: threading.Event,
        wake_heartbeat: threading.Event,
        shutdown_event: threading.Event,
        signal_cancel: Callable[[], None],
        supported_job_types: tuple[str, ...],
        runtime_metadata: dict[str, Any] | None,
        worker_started_at: datetime | None,
    ) -> None:
        last_renewal_mono = self._monotonic()
        last_progress_flush_mono = last_renewal_mono

        while not stop_supervision.is_set():
            now_mono = self._monotonic()
            with state.lock:
                confirmed_lease_deadline = state.confirmed_lease_deadline_mono
                failures = state.consecutive_hb_failures

            remaining_lease = confirmed_lease_deadline - now_mono
            if failures > 0 and remaining_lease <= self._lease_safety_margin:
                with state.lock:
                    state.self_aborted_lease_margin = True
                signal_cancel()
                return

            _, _, progress_dirty = progress_buffer.peek()
            if failures > 0:
                retry_delay = min(
                    self._heartbeat_interval,
                    max(0.1, min(5.0, max(0.0, remaining_lease - self._lease_safety_margin) / 3.0)),
                )
                next_due_mono = last_renewal_mono + retry_delay
            else:
                next_due_mono = last_renewal_mono + self._heartbeat_interval
                if progress_dirty:
                    progress_due = last_progress_flush_mono + self._progress_coalesce
                    next_due_mono = min(next_due_mono, progress_due)

            wait_seconds = next_due_mono - now_mono
            if wait_seconds > 0:
                # Cap wait so monotonic clock injections or lease-margin checks respond promptly.
                wake_heartbeat.wait(timeout=min(wait_seconds, self._supervision_poll * 4.0))
                wake_heartbeat.clear()
                continue

            if stop_supervision.is_set():
                return

            req_start_mono = self._monotonic()
            pending_percent, pending_msg, is_dirty = progress_buffer.peek()
            # Bound statement timeout strictly below remaining lease margin where possible.
            bounded_stmt_timeout = max(
                1,
                min(
                    self._settings.worker_db_statement_timeout,
                    int(max(1.0, confirmed_lease_deadline - req_start_mono)),
                ),
            )
            try:
                with self._db_manager.session_scope(
                    statement_timeout_seconds=bounded_stmt_timeout
                ) as db:
                    renewed = self._lifecycle.renew_job_lease(
                        db,
                        RenewJobLeaseCommand(
                            lease=proof,
                            lease_seconds=self._settings.worker_lease_seconds,
                            progress_percent=pending_percent if is_dirty else None,
                            progress_message=pending_msg if is_dirty else None,
                        ),
                    )
                    hb_status = (
                        WorkerStatus.DRAINING.value
                        if shutdown_event.is_set()
                        else WorkerStatus.BUSY.value
                    )
                    self._repository.upsert_worker_heartbeat(
                        db,
                        UpsertWorkerHeartbeatCommand(
                            worker_id=self._worker_id,
                            worker_name=self._settings.worker_name,
                            status=hb_status,
                            current_job_id=claimed.job_id,
                            concurrency_limit=self._settings.worker_max_concurrency,
                            supported_job_types=supported_job_types,
                            runtime_metadata=runtime_metadata or {},
                            started_at=worker_started_at,
                        ),
                    )
                    db.commit()

                if is_dirty:
                    progress_buffer.mark_flushed(pending_percent, pending_msg)
                    last_progress_flush_mono = self._monotonic()

                confirmed_lease_ttl = max(
                    0.0, (renewed.lease_expires_at - renewed.last_heartbeat_at).total_seconds()
                )
                confirmed_deadline_ttl = max(
                    0.0,
                    (renewed.execution_deadline_at - renewed.last_heartbeat_at).total_seconds(),
                )
                with state.lock:
                    state.confirmed_lease_deadline_mono = req_start_mono + confirmed_lease_ttl
                    state.hard_execution_deadline_mono = min(
                        state.hard_execution_deadline_mono,
                        req_start_mono + confirmed_deadline_ttl,
                    )
                    state.consecutive_hb_failures = 0
                    state.heartbeat_renewals += 1
                    if renewed.cancel_requested:
                        state.cancel_requested_observed = True

                last_renewal_mono = self._monotonic()
                if renewed.cancel_requested:
                    log_worker_event(
                        self._logger,
                        logging.INFO,
                        "worker.cancel_requested_observed",
                        "Observed cancel_requested during lease renewal; signaling handler abort.",
                        worker_name=self._settings.worker_name,
                        job_id=str(claimed.job_id),
                        attempt_id=str(claimed.attempt_id),
                        channel_id=str(claimed.channel_id),
                        job_type=claimed.job_type,
                    )
                    signal_cancel()
            except JobLeaseLostError:
                with state.lock:
                    state.lease_lost = True
                log_worker_event(
                    self._logger,
                    logging.WARNING,
                    "worker.lease_lost_detected",
                    "Lease renewal rejected with JobLeaseLostError; aborting handler immediately.",
                    worker_name=self._settings.worker_name,
                    job_id=str(claimed.job_id),
                    attempt_id=str(claimed.attempt_id),
                    channel_id=str(claimed.channel_id),
                    job_type=claimed.job_type,
                )
                signal_cancel()
                return
            except (
                SQLAlchemyError,
                JobQueueStorageUnavailableError,
                WorkerDatabaseClosedError,
                OSError,
            ) as exc:
                last_renewal_mono = self._monotonic()
                with state.lock:
                    state.consecutive_hb_failures += 1
                    failures_now = state.consecutive_hb_failures
                    rem = state.confirmed_lease_deadline_mono - last_renewal_mono
                log_worker_event(
                    self._logger,
                    logging.WARNING,
                    "worker.lease_renewal_db_error",
                    f"Lease renewal failed ({type(exc).__name__}); preserving previous confirmed lease deadline.",
                    worker_name=self._settings.worker_name,
                    job_id=str(claimed.job_id),
                    attempt_id=str(claimed.attempt_id),
                    extra={
                        "consecutive_failures": failures_now,
                        "remaining_confirmed_lease_seconds": round(max(0.0, rem), 2),
                    },
                )
                if rem <= self._lease_safety_margin:
                    with state.lock:
                        state.self_aborted_lease_margin = True
                    signal_cancel()
                    return

    def _run_supervised_subprocess(
        self,
        *,
        mp_ctx: Any,
        handler: JobHandler,
        validated_input_dict: dict[str, Any],
        claimed: ClaimedJob,
        attempt_dir: Path,
        mp_cancel_event: Any,
        state: _SupervisionState,
        progress_buffer: _ProgressBuffer,
        wake_heartbeat: threading.Event,
        wake_supervisor: threading.Event,
        shutdown_event: threading.Event,
        shutdown_requested_mono_fn: Callable[[], float | None] | None,
        signal_cancel: Callable[[], None],
        supported_job_types: tuple[str, ...],
        runtime_metadata: dict[str, Any] | None,
        worker_started_at: datetime | None,
    ) -> tuple[_HandlerOutcome | None, bool, bool, bool, bool]:
        progress_queue = mp_ctx.Queue(maxsize=64)
        result_queue = mp_ctx.Queue(maxsize=1)
        proc = mp_ctx.Process(
            target=run_handler_in_subprocess,
            kwargs={
                "handler": handler,
                "validated_input_dict": validated_input_dict,
                "job_id": claimed.job_id,
                "channel_id": claimed.channel_id,
                "attempt_id": claimed.attempt_id,
                "attempt_number": claimed.attempt_number,
                "job_type": claimed.job_type,
                "temp_dir_str": str(attempt_dir),
                "execution_deadline_at": claimed.execution_deadline_at,
                "mp_cancel_event": mp_cancel_event,
                "progress_queue": progress_queue,
                "result_queue": result_queue,
            },
            name=f"vf-job-{claimed.job_id.hex[:8]}",
            daemon=False,
        )
        proc.start()

        timed_out = False
        shutdown_aborted = False
        process_terminated = False
        shutdown_grace_deadline_mono: float | None = None

        def _drain_progress() -> None:
            while True:
                try:
                    msg = progress_queue.get_nowait()
                except queue.Empty:
                    break
                except (OSError, ValueError):
                    break
                if isinstance(msg, dict) and isinstance(msg.get("percent"), int):
                    progress_buffer.record(msg["percent"], msg.get("message"))
                    wake_heartbeat.set()

        def _force_terminate_subprocess() -> bool:
            signal_cancel()
            proc.join(timeout=self._terminate_grace)
            if not proc.is_alive():
                return False
            proc.terminate()
            proc.join(timeout=min(2.0, self._terminate_grace))
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=2.0)
            return True

        try:
            while proc.is_alive():
                _drain_progress()
                now_mono = self._monotonic()
                with state.lock:
                    lease_lost = state.lease_lost
                    self_aborted = state.self_aborted_lease_margin
                    confirmed_lease_deadline = state.confirmed_lease_deadline_mono
                    hard_deadline = state.hard_execution_deadline_mono
                    failures = state.consecutive_hb_failures
                    draining_notified = state.draining_notified

                # Independent local lease-margin guard (protects against blocked HB thread too).
                if failures > 0 and (confirmed_lease_deadline - now_mono) <= self._lease_safety_margin:
                    with state.lock:
                        state.self_aborted_lease_margin = True
                    self_aborted = True

                if lease_lost or self_aborted:
                    process_terminated = _force_terminate_subprocess()
                    break

                if now_mono >= hard_deadline:
                    timed_out = True
                    process_terminated = _force_terminate_subprocess()
                    break

                if shutdown_event.is_set():
                    if not draining_notified:
                        with state.lock:
                            state.draining_notified = True
                        self._upsert_worker_status_best_effort(
                            status=WorkerStatus.DRAINING.value,
                            current_job_id=claimed.job_id,
                            supported_job_types=supported_job_types,
                            runtime_metadata=runtime_metadata,
                            worker_started_at=worker_started_at,
                        )
                    if shutdown_grace_deadline_mono is None:
                        req_mono = (
                            shutdown_requested_mono_fn()
                            if shutdown_requested_mono_fn is not None
                            else None
                        )
                        shutdown_grace_deadline_mono = (
                            req_mono if req_mono is not None else now_mono
                        ) + self._shutdown_grace
                    if now_mono >= shutdown_grace_deadline_mono:
                        shutdown_aborted = True
                        process_terminated = _force_terminate_subprocess()
                        break

                wake_supervisor.wait(timeout=self._supervision_poll)
                wake_supervisor.clear()

            _drain_progress()
            if proc.is_alive():
                proc.join(timeout=1.0)
            still_alive = proc.is_alive()

            outcome: _HandlerOutcome | None = None
            if not timed_out and not shutdown_aborted:
                try:
                    raw_msg = result_queue.get(timeout=1.0)
                    if isinstance(raw_msg, dict):
                        kind = raw_msg.get("kind")
                        if kind == "ok":
                            outcome = _HandlerOutcome(kind="ok", output=raw_msg.get("output"))
                        elif kind == "cancelled":
                            outcome = _HandlerOutcome(
                                kind="cancelled",
                                error_code=raw_msg.get("error_code"),
                                error_message=raw_msg.get("error_message"),
                                failure_kind="cancelled",
                            )
                        else:
                            outcome = _HandlerOutcome(
                                kind="error",
                                error_code=raw_msg.get("error_code") or "handler_error",
                                error_message=raw_msg.get("error_message")
                                or "Job execution failed.",
                                failure_kind=raw_msg.get("failure_kind")
                                or FailureKind.TRANSIENT.value,
                            )
                except queue.Empty:
                    exit_code = proc.exitcode
                    outcome = _HandlerOutcome(
                        kind="error",
                        error_code="worker_subprocess_crashed",
                        error_message=(
                            f"Isolated handler subprocess exited unexpectedly (exit_code={exit_code})."
                        ),
                        failure_kind=FailureKind.TRANSIENT.value,
                    )

            return outcome, timed_out, shutdown_aborted, process_terminated, still_alive
        finally:
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=1.0)
            for q in (progress_queue, result_queue):
                try:
                    q.close()
                    q.join_thread()
                except Exception:
                    pass

    def _run_supervised_thread(
        self,
        *,
        handler: JobHandler,
        validated_input: Any,
        claimed: ClaimedJob,
        attempt_dir: Path,
        cancel_event: threading.Event,
        state: _SupervisionState,
        progress_buffer: _ProgressBuffer,
        wake_heartbeat: threading.Event,
        wake_supervisor: threading.Event,
        shutdown_event: threading.Event,
        shutdown_requested_mono_fn: Callable[[], float | None] | None,
        signal_cancel: Callable[[], None],
        supported_job_types: tuple[str, ...],
        runtime_metadata: dict[str, Any] | None,
        worker_started_at: datetime | None,
    ) -> tuple[_HandlerOutcome | None, bool, bool, bool]:
        done_event = threading.Event()
        outcome_holder: list[_HandlerOutcome] = []

        def _report_progress(percent: int, message: str | None) -> None:
            progress_buffer.record(percent, message)
            wake_heartbeat.set()

        context = ExecutionContext(
            job_id=claimed.job_id,
            channel_id=claimed.channel_id,
            attempt_id=claimed.attempt_id,
            attempt_number=claimed.attempt_number,
            job_type=claimed.job_type,
            temp_dir=attempt_dir,
            cancel_event=cancel_event,
            execution_deadline_at=claimed.execution_deadline_at,
            _progress_reporter=_report_progress,
        )

        def _target() -> None:
            try:
                raw_output = handler.execute(validated_input, context)
                outcome_holder.append(_HandlerOutcome(kind="ok", output=raw_output))
            except Exception as exc:
                outcome_holder.append(_classify_exception(exc))
            finally:
                done_event.set()
                wake_supervisor.set()

        exec_thread = threading.Thread(
            target=_target,
            name=f"vf-exec-{claimed.job_id.hex[:8]}",
            daemon=True,
        )
        exec_thread.start()

        timed_out = False
        shutdown_aborted = False
        shutdown_grace_deadline_mono: float | None = None

        while not done_event.is_set():
            now_mono = self._monotonic()
            with state.lock:
                lease_lost = state.lease_lost
                self_aborted = state.self_aborted_lease_margin
                confirmed_lease_deadline = state.confirmed_lease_deadline_mono
                hard_deadline = state.hard_execution_deadline_mono
                failures = state.consecutive_hb_failures
                draining_notified = state.draining_notified

            if failures > 0 and (confirmed_lease_deadline - now_mono) <= self._lease_safety_margin:
                with state.lock:
                    state.self_aborted_lease_margin = True
                self_aborted = True

            if lease_lost or self_aborted:
                signal_cancel()
                exec_thread.join(timeout=self._terminate_grace)
                break

            if now_mono >= hard_deadline:
                timed_out = True
                signal_cancel()
                exec_thread.join(timeout=self._terminate_grace)
                break

            if shutdown_event.is_set():
                if not draining_notified:
                    with state.lock:
                        state.draining_notified = True
                    self._upsert_worker_status_best_effort(
                        status=WorkerStatus.DRAINING.value,
                        current_job_id=claimed.job_id,
                        supported_job_types=supported_job_types,
                        runtime_metadata=runtime_metadata,
                        worker_started_at=worker_started_at,
                    )
                if shutdown_grace_deadline_mono is None:
                    req_mono = (
                        shutdown_requested_mono_fn()
                        if shutdown_requested_mono_fn is not None
                        else None
                    )
                    shutdown_grace_deadline_mono = (
                        req_mono if req_mono is not None else now_mono
                    ) + self._shutdown_grace
                if now_mono >= shutdown_grace_deadline_mono:
                    shutdown_aborted = True
                    signal_cancel()
                    exec_thread.join(timeout=self._terminate_grace)
                    break

            wake_supervisor.wait(timeout=self._supervision_poll)
            wake_supervisor.clear()

        if done_event.is_set():
            exec_thread.join(timeout=1.0)

        still_alive = exec_thread.is_alive()
        outcome = outcome_holder[0] if outcome_holder else None
        return outcome, timed_out, shutdown_aborted, still_alive
