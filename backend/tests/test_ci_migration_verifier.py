"""Offline unit tests for the GitHub Actions PostgreSQL 17 migration verifier safeguards."""

from __future__ import annotations

import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

from app.core.config import BACKEND_DIR
from scripts.verify_ci_migrations import (
    CI_PG_DATABASE,
    CI_PG_HOST,
    CI_PG_USER,
    EXPECTED_HEAD_APP_TABLES,
    EXPECTED_HEAD_BACKING_INDEXES,
    EXPECTED_HEAD_COLUMNS,
    EXPECTED_HEAD_CONSTRAINTS,
    EXPECTED_HEAD_EXPLICIT_INDEXES,
    EXPECTED_HEAD_REVISION,
    EXPECTED_HEAD_UPGRADED_TABLES,
    EXPECTED_UPGRADED_TABLES,
    SafetyGuardError,
    VerificationError,
    _normalize_pg_default,
    _normalize_pg_predicate,
    build_alembic_subprocess_env,
    build_ci_database_url,
    run_alembic,
    verify_downgraded_schema,
    verify_head_schema,
    verify_target_identity,
)


def _valid_ci_env() -> dict[str, str]:
    return {
        "GITHUB_ACTIONS": "true",
        "VIRALFLOW_ALLOW_CI_MIGRATION_TEST": "1",
        "VIRALFLOW_CI_PG_PORT": "54321",
        "VIRALFLOW_CI_PG_PASSWORD": "ephemeral-ci-password",
    }


def _mock_conn_with_results(results: list[object]) -> MagicMock:
    """Build a mock SQLAlchemy Connection returning sequential execute() results."""
    conn = MagicMock()
    side_effects = []
    for item in results:
        res = MagicMock()
        if isinstance(item, tuple):
            res.one.return_value = item
        else:
            res.all.return_value = item
        side_effects.append(res)
    conn.execute.side_effect = side_effects
    return conn


def test_verifier_module_is_outside_default_pytest_discovery() -> None:
    """Verifier script lives in backend/scripts/ so default pytest never runs it."""
    verifier_path = BACKEND_DIR / "scripts" / "verify_ci_migrations.py"
    assert verifier_path.is_file()
    assert not verifier_path.name.startswith("test_")
    assert verifier_path.parent.name != "tests"


@pytest.mark.parametrize("gh_value", [None, "", "false", "TRUE", "1"])
def test_build_ci_url_requires_github_actions_flag(gh_value: str | None) -> None:
    """Verifier refuses execution unless GITHUB_ACTIONS == 'true'."""
    env = _valid_ci_env()
    if gh_value is None:
        env.pop("GITHUB_ACTIONS")
    else:
        env["GITHUB_ACTIONS"] = gh_value

    with pytest.raises(SafetyGuardError, match="GITHUB_ACTIONS"):
        build_ci_database_url(env)


@pytest.mark.parametrize("opt_in", [None, "", "0", "true", "yes"])
def test_build_ci_url_requires_explicit_opt_in(opt_in: str | None) -> None:
    """Verifier refuses execution unless VIRALFLOW_ALLOW_CI_MIGRATION_TEST == '1'."""
    env = _valid_ci_env()
    if opt_in is None:
        env.pop("VIRALFLOW_ALLOW_CI_MIGRATION_TEST")
    else:
        env["VIRALFLOW_ALLOW_CI_MIGRATION_TEST"] = opt_in

    with pytest.raises(SafetyGuardError, match="VIRALFLOW_ALLOW_CI_MIGRATION_TEST"):
        build_ci_database_url(env)


def test_build_ci_url_refuses_inherited_database_url() -> None:
    """Verifier refuses to run when DATABASE_URL is already set in its environment."""
    env = _valid_ci_env()
    env["DATABASE_URL"] = "postgresql://user:FAKE_DEV_SECRET@db.example.invalid:5432/app?sslmode=require"

    with pytest.raises(SafetyGuardError, match="inherited DATABASE_URL") as exc_info:
        build_ci_database_url(env)

    assert "FAKE_DEV_SECRET" not in str(exc_info.value)


