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

import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session, sessionmaker

from app.jobs.contracts import QueuePolicyConfig
from app.jobs.policies import DEFAULT_JOB_TYPE_REGISTRY
from app.models.channel import Channel
from app.models.channel_settings import ChannelSettings
from app.models.user import User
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
    "worker_heartbeat_atomic_upsert_and_stale_threshold",
    "recovery_vs_late_worker_completion",
    "renewal_vs_lease_expiration",
    "cancellation_vs_successful_completion",
    "concurrent_identical_manual_retries",
    "concurrent_recovery_sweeps",
    "archive_vs_atomic_job_claiming",
    "expiration_during_lock_contention",
    "job_and_attempt_rollback_on_forced_failure",
    "retention_cleanup_with_linked_retry_chains",
    "identity_map_freshness_under_for_update",
    "least_privilege_worker_role_verification",
    "retry_lineage_composite_fk_and_self_retry_rejection",
    "concurrent_unique_running_attempt_enforcement",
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


def test_job_queue_scenario_registry_covers_all_28_required_vf039_to_vf046_scenarios() -> None:
    names = tuple(name for name, _ in verifier.SCENARIOS)
    assert names == EXPECTED_SCENARIO_NAMES
    assert len(set(names)) == 28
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
    assert '"ai-worker/**"' in content
    assert '"backend/pyproject.toml"' in content
    assert "image: postgres:17" in content
    assert "contents: read" in content
    assert "persist-credentials: false" in content
    assert "secrets." not in content
    assert "continue-on-error" not in content

    offline_pos = content.index("python -W error -m pytest -v")
    migration_pos = content.index("python scripts/verify_ci_migrations.py")
    auth_pos = content.index("python scripts/verify_ci_auth_concurrency.py")
    queue_pos = content.index("python scripts/verify_ci_job_queue_concurrency.py")
    worker_pg17_pos = content.index("scripts/verify_worker_pg17.py")
    assert offline_pos < migration_pos < auth_pos < queue_pos < worker_pg17_pos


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


