"""Process-isolated handler execution entrypoint for ViralFlow AI Worker (VF-042 / VF-042A / VF-042B).

Security & isolation guarantees:
- Launched via ``subprocess.Popen([sys.executable, "-m", "worker.subprocess_entry"], env=minimal_env, cwd=attempt_dir)``
  so isolated handler processes receive ONLY a minimal OS runtime environment and
  NEVER inherit parent ``DATABASE_URL``, ``AUTH_*``, ``TOTP_*``, OAuth secrets,
  cloud credentials, or unrelated worker/backend environment variables.
- Running with ``cwd=attempt_dir`` prevents accidental ``.env`` auto-loading from
  ``ai-worker/`` or ``backend/``.
- Resolves handlers primarily via a **closed static allowlist of child-side
  stateless factory IDs** (``TRUSTED_HANDLER_FACTORIES``; zero pickled runtime
  objects cross IPC for factory-registered handlers and zero arbitrary import
  paths are accepted from database job payloads or IPC).
- Only permits explicitly deep-validated pickled handler fallback outside
  production when ``VIRALFLOW_ALLOW_PICKLED_HANDLER=1`` is set by the parent.
- Saves the protocol pipe before redirecting ``sys.stdout`` to ``sys.stderr`` so
  accidental handler ``print()`` calls can never corrupt NDJSON IPC frames.
- Enforces strict serialized IPC byte limits (``MAX_IPC_RESULT_BYTES``) BEFORE
  writing results and listens on ``sys.stdin`` for instant cooperative ``CANCEL``.

Note on scope: this provides clean process & environment credential isolation and
enforceable OS-level process termination (Windows & Linux ARM64), not OS-kernel
sandboxing (containers/seccomp/AppArmor belong to Milestone 15).
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from datetime import datetime
import importlib
import json
import os
from pathlib import Path
import pickle
import sys
import threading
import time
from typing import Any, TextIO
import uuid

from app.jobs.lifecycle import sanitize_error_code, sanitize_error_message
from app.jobs.policies import is_mock_job_type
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
from worker.handlers.mock import MOCK_HANDLER_FACTORIES
from worker.registry import JobHandler

# Bounded IPC limits: comfortably above JOB_RESULT_PAYLOAD_DB_TEXT_MAX_BYTES (49,152 B)
# while rejecting multi-hundred-KiB / 1 MiB oversized payloads before pipe transfer.
MAX_IPC_INIT_BYTES = 262_144
MAX_IPC_RESULT_BYTES = 65_536
MAX_IPC_LINE_BYTES = 98_304
_MIN_PROGRESS_INTERVAL_SECONDS = 0.05

# Closed static allowlist of built-in stateless handler factories (VF-045+).
TRUSTED_HANDLER_FACTORIES: dict[str, Callable[[], JobHandler]] = {
    **MOCK_HANDLER_FACTORIES,
}

# Explicitly allowlisted non-production test factory module (never arbitrary paths).
ALLOWED_TEST_FACTORY_MODULES: frozenset[str] = frozenset({"tests.fake_handlers"})

_COMMON_ALLOWED_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "VIRTUAL_ENV",
    "LANG",
    "LC_ALL",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)

_WINDOWS_ALLOWED_ENV_KEYS: tuple[str, ...] = (
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "OS",
    "PATHEXT",
    "SYSTEMDRIVE",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
)


def resolve_trusted_handler_factory(
    factory_id: str,
    *,
    test_factory_module: str | None = None,
    allow_mock_handlers: bool = True,
) -> JobHandler:
    """Resolve an allowlisted stateless handler factory by explicit ID (fail-closed)."""
    if not isinstance(factory_id, str) or not factory_id.strip():
        raise UnsupportedJobTypeError("Handler factory identifier is invalid.")
    clean_id = factory_id.strip()

    builtin_factory = TRUSTED_HANDLER_FACTORIES.get(clean_id)
    if builtin_factory is not None:
        handler = builtin_factory()
        if handler.is_simulated or is_mock_job_type(handler.job_type):
            env_app = os.environ.get("APP_ENV", "").strip().lower()
            if env_app == "production" or not allow_mock_handlers:
                raise MockHandlersDisabledError(
                    "Mock handlers are disabled in production or not enabled for this worker."
                )
        return handler

    if test_factory_module is not None:
        if test_factory_module not in ALLOWED_TEST_FACTORY_MODULES:
            raise UnsupportedJobTypeError("Untrusted test handler factory module.")
        mod = importlib.import_module(test_factory_module)
        table = getattr(mod, "TEST_HANDLER_FACTORIES", None)
        if isinstance(table, dict):
            test_factory = table.get(clean_id)
            if callable(test_factory):
                handler = test_factory()
                if isinstance(handler, JobHandler):
                    if handler.is_simulated or is_mock_job_type(handler.job_type):
                        env_app = os.environ.get("APP_ENV", "").strip().lower()
                        if env_app == "production" or not allow_mock_handlers:
                            raise MockHandlersDisabledError(
                                "Mock handlers are disabled in production or not enabled for this worker."
                            )
                    return handler

    raise UnsupportedJobTypeError(
        f"Handler factory '{clean_id}' is not in the trusted allowlist."
    )


def build_isolated_subprocess_env(
    *,
    attempt_dir: Path,
    worker_root_dir: Path,
    parent_env: dict[str, str] | None = None,
    allow_pickled_handler: bool = False,
    allow_mock_handlers: bool = False,
    test_factory_module: str | None = None,
) -> dict[str, str]:
    """Construct a minimal allowlisted environment for an isolated handler child process.

    Never mutates global ``os.environ``; excludes all database URLs, auth secrets,
    TOTP keys, OAuth credentials, cloud keys, and ``WORKER_*`` configuration.
    """
    source = parent_env if parent_env is not None else dict(os.environ)
    isolated: dict[str, str] = {}

    allowed_keys = list(_COMMON_ALLOWED_ENV_KEYS)
    if sys.platform == "win32":
        allowed_keys.extend(_WINDOWS_ALLOWED_ENV_KEYS)

    if sys.platform == "win32":
        lower_map = {k.upper(): v for k, v in source.items()}
        for key in allowed_keys:
            if key.upper() in lower_map:
                isolated[key] = lower_map[key.upper()]
    else:
        for key in allowed_keys:
            if key in source:
                isolated[key] = source[key]

    attempt_str = str(attempt_dir)
    isolated["TMP"] = attempt_str
    isolated["TEMP"] = attempt_str
    isolated["TMPDIR"] = attempt_str
    isolated["HOME"] = attempt_str
    if sys.platform == "win32":
        isolated["USERPROFILE"] = attempt_str

    isolated["PYTHONUTF8"] = "1"
    isolated["PYTHONDONTWRITEBYTECODE"] = "1"
    isolated["PYTHONNOUSERSITE"] = "1"
    isolated["PYTHONPATH"] = str(worker_root_dir)
    isolated["VIRALFLOW_ISOLATED_HANDLER"] = "1"
    if allow_pickled_handler:
        isolated["VIRALFLOW_ALLOW_PICKLED_HANDLER"] = "1"
    if allow_mock_handlers:
        isolated["VIRALFLOW_ALLOW_MOCK_HANDLERS"] = "1"
    if test_factory_module is not None and test_factory_module in ALLOWED_TEST_FACTORY_MODULES:
        isolated["VIRALFLOW_TEST_FACTORY_MODULE"] = test_factory_module
    return isolated


def _classify_for_ipc(exc: Exception) -> dict[str, Any]:
    """Serialize any handler exception into a strictly sanitized IPC error envelope."""
    if isinstance(exc, HandlerCancelledError):
        return {
            "type": "result",
            "kind": "cancelled",
            "error_code": "handler_cancelled",
            "error_message": sanitize_error_message(exc.message)
            or "Job execution was cancelled cooperatively.",
            "failure_kind": "cancelled",
        }
    if isinstance(exc, HandlerTimeoutError):
        return {
            "type": "result",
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
            "type": "result",
            "kind": "error",
            "error_code": sanitize_error_code(exc.error_code),
            "error_message": sanitize_error_message(exc.message)
            or "Job failed permanently.",
            "failure_kind": "permanent",
        }
    if isinstance(exc, RetryableHandlerError):
        return {
            "type": "result",
            "kind": "error",
            "error_code": sanitize_error_code(exc.error_code),
            "error_message": sanitize_error_message(exc.message)
            or "Transient job execution error.",
            "failure_kind": "transient",
        }
    if isinstance(exc, WorkerError):
        return {
            "type": "result",
            "kind": "error",
            "error_code": sanitize_error_code(exc.error_code),
            "error_message": sanitize_error_message(exc.message)
            or "Worker execution error.",
            "failure_kind": "transient" if exc.retryable else "permanent",
        }
    return {
        "type": "result",
        "kind": "error",
        "error_code": "unhandled_handler_exception",
        "error_message": sanitize_error_message(
            f"Unexpected handler exception ({type(exc).__name__}): {exc}"
        )
        or f"Unexpected handler exception ({type(exc).__name__}).",
        "failure_kind": "transient",
    }


def _write_frame(proto_out: TextIO, write_lock: threading.Lock, frame: dict[str, Any]) -> None:
    line = json.dumps(frame, separators=(",", ":"), ensure_ascii=False) + "\n"
    with write_lock:
        try:
            proto_out.write(line)
            proto_out.flush()
        except OSError:
            pass


def _cancel_listener(
    stdin_stream: TextIO,
    local_cancel: threading.Event,
    stop_listener: threading.Event,
) -> None:
    """Wait on parent stdin for a cooperative CANCEL line or EOF."""
    while not stop_listener.is_set():
        try:
            line = stdin_stream.readline(64)
        except (OSError, ValueError):
            local_cancel.set()
            return
        if not line:
            if not stop_listener.is_set():
                local_cancel.set()
            return
        if line.strip().upper() == "CANCEL":
            local_cancel.set()
            return


def _run_from_stdio() -> int:
    """Subprocess entrypoint reading init envelope from stdin and emitting NDJSON on stdout."""
    proto_out = sys.stdout
    # Redirect user handler stdout prints to stderr so NDJSON IPC can never be corrupted.
    sys.stdout = sys.stderr
    write_lock = threading.Lock()

    try:
        raw_init = sys.stdin.readline(MAX_IPC_INIT_BYTES + 1)
        if not raw_init or len(raw_init.encode("utf-8")) > MAX_IPC_INIT_BYTES:
            _write_frame(
                proto_out,
                write_lock,
                {
                    "type": "result",
                    "kind": "error",
                    "error_code": "worker_ipc_init_error",
                    "error_message": "Invalid or oversized subprocess init payload.",
                    "failure_kind": "permanent",
                },
            )
            return 2

        init_msg = json.loads(raw_init)
        factory_id = init_msg.get("handler_factory_id")
        handler_b64 = init_msg.get("handler_b64")
        if isinstance(factory_id, str) and factory_id:
            test_mod = os.environ.get("VIRALFLOW_TEST_FACTORY_MODULE")
            allow_mocks = (
                os.environ.get("VIRALFLOW_ALLOW_MOCK_HANDLERS") == "1"
                and os.environ.get("APP_ENV", "").strip().lower() != "production"
            )
            handler = resolve_trusted_handler_factory(
                factory_id,
                test_factory_module=test_mod,
                allow_mock_handlers=allow_mocks,
            )
        elif (
            isinstance(handler_b64, str)
            and handler_b64
            and os.environ.get("VIRALFLOW_ALLOW_PICKLED_HANDLER") == "1"
        ):
            handler_bytes = base64.b64decode(handler_b64.encode("ascii"))
            loaded = pickle.loads(handler_bytes)
            if not isinstance(loaded, JobHandler):
                raise PermanentHandlerError(
                    "Deserialized handler does not satisfy JobHandler protocol.",
                    error_code="handler_not_isolatable",
                )
            if loaded.is_simulated or is_mock_job_type(loaded.job_type):
                allow_mocks = (
                    os.environ.get("VIRALFLOW_ALLOW_MOCK_HANDLERS") == "1"
                    and os.environ.get("APP_ENV", "").strip().lower() != "production"
                )
                if not allow_mocks:
                    raise MockHandlersDisabledError(
                        "Mock handlers are disabled in production or not enabled for this worker."
                    )
            handler = loaded
        else:
            raise PermanentHandlerError(
                "Missing trusted handler_factory_id and pickled handlers are disabled.",
                error_code="handler_not_isolatable",
            )

        validated_input_dict: dict[str, Any] = init_msg["validated_input_dict"]
        job_id = uuid.UUID(init_msg["job_id"])
        channel_id = uuid.UUID(init_msg["channel_id"])
        attempt_id = uuid.UUID(init_msg["attempt_id"])
        attempt_number = int(init_msg["attempt_number"])
        job_type = str(init_msg["job_type"])
        temp_dir = Path(str(init_msg["temp_dir_str"]))
        execution_deadline_at = datetime.fromisoformat(str(init_msg["execution_deadline_at"]))
    except Exception as exc:
        _write_frame(proto_out, write_lock, _classify_for_ipc(exc))
        return 2

    local_cancel = threading.Event()
    stop_listener = threading.Event()
    listener_thread = threading.Thread(
        target=_cancel_listener,
        args=(sys.stdin, local_cancel, stop_listener),
        name="vf-subprocess-cancel-listener",
        daemon=True,
    )
    listener_thread.start()

    last_progress_mono = [0.0]
    last_progress_pct = [-1]

    def _report_progress(percent: int, message: str | None) -> None:
        now = time.monotonic()
        if (
            percent < 100
            and last_progress_pct[0] != -1
            and abs(percent - last_progress_pct[0]) < 5
            and (now - last_progress_mono[0]) < _MIN_PROGRESS_INTERVAL_SECONDS
        ):
            return
        last_progress_mono[0] = now
        last_progress_pct[0] = percent
        _write_frame(
            proto_out,
            write_lock,
            {
                "type": "progress",
                "percent": percent,
                "message": message,
            },
        )

    context = ExecutionContext(
        job_id=job_id,
        channel_id=channel_id,
        attempt_id=attempt_id,
        attempt_number=attempt_number,
        job_type=job_type,
        temp_dir=temp_dir,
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

        result_frame: dict[str, Any] = {
            "type": "result",
            "kind": "ok",
            "output": output_payload,
        }
        encoded = json.dumps(result_frame, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(encoded) > MAX_IPC_RESULT_BYTES:
            _write_frame(
                proto_out,
                write_lock,
                {
                    "type": "result",
                    "kind": "error",
                    "error_code": "invalid_job_output",
                    "error_message": (
                        f"Handler output payload ({len(encoded)} bytes) exceeded "
                        f"maximum allowed IPC result limit ({MAX_IPC_RESULT_BYTES} bytes)."
                    ),
                    "failure_kind": "permanent",
                },
            )
            return 0

        with write_lock:
            proto_out.write(encoded.decode("utf-8") + "\n")
            proto_out.flush()
        return 0
    except Exception as exc:
        _write_frame(proto_out, write_lock, _classify_for_ipc(exc))
        return 0
    finally:
        stop_listener.set()


if __name__ == "__main__":
    raise SystemExit(_run_from_stdio())
