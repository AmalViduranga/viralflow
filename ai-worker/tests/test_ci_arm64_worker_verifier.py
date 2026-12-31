"""Offline unit and CI contract tests for VF-046 Linux ARM64 AI worker verification."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts import verify_ci_arm64_worker as arm64_worker

WORKER_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = WORKER_DIR.parent
SCRIPT_PATH = WORKER_DIR / "scripts" / "verify_ci_arm64_worker.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "backend-migrations.yml"


def test_arm64_worker_verifier_lives_outside_tests_directory() -> None:
    assert SCRIPT_PATH.is_file()
    assert "tests" not in SCRIPT_PATH.relative_to(WORKER_DIR).parts


@pytest.mark.parametrize("machine", ["aarch64", "arm64", "AARCH64"])
def test_verify_linux_arm64_host_accepts_linux_arm64_python313(machine: str) -> None:
    system, arch, py_ver = arm64_worker.verify_linux_arm64_host(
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
    with pytest.raises(arm64_worker.Arm64WorkerVerificationError, match=expected_fragment):
        arm64_worker.verify_linux_arm64_host(
            system=system,
            machine=machine,
            version_info=version_info,
        )


def test_verify_worker_runtime_components_succeeds_offline() -> None:
    results = arm64_worker.verify_worker_runtime_components()
    assert set(results.keys()) == {
        "shared_backend_package",
        "native_stack",
        "connection_pool_budget",
        "cli_smoke",
        "isolated_subprocess",
        "production_mock_lockout",
    }
    assert "pool_size=2, max_overflow=0, max=2" in results["connection_pool_budget"]
    assert "NDJSON round-trip" in results["isolated_subprocess"]


def test_ci_workflow_triggers_for_ai_worker_and_runs_amd64_and_arm64_worker_checks() -> None:
    content = WORKFLOW_PATH.read_text(encoding="utf-8")

    # Path filters cover ai-worker/** and shared backend packaging metadata.
    assert '"ai-worker/**"' in content
    assert '"backend/pyproject.toml"' in content
    assert "workflow_dispatch:" in content

    # Minimal permissions and zero secrets/bypass flags.
    assert "contents: read" in content
    assert "persist-credentials: false" in content
    assert "secrets." not in content
    assert "continue-on-error" not in content

    # Dedicated worker PG17 database provisioned with positive ownership marker (never reusing viralflow_ci_test).
    assert "viralflow_ci_pg17_vf046" in content
    assert "viralflow-disposable-pg17-test-db" in content
    assert "VF_DISPOSABLE_PG17_URL" in content
    assert "scripts/verify_worker_pg17.py" in content

    # Linux ARM64 job runs both backend and AI worker checks.
    arm_section = content[content.index("verify-linux-arm64-runtime:") :]
    assert "runs-on: ubuntu-24.04-arm" in arm_section
    assert "scripts/verify_ci_arm64_worker.py" in arm_section
    assert ".venv/bin/python -W error -m pytest -v" in arm_section
