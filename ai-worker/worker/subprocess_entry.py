"""Process-isolated handler execution entrypoint for ViralFlow AI Worker (VF-042).

Security & isolation guarantees:
- Executed strictly via ``multiprocessing.get_context("spawn")`` so behavior is
  identical on Windows development hosts and Linux AMD64/ARM64 production hosts.
- Receives ZERO SQLAlchemy engines, ZERO database sessions, ZERO database
  credentials, and ZERO lease fencing tokens.
- Communicates progress updates and sanitized final result/error envelopes back
  to the parent ``JobExecutor`` over a bounded ``multiprocessing.Queue``.
- Enables genuine OS-level ``terminate()`` / ``kill()`` enforcement when a
  non-cooperative or hanging handler ignores cooperative cancellation past its
  authoritative ``execution_deadline_at``.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import queue
import threading
from typing import Any
import uuid

from app.jobs.lifecycle import sanitize_error_code, sanitize_error_message
from worker.context import ExecutionContext
from worker.exceptions import (
    HandlerCancelledError,
    HandlerInputValidationError,
    HandlerOutputValidationError,
    HandlerTimeoutError,
    MockHandlersDisabledError,
    PermanentHandlerError,
    RetryableHandlerError,
    UnsupportedJobTypeError,
    WorkerError,
)
from worker.registry import JobHandler


def _bridge_cancel_event(
    mp_cancel_event: Any,
    local_cancel_event: threading.Event,
    stop_bridge: threading.Event,
) -> None:
    """Mirror a ``multiprocessing.Event`` into a standard ``threading.Event``."""
    while not stop_bridge.is_set():
        if mp_cancel_event.wait(0.05):
            local_cancel_event.set()
            return


def _classify_for_ipc(exc: Exception) -> dict[str, Any]:
    """Serialize any handler exception into a strictly sanitized IPC error envelope."""
    if isinstance(exc, HandlerCancelledError):
        return {
            "kind": "cancelled",
            "error_code": "handler_cancelled",
            "error_message": sanitize_error_message(exc.message)
            or "Job execution was cancelled cooperatively.",
            "failure_kind": "cancelled",
        }
    if isinstance(exc, HandlerTimeoutError):
        return {
            "kind": "error",
            "error_code": sanitize_error_code(exc.error_code),
            "error_message": sanitize_error_message(exc.message)
            or "Job execution exceeded its timeout.",
            "failure_kind": "timeout",
        }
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
        return {
            "kind": "error",
            "error_code": sanitize_error_code(exc.error_code),
            "error_message": sanitize_error_message(exc.message)
            or "Job failed permanently.",
            "failure_kind": "permanent",
        }
    if isinstance(exc, RetryableHandlerError):
        return {
            "kind": "error",
            "error_code": sanitize_error_code(exc.error_code),
            "error_message": sanitize_error_message(exc.message)
            or "Transient job execution error.",
            "failure_kind": "transient",
        }
    if isinstance(exc, WorkerError):
        return {
            "kind": "error",
            "error_code": sanitize_error_code(exc.error_code),
            "error_message": sanitize_error_message(exc.message)
            or "Worker execution error.",
            "failure_kind": "transient" if exc.retryable else "permanent",
        }
    return {
        "kind": "error",
        "error_code": "unhandled_handler_exception",
        "error_message": sanitize_error_message(
            f"Unexpected handler exception ({type(exc).__name__}): {exc}"
        )
        or f"Unexpected handler exception ({type(exc).__name__}).",
        "failure_kind": "transient",
    }


def _safe_queue_put(ipc_queue: Any, item: dict[str, Any], *, block: bool = True) -> None:
    try:
        if block:
            ipc_queue.put(item, timeout=2.0)
        else:
            ipc_queue.put_nowait(item)
    except (queue.Full, OSError, ValueError):
        pass


def run_handler_in_subprocess(
    *,
    handler: JobHandler,
    validated_input_dict: dict[str, Any],
    job_id: uuid.UUID,
    channel_id: uuid.UUID,
    attempt_id: uuid.UUID,
    attempt_number: int,
    job_type: str,
    temp_dir_str: str,
    execution_deadline_at: datetime,
    mp_cancel_event: Any,
    progress_queue: Any,
    result_queue: Any,
) -> None:
    """Execute a single validated allowlisted handler inside an isolated child process."""
    local_cancel = threading.Event()
    if mp_cancel_event.is_set():
        local_cancel.set()

    stop_bridge = threading.Event()
    bridge_thread = threading.Thread(
        target=_bridge_cancel_event,
        args=(mp_cancel_event, local_cancel, stop_bridge),
        name="vf-subprocess-cancel-bridge",
        daemon=True,
    )
    bridge_thread.start()

    def _report_progress(percent: int, message: str | None) -> None:
        _safe_queue_put(
            progress_queue,
            {"percent": percent, "message": message},
            block=False,
        )

    context = ExecutionContext(
        job_id=job_id,
        channel_id=channel_id,
        attempt_id=attempt_id,
        attempt_number=attempt_number,
        job_type=job_type,
        temp_dir=Path(temp_dir_str),
        cancel_event=local_cancel,
        execution_deadline_at=execution_deadline_at,
        _progress_reporter=_report_progress,
    )

    try:
        validated_input = handler.input_model.model_validate(validated_input_dict)
        raw_output = handler.execute(validated_input, context)
        if hasattr(raw_output, "model_dump"):
            output_payload: Any = raw_output.model_dump(mode="json")
        else:
            output_payload = raw_output
        _safe_queue_put(result_queue, {"kind": "ok", "output": output_payload})
    except Exception as exc:
        _safe_queue_put(result_queue, _classify_for_ipc(exc))
    finally:
        stop_bridge.set()
        bridge_thread.join(timeout=1.0)
