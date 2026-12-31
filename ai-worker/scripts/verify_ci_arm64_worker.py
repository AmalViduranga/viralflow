"""Linux ARM64 AI worker runtime compatibility verifier for GitHub Actions CI (VF-046).

Verifies on a real GitHub-hosted ``ubuntu-24.04-arm`` runner (zero paid runners,
zero live database connections, zero real secrets) that:
1. The execution host is genuinely Linux ARM64 (``aarch64`` / ``arm64``) on Python 3.13+.
2. The AI worker's editable shared backend package (``app.jobs``, ``app.models.*``)
   imports cleanly without ``sys.path`` hacks or FastAPI/auth dependency coupling.
3. Native / core dependencies (Psycopg 3 native ``c``/``binary`` libpq, SQLAlchemy 2.x,
   Pydantic v2, pydantic-settings) work properly on Linux ARM64.
4. Worker connection pool defaults honor the conservative budget
   (``worker_db_pool_size=2``, ``worker_db_max_overflow=0`` -> max 2 connections).
5. Worker CLI smoke commands (``--help``, ``--version``, ``--check-config`` with
   synthetic configuration) exit cleanly with code 0 without opening any DB connection.
6. Isolated ``subprocess.Popen`` handler execution (``worker.subprocess_entry``)
   starts, executes ``mock_noop`` in a temporary directory with an allowlisted
   minimal environment, returns validated NDJSON output, and exits cleanly.
7. Production mock lockout refuses ``enable_mock_handlers=True`` in settings and
   refuses mock registration/execution in ``JobHandlerRegistry``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time
import uuid

import psycopg
import pydantic
import pydantic_settings
import sqlalchemy

from app.jobs import JobLifecycleService, JobQueueRepository, QueuePolicyConfig
from app.models.job import Job
from app.models.job_attempt import JobAttempt
from app.models.worker_heartbeat import WorkerHeartbeat
from worker.__main__ import build_default_registry
from worker.config import WORKER_ROOT_DIR, WorkerAppEnvironment, WorkerSettings
from worker.exceptions import MockHandlersDisabledError
from worker.handlers import MockNoopHandler
from worker.registry import JobHandlerRegistry
from worker.subprocess_entry import build_isolated_subprocess_env

EXPECTED_ARM64_MACHINES: frozenset[str] = frozenset({"aarch64", "arm64"})


class Arm64WorkerVerificationError(RuntimeError):
    """Raised when Linux ARM64 worker host or runtime compatibility checks fail."""


def verify_linux_arm64_host(
    *,
    system: str | None = None,
    machine: str | None = None,
    version_info: tuple[int, int] | None = None,
) -> tuple[str, str, str]:
    """Assert the current process runs on Linux ARM64 with Python 3.13+."""
    detected_system = platform.system() if system is None else system
    detected_machine = (platform.machine() if machine is None else machine).lower()
    detected_version = (
        (sys.version_info.major, sys.version_info.minor)
        if version_info is None
        else version_info
    )

    if detected_system != "Linux":
        raise Arm64WorkerVerificationError(
            f"Expected Linux host for ARM64 worker verification, got {detected_system!r}."
        )
    if detected_machine not in EXPECTED_ARM64_MACHINES:
        raise Arm64WorkerVerificationError(
            f"Expected ARM64 machine architecture ({sorted(EXPECTED_ARM64_MACHINES)}), "
            f"got {detected_machine!r}."
        )
    if detected_version < (3, 13):
        raise Arm64WorkerVerificationError(
            f"Expected Python 3.13+, got {detected_version[0]}.{detected_version[1]}."
        )
    return detected_system, detected_machine, f"{detected_version[0]}.{detected_version[1]}"


def _minimal_cli_env(overrides: dict[str, str]) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "SYSTEMROOT", "PATHEXT", "TMP", "TEMP", "HOME", "USERPROFILE", "VIRTUAL_ENV"):
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(overrides)
    return env


def verify_worker_runtime_components() -> dict[str, str]:
    """Exercise shared imports, native libs, pool budget, CLI smoke, subprocess isolation, and prod lockout."""
    # 1. Shared editable backend package & native Psycopg 3 check.
    _ = (JobQueueRepository, JobLifecycleService, QueuePolicyConfig, Job, JobAttempt, WorkerHeartbeat)
    pq_impl = getattr(psycopg.pq, "__impl__", "unknown")
    if pq_impl not in {"c", "binary"}:
        raise Arm64WorkerVerificationError(
            f"Expected native Psycopg 3 libpq implementation ('c' or 'binary'), got {pq_impl!r}."
        )

    # 2. Conservative connection pool budget defaults (max 2 connections per worker process).
    default_settings = WorkerSettings(_env_file=None)
    if default_settings.worker_db_pool_size != 2 or default_settings.worker_db_max_overflow != 0:
        raise Arm64WorkerVerificationError(
            "Unexpected worker DB pool defaults: "
            f"pool_size={default_settings.worker_db_pool_size}, "
            f"max_overflow={default_settings.worker_db_max_overflow}."
        )

    # 3. Production mock lockout at settings & registry layers.
    try:
        WorkerSettings(
            _env_file=None,
            app_env=WorkerAppEnvironment.PRODUCTION,
            enable_mock_handlers=True,
        )
    except pydantic.ValidationError:
        pass
    else:
        raise Arm64WorkerVerificationError(
            "WorkerSettings failed to reject enable_mock_handlers=True in production."
        )

    prod_settings = WorkerSettings(
        _env_file=None,
        app_env=WorkerAppEnvironment.PRODUCTION,
        enable_mock_handlers=False,
    )
    prod_registry = build_default_registry(prod_settings)
    if prod_registry.supported_job_types() != ():
        raise Arm64WorkerVerificationError(
            f"Expected empty production handler allowlist, got {prod_registry.supported_job_types()!r}."
        )
    try:
        JobHandlerRegistry(
            app_env=WorkerAppEnvironment.PRODUCTION,
            enable_mock_handlers=False,
        ).register(MockNoopHandler())
    except MockHandlersDisabledError:
        pass
    else:
        raise Arm64WorkerVerificationError(
            "Production JobHandlerRegistry failed to block mock handler registration."
        )

    # 4. Worker CLI smoke tests (--help, --version, --check-config with synthetic settings).
    for cli_args in (["--help"], ["--version"]):
        proc = subprocess.run(
            [sys.executable, "-m", "worker", *cli_args],
            cwd=str(WORKER_ROOT_DIR),
            env=_minimal_cli_env({}),
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        if proc.returncode != 0:
            raise Arm64WorkerVerificationError(
                f"Worker CLI {' '.join(cli_args)} failed (exit={proc.returncode}): {proc.stderr}"
            )

    with tempfile.TemporaryDirectory(prefix="vf-arm64-cli-") as tmp_dir:
        check_proc = subprocess.run(
            [sys.executable, "-m", "worker", "--check-config"],
            cwd=str(WORKER_ROOT_DIR),
            env=_minimal_cli_env(
                {
                    "APP_ENV": "development",
                    "WORKER_NAME": "vf-arm64-smoke-worker",
                    "WORKER_TEMP_DIR": tmp_dir,
                    "WORKER_MIN_FREE_DISK_MIB": "64",
                    "ENABLE_MOCK_HANDLERS": "false",
                }
            ),
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        if check_proc.returncode != 0:
            raise Arm64WorkerVerificationError(
                f"Worker CLI --check-config failed (exit={check_proc.returncode}): {check_proc.stderr}"
            )

    # 5. Isolated subprocess startup & execution compatibility (mock_noop via static allowlisted factory).
    with tempfile.TemporaryDirectory(prefix="vf-arm64-subproc-") as attempt_tmp:
        attempt_dir = Path(attempt_tmp)
        isolated_env = build_isolated_subprocess_env(
            attempt_dir=attempt_dir,
            worker_root_dir=WORKER_ROOT_DIR,
            allow_pickled_handler=False,
            allow_mock_handlers=True,
        )
        init_frame = (
            json.dumps(
                {
                    "handler_factory_id": "mock_noop",
                    "validated_input_dict": {"label": "arm64-smoke"},
                    "job_id": str(uuid.uuid4()),
                    "channel_id": str(uuid.uuid4()),
                    "attempt_id": str(uuid.uuid4()),
                    "attempt_number": 1,
                    "job_type": "mock_noop",
                    "temp_dir_str": str(attempt_dir),
                    "execution_deadline_at": (datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
                },
                separators=(",", ":"),
            )
            + "\n"
        )
        sub_proc = subprocess.Popen(
            [sys.executable, "-m", "worker.subprocess_entry"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(attempt_dir),
            env=isolated_env,
            text=True,
            encoding="utf-8",
        )
        stdout_lines: list[str] = []
        stderr_text = ""
        try:
            assert sub_proc.stdin is not None
            assert sub_proc.stdout is not None
            assert sub_proc.stderr is not None
            # Keep stdin open while the handler executes; closing stdin early signals parent death (EOF cancellation).
            sub_proc.stdin.write(init_frame)
            sub_proc.stdin.flush()

            deadline = time.monotonic() + 20.0
            for raw_line in sub_proc.stdout:
                stdout_lines.append(raw_line)
                if raw_line.strip().startswith("{"):
                    try:
                        parsed_frame = json.loads(raw_line)
                    except json.JSONDecodeError:
                        parsed_frame = None
                    if isinstance(parsed_frame, dict) and parsed_frame.get("type") == "result":
                        break
                if time.monotonic() > deadline:
                    raise Arm64WorkerVerificationError(
                        "Isolated subprocess smoke execution timed out waiting for result frame."
                    )

            remaining = max(1.0, deadline - time.monotonic())
            sub_proc.stdin.close()
            try:
                returncode = sub_proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired as exc:
                sub_proc.kill()
                sub_proc.wait(timeout=5)
                raise Arm64WorkerVerificationError(
                    "Isolated subprocess did not exit cleanly after returning result frame."
                ) from exc
            stderr_text = sub_proc.stderr.read()
        finally:
            if sub_proc.poll() is None:
                sub_proc.kill()
                sub_proc.wait(timeout=5)
            for pipe in (sub_proc.stdin, sub_proc.stdout, sub_proc.stderr):
                if pipe is not None and not pipe.closed:
                    pipe.close()

        if returncode != 0:
            raise Arm64WorkerVerificationError(
                f"Isolated subprocess smoke execution failed (exit={returncode}): {stderr_text}"
            )
        result_frames = [
            json.loads(line)
            for line in stdout_lines
            if line.strip().startswith("{")
        ]
        ok_frames = [f for f in result_frames if f.get("type") == "result" and f.get("kind") == "ok"]
        if not ok_frames or ok_frames[0].get("output", {}).get("simulated") is not True:
            raise Arm64WorkerVerificationError(
                f"Unexpected isolated subprocess output frames: {result_frames!r}."
            )

    return {
        "shared_backend_package": "ok (app.jobs + app.models editable import)",
        "native_stack": (
            f"ok (psycopg {psycopg.__version__} [{pq_impl}], "
            f"sqlalchemy {sqlalchemy.__version__}, "
            f"pydantic {pydantic.__version__}, "
            f"pydantic-settings {pydantic_settings.__version__})"
        ),
        "connection_pool_budget": "ok (pool_size=2, max_overflow=0, max=2)",
        "cli_smoke": "ok (--help, --version, --check-config)",
        "isolated_subprocess": "ok (mock_noop static factory NDJSON round-trip)",
        "production_mock_lockout": "ok (settings + registry fail closed)",
    }


def main() -> int:
    """Verify Linux ARM64 host architecture and AI worker offline runtime compatibility."""
    system, machine, py_ver = verify_linux_arm64_host()
    print(f"OK: Verified host architecture: {system} {machine} (Python {py_ver}).")
    results = verify_worker_runtime_components()
    for component, status in results.items():
        print(f"OK: [{component}] {status}")
    print("ALL LINUX ARM64 AI WORKER COMPATIBILITY CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
