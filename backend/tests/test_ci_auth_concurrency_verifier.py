"""Offline safeguard and contract tests for VF-015 PostgreSQL 17 CI concurrency verifier.

Verifies that ``backend/scripts/verify_ci_auth_concurrency.py``:
- Lives outside ``backend/tests/`` so default offline pytest never requires PostgreSQL.
- Fails closed (non-zero exit, ``SafetyGuardError``) outside GitHub Actions,
  without explicit opt-in, or with an inherited ``DATABASE_URL``—never skips.
- Registers all 12 required PostgreSQL 17 auth integration/concurrency scenarios
  and derives cleanup strictly from the 10 expected head application tables.
- Is wired as a mandatory step in ``.github/workflows/backend-migrations.yml``
  alongside offline ``pytest -W error`` and ``verify_ci_migrations.py`` without
  weakening least-privilege permissions or existing checks.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.engine import URL

from scripts import verify_ci_auth_concurrency as verifier
from scripts.verify_ci_migrations import (
    EXPECTED_HEAD_APP_TABLES,
    SafetyGuardError,
    VerificationError,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
SCRIPT_PATH = BACKEND_DIR / "scripts" / "verify_ci_auth_concurrency.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "backend-migrations.yml"

EXPECTED_SCENARIO_NAMES: tuple[str, ...] = (
    "schema_and_migration_consistency",
    "concurrent_session_validation_revocation_and_rotation",
    "password_change_racing_with_login",
    "concurrent_mfa_challenge_consumption",
    "concurrent_totp_replay_and_recovery_double_redemption",
    "recovery_regeneration_vs_session_revocation",
    "concurrent_rate_limit_failure_increments",
    "rate_limit_cooldowns_and_window_boundaries",
    "rate_limit_reset_racing_with_failures",
    "rate_limit_cleanup_racing_with_active_bucket",
    "channel_ownership_isolation",
    "transaction_rollback_and_db_constraints",
    "concurrent_channel_slug_and_version_conflicts",
    "concurrent_channel_settings_and_archive_races",
    "concurrent_schedule_automation_and_archive_races",
    "concurrent_destination_creation_and_version_conflicts",
)


def _minimal_subprocess_env(overrides: dict[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "SYSTEMROOT", "PATHEXT", "TMP", "TEMP", "PYTHONUTF8", "VIRTUAL_ENV"):
        if key in os.environ:
            env[key] = os.environ[key]
    if overrides:
        env.update(overrides)
    return env


def test_concurrency_verifier_lives_outside_pytest_tests_directory() -> None:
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
def test_concurrency_verifier_fails_closed_outside_ci_never_skips(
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


def test_scenario_registry_covers_all_required_vf015_concurrency_areas() -> None:
    names = tuple(name for name, _ in verifier.SCENARIOS)
    assert names == EXPECTED_SCENARIO_NAMES
    assert len(set(names)) == len(EXPECTED_SCENARIO_NAMES)
    for name, fn in verifier.SCENARIOS:
        assert callable(fn), f"Scenario {name!r} must be callable."


def test_truncate_statement_targets_only_expected_head_app_tables() -> None:
    sql = verifier._TRUNCATE_TABLES_SQL
    assert sql.startswith("TRUNCATE TABLE ")
    listed_tables = [t.strip() for t in sql.removeprefix("TRUNCATE TABLE ").split(",")]
    assert set(listed_tables) == set(EXPECTED_HEAD_APP_TABLES)
    assert len(listed_tables) == len(EXPECTED_HEAD_APP_TABLES)
    assert "alembic_version" not in listed_tables


def test_ci_workflow_executes_offline_tests_migrations_and_concurrency_without_skip() -> None:
    content = WORKFLOW_PATH.read_text(encoding="utf-8")

    # Preserves branch triggers and disposable PostgreSQL 17 service.
    assert "feature/authentication-access-control" in content
    assert "image: postgres:17" in content

    # Preserves least-privilege security posture and zero repository secrets.
    assert "contents: read" in content
    assert "persist-credentials: false" in content
    assert "secrets." not in content
    assert "continue-on-error" not in content

    # Executes all three mandatory verification layers in order.
    offline_pos = content.index("python -W error -m pytest -v")
    migration_pos = content.index("python scripts/verify_ci_migrations.py")
    concurrency_pos = content.index("python scripts/verify_ci_auth_concurrency.py")
    assert offline_pos < migration_pos < concurrency_pos


def test_verifier_helper_invariants_and_factories() -> None:
    verifier._assert(True, "should pass")
    with pytest.raises(VerificationError, match="boom"):
        verifier._assert(False, "boom")

    mfa = verifier._make_mfa_service()
    assert mfa.issuer == "ViralFlow-CI"

    rl = verifier._make_rate_limit_service()
    assert rl.config.free_failures == 5
    assert rl.config.cooldown_steps_seconds == (30, 60, 300, 900)

    # build_ci_database_url remains fail-closed if invoked directly with empty env.
    with pytest.raises(SafetyGuardError):
        verifier.build_ci_database_url({})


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
            side_effect=VerificationError("Expected 0 rows in 'users', found 1."),
        ),
        patch.object(verifier, "_truncate_app_tables") as mock_truncate,
    ):
        with pytest.raises(VerificationError, match="Expected 0 rows in 'users'"):
            verifier.main()

    mock_truncate.assert_not_called()
    mock_engine.dispose.assert_called_once()


def test_authorized_scenario_failure_runs_cleanup_and_disposes_engine() -> None:
    mock_engine, dummy_url = _mock_engine_and_url()

    def _failing_scenario(_eng: object, _fac: object) -> None:
        raise VerificationError("Synthetic concurrency assertion failed.")

    with (
        patch.object(verifier, "build_ci_database_url", return_value=dummy_url),
        patch.object(verifier, "create_engine", return_value=mock_engine),
        patch.object(verifier, "verify_target_identity"),
        patch.object(verifier, "_verify_all_app_tables_empty"),
        patch.object(verifier, "SCENARIOS", (("failing_case", _failing_scenario),)),
        patch.object(verifier, "_truncate_app_tables") as mock_truncate,
    ):
        with pytest.raises(VerificationError, match="Synthetic concurrency assertion failed"):
            verifier.main()

    # Called once before the scenario and once in finally cleanup.
    assert mock_truncate.call_count == 2
    mock_engine.dispose.assert_called_once()


def test_authorized_scenario_failure_preserves_original_error_when_cleanup_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    mock_engine, dummy_url = _mock_engine_and_url()

    def _failing_scenario(_eng: object, _fac: object) -> None:
        raise VerificationError("Primary scenario failure.")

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
        with pytest.raises(VerificationError, match="Primary scenario failure") as exc_info:
            verifier.main()

    assert truncate_calls == 2
    assert any(
        "Post-run cleanup also failed: RuntimeError" in note
        for note in getattr(exc_info.value, "__notes__", [])
    )
    assert "RuntimeError" in capsys.readouterr().err
    mock_engine.dispose.assert_called_once()


def test_cleanup_failure_after_passing_scenarios_never_returns_success() -> None:
    mock_engine, dummy_url = _mock_engine_and_url()
    truncate_calls = 0

    def _truncate_fails_at_end(_eng: object) -> None:
        nonlocal truncate_calls
        truncate_calls += 1
        if truncate_calls == 2:
            raise RuntimeError("final truncate failed")

    with (
        patch.object(verifier, "build_ci_database_url", return_value=dummy_url),
        patch.object(verifier, "create_engine", return_value=mock_engine),
        patch.object(verifier, "verify_target_identity"),
        patch.object(verifier, "_verify_all_app_tables_empty"),
        patch.object(verifier, "SCENARIOS", (("passing_case", lambda _e, _f: None),)),
        patch.object(
            verifier, "_truncate_app_tables", side_effect=_truncate_fails_at_end
        ),
    ):
        with pytest.raises(RuntimeError, match="final truncate failed"):
            verifier.main()

    assert truncate_calls == 2
    mock_engine.dispose.assert_called_once()
