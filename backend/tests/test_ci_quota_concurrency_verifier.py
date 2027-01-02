"""Offline unit tests for the PostgreSQL 17 shared quota concurrency CI verifier (VF-049/VF-049A)."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from app.core.config import BACKEND_DIR
from scripts import verify_ci_quota_concurrency as verifier
from scripts.verify_ci_migrations import EXPECTED_HEAD_APP_TABLES, SafetyGuardError

WORKFLOW_PATH = BACKEND_DIR.parent / ".github" / "workflows" / "backend-migrations.yml"

EXPECTED_REQUIRED_SCENARIO_NAMES: frozenset[str] = frozenset(
    {
        "01_two_workers_race_for_last_slot",
        "02_multiple_workers_compete_for_shared_cap",
        "03_different_models_share_provider_global_limit",
        "04_channels_share_global_limit_and_fairness",
        "05_concurrent_identical_requests_idempotent",
        "06_failed_multi_metric_no_partial_rows",
        "07_opposite_metric_order_no_deadlock",
        "08_dispatch_marker_survives_connection_loss",
        "09_stale_dispatching_becomes_unknown_counted",
        "10_released_reservation_returns_capacity",
        "11_confirm_racing_cleanup_preserves_usage",
        "12_concurrent_dispatch_no_duplicate_send",
        "13_delayed_dispatch_rolling_limit",
        "14_calendar_rollover_day2_cap",
        "15_job_attempt_deletion_preserves_quota",
        "16_provider_cooldowns_visible_across_workers",
        "17_zero_budget_omission_rejection",
        "18_mandatory_global_metric_enforcement",
        "19_manual_dispatch_transaction_rejection",
        "20_midnight_rollover_lock_order_regression",
        "21_atomic_multi_metric_stale_cleanup",
        "22_locked_sibling_row_during_cleanup",
        "23_two_concurrent_sweepers",
        "24_cross_model_http_402_blocking",
        "25_long_retry_after_preservation_across_workers",
        "26_concurrent_physical_attempt_rekeying",
        "27_default_session_transaction_release",
        "28_confirmation_racing_against_fresh_reservations",
        "29_disabled_provider_after_initial_reservation",
        "30_conflicting_retry_identity_under_simultaneous_requests",
        "31_mixed_provider_timeout_starvation_prevention",
        "32_corrupt_persisted_cooldown_and_billing_state_fails_closed",
    }
)


def test_quota_concurrency_verifier_lives_outside_pytest_discovery() -> None:
    script_path = BACKEND_DIR / "scripts" / "verify_ci_quota_concurrency.py"
    assert script_path.is_file()
    assert not script_path.name.startswith("test_")
    assert script_path.parent.name == "scripts"


def test_quota_concurrency_verifier_fails_closed_locally() -> None:
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "GITHUB_ACTIONS",
            "VIRALFLOW_ALLOW_CI_MIGRATION_TEST",
            "VIRALFLOW_CI_PG_PORT",
            "VIRALFLOW_CI_PG_PASSWORD",
            "DATABASE_URL",
        }
    }
    proc = subprocess.run(
        [sys.executable, "scripts/verify_ci_quota_concurrency.py"],
        cwd=BACKEND_DIR,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "SafetyGuardError" in proc.stderr
    assert "GITHUB_ACTIONS" in proc.stderr

    with pytest.raises(SafetyGuardError):
        verifier.build_ci_database_url({})


def test_quota_verifier_registers_all_required_scenarios_and_truncate_tables() -> None:
    names = [name for name, _fn in verifier.SCENARIOS]
    assert len(names) == len(set(names)), "Scenario names must be unique."
    assert len(names) >= 32
    missing = EXPECTED_REQUIRED_SCENARIO_NAMES - set(names)
    assert not missing, f"Missing required PostgreSQL 17 quota scenarios: {sorted(missing)}"
    for name, fn in verifier.SCENARIOS:
        assert callable(fn), f"Scenario {name!r} must be callable."

    sql = verifier._TRUNCATE_TABLES_SQL
    assert sql.startswith("TRUNCATE TABLE ")
    listed = [t.strip() for t in sql.removeprefix("TRUNCATE TABLE ").split(",")]
    assert set(listed) == set(EXPECTED_HEAD_APP_TABLES)
    assert len(listed) == len(EXPECTED_HEAD_APP_TABLES)
    assert "alembic_version" not in listed


def test_ci_workflow_executes_quota_concurrency_verifier_in_order() -> None:
    content = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert '"feature/**"' in content
    assert "contents: read" in content
    assert "persist-credentials: false" in content
    assert "secrets." not in content
    assert "continue-on-error" not in content

    offline_pos = content.index("python -W error -m pytest -v")
    migration_pos = content.index("python scripts/verify_ci_migrations.py")
    auth_pos = content.index("python scripts/verify_ci_auth_concurrency.py")
    queue_pos = content.index("python scripts/verify_ci_job_queue_concurrency.py")
    quota_pos = content.index("python scripts/verify_ci_quota_concurrency.py")
    worker_pg17_pos = content.index("scripts/verify_worker_pg17.py")
    assert offline_pos < migration_pos < auth_pos < queue_pos < quota_pos < worker_pg17_pos
