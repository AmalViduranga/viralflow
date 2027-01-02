"""Import boundary and CLI foundation tests for standalone AI Worker (VF-041).

Verifies that importing ``worker`` and shared backend domain modules
(``app.db.base``, ``app.db.url``, ``app.models.*``, ``app.jobs.*``) works cleanly
inside a standalone worker-only environment with:
- Zero ``sys.path`` hacks.
- Zero FastAPI, Starlette, Uvicorn, Argon2, Cryptography, or ``app.auth`` imports.
- Zero ``app.core.config`` backend API settings initialization.
- Zero eager PostgreSQL connections.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess
import sys

import pytest

WORKER_DIR = Path(__file__).resolve().parents[1]
WORKER_SRC_DIR = WORKER_DIR / "worker"

FORBIDDEN_RUNTIME_MODULES: tuple[str, ...] = (
    "fastapi",
    "starlette",
    "uvicorn",
    "argon2",
    "cryptography",
    "app.auth",
    "app.api",
    "app.core.config",
    "app.main",
)


def _clean_env(overrides: dict[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "SYSTEMROOT", "PATHEXT", "TMP", "TEMP", "PYTHONUTF8", "VIRTUAL_ENV"):
        if key in os.environ:
            env[key] = os.environ[key]
    if overrides:
        env.update(overrides)
    return env


def test_worker_source_files_contain_zero_sys_path_hacks_or_unsafe_eval() -> None:
    """No worker module may manipulate sys.path or use eval/exec/shell=True."""
    for py_file in WORKER_SRC_DIR.rglob("*.py"):
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec"}:
                    pytest.fail(f"Forbidden {node.func.id}() call in {py_file}")
                for kw in node.keywords:
                    if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                        pytest.fail(f"Forbidden shell=True in {py_file}")
            if isinstance(node, ast.Attribute) and node.attr == "path":
                if isinstance(node.value, ast.Name) and node.value.id == "sys":
                    pytest.fail(f"Forbidden sys.path reference in {py_file}")


def test_clean_subprocess_import_has_zero_fastapi_auth_or_backend_settings() -> None:
    """Importing worker and shared backend queue/model modules never loads FastAPI or auth."""
    code = (
        "import sys\n"
        "import worker\n"
        "import worker.config\n"
        "import worker.database\n"
        "import worker.logging\n"
        "import worker.context\n"
        "import worker.registry\n"
        "import worker.workspace\n"
        "import worker.subprocess_entry\n"
        "import worker.executor\n"
        "import worker.runner\n"
        "import worker.__main__\n"
        "import app.db.base\n"
        "import app.db.url\n"
        "import app.models\n"
        "from app.models import ApiUsage, ContentIdea, Trend, TrendObservation, TrendSource\n"
        "import app.jobs\n"
        "import app.quotas\n"
        "from app.quotas import QuotaPolicyRegistry, QuotaService\n"
        "assert {TrendSource.__tablename__, Trend.__tablename__, TrendObservation.__tablename__, ContentIdea.__tablename__, ApiUsage.__tablename__} == {'trend_sources', 'trends', 'trend_observations', 'content_ideas', 'api_usage'}\n"
        f"forbidden = {FORBIDDEN_RUNTIME_MODULES!r}\n"
        "loaded = [m for m in sys.modules if any(m == f or m.startswith(f + '.') for f in forbidden)]\n"
        "assert not loaded, f'Forbidden modules imported: {loaded}'\n"
        "print('CLEAN_IMPORTS_OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=WORKER_DIR,
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "CLEAN_IMPORTS_OK" in proc.stdout


def test_cli_help_and_check_config_succeed_without_database_connection() -> None:
    """python -m worker --help and --check-config succeed cleanly with synthetic config."""
    help_proc = subprocess.run(
        [sys.executable, "-m", "worker", "--help"],
        cwd=WORKER_DIR,
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert help_proc.returncode == 0
    assert "--check-config" in help_proc.stdout
    assert "--once" in help_proc.stdout
    assert "--idle-exit-seconds" in help_proc.stdout

    # Unreachable synthetic remote host with sslmode=require proves zero DB connection occurs!
    check_proc = subprocess.run(
        [sys.executable, "-m", "worker", "--check-config"],
        cwd=WORKER_DIR,
        env=_clean_env(
            {
                "APP_ENV": "development",
                "DATABASE_URL": "postgresql+psycopg://worker_user:SyntheticSecret99@192.0.2.10/viralflow?sslmode=require",
                "WORKER_NAME": "viralflow-ci-check",
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert check_proc.returncode == 0, f"stderr={check_proc.stderr}"
    assert "worker.config_valid" in check_proc.stdout
    assert "SyntheticSecret99" not in check_proc.stdout + check_proc.stderr


def test_cli_invalid_config_and_unconfigured_once_exit_2_without_secret_leaks() -> None:
    """Invalid settings and missing DATABASE_URL for --once exit 2 cleanly without secrets."""
    bad_proc = subprocess.run(
        [sys.executable, "-m", "worker", "--check-config"],
        cwd=WORKER_DIR,
        env=_clean_env(
            {
                "APP_ENV": "production",
                "ENABLE_MOCK_HANDLERS": "true",
                "DATABASE_URL": "postgresql+psycopg://u:UltraSecretPass123@remote.example.com/db",
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert bad_proc.returncode == 2
    combined = bad_proc.stdout + bad_proc.stderr
    assert "UltraSecretPass123" not in combined
    assert "Invalid worker configuration" in combined

    once_proc = subprocess.run(
        [sys.executable, "-m", "worker", "--once"],
        cwd=WORKER_DIR,
        env=_clean_env({"APP_ENV": "development"}),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert once_proc.returncode == 2
    assert "DATABASE_URL" in once_proc.stderr
