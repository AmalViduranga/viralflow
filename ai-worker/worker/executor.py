"""Single-job execution engine with lease fencing, heartbeats, cancellation & hard deadlines (VF-042 / VF-042A).

Concurrency, transaction, and security invariants:
- Claims jobs in a short committed transaction, capturing a conservative pre-claim
  monotonic anchor BEFORE opening the claim transaction so claim, validation, and
  workspace setup latency consume the available lease and execution budget.
- Never shares a SQLAlchemy ``Session`` between threads or passes DB engines,
  credentials, or ``lease_token`` values into handlers or handler subprocesses.
- Supervises leases with a dedicated background heartbeat thread using independent
  short-lived sessions and progress coalescing.
- Main supervisor independently enforces confirmed monotonic lease margins even
  when the first heartbeat renewal blocks indefinitely (``failures == 0``) or the
  heartbeat thread dies unexpectedly, while preserving healthy short-duration jobs
  whose lease is capped by ``execution_deadline_at``.
- Isolates handler subprocesses via ``subprocess.Popen`` with an explicit minimal
  allowlisted OS environment (never mutating global ``os.environ``), ``cwd=attempt_dir``,
  bounded NDJSON stdio IPC consumed concurrently while the child runs (preventing
  pipe deadlocks and bounding memory), and genuine OS ``terminate()`` -> ``kill()``
  termination before workspace cleanup.
- Verifies ``hb_thread.is_alive()`` after bounded join before terminal finalization;
  if the heartbeat thread remains blocked, skips terminal finalization and idle
  updates and signals ``requires_process_exit=True`` (``supervisor_stuck``).
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import pickle
import subprocess
import sys
import threading
import time
from typing import Any, Literal
import uuid

from pydantic import SecretStr
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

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
from worker.config import WORKER_ROOT_DIR, WorkerSettings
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
from worker.subprocess_entry import (
    ALLOWED_TEST_FACTORY_MODULES,
    MAX_IPC_INIT_BYTES,
    MAX_IPC_LINE_BYTES,
    TRUSTED_HANDLER_FACTORIES,
    build_isolated_subprocess_env,
    resolve_trusted_handler_factory,
)
from worker.workspace import AttemptWorkspaceManager

ExecutionMode = Literal["subprocess", "in_process"]

_FORBIDDEN_HANDLER_ATTR_TYPES = (
    WorkerSettings,
    WorkerDatabaseManager,
    Engine,
    Session,
    SecretStr,
    WorkerLeaseProof,
)

_SENSITIVE_CONFIG_KEY_TOKENS: tuple[str, ...] = (
    "database_url",
    "dsn",
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "credential",
    "authorization",
    "private_key",
    "cookie",
    "lease_token",
)

_STDIN_WRITE_CHUNK_BYTES = 4096
_MAX_SENSITIVE_INSPECT_DEPTH = 12
_MAX_SENSITIVE_INSPECT_NODES = 1024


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
        "supervisor_stuck",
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
    lease_capped_by_deadline: bool
    cancel_requested_observed: bool = False
    lease_lost: bool = False
    self_aborted_lease_margin: bool = False
    hb_thread_failed: bool = False
    consecutive_hb_failures: int = 0
    heartbeat_renewals: int = 0
    draining_requested: bool = False


@dataclass(slots=True)
class _HandlerOutcome:
    kind: Literal["ok", "cancelled", "error"]
    output: Any = None
    error_code: str | None = None
    error_message: str | None = None
    failure_kind: str = FailureKind.TRANSIENT.value


def _is_sensitive_key_name(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    return any(tok in normalized for tok in _SENSITIVE_CONFIG_KEY_TOKENS)


def _validate_handler_has_no_sensitive_state(handler: Any) -> None:
    """Recursively inspect a handler object graph and reject nested sensitive runtime state.

    Traverses instance ``__dict__``, ``__slots__``, mappings, sequences, sets,
    and function closure cells with cycle protection and bounded node/depth caps
    so nested ``WorkerSettings``, ``SecretStr``, DB sessions/engines, lease
    tokens, and credential-bearing dicts can never cross IPC boundaries.
    """
    visited: set[int] = set()
    stack: list[tuple[Any, int, str]] = [(handler, 0, "handler")]
    nodes_inspected = 0

    while stack:
        current, depth, path_label = stack.pop()
        if current is None or isinstance(current, (bool, int, float, bytes, bytearray)):
            continue
        if isinstance(current, _FORBIDDEN_HANDLER_ATTR_TYPES):
            raise PermanentHandlerError(
                f"Handler state at '{path_label}' contains non-isolatable type "
                f"'{type(current).__name__}'.",
                error_code="handler_not_isolatable",
            )
        if isinstance(current, str):
            lowered = current.lower()
            if "postgresql://" in lowered or "postgresql+psycopg://" in lowered:
                raise PermanentHandlerError(
                    f"Handler state at '{path_label}' contains a database connection URL.",
                    error_code="handler_not_isolatable",
                )
            continue

        obj_id = id(current)
        if obj_id in visited:
            continue
        visited.add(obj_id)

        nodes_inspected += 1
        if nodes_inspected > _MAX_SENSITIVE_INSPECT_NODES or depth > _MAX_SENSITIVE_INSPECT_DEPTH:
            raise PermanentHandlerError(
                "Handler state graph exceeded safe isolation inspection limits.",
                error_code="handler_not_isolatable",
            )

        if isinstance(current, dict):
            for k, v in current.items():
                if isinstance(k, str) and _is_sensitive_key_name(k):
                    raise PermanentHandlerError(
                        f"Handler mapping at '{path_label}' contains sensitive key '{k}'.",
                        error_code="handler_not_isolatable",
                    )
                stack.append((k, depth + 1, f"{path_label}.<key>"))
                stack.append((v, depth + 1, f"{path_label}[{k!r}]"))
            continue

        if isinstance(current, (list, tuple, set, frozenset)):
            for idx, item in enumerate(current):
                stack.append((item, depth + 1, f"{path_label}[{idx}]"))
            continue

        # Skip class/type objects (e.g. Pydantic model classes) and modules.
        if isinstance(current, type):
            continue

        # Inspect function closures if a handler attaches callable attributes.
        closure = getattr(current, "__closure__", None)
        if isinstance(closure, tuple):
            for idx, cell in enumerate(closure):
                try:
                    cell_val = cell.cell_contents
                except ValueError:
                    continue
                stack.append((cell_val, depth + 1, f"{path_label}.__closure__[{idx}]"))

        obj_dict = getattr(current, "__dict__", None)
        if isinstance(obj_dict, dict):
            for attr_name, attr_val in obj_dict.items():
                if isinstance(attr_name, str) and _is_sensitive_key_name(attr_name):
                    raise PermanentHandlerError(
                        f"Handler attribute '{path_label}.{attr_name}' has a sensitive name.",
                        error_code="handler_not_isolatable",
                    )
                stack.append((attr_val, depth + 1, f"{path_label}.{attr_name}"))

        for cls in type(current).__mro__:
            slots = cls.__dict__.get("__slots__")
            if not slots:
                continue
            slot_names = (slots,) if isinstance(slots, str) else slots
            for slot_name in slot_names:
                if not isinstance(slot_name, str) or slot_name in {"__dict__", "__weakref__"}:
                    continue
                if _is_sensitive_key_name(slot_name):
                    raise PermanentHandlerError(
                        f"Handler slot '{path_label}.{slot_name}' has a sensitive name.",
                        error_code="handler_not_isolatable",
                    )
                if hasattr(current, slot_name):
                    stack.append((getattr(current, slot_name), depth + 1, f"{path_label}.{slot_name}"))


@dataclass(frozen=True, slots=True)
class _IsolatedHandlerSpec:
    """Validated child-side handler specification preferring static allowlisted factories."""

    handler_factory_id: str | None = None
    test_factory_module: str | None = None
    handler_b64: str | None = None


def _prepare_isolated_handler_spec(
    handler: JobHandler,
    *,
    is_production: bool,
) -> _IsolatedHandlerSpec:
    """Validate handler state and resolve a static child-side factory (or safe non-prod fallback)."""
    # Always inspect the handler object graph deeply, even if a factory ID is declared.
    _validate_handler_has_no_sensitive_state(handler)

    if is_production and (handler.is_simulated or is_mock_job_type(handler.job_type)):
        raise MockHandlersDisabledError(
            "Mock handlers are strictly forbidden in production."
        )

    factory_id = getattr(handler, "handler_factory_id", None)
    if isinstance(factory_id, str) and factory_id.strip():
        clean_id = factory_id.strip()
        if clean_id in TRUSTED_HANDLER_FACTORIES:
            return _IsolatedHandlerSpec(handler_factory_id=clean_id)
        if not is_production:
            mod_name = type(handler).__module__
            if mod_name in ALLOWED_TEST_FACTORY_MODULES:
                # Verify factory resolves cleanly before spawning child.
                resolve_trusted_handler_factory(clean_id, test_factory_module=mod_name)
                return _IsolatedHandlerSpec(
                    handler_factory_id=clean_id,
                    test_factory_module=mod_name,
                )
        raise PermanentHandlerError(
            f"Handler factory '{clean_id}' is not in the trusted static allowlist.",
            error_code="handler_not_isolatable",
        )

    if is_production:
        raise PermanentHandlerError(
            "Production isolated execution requires an allowlisted static handler_factory_id.",
            error_code="handler_not_isolatable",
        )

    try:
        blob = pickle.dumps(handler)
    except Exception:
        raise PermanentHandlerError(
            "Handler cannot be serialized for isolated subprocess execution.",
            error_code="handler_not_isolatable",
        ) from None
    encoded = base64.b64encode(blob).decode("ascii")
    if len(encoded) > MAX_IPC_INIT_BYTES // 2:
        raise PermanentHandlerError(
            "Serialized handler exceeded maximum allowed IPC initialization size.",
            error_code="handler_not_isolatable",
        )
    return _IsolatedHandlerSpec(handler_b64=encoded)


def _serialize_isolated_handler(handler: JobHandler) -> str:
    """Deeply validate and serialize a non-production handler (retained for unit tests)."""
    spec = _prepare_isolated_handler_spec(handler, is_production=False)
    if spec.handler_b64 is not None:
        return spec.handler_b64
    blob = pickle.dumps(handler)
    return base64.b64encode(blob).decode("ascii")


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
    """Claims and executes one job at a time with strict lease fencing and process isolation."""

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
        execution_mode: ExecutionMode = "subprocess",
        heartbeat_interval_seconds: float | None = None,
        progress_coalesce_seconds: float = 2.0,
        supervision_poll_seconds: float = 0.05,
        terminate_grace_seconds: float = 2.0,
        hb_join_timeout_seconds: float | None = None,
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
        self._hb_join_timeout = (
            max(0.05, hb_join_timeout_seconds)
            if hb_join_timeout_seconds is not None
            else min(10.0, max(2.0, float(settings.worker_db_connect_timeout)))
        )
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
        self._claim_anchors_lock = threading.Lock()
        self._claim_anchors: dict[uuid.UUID, float] = {}

    @property
    def worker_id(self) -> str:
        return self._worker_id

    def _record_claim_anchor(self, attempt_id: uuid.UUID, anchor_mono: float) -> None:
        with self._claim_anchors_lock:
            if len(self._claim_anchors) >= 64:
                self._claim_anchors.clear()
            self._claim_anchors[attempt_id] = anchor_mono

    def _pop_claim_anchor(self, attempt_id: uuid.UUID) -> float | None:
        with self._claim_anchors_lock:
            return self._claim_anchors.pop(attempt_id, None)

    def _is_lease_unsafe(
        self,
        *,
        now_mono: float,
        confirmed_lease_deadline_mono: float,
        lease_capped_by_deadline: bool,
        consecutive_hb_failures: int,
    ) -> bool:
        """Return True when remaining confirmed lease margin is unsafe for continued execution.

        Crucial distinction:
        - When the lease expires strictly BEFORE ``execution_deadline_at``
          (``not lease_capped_by_deadline``), ongoing renewal is REQUIRED; any
          blocked, slow, crashed, or failing heartbeat that leaves
          ``remaining_lease <= safety_margin`` triggers immediate local abort
          even when ``consecutive_hb_failures == 0``.
        - When the lease is already capped by ``execution_deadline_at`` (e.g. a
          healthy short-duration job with ``timeout_seconds <= lease_seconds``),
          a healthy job may run up to ``hard_execution_deadline_mono`` where the
          hard execution timeout fires instead of prematurely aborting as
          ``lease_lost``.
        """
        remaining_lease = confirmed_lease_deadline_mono - now_mono
        if not lease_capped_by_deadline:
            return remaining_lease <= self._lease_safety_margin
        return remaining_lease <= 0.0 and consecutive_hb_failures > 0

    def claim_next_job(
        self,
        *,
        supported_job_types: tuple[str, ...],
        runtime_metadata: dict[str, Any] | None = None,
        worker_started_at: datetime | None = None,
    ) -> ClaimedJob | None:
        """Atomically claim one eligible job, record conservative pre-claim anchor, and commit."""
        if not supported_job_types:
            return None

        # Conservative anchor captured BEFORE opening the claim transaction so claim
        # RPC/commit latency can never overestimate remaining lease or execution time.
        claim_started_mono = self._monotonic()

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
            self._record_claim_anchor(claimed.attempt_id, claim_started_mono)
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
        claimed_anchor_mono: float | None = None,
        shutdown_event: threading.Event | None = None,
        shutdown_requested_mono_fn: Callable[[], float | None] | None = None,
        supported_job_types: tuple[str, ...] = (),
        runtime_metadata: dict[str, Any] | None = None,
        worker_started_at: datetime | None = None,
    ) -> JobExecutionResult:
        """Execute one already-committed claimed job outside any open DB transaction."""
        # Anchor immediately using pre-claim monotonic timestamp (or entry timestamp
        # if called directly) BEFORE validation and workspace preparation consume time.
        stored_anchor = self._pop_claim_anchor(claimed.attempt_id)
        if claimed_anchor_mono is not None:
            anchor_mono = claimed_anchor_mono
        elif stored_anchor is not None:
            anchor_mono = stored_anchor
        else:
            anchor_mono = self._monotonic()

        initial_lease_ttl = max(
            0.0, (claimed.lease_expires_at - claimed.claimed_at).total_seconds()
        )
        initial_deadline_ttl = max(
            0.0, (claimed.execution_deadline_at - claimed.claimed_at).total_seconds()
        )
        confirmed_lease_deadline_mono = anchor_mono + initial_lease_ttl
        hard_execution_deadline_mono = anchor_mono + initial_deadline_ttl
        lease_capped_by_deadline = claimed.lease_expires_at >= claimed.execution_deadline_at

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

        # Step 5: Validate handler registration, isolation safety & strict input schema.
        try:
            handler = self._registry.resolve(claimed.job_type)
            validated_input = self._registry.validate_input(
                claimed.job_type, claimed.input_payload
            )
            isolated_handler_spec: _IsolatedHandlerSpec | None = None
            if self._execution_mode == "subprocess":
                isolated_handler_spec = _prepare_isolated_handler_spec(
                    handler,
                    is_production=self._settings.is_production,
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

        # Pre-launch safety check: never start a handler if claim/validation/workspace
        # delays already consumed the execution deadline or safe lease window.
        pre_launch_mono = self._monotonic()
        if pre_launch_mono >= hard_execution_deadline_mono:
            self._workspace_manager.release_attempt_workspace(job_dir, attempt_dir, cleanup=True)
            res = self._finalize_failure(
                claimed=claimed,
                proof=proof,
                error_code="handler_timeout",
                error_message="Job execution deadline expired before handler startup completed.",
                failure_kind=FailureKind.TIMEOUT.value,
            )
            self._return_worker_idle(
                effective_shutdown, effective_types, runtime_metadata, worker_started_at
            )
            return res

        if self._is_lease_unsafe(
            now_mono=pre_launch_mono,
            confirmed_lease_deadline_mono=confirmed_lease_deadline_mono,
            lease_capped_by_deadline=lease_capped_by_deadline,
            consecutive_hb_failures=0,
        ):
            self._workspace_manager.release_attempt_workspace(job_dir, attempt_dir, cleanup=True)
            log_worker_event(
                self._logger,
                logging.WARNING,
                "worker.pre_launch_aborted_unsafe_lease",
                "Skipped handler startup because remaining confirmed lease margin was already unsafe.",
                worker_name=self._settings.worker_name,
                job_id=str(claimed.job_id),
                attempt_id=str(claimed.attempt_id),
                channel_id=str(claimed.channel_id),
                job_type=claimed.job_type,
            )
            self._return_worker_idle(
                effective_shutdown, effective_types, runtime_metadata, worker_started_at
            )
            return JobExecutionResult(
                job_id=claimed.job_id,
                attempt_id=claimed.attempt_id,
                job_type=claimed.job_type,
                outcome="lease_lost",
                error_code="lease_lost",
            )

        # Step 8: Initialize supervision state anchored to pre-claim monotonic time.
        state = _SupervisionState(
            lock=threading.Lock(),
            confirmed_lease_deadline_mono=confirmed_lease_deadline_mono,
            hard_execution_deadline_mono=hard_execution_deadline_mono,
            lease_capped_by_deadline=lease_capped_by_deadline,
        )
        progress_buffer = _ProgressBuffer()
        stop_supervision = threading.Event()
        wake_heartbeat = threading.Event()
        wake_supervisor = threading.Event()
        cancel_event = threading.Event()

        def _signal_cancel() -> None:
            cancel_event.set()
            wake_supervisor.set()

        # Step 9: Start lease renewal & worker heartbeat supervision thread.
        hb_thread = threading.Thread(
            target=self._heartbeat_supervision_loop,
            kwargs={
                "claimed": claimed,
                "proof": proof,
                "anchor_mono": anchor_mono,
                "state": state,
                "progress_buffer": progress_buffer,
                "stop_supervision": stop_supervision,
                "wake_heartbeat": wake_heartbeat,
                "wake_supervisor": wake_supervisor,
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
        supervisor_still_alive = False
        process_terminated = False
        timed_out = False
        shutdown_aborted = False
        handler_outcome: _HandlerOutcome | None = None

        try:
            # Step 10: Execute handler outside any DB transaction with independent supervision.
            if self._execution_mode == "subprocess":
                assert isolated_handler_spec is not None
                (
                    handler_outcome,
                    timed_out,
                    shutdown_aborted,
                    process_terminated,
                    execution_still_alive,
                ) = self._run_supervised_subprocess(
                    handler_spec=isolated_handler_spec,
                    validated_input_dict=validated_input.model_dump(mode="json"),
                    claimed=claimed,
                    attempt_dir=attempt_dir,
                    cancel_event=cancel_event,
                    state=state,
                    hb_thread=hb_thread,
                    progress_buffer=progress_buffer,
                    wake_heartbeat=wake_heartbeat,
                    wake_supervisor=wake_supervisor,
                    shutdown_event=effective_shutdown,
                    shutdown_requested_mono_fn=shutdown_requested_mono_fn,
                    signal_cancel=_signal_cancel,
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
                    cancel_event=cancel_event,
                    state=state,
                    hb_thread=hb_thread,
                    progress_buffer=progress_buffer,
                    wake_heartbeat=wake_heartbeat,
                    wake_supervisor=wake_supervisor,
                    shutdown_event=effective_shutdown,
                    shutdown_requested_mono_fn=shutdown_requested_mono_fn,
                    signal_cancel=_signal_cancel,
                )

            # Step 13 (pre-finalization): Stop and join heartbeat thread with bounded wait,
            # then VERIFY hb_thread.is_alive() before any terminal DB write.
            stop_supervision.set()
            wake_heartbeat.set()
            hb_thread.join(timeout=self._hb_join_timeout)
            supervisor_still_alive = hb_thread.is_alive()

            if supervisor_still_alive:
                log_worker_event(
                    self._logger,
                    logging.ERROR,
                    "worker.heartbeat_supervisor_unresponsive",
                    (
                        "Heartbeat supervision thread remained blocked after bounded join; "
                        "skipping terminal job finalization to prevent concurrent race and "
                        "requesting worker process containment exit."
                    ),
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
                    outcome="supervisor_stuck",
                    error_code="heartbeat_supervisor_unresponsive",
                    process_terminated=process_terminated,
                    requires_process_exit=True,
                )

            # Step 11 & 12: Strictly fenced, single-path finalization (HB thread confirmed stopped).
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
                if res.outcome == "lease_lost":
                    # When lease_expires_at was clamped to execution_deadline_at, killing the
                    # subprocess at the deadline may finish milliseconds after lease_expires_at.
                    # Trigger a bounded stale-lease recovery sweep immediately so the timed-out
                    # job transitions deterministically without waiting for a later sweep.
                    recovered_res = self._recover_timed_out_job_immediately(claimed)
                    if recovered_res is not None:
                        res = recovered_res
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
                    return JobExecutionResult(
                        job_id=claimed.job_id,
                        attempt_id=claimed.attempt_id,
                        job_type=claimed.job_type,
                        outcome="shutdown_interrupted",
                        error_code="worker_shutdown",
                    )
                return self._finalize_failure(
                    claimed=claimed,
                    proof=proof,
                    error_code="handler_cancelled",
                    error_message=handler_outcome.error_message
                    or "Handler aborted with cancellation error.",
                    failure_kind=FailureKind.TRANSIENT.value,
                )

            res = self._finalize_failure(
                claimed=claimed,
                proof=proof,
                error_code=handler_outcome.error_code or "handler_error",
                error_message=handler_outcome.error_message or "Job execution failed.",
                failure_kind=handler_outcome.failure_kind,
            )
            if (
                res.outcome == "lease_lost"
                and handler_outcome.failure_kind == FailureKind.TIMEOUT.value
            ):
                recovered_res = self._recover_timed_out_job_immediately(claimed)
                if recovered_res is not None:
                    res = recovered_res
            return res
        finally:
            stop_supervision.set()
            wake_heartbeat.set()
            if hb_thread.is_alive() and not supervisor_still_alive:
                hb_thread.join(timeout=self._hb_join_timeout)
                supervisor_still_alive = hb_thread.is_alive()
            # Step 14: Clean attempt workspace ONLY if handler execution has genuinely stopped.
            self._workspace_manager.release_attempt_workspace(
                job_dir,
                attempt_dir,
                cleanup=not execution_still_alive,
            )
            # Step 15: Return worker liveness to idle/draining ONLY when supervisor stopped cleanly.
            if not supervisor_still_alive:
                self._return_worker_idle(
                    effective_shutdown, effective_types, runtime_metadata, worker_started_at
                )

    def _recover_timed_out_job_immediately(
        self,
        claimed: ClaimedJob,
    ) -> JobExecutionResult | None:
        """Run one bounded recovery sweep after a deadline-clamped timeout kill."""
        if self._db_manager.is_closed:
            return None
        try:
            with self._db_manager.session_scope() as db:
                sweep = self._lifecycle.recover_stale_leases(db, limit=20)
                db.commit()
            for item in sweep.items:
                if item.job_id == claimed.job_id and item.attempt_id == claimed.attempt_id:
                    if item.new_status == "cancelled":
                        return JobExecutionResult(
                            job_id=claimed.job_id,
                            attempt_id=claimed.attempt_id,
                            job_type=claimed.job_type,
                            outcome="cancelled",
                            final_job_status=item.new_status,
                            error_code="lease_expired_during_cancel",
                        )
                    return JobExecutionResult(
                        job_id=claimed.job_id,
                        attempt_id=claimed.attempt_id,
                        job_type=claimed.job_type,
                        outcome="timed_out",
                        final_job_status=item.new_status,
                        error_code=(
                            "execution_timeout"
                            if item.attempt_outcome == "timed_out"
                            else "worker_lease_expired"
                        ),
                    )
            return None
        except (
            SQLAlchemyError,
            JobQueueStorageUnavailableError,
            WorkerDatabaseClosedError,
            OSError,
        ):
            return None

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
        anchor_mono: float,
        state: _SupervisionState,
        progress_buffer: _ProgressBuffer,
        stop_supervision: threading.Event,
        wake_heartbeat: threading.Event,
        wake_supervisor: threading.Event,
        shutdown_event: threading.Event,
        signal_cancel: Callable[[], None],
        supported_job_types: tuple[str, ...],
        runtime_metadata: dict[str, Any] | None,
        worker_started_at: datetime | None,
    ) -> None:
        last_renewal_mono = anchor_mono
        last_progress_flush_mono = anchor_mono
        draining_persisted = False

        try:
            while not stop_supervision.is_set():
                now_mono = self._monotonic()
                with state.lock:
                    confirmed_lease_deadline = state.confirmed_lease_deadline_mono
                    lease_capped = state.lease_capped_by_deadline
                    failures = state.consecutive_hb_failures
                    already_aborted = state.lease_lost or state.self_aborted_lease_margin

                if already_aborted:
                    return

                if self._is_lease_unsafe(
                    now_mono=now_mono,
                    confirmed_lease_deadline_mono=confirmed_lease_deadline,
                    lease_capped_by_deadline=lease_capped,
                    consecutive_hb_failures=failures,
                ):
                    with state.lock:
                        state.self_aborted_lease_margin = True
                    signal_cancel()
                    return

                _, _, progress_dirty = progress_buffer.peek()
                need_draining_flush = shutdown_event.is_set() and not draining_persisted
                if need_draining_flush:
                    next_due_mono = now_mono
                elif failures > 0:
                    remaining_lease = confirmed_lease_deadline - now_mono
                    retry_delay = min(
                        self._heartbeat_interval,
                        max(
                            0.1,
                            min(5.0, max(0.0, remaining_lease - self._lease_safety_margin) / 3.0),
                        ),
                    )
                    next_due_mono = last_renewal_mono + retry_delay
                else:
                    next_due_mono = last_renewal_mono + self._heartbeat_interval
                    if progress_dirty:
                        progress_due = last_progress_flush_mono + self._progress_coalesce
                        next_due_mono = min(next_due_mono, progress_due)

                wait_seconds = next_due_mono - now_mono
                if wait_seconds > 0:
                    wake_heartbeat.wait(timeout=min(wait_seconds, self._supervision_poll * 4.0))
                    wake_heartbeat.clear()
                    continue

                if stop_supervision.is_set():
                    return

                req_start_mono = self._monotonic()
                pending_percent, pending_msg, is_dirty = progress_buffer.peek()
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
                        # Guard before writing worker heartbeat / committing: if supervision
                        # already stopped or locally aborted while renewal ran, roll back cleanly!
                        with state.lock:
                            abort_now = (
                                stop_supervision.is_set()
                                or state.self_aborted_lease_margin
                                or state.lease_lost
                            )
                        if abort_now:
                            db.rollback()
                            return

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

                    if hb_status == WorkerStatus.DRAINING.value:
                        draining_persisted = True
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
                    renewed_capped = renewed.lease_expires_at >= renewed.execution_deadline_at
                    with state.lock:
                        # Late renewal response after local abort must NEVER undo abort state!
                        if (
                            stop_supervision.is_set()
                            or state.self_aborted_lease_margin
                            or state.lease_lost
                        ):
                            return
                        state.confirmed_lease_deadline_mono = req_start_mono + confirmed_lease_ttl
                        state.hard_execution_deadline_mono = min(
                            state.hard_execution_deadline_mono,
                            req_start_mono + confirmed_deadline_ttl,
                        )
                        state.lease_capped_by_deadline = renewed_capped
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
                    now_hb_mono = self._monotonic()
                    with state.lock:
                        hit_hard_deadline = (
                            state.lease_capped_by_deadline
                            and now_hb_mono >= state.hard_execution_deadline_mono
                        )
                        if not hit_hard_deadline:
                            state.lease_lost = True
                    if hit_hard_deadline:
                        wake_supervisor.set()
                        return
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
                        capped_now = state.lease_capped_by_deadline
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
                    if self._is_lease_unsafe(
                        now_mono=last_renewal_mono,
                        confirmed_lease_deadline_mono=last_renewal_mono + rem,
                        lease_capped_by_deadline=capped_now,
                        consecutive_hb_failures=failures_now,
                    ):
                        with state.lock:
                            state.self_aborted_lease_margin = True
                        signal_cancel()
                        return
        except Exception as exc:
            # Unexpected non-DB exception inside heartbeat thread: record failure safely
            # so main supervisor enforces lease safety without unhandled thread crashes.
            with state.lock:
                state.hb_thread_failed = True
                state.consecutive_hb_failures += 1
            log_worker_event(
                self._logger,
                logging.ERROR,
                "worker.heartbeat_thread_crashed",
                f"Heartbeat supervision thread terminated unexpectedly ({type(exc).__name__}).",
                worker_name=self._settings.worker_name,
                job_id=str(claimed.job_id),
                attempt_id=str(claimed.attempt_id),
            )
            wake_supervisor_needed = False
            with state.lock:
                if self._is_lease_unsafe(
                    now_mono=self._monotonic(),
                    confirmed_lease_deadline_mono=state.confirmed_lease_deadline_mono,
                    lease_capped_by_deadline=state.lease_capped_by_deadline,
                    consecutive_hb_failures=state.consecutive_hb_failures,
                ):
                    state.self_aborted_lease_margin = True
                    wake_supervisor_needed = True
            if wake_supervisor_needed:
                signal_cancel()

    def _run_supervised_subprocess(
        self,
        *,
        handler_spec: _IsolatedHandlerSpec,
        validated_input_dict: dict[str, Any],
        claimed: ClaimedJob,
        attempt_dir: Path,
        cancel_event: threading.Event,
        state: _SupervisionState,
        hb_thread: threading.Thread,
        progress_buffer: _ProgressBuffer,
        wake_heartbeat: threading.Event,
        wake_supervisor: threading.Event,
        shutdown_event: threading.Event,
        shutdown_requested_mono_fn: Callable[[], float | None] | None,
        signal_cancel: Callable[[], None],
    ) -> tuple[_HandlerOutcome | None, bool, bool, bool, bool]:
        init_obj: dict[str, Any] = {
            "validated_input_dict": validated_input_dict,
            "job_id": str(claimed.job_id),
            "channel_id": str(claimed.channel_id),
            "attempt_id": str(claimed.attempt_id),
            "attempt_number": claimed.attempt_number,
            "job_type": claimed.job_type,
            "temp_dir_str": str(attempt_dir),
            "execution_deadline_at": claimed.execution_deadline_at.isoformat(),
        }
        if handler_spec.handler_factory_id is not None:
            init_obj["handler_factory_id"] = handler_spec.handler_factory_id
        elif handler_spec.handler_b64 is not None:
            init_obj["handler_b64"] = handler_spec.handler_b64

        init_payload = (
            json.dumps(
                init_obj,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")

        if len(init_payload) > MAX_IPC_INIT_BYTES:
            return (
                _HandlerOutcome(
                    kind="error",
                    error_code="invalid_job_input",
                    error_message="Serialized job initialization payload exceeded IPC limit.",
                    failure_kind=FailureKind.PERMANENT.value,
                ),
                False,
                False,
                False,
                False,
            )

        isolated_env = build_isolated_subprocess_env(
            attempt_dir=attempt_dir,
            worker_root_dir=WORKER_ROOT_DIR,
            allow_pickled_handler=handler_spec.handler_b64 is not None,
            allow_mock_handlers=self._settings.mock_handlers_allowed,
            test_factory_module=handler_spec.test_factory_module,
        )

        try:
            proc = subprocess.Popen(
                [sys.executable, "-m", "worker.subprocess_entry"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=isolated_env,
                cwd=str(attempt_dir),
            )
        except OSError as exc:
            return (
                _HandlerOutcome(
                    kind="error",
                    error_code="worker_subprocess_start_failed",
                    error_message=f"Failed to spawn isolated handler subprocess ({type(exc).__name__}).",
                    failure_kind=FailureKind.TRANSIENT.value,
                ),
                False,
                False,
                False,
                False,
            )

        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        stdin_pipe = proc.stdin
        stdout_pipe = proc.stdout
        stderr_pipe = proc.stderr

        # Asynchronous non-blocking stdin writer thread: prevents large init payloads
        # or a non-reading child from ever blocking the main supervision loop!
        init_sent_event = threading.Event()
        stop_stdin_writer = threading.Event()
        child_cancel_trigger = threading.Event()

        def _stdin_writer_loop() -> None:
            try:
                view = memoryview(init_payload)
                offset = 0
                total_len = len(view)
                while offset < total_len:
                    if stop_stdin_writer.is_set():
                        return
                    chunk = view[offset : offset + _STDIN_WRITE_CHUNK_BYTES]
                    stdin_pipe.write(chunk)
                    offset += len(chunk)
                stdin_pipe.flush()
                init_sent_event.set()

                # Wait without holding any lock until cancellation or writer shutdown.
                while not stop_stdin_writer.is_set():
                    if child_cancel_trigger.wait(timeout=0.05):
                        if not stop_stdin_writer.is_set():
                            stdin_pipe.write(b"CANCEL\n")
                            stdin_pipe.flush()
                        return
            except (OSError, ValueError):
                pass
            finally:
                try:
                    stdin_pipe.close()
                except OSError:
                    pass

        def _send_cancel_to_child() -> None:
            child_cancel_trigger.set()

        outcome_lock = threading.Lock()
        terminal_outcome: list[_HandlerOutcome] = []
        result_received = threading.Event()

        def _set_terminal_outcome(item: _HandlerOutcome) -> None:
            with outcome_lock:
                if not terminal_outcome:
                    terminal_outcome.append(item)
            result_received.set()
            wake_supervisor.set()

        def _read_stdout_loop() -> None:
            try:
                while True:
                    raw_line = stdout_pipe.readline(MAX_IPC_LINE_BYTES + 1)
                    if not raw_line:
                        break
                    if len(raw_line) > MAX_IPC_LINE_BYTES:
                        _set_terminal_outcome(
                            _HandlerOutcome(
                                kind="error",
                                error_code="invalid_job_output",
                                error_message="Handler IPC output line exceeded maximum allowed size.",
                                failure_kind=FailureKind.PERMANENT.value,
                            )
                        )
                        break
                    try:
                        msg = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    msg_type = msg.get("type")
                    if msg_type == "progress":
                        pct = msg.get("percent")
                        if isinstance(pct, int) and not isinstance(pct, bool) and 0 <= pct <= 100:
                            raw_msg = msg.get("message")
                            progress_buffer.record(
                                pct, raw_msg if isinstance(raw_msg, str) else None
                            )
                            wake_heartbeat.set()
                    elif msg_type == "result":
                        kind = msg.get("kind")
                        if kind == "ok":
                            _set_terminal_outcome(
                                _HandlerOutcome(kind="ok", output=msg.get("output"))
                            )
                        elif kind == "cancelled":
                            _set_terminal_outcome(
                                _HandlerOutcome(
                                    kind="cancelled",
                                    error_code=str(msg.get("error_code") or "handler_cancelled"),
                                    error_message=str(
                                        msg.get("error_message")
                                        or "Job execution was cancelled cooperatively."
                                    ),
                                    failure_kind="cancelled",
                                )
                            )
                        else:
                            _set_terminal_outcome(
                                _HandlerOutcome(
                                    kind="error",
                                    error_code=str(msg.get("error_code") or "handler_error"),
                                    error_message=str(
                                        msg.get("error_message") or "Job execution failed."
                                    ),
                                    failure_kind=str(
                                        msg.get("failure_kind") or FailureKind.TRANSIENT.value
                                    ),
                                )
                            )
                        break
            except (OSError, ValueError):
                pass
            finally:
                wake_supervisor.set()

        def _drain_stderr_loop() -> None:
            try:
                while stderr_pipe.read(4096):
                    pass
            except (OSError, ValueError):
                pass

        stdin_thread = threading.Thread(
            target=_stdin_writer_loop,
            name=f"vf-ipc-in-{claimed.job_id.hex[:8]}",
            daemon=True,
        )
        stdout_thread = threading.Thread(
            target=_read_stdout_loop,
            name=f"vf-ipc-out-{claimed.job_id.hex[:8]}",
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=_drain_stderr_loop,
            name=f"vf-ipc-err-{claimed.job_id.hex[:8]}",
            daemon=True,
        )
        stdin_thread.start()
        stdout_thread.start()
        stderr_thread.start()

        timed_out = False
        shutdown_aborted = False
        process_terminated = False
        shutdown_grace_deadline_mono: float | None = None
        init_cancel_deadline_mono: float | None = None

        def _force_terminate_subprocess() -> bool:
            signal_cancel()
            _send_cancel_to_child()
            # If child has NOT even consumed init_payload yet, do not wait for
            # cooperative cancel over a blocked stdin pipe — terminate immediately!
            if init_sent_event.is_set():
                try:
                    proc.wait(timeout=self._terminate_grace)
                    return False
                except subprocess.TimeoutExpired:
                    pass
            stop_stdin_writer.set()
            try:
                proc.terminate()
                proc.wait(timeout=min(2.0, self._terminate_grace))
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except OSError:
                    pass
            except OSError:
                pass
            return True

        try:
            while proc.poll() is None:
                if cancel_event.is_set():
                    _send_cancel_to_child()
                    if not init_sent_event.is_set():
                        if init_cancel_deadline_mono is None:
                            init_cancel_deadline_mono = self._monotonic() + self._terminate_grace
                        elif self._monotonic() >= init_cancel_deadline_mono:
                            process_terminated = _force_terminate_subprocess()
                            _set_terminal_outcome(
                                _HandlerOutcome(
                                    kind="cancelled",
                                    error_code="handler_cancelled",
                                    error_message="Job cancelled before subprocess finished initialization.",
                                    failure_kind="cancelled",
                                )
                            )
                            break

                now_mono = self._monotonic()
                with state.lock:
                    lease_lost = state.lease_lost
                    self_aborted = state.self_aborted_lease_margin
                    confirmed_lease_deadline = state.confirmed_lease_deadline_mono
                    hard_deadline = state.hard_execution_deadline_mono
                    lease_capped = state.lease_capped_by_deadline
                    failures = state.consecutive_hb_failures
                    draining_requested = state.draining_requested

                # If lease was not already lost/aborted before the hard execution
                # deadline, classify reaching hard_deadline as timeout BEFORE
                # checking hb_dead (which may have exited cleanly at deadline).
                if not lease_lost and not self_aborted and now_mono >= hard_deadline:
                    timed_out = True
                    process_terminated = _force_terminate_subprocess()
                    break

                # Independent lease safety check (protects against blocked FIRST renewal,
                # slow renewals, DB disconnects, and dead heartbeat threads).
                hb_dead = not hb_thread.is_alive()
                if self._is_lease_unsafe(
                    now_mono=now_mono,
                    confirmed_lease_deadline_mono=confirmed_lease_deadline,
                    lease_capped_by_deadline=lease_capped,
                    consecutive_hb_failures=failures + (1 if hb_dead else 0),
                ):
                    with state.lock:
                        state.self_aborted_lease_margin = True
                    self_aborted = True

                if lease_lost or self_aborted:
                    process_terminated = _force_terminate_subprocess()
                    break

                if shutdown_event.is_set():
                    if not draining_requested:
                        with state.lock:
                            state.draining_requested = True
                        # Delegate draining heartbeat to HB thread — never block supervisor on DB!
                        wake_heartbeat.set()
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

                if result_received.is_set():
                    # Terminal frame received; give child a brief moment to exit cleanly.
                    try:
                        proc.wait(timeout=min(1.0, self._terminate_grace))
                    except subprocess.TimeoutExpired:
                        process_terminated = _force_terminate_subprocess()
                    break

                wake_supervisor.wait(timeout=self._supervision_poll)
                wake_supervisor.clear()

            # Wait briefly for stdout reader to finish consuming final buffered bytes.
            if proc.poll() is None:
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
            stdout_thread.join(timeout=2.0)
            stderr_thread.join(timeout=1.0)
            still_alive = proc.poll() is None

            outcome: _HandlerOutcome | None = None
            with outcome_lock:
                if terminal_outcome:
                    outcome = terminal_outcome[0]

            if outcome is None and not timed_out and not shutdown_aborted:
                exit_code = proc.returncode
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
            stop_stdin_writer.set()
            child_cancel_trigger.set()
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except OSError:
                    pass
            stdin_thread.join(timeout=1.0)
            for pipe in (stdin_pipe, stdout_pipe, stderr_pipe):
                try:
                    pipe.close()
                except (OSError, ValueError, RuntimeError):
                    pass
            stdout_thread.join(timeout=1.0)
            stderr_thread.join(timeout=1.0)

    def _run_supervised_thread(
        self,
        *,
        handler: JobHandler,
        validated_input: Any,
        claimed: ClaimedJob,
        attempt_dir: Path,
        cancel_event: threading.Event,
        state: _SupervisionState,
        hb_thread: threading.Thread,
        progress_buffer: _ProgressBuffer,
        wake_heartbeat: threading.Event,
        wake_supervisor: threading.Event,
        shutdown_event: threading.Event,
        shutdown_requested_mono_fn: Callable[[], float | None] | None,
        signal_cancel: Callable[[], None],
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
                lease_capped = state.lease_capped_by_deadline
                failures = state.consecutive_hb_failures
                draining_requested = state.draining_requested

            if not lease_lost and not self_aborted and now_mono >= hard_deadline:
                timed_out = True
                signal_cancel()
                exec_thread.join(timeout=self._terminate_grace)
                break

            hb_dead = not hb_thread.is_alive()
            if self._is_lease_unsafe(
                now_mono=now_mono,
                confirmed_lease_deadline_mono=confirmed_lease_deadline,
                lease_capped_by_deadline=lease_capped,
                consecutive_hb_failures=failures + (1 if hb_dead else 0),
            ):
                with state.lock:
                    state.self_aborted_lease_margin = True
                self_aborted = True

            if lease_lost or self_aborted:
                signal_cancel()
                exec_thread.join(timeout=self._terminate_grace)
                break

            if shutdown_event.is_set():
                if not draining_requested:
                    with state.lock:
                        state.draining_requested = True
                    wake_heartbeat.set()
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
