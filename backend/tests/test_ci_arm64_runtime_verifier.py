"""Offline unit and CI contract tests for VF-016A Linux ARM64 runtime verification."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts import verify_ci_arm64_runtime as arm64_verifier
from scripts.verify_ci_migrations import EXPECTED_HEAD_APP_TABLES

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
SCRIPT_PATH = BACKEND_DIR / "scripts" / "verify_ci_arm64_runtime.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "backend-migrations.yml"


def test_arm64_verifier_lives_outside_pytest_tests_directory() -> None:
    assert SCRIPT_PATH.is_file()
    assert "tests" not in SCRIPT_PATH.relative_to(BACKEND_DIR).parts


@pytest.mark.parametrize("machine", ["aarch64", "arm64", "AARCH64"])
def test_verify_linux_arm64_host_accepts_linux_arm64_python313(machine: str) -> None:
    system, arch, py_ver = arm64_verifier.verify_linux_arm64_host(
        system="Linux",
        machine=machine,
        version_info=(3, 13),
    )
    assert system == "Linux"
    assert arch in {"aarch64", "arm64"}
    assert py_ver == "3.13"


@pytest.mark.parametrize(
    ("system", "machine", "version_info", "expected_fragment"),
    [
        ("Windows", "AMD64", (3, 13), "Expected Linux host"),
        ("Darwin", "arm64", (3, 13), "Expected Linux host"),
        ("Linux", "x86_64", (3, 13), "Expected ARM64 machine architecture"),
        ("Linux", "aarch64", (3, 12), "Expected Python 3.13+"),
    ],
)
def test_verify_linux_arm64_host_rejects_non_arm64_or_old_python(
    system: str,
    machine: str,
    version_info: tuple[int, int],
    expected_fragment: str,
) -> None:
    with pytest.raises(arm64_verifier.Arm64VerificationError, match=expected_fragment):
        arm64_verifier.verify_linux_arm64_host(
            system=system,
            machine=machine,
            version_info=version_info,
        )


def test_verify_runtime_components_succeeds_offline() -> None:
    results = arm64_verifier.verify_runtime_components()
    assert set(results.keys()) == {
        "fastapi",
        "argon2id",
        "cryptography_aes_gcm",
        "totp",
        "sqlalchemy",
        "psycopg",
    }
    assert "200" in results["fastapi"]
    assert f"{len(EXPECTED_HEAD_APP_TABLES)} PG tables compiled" in results["sqlalchemy"]
    assert "pq_impl=" in results["psycopg"]


def test_ci_workflow_runs_free_ubuntu_arm64_job_preserving_pg17_checks() -> None:
    content = WORKFLOW_PATH.read_text(encoding="utf-8")

    # Preserves existing PostgreSQL 17 job and security posture.
    assert "verify-backend-migrations:" in content
    assert "image: postgres:17" in content
    assert "python scripts/verify_ci_migrations.py" in content
    assert "python scripts/verify_ci_auth_concurrency.py" in content
    assert "contents: read" in content
    assert "persist-credentials: false" in content
    assert "secrets." not in content
    assert "continue-on-error" not in content

    # Adds standard free GitHub-hosted Linux ARM64 job for public repository.
    arm_section = content[content.index("verify-linux-arm64-runtime:") :]
    assert "runs-on: ubuntu-24.04-arm" in arm_section
    assert 'python-version: "3.13"' in arm_section
    assert "python -m pip install --no-cache-dir -r requirements-dev.txt" in arm_section
    assert "python -m pip check" in arm_section
    assert "python scripts/verify_ci_arm64_runtime.py" in arm_section
    assert "python -W error -m pytest -v" in arm_section