def test_seed_owner_and_channels_populates_all_required_not_null_columns() -> None:
    """Regression test for CI Run #31: _seed_owner_and_channels populates non-null categories."""
    orig_bind = postgresql.ARRAY.bind_processor
    orig_result = postgresql.ARRAY.result_processor

    def _patched_bind(self: postgresql.ARRAY[object], dialect: object) -> object:
        if getattr(dialect, "name", "") == "sqlite":
            return lambda value: json.dumps(list(value)) if value is not None else None
        return orig_bind(self, dialect)

    def _patched_result(
        self: postgresql.ARRAY[object], dialect: object, coltype: object
    ) -> object:
        if getattr(dialect, "name", "") == "sqlite":
            return lambda value: json.loads(value) if isinstance(value, str) else value
        return orig_result(self, dialect, coltype)

    engine = create_engine("sqlite:///:memory:")
    event.listen(
        engine,
        "connect",
        lambda dbapi_conn, _record: dbapi_conn.execute("PRAGMA foreign_keys = ON"),
    )
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE users (
                        id CHAR(32) PRIMARY KEY,
                        email TEXT NOT NULL UNIQUE,
                        password_hash TEXT NOT NULL,
                        is_active BOOLEAN NOT NULL DEFAULT 1,
                        last_login_at DATETIME,
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE channels (
                        id CHAR(32) PRIMARY KEY,
                        owner_id CHAR(32) NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                        slug TEXT NOT NULL UNIQUE,
                        display_name TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'draft',
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        description TEXT,
                        branding_config JSON NOT NULL DEFAULT '{}',
                        activated_at DATETIME,
                        paused_at DATETIME,
                        archived_at DATETIME,
                        version INTEGER NOT NULL DEFAULT 1
                    )
                    """
                )
            )
            # Mirrors PostgreSQL NOT NULL with NO default on categories!
            conn.execute(
                text(
                    """
                    CREATE TABLE channel_settings (
                        channel_id CHAR(32) PRIMARY KEY REFERENCES channels(id) ON DELETE RESTRICT,
                        language TEXT NOT NULL DEFAULT 'en',
                        timezone TEXT NOT NULL DEFAULT 'Asia/Colombo',
                        categories JSON NOT NULL,
                        daily_target INTEGER NOT NULL DEFAULT 2,
                        time_windows JSON NOT NULL DEFAULT '[]',
                        retention_hours INTEGER NOT NULL DEFAULT 24,
                        auto_publish BOOLEAN NOT NULL DEFAULT 0,
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        target_regions JSON NOT NULL DEFAULT '["US"]',
                        custom_niches JSON NOT NULL DEFAULT '[]',
                        automation_mode TEXT NOT NULL DEFAULT 'manual',
                        auto_generate BOOLEAN NOT NULL DEFAULT 0,
                        require_manual_review BOOLEAN NOT NULL DEFAULT 1,
                        daily_generation_limit INTEGER NOT NULL DEFAULT 3,
                        min_duration_seconds INTEGER NOT NULL DEFAULT 20,
                        target_duration_seconds INTEGER NOT NULL DEFAULT 35,
                        max_duration_seconds INTEGER NOT NULL DEFAULT 55,
                        schedule_optimization_enabled BOOLEAN NOT NULL DEFAULT 0,
                        content_preferences JSON NOT NULL DEFAULT '{}',
                        media_preferences JSON NOT NULL DEFAULT '{}',
                        version INTEGER NOT NULL DEFAULT 1
                    )
                    """
                )
            )

        factory = sessionmaker(bind=engine, class_=Session, autoflush=False, expire_on_commit=False)
        with (
            patch.object(postgresql.ARRAY, "bind_processor", _patched_bind),
            patch.object(postgresql.ARRAY, "result_processor", _patched_result),
        ):
            owner_id, ch_ids = verifier._seed_owner_and_channels(
                factory, slugs=("ci-reg-ch1", "ci-reg-ch2")
            )
            with factory() as db:
                owner = db.get(User, owner_id)
                assert owner is not None
                for cid in ch_ids:
                    channel = db.get(Channel, cid)
                    settings = db.get(ChannelSettings, cid)
                    assert channel is not None and settings is not None
                    assert isinstance(settings.categories, list) and len(settings.categories) >= 1
                    # Verify every non-nullable ORM column on ChannelSettings is populated.
                    for col in ChannelSettings.__table__.columns:
                        if not col.nullable:
                            assert getattr(settings, col.name) is not None, (
                                f"ChannelSettings.{col.name} must not be None."
                            )
    finally:
        engine.dispose()


def test_verifier_payloads_and_production_registry_validate_strictly() -> None:
    """Regression test: verifier payloads and Scenario 13 registry pass strict validation."""
    dev_policy = QueuePolicyConfig(app_env="development", enable_mock_jobs=True)
    prod_policy = QueuePolicyConfig(app_env="production", enable_mock_jobs=False)

    # Validate Scenario 3 & 4 mock_noop payloads against DEFAULT_JOB_TYPE_REGISTRY.
    for payload in ({"label": "identical"}, {"label": "payload-a"}, {"label": "payload-b"}):
        spec, canonical = DEFAULT_JOB_TYPE_REGISTRY.validate_for_enqueue(
            job_type="mock_noop",
            raw_payload=payload,
            max_attempts=3,
            timeout_seconds=300,
            policy=dev_policy,
        )
        assert spec.job_type == "mock_noop"
        assert canonical == payload

    # Validate Scenario 13 custom registry builds cleanly and accepts content_plan_v1
    # with default EnqueueJobCommand timeout_seconds=300 in prod.
    prod_registry = verifier._build_production_test_registry()
    assert prod_registry.is_registered("mock_noop")
    assert prod_registry.is_registered("content_plan_v1")
    spec_real, canonical_real = prod_registry.validate_for_enqueue(
        job_type="content_plan_v1",
        raw_payload={"topic": "prod-check"},
        max_attempts=3,
        timeout_seconds=300,
        policy=prod_policy,
    )
    assert spec_real.job_type == "content_plan_v1"
    assert canonical_real == {"topic": "prod-check"}

    # Validate Scenario 6 capacity configuration satisfies QueuePolicyConfig bounds.
    s6_repo = verifier._make_dev_repo(max_queued_per_channel=5, max_queued_global=6)
    assert s6_repo._policy.max_queued_per_channel == 5
    assert s6_repo._policy.max_queued_global == 6