@pytest.mark.parametrize(
    "bad_port",
    ["", "   ", "0", "-1", "65536", "abc", "5432/neondb", "127.0.0.1:5432"],
)
def test_build_ci_url_validates_mapped_port(bad_port: str) -> None:
    """VIRALFLOW_CI_PG_PORT must be a strictly numeric TCP port in 1..65535."""
    env = _valid_ci_env()
    env["VIRALFLOW_CI_PG_PORT"] = bad_port

    with pytest.raises(SafetyGuardError, match="VIRALFLOW_CI_PG_PORT"):
        build_ci_database_url(env)


@pytest.mark.parametrize("bad_password", ["", "   ", "has space", " leading"])
def test_build_ci_url_validates_ephemeral_password_without_leaking(
    bad_password: str,
) -> None:
    """VIRALFLOW_CI_PG_PASSWORD must be non-empty without whitespace and never echoed."""
    env = _valid_ci_env()
    env["VIRALFLOW_CI_PG_PASSWORD"] = bad_password

    with pytest.raises(SafetyGuardError, match="VIRALFLOW_CI_PG_PASSWORD") as exc_info:
        build_ci_database_url(env)

    if bad_password.strip():
        assert bad_password not in str(exc_info.value)


def test_build_ci_url_constructs_fixed_loopback_disposable_url() -> None:
    """Valid CI inputs produce a fixed 127.0.0.1 Psycopg 3 URL for viralflow_ci_test."""
    url = build_ci_database_url(_valid_ci_env())
    assert url.drivername == "postgresql+psycopg"
    assert url.host == CI_PG_HOST == "127.0.0.1"
    assert url.port == 54321
    assert url.username == CI_PG_USER == "viralflow_ci_test"
    assert url.database == CI_PG_DATABASE == "viralflow_ci_test"
    assert url.password == "ephemeral-ci-password"


def test_build_alembic_subprocess_env_is_isolated_and_explicit() -> None:
    """Alembic subprocess env receives explicit CI URL and omits unrelated secrets."""
    url = build_ci_database_url(_valid_ci_env())
    noisy_env = {
        "PATH": "/usr/bin",
        "GEMINI_API_KEY": "FAKE_GEMINI_SECRET",
        "NEON_API_TOKEN": "FAKE_NEON_TOKEN",
        "DATABASE_URL": "postgresql://wrong:wrong@wrong.invalid/wrong?sslmode=require",
    }

    sub_env = build_alembic_subprocess_env(url, base_env=noisy_env)
    assert sub_env["PATH"] == "/usr/bin"
    assert sub_env["APP_ENV"] == "testing"
    assert sub_env["DEBUG"] == "false"
    assert sub_env["API_DOCS_ENABLED"] == "false"
    assert sub_env["GEMINI_API_KEY"] == ""
    assert "NEON_API_TOKEN" not in sub_env
    assert sub_env["DATABASE_URL"] == (
        "postgresql+psycopg://viralflow_ci_test:ephemeral-ci-password"
        "@127.0.0.1:54321/viralflow_ci_test"
    )


def test_verify_target_identity_accepts_clean_disposable_pg17() -> None:
    """Clean PostgreSQL 17 viralflow_ci_test target passes pre-flight verification."""
    conn = _mock_conn_with_results(
        [
            ("viralflow_ci_test", "viralflow_ci_test", 170004, "public"),
            [],
            [],
        ]
    )
    verify_target_identity(conn, require_empty_schema=True)
    assert conn.execute.call_count == 3


