"""Offline safeguard and contract tests for VF-039 PostgreSQL 17 job queue CI verifier.

Verifies that ``backend/scripts/verify_ci_job_queue_concurrency.py``:
- Lives outside ``backend/tests/`` so default offline pytest never requires PostgreSQL.
- Fails closed (non-zero exit, ``SafetyGuardError``) outside GitHub Actions,
  without explicit opt-in, or with an inherited ``DATABASE_URL``—never skips.
- Registers all 14 required VF-039 PostgreSQL 17 integration/concurrency scenarios
  and derives cleanup strictly from the registered head application tables.
- Authorizes destructive truncation only after target identity and initial table
  emptiness succeed, preserves primary errors when cleanup fails, and always
  disposes the SQLAlchemy engine.
- Is wired as a mandatory step in ``.github/workflows/backend-migrations.yml``.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.engine import URL

from scripts import verify_ci_job_queue_concurrency as verifier
from scripts.verify_ci_migrations import (
    EXPECTED_HEAD_APP_TABLES,
    SafetyGuardError,
    VerificationError,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
SCRIPT_PATH = BACKEND_DIR / "scripts" / "verify_ci_job_queue_concurrency.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "backend-migrations.yml"

EXPECTED_SCENARIO_NAMES: tuple[str, ...] = (
    "concurrent_claim_single_job_two_workers",
    "concurrent_claim_multiple_jobs_multiple_workers",
    "concurrent_identical_enqueue_idempotency",
    "concurrent_conflicting_enqueue_idempotency",
    "concurrent_enqueue_per_channel_capacity_boundary",
    "concurrent_enqueue_global_capacity_boundary",
    "concurrent_claim_per_channel_active_cap",
    "locked_candidate_row_does_not_block_other_channel",
    "channel_pause_and_archive_racing_with_claim",
    "job_expiring_during_lock_contention_not_claimed",
    "failed_attempt_insert_rolls_back_claim",
    "short_timeout_clamps_lease_expiry",
    "production_mode_excludes_previously_queued_mock_jobs",
    "fairness_priority_aging_and_deterministic_tie_breaking",
)


def _minimal_subprocess_env(overrides: dict[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "SYSTEMROOT", "PATHEXT", "TMP", "TEMP", "PYTHONUTF8", "VIRTUAL_ENV"):
        if key in os.environ:
            env[key] = os.environ[key]
    if overrides:
        env.update(overrides)
    return env


def test_job_queue_concurrency_verifier_lives_outside_pytest_tests_directory() -> None:
    assert SCRIPT_PATH.is_file()
    assert "tests" not in SCRIPT_PATH.relative_to(BACKEND_DIR).parts


@pytest.mark.parametrize(
    ("env_overrides", "expected_fragment"),
    [
        ({}, "GITHUB_ACTIONS must be 'true'"),
        ({"GITHUB_ACTIONS": "true"}, "VIRALFLOW_ALLOW_CI_MIGRATION_TEST must be '1'"),
        (
            {
                "GITHUB_ACTIONS": "true",
                "VIRALFLOW_ALLOW_CI_MIGRATION_TEST": "1",
                "DATABASE_URL": "postgresql+psycopg://user:pass@remote.example/db",
                "VIRALFLOW_CI_PG_PORT": "5432",
                "VIRALFLOW_CI_PG_PASSWORD": "ephemeral_ci_password",
            },
            "inherited DATABASE_URL must not be set",
        ),
    ],
)
def test_job_queue_concurrency_verifier_fails_closed_outside_ci_never_skips(
    env_overrides: dict[str, str],
    expected_fragment: str,
) -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH)],
        cwd=BACKEND_DIR,
        env=_minimal_subprocess_env(env_overrides),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "SafetyGuardError" in combined
    assert expected_fragment in combined


def test_job_queue_scenario_registry_covers_all_14_required_vf039_scenarios() -> None:
    names = tuple(name for name, _ in verifier.SCENARIOS)
    assert names == EXPECTED_SCENARIO_NAMES
    assert len(set(names)) == 14
    for name, fn in verifier.SCENARIOS:
        assert callable(fn), f"Scenario {name!r} must be callable."


def test_job_queue_truncate_statement_targets_only_expected_head_app_tables() -> None:
    sql = verifier._TRUNCATE_TABLES_SQL
    assert sql.startswith("TRUNCATE TABLE ")
    listed_tables = [t.strip() for t in sql.removeprefix("TRUNCATE TABLE ").split(",")]
    assert set(listed_tables) == set(EXPECTED_HEAD_APP_TABLES)
    assert len(listed_tables) == len(EXPECTED_HEAD_APP_TABLES)
    assert "alembic_version" not in listed_tables


def test_ci_workflow_executes_job_queue_concurrency_verifier_in_order() -> None:
    content = WORKFLOW_PATH.read_text(encoding="utf-8")

    assert "feature/job-queue-ai-worker" in content
    assert "image: postgres:17" in content
    assert "contents: read" in content
    assert "persist-credentials: false" in content
    assert "secrets." not in content
    assert "continue-on-error" not in content

    offline_pos = content.index("python -W error -m pytest -v")
    migration_pos = content.index("python scripts/verify_ci_migrations.py")
    auth_pos = content.index("python scripts/verify_ci_auth_concurrency.py")
    queue_pos = content.index("python scripts/verify_ci_job_queue_concurrency.py")
    assert offline_pos < migration_pos < auth_pos < queue_pos


def _mock_engine_and_url() -> tuple[MagicMock, URL]:
    mock_conn = MagicMock()
    mock_connect_cm = MagicMock()
    mock_connect_cm.__enter__.return_value = mock_conn
    mock_connect_cm.__exit__.return_value = False

    mock_engine = MagicMock()
    mock_engine.connect.return_value = mock_connect_cm
    dummy_url = URL.create(
        drivername="postgresql+psycopg",
        username="viralflow_ci_test",
        password="synthetic_ephemeral_pw",
        host="127.0.0.1",
        port=5432,
        database="viralflow_ci_test",
    )
    return mock_engine, dummy_url


def test_identity_verification_failure_never_truncates_and_disposes_engine() -> None:
    mock_engine, dummy_url = _mock_engine_and_url()
    with (
        patch.object(verifier, "build_ci_database_url", return_value=dummy_url),
        patch.object(verifier, "create_engine", return_value=mock_engine),
        patch.object(
            verifier,
            "verify_target_identity",
            side_effect=SafetyGuardError("Unexpected database target 'prod'."),
        ),
        patch.object(verifier, "_verify_all_app_tables_empty") as mock_empty_check,
        patch.object(verifier, "_truncate_app_tables") as mock_truncate,
    ):
        with pytest.raises(SafetyGuardError, match="Unexpected database target"):
            verifier.main()

    mock_empty_check.assert_not_called()
    mock_truncate.assert_not_called()
    mock_engine.dispose.assert_called_once()


def test_non_empty_target_never_truncates_and_disposes_engine() -> None:
    mock_engine, dummy_url = _mock_engine_and_url()
    with (
        patch.object(verifier, "build_ci_database_url", return_value=dummy_url),
        patch.object(verifier, "create_engine", return_value=mock_engine),
        patch.object(verifier, "verify_target_identity"),
        patch.object(
            verifier,
            "_verify_all_app_tables_empty",
            side_effect=VerificationError("Expected 0 rows in 'jobs', found 1."),
        ),
        patch.object(verifier, "_truncate_app_tables") as mock_truncate,
    ):
        with pytest.raises(VerificationError, match="Expected 0 rows in 'jobs'"):
            verifier.main()

    mock_truncate.assert_not_called()
    mock_engine.dispose.assert_called_once()


def test_authorized_scenario_failure_runs_cleanup_and_preserves_primary_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    mock_engine, dummy_url = _mock_engine_and_url()

    def _failing_scenario(_eng: object, _fac: object) -> None:
        raise VerificationError("Primary queue scenario failure.")

    truncate_calls = 0

    def _truncate_fails_on_cleanup(_eng: object) -> None:
        nonlocal truncate_calls
        truncate_calls += 1
        if truncate_calls == 2:
            raise RuntimeError("cleanup connection dropped")

    with (
        patch.object(verifier, "build_ci_database_url", return_value=dummy_url),
        patch.object(verifier, "create_engine", return_value=mock_engine),
        patch.object(verifier, "verify_target_identity"),
        patch.object(verifier, "_verify_all_app_tables_empty"),
        patch.object(verifier, "SCENARIOS", (("failing_case", _failing_scenario),)),
        patch.object(
            verifier, "_truncate_app_tables", side_effect=_truncate_fails_on_cleanup
        ),
    ):
        with pytest.raises(VerificationError, match="Primary queue scenario failure") as exc_info:
            verifier.main()

    assert truncate_calls == 2
    assert any(
        "Post-run cleanup also failed: RuntimeError" in note
        for note in getattr(exc_info.value, "__notes__", [])
    )
    assert "RuntimeError" in capsys.readouterr().err
    mock_engine.dispose.assert_called_once()