@pytest.mark.parametrize(
    ("identity_row", "expected_msg"),
    [
        (("neondb", "viralflow_ci_test", 170004, "public"), "Unexpected database target"),
        (("viralflow_dev", "viralflow_ci_test", 170004, "public"), "Unexpected database target"),
        (("viralflow_ci_test", "neondb_owner", 170004, "public"), "Unexpected database role"),
        (("viralflow_ci_test", "viralflow_ci_test", 160006, "public"), "PostgreSQL major version"),
        (("viralflow_ci_test", "viralflow_ci_test", 180000, "public"), "PostgreSQL major version"),
        (("viralflow_ci_test", "viralflow_ci_test", 170004, "custom"), "Unexpected active schema"),
    ],
)
def test_verify_target_identity_rejects_wrong_db_role_version_or_schema(
    identity_row: tuple[str, str, int, str],
    expected_msg: str,
) -> None:
    """Unexpected database, role, PostgreSQL version, or schema is refused immediately."""
    conn = _mock_conn_with_results([identity_row])
    with pytest.raises(SafetyGuardError, match=expected_msg):
        verify_target_identity(conn, require_empty_schema=True)


def test_verify_target_identity_refuses_unexpected_non_system_schemas() -> None:
    """Unexpected non-system schemas cause pre-flight verification to fail closed."""
    conn = _mock_conn_with_results(
        [
            ("viralflow_ci_test", "viralflow_ci_test", 170004, "public"),
            [("other_app_schema",)],
        ]
    )
    with pytest.raises(SafetyGuardError, match="Unexpected non-system schemas"):
        verify_target_identity(conn, require_empty_schema=True)


def test_verify_target_identity_refuses_non_empty_schema_before_ddl() -> None:
    """Pre-existing tables or views in public schema are refused before any DDL runs."""
    conn = _mock_conn_with_results(
        [
            ("viralflow_ci_test", "viralflow_ci_test", 170004, "public"),
            [],
            [("existing_user_data", "r")],
        ]
    )
    with pytest.raises(SafetyGuardError, match="Expected clean empty 'public' schema"):
        verify_target_identity(conn, require_empty_schema=True)


def test_verify_target_identity_before_downgrade_checks_exact_allowed_tables() -> None:
    """Downgrade revalidation accepts only the expected 5 tables and refuses extras."""
    valid_conn = _mock_conn_with_results(
        [
            ("viralflow_ci_test", "viralflow_ci_test", 170004, "public"),
            [],
            [(t, "r") for t in sorted(EXPECTED_UPGRADED_TABLES)],
        ]
    )
    verify_target_identity(
        valid_conn,
        require_empty_schema=False,
        allowed_tables=EXPECTED_UPGRADED_TABLES,
    )

    rogue_conn = _mock_conn_with_results(
        [
            ("viralflow_ci_test", "viralflow_ci_test", 170004, "public"),
            [],
            [(t, "r") for t in sorted((*EXPECTED_UPGRADED_TABLES, "unexpected_table"))],
        ]
    )
    with pytest.raises(SafetyGuardError, match="Unexpected table set"):
        verify_target_identity(
            rogue_conn,
            require_empty_schema=False,
            allowed_tables=EXPECTED_UPGRADED_TABLES,
        )


def test_run_alembic_redacts_password_on_failure() -> None:
    """Failed Alembic subprocess diagnostics redact the ephemeral CI password."""
    fake_result = subprocess.CompletedProcess(
        args=[sys.executable, "-m", "alembic", "check"],
        returncode=1,
        stdout="",
        stderr="error connecting with SECRET_CI_PW_999",
    )
    with patch("scripts.verify_ci_migrations.subprocess.run", return_value=fake_result):
        with pytest.raises(VerificationError) as exc_info:
            run_alembic(["check"], {}, password_to_redact="SECRET_CI_PW_999")

    assert "SECRET_CI_PW_999" not in str(exc_info.value)
    assert "***REDACTED***" in str(exc_info.value)


def test_verify_downgraded_schema_allows_empty_alembic_version_and_rejects_leftovers() -> None:
    """Downgrade verification allows an empty alembic_version table and rejects leftovers."""
    clean_conn = _mock_conn_with_results([[("alembic_version",)], [], []])
    verify_downgraded_schema(clean_conn)

    leftover_table_conn = _mock_conn_with_results([[("alembic_version",), ("users",)]])
    with pytest.raises(VerificationError, match="Application tables still exist"):
        verify_downgraded_schema(leftover_table_conn)

    leftover_index_conn = _mock_conn_with_results(
        [[("alembic_version",)], [("ux_users_email_lower",)]]
    )
    with pytest.raises(VerificationError, match="Application indexes still exist"):
        verify_downgraded_schema(leftover_index_conn)

    leftover_version_conn = _mock_conn_with_results(
        [[("alembic_version",)], [], [("c6706b1eb6ae",)]]
    )
    with pytest.raises(VerificationError, match="Expected empty alembic_version"):
        verify_downgraded_schema(leftover_version_conn)


def test_running_verifier_script_locally_fails_closed_without_skip() -> None:
    """Running verify_ci_migrations.py outside GitHub Actions fails closed (never skips)."""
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
    result = subprocess.run(
        [sys.executable, "scripts/verify_ci_migrations.py"],
        cwd=BACKEND_DIR,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "SafetyGuardError" in result.stderr
    assert "GITHUB_ACTIONS" in result.stderr


def test_verify_head_schema_specs_match_complete_ten_table_counts() -> None:
    """Head schema specification matches Base.metadata across all 10 tables, 96 cols, 62 constraints."""
    from sqlalchemy import (
        CheckConstraint,
        ForeignKeyConstraint,
        PrimaryKeyConstraint,
        UniqueConstraint,
    )

    from app.db.models import Base

    assert set(EXPECTED_HEAD_APP_TABLES) == set(Base.metadata.tables.keys())
    assert len(EXPECTED_HEAD_APP_TABLES) == 10
    assert sum(len(cols) for cols in EXPECTED_HEAD_COLUMNS.values()) == 96
    assert sum(len(cons) for cons in EXPECTED_HEAD_CONSTRAINTS.values()) == 62
    assert len(EXPECTED_HEAD_BACKING_INDEXES) == 18
    assert len(EXPECTED_HEAD_EXPLICIT_INDEXES) == 21

    # Cross-check every column name, constraint name, and explicit index name against Base.metadata.
    for table_name in EXPECTED_HEAD_APP_TABLES:
        orm_table = Base.metadata.tables[table_name]
        assert [c[0] for c in EXPECTED_HEAD_COLUMNS[table_name]] == list(orm_table.columns.keys())
        orm_cons = {
            c.name
            for c in orm_table.constraints
            if isinstance(
                c,
                (
                    PrimaryKeyConstraint,
                    ForeignKeyConstraint,
                    UniqueConstraint,
                    CheckConstraint,
                ),
            )
        }
        assert set(EXPECTED_HEAD_CONSTRAINTS[table_name].keys()) == orm_cons
    orm_explicit_indexes = {
        idx.name for t in Base.metadata.tables.values() for idx in t.indexes
    }
    assert set(EXPECTED_HEAD_EXPLICIT_INDEXES.keys()) == orm_explicit_indexes

    wrong_version_conn = _mock_conn_with_results([[("c6706b1eb6ae",)]])
    with pytest.raises(VerificationError, match=EXPECTED_HEAD_REVISION):
        verify_head_schema(wrong_version_conn)

    missing_table_conn = _mock_conn_with_results(
        [[(EXPECTED_HEAD_REVISION,)], [("alembic_version",), ("users",)]]
    )
    with pytest.raises(VerificationError, match="Expected application tables"):
        verify_head_schema(missing_table_conn)


def test_pg_default_and_predicate_normalizers() -> None:
    """PostgreSQL canonical text casts and outer parens normalize deterministically."""
    assert _normalize_pg_default("'draft'::text") == "'draft'"
    assert _normalize_pg_default("gen_random_uuid()") == "gen_random_uuid()"
    assert _normalize_pg_default(None) is None
    assert _normalize_pg_predicate("(status = 'active'::text)") == "status = 'active'"
    assert _normalize_pg_predicate("((status = 'active'::text))") == "status = 'active'"
    assert _normalize_pg_predicate(None) is None
