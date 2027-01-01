"""Offline unit tests for the GitHub Actions PostgreSQL 17 migration verifier safeguards."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import os
import subprocess
import sys
import uuid
from unittest.mock import MagicMock, patch

import psycopg
import pytest
from sqlalchemy import Connection, create_engine, event, text
from sqlalchemy.exc import IntegrityError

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
    EXPECTED_REVISION,
    EXPECTED_UPGRADED_TABLES,
    SafetyGuardError,
    VerificationError,
    _expect_pg_error,
    _normalize_pg_default,
    _normalize_pg_predicate,
    build_alembic_subprocess_env,
    build_ci_database_url,
    run_alembic,
    verify_downgraded_schema,
    verify_head_runtime_constraints,
    verify_head_schema,
    verify_multi_user_precheck,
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


def test_verify_head_schema_specs_match_complete_head_table_counts() -> None:
    """Head schema specification matches Base.metadata across all 19 tables, 304 cols, 246 constraints."""
    from sqlalchemy import (
        CheckConstraint,
        ForeignKeyConstraint,
        PrimaryKeyConstraint,
        UniqueConstraint,
    )

    from app.db.models import Base

    assert set(EXPECTED_HEAD_APP_TABLES) == set(Base.metadata.tables.keys())
    assert len(EXPECTED_HEAD_APP_TABLES) == 19
    assert sum(len(cols) for cols in EXPECTED_HEAD_COLUMNS.values()) == 304
    assert sum(len(cons) for cons in EXPECTED_HEAD_CONSTRAINTS.values()) == 246
    assert len(EXPECTED_HEAD_BACKING_INDEXES) == 39
    assert len(EXPECTED_HEAD_EXPLICIT_INDEXES) == 53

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


def test_expect_pg_error_strictly_enforces_sqlstate_and_constraint_name() -> None:
    """_expect_pg_error rejects mismatched SQLSTATEs (e.g. 23505 vs 23503) or constraint names."""

    class _FakeDiag:
        def __init__(self, constraint_name: str) -> None:
            self.constraint_name = constraint_name

    class _FakePgError(psycopg.errors.Error):
        def __init__(self, sqlstate: str, constraint_name: str) -> None:
            self._sqlstate = sqlstate
            self._diag = _FakeDiag(constraint_name)

        @property
        def sqlstate(self) -> str:
            return self._sqlstate

        @property
        def diag(self) -> _FakeDiag:
            return self._diag

    def _conn_raising(sqlstate: str, constraint_name: str) -> MagicMock:
        conn = MagicMock()
        conn.begin_nested.return_value.__enter__.return_value = MagicMock()
        conn.execute.side_effect = IntegrityError(
            "INSERT ...", {}, _FakePgError(sqlstate, constraint_name)
        )
        return conn

    # Exact match succeeds.
    _expect_pg_error(
        _conn_raising("23503", "fk_auth_totp_credentials_enrollment_challenge"),
        "INSERT INTO auth_totp_credentials ...",
        {},
        expected_sqlstate="23503",
        expected_constraint="fk_auth_totp_credentials_enrollment_challenge",
        case_name="exact fk match",
    )

    # Wrong SQLSTATE (23505 instead of 23503) fails strictly.
    with pytest.raises(VerificationError, match="expected SQLSTATE 23503, got 23505"):
        _expect_pg_error(
            _conn_raising("23505", "ux_auth_totp_credentials_user_pending"),
            "INSERT INTO auth_totp_credentials ...",
            {},
            expected_sqlstate="23503",
            expected_constraint="fk_auth_totp_credentials_enrollment_challenge",
            case_name="sqlstate mismatch",
        )

    # Wrong constraint name with matching SQLSTATE fails strictly.
    with pytest.raises(VerificationError, match="expected constraint/index 'ux_auth_totp_credentials_user_active'"):
        _expect_pg_error(
            _conn_raising("23505", "ux_auth_totp_credentials_user_pending"),
            "INSERT INTO auth_totp_credentials ...",
            {},
            expected_sqlstate="23505",
            expected_constraint="ux_auth_totp_credentials_user_active",
            case_name="constraint mismatch",
        )


def test_verify_multi_user_precheck_cleans_only_captured_synthetic_ids() -> None:
    """verify_multi_user_precheck deletes only its own inserted IDs on both success and failure."""
    engine = create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE users ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "email TEXT NOT NULL, "
                    "password_hash TEXT NOT NULL)"
                )
            )
            conn.execute(text("CREATE TABLE alembic_version (version_num TEXT NOT NULL)"))
            conn.execute(
                text("INSERT INTO alembic_version (version_num) VALUES (:rev)"),
                {"rev": EXPECTED_REVISION},
            )
            preexisting_id = conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('preexisting@example.invalid', 'keep-me') RETURNING id"
                )
            ).scalar_one()

        # 1. Normal expected failure from upgrade head -> preserves preexisting row, removes only synthetic 2.
        expected_fail = subprocess.CompletedProcess(
            args=[sys.executable, "-m", "alembic", "upgrade", "head"],
            returncode=1,
            stdout="",
            stderr=(
                "Cannot enforce single-administrator invariant (ux_users_single_admin): "
                "existing user data was not modified."
            ),
        )
        with patch("scripts.verify_ci_migrations.subprocess.run", return_value=expected_fail):
            verify_multi_user_precheck(engine, {}, password_to_redact="ci-secret")

        with engine.connect() as conn:
            remaining = conn.execute(text("SELECT id, email FROM users")).all()
        assert remaining == [(preexisting_id, "preexisting@example.invalid")]

        # 2. Even when assertion fails (unexpected returncode=0), finally still cleans only synthetic IDs.
        unexpected_ok = subprocess.CompletedProcess(
            args=[sys.executable, "-m", "alembic", "upgrade", "head"],
            returncode=0,
            stdout="ok",
            stderr="",
        )
        with patch("scripts.verify_ci_migrations.subprocess.run", return_value=unexpected_ok):
            with pytest.raises(VerificationError, match="Expected upgrade head to fail"):
                verify_multi_user_precheck(engine, {}, password_to_redact="ci-secret")

        with engine.connect() as conn:
            remaining_after_err = conn.execute(text("SELECT id, email FROM users")).all()
        assert remaining_after_err == [(preexisting_id, "preexisting@example.invalid")]
    finally:
        engine.dispose()


def test_verify_head_runtime_constraints_isolates_negative_cases_without_index_collisions() -> None:
    """Each negative TOTP test runs in a DB state where only its target invariant can fail."""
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
                    "CREATE TABLE users ("
                    "id TEXT PRIMARY KEY DEFAULT (lower(hex(randomblob(16)))), "
                    "email TEXT NOT NULL, "
                    "password_hash TEXT NOT NULL, "
                    "is_active BOOLEAN NOT NULL DEFAULT 1, "
                    "last_login_at DATETIME, "
                    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(text("CREATE UNIQUE INDEX ux_users_single_admin ON users ((1))"))
            conn.execute(
                text(
                    "CREATE TABLE auth_challenges ("
                    "id TEXT PRIMARY KEY DEFAULT (lower(hex(randomblob(16)))), "
                    "user_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT, "
                    "token_digest TEXT NOT NULL UNIQUE, "
                    "purpose TEXT NOT NULL, "
                    "attempt_count INTEGER NOT NULL DEFAULT 0, "
                    "max_attempts INTEGER NOT NULL DEFAULT 5, "
                    "device_label TEXT NOT NULL, "
                    "ip_prefix TEXT, "
                    "expires_at DATETIME NOT NULL, "
                    "consumed_at DATETIME, "
                    "revoked_at DATETIME, "
                    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                    "UNIQUE (user_id, id))"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE auth_totp_credentials ("
                    "id TEXT PRIMARY KEY DEFAULT (lower(hex(randomblob(16)))), "
                    "user_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT, "
                    "enrollment_challenge_id TEXT, "
                    "secret_ciphertext TEXT NOT NULL, "
                    "key_version TEXT NOT NULL, "
                    "algorithm TEXT NOT NULL DEFAULT 'SHA1', "
                    "digits INTEGER NOT NULL DEFAULT 6, "
                    "period_seconds INTEGER NOT NULL DEFAULT 30, "
                    "status TEXT NOT NULL DEFAULT 'pending', "
                    "last_used_step INTEGER, "
                    "confirmed_at DATETIME, "
                    "disabled_at DATETIME, "
                    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                    "CHECK (status <> 'active' OR confirmed_at IS NOT NULL), "
                    "CHECK (status <> 'disabled' OR disabled_at IS NOT NULL), "
                    "CHECK ((status = 'pending' AND enrollment_challenge_id IS NOT NULL) "
                    "    OR (status <> 'pending' AND enrollment_challenge_id IS NULL)), "
                    "FOREIGN KEY (user_id, enrollment_challenge_id) "
                    "    REFERENCES auth_challenges(user_id, id) ON DELETE RESTRICT)"
                )
            )
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX ux_auth_totp_credentials_user_pending "
                    "ON auth_totp_credentials (user_id) WHERE status = 'pending'"
                )
            )
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX ux_auth_totp_credentials_user_active "
                    "ON auth_totp_credentials (user_id) WHERE status = 'active'"
                )
            )
            # Minimal empty sibling tables so final head 0-row check runs cleanly.
            for tbl in (
                "channels",
                "channel_settings",
                "channel_schedule_slots",
                "social_accounts",
                "auth_sessions",
                "auth_recovery_codes",
                "auth_rate_limits",
                "audit_logs",
                "jobs",
                "job_attempts",
                "worker_heartbeats",
                "trend_sources",
                "trends",
                "trend_observations",
                "content_ideas",
                "api_usage",
            ):
                conn.execute(text(f"CREATE TABLE {tbl} (id TEXT PRIMARY KEY)"))

        observed_cases: list[tuple[str, str, str, int, int]] = []

        def _sqlite_expect_error(
            conn: Connection,
            sql: str,
            params: Mapping[str, object],
            *,
            expected_sqlstate: str,
            expected_constraint: str,
            case_name: str,
        ) -> None:
            pending_count = conn.execute(
                text("SELECT COUNT(*) FROM auth_totp_credentials WHERE status = 'pending'")
            ).scalar_one()
            active_count = conn.execute(
                text("SELECT COUNT(*) FROM auth_totp_credentials WHERE status = 'active'")
            ).scalar_one()
            observed_cases.append(
                (case_name, expected_sqlstate, expected_constraint, pending_count, active_count)
            )

            # Bind UUID and datetime values cleanly for SQLite raw text() inserts.
            adapted = {
                k: (
                    v.hex
                    if isinstance(v, uuid.UUID)
                    else v.isoformat()
                    if isinstance(v, datetime)
                    else v
                )
                for k, v in params.items()
            }
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(text(sql), adapted)

        # Populate client-side UUIDs for SQLite inserts (PostgreSQL uses gen_random_uuid()).
        from sqlalchemy.orm import Session as _OrmSession

        def _assign_sqlite_uuids(session: _OrmSession, _flush_context: object, _instances: object) -> None:
            for obj in session.new:
                if getattr(obj, "id", None) is None:
                    obj.id = uuid.uuid4()

        event.listen(_OrmSession, "before_flush", _assign_sqlite_uuids)
        try:
            with patch(
                "scripts.verify_ci_migrations._expect_pg_error",
                side_effect=_sqlite_expect_error,
            ):
                verify_head_runtime_constraints(engine)
        finally:
            event.remove(_OrmSession, "before_flush", _assign_sqlite_uuids)

        by_case = {c[0]: c for c in observed_cases}
        assert by_case["second administrator rejected by ux_users_single_admin"][1:3] == (
            "23505",
            "ux_users_single_admin",
        )
        # Missing/unrelated challenge FK test MUST run when 0 pending credentials exist!
        assert by_case["pending TOTP with unrelated/non-existent challenge rejected"] == (
            "pending TOTP with unrelated/non-existent challenge rejected",
            "23503",
            "fk_auth_totp_credentials_enrollment_challenge",
            0,
            0,
        )
        # Pending NULL challenge CHECK test MUST run when 0 pending credentials exist!
        assert by_case["pending TOTP without enrollment_challenge_id rejected"] == (
            "pending TOTP without enrollment_challenge_id rejected",
            "23514",
            "ck_auth_totp_credentials_pending_requires_challenge",
            0,
            0,
        )
        # Active non-null challenge CHECK test MUST run when 0 active credentials exist!
        assert by_case["active TOTP with non-null enrollment_challenge_id rejected"] == (
            "active TOTP with non-null enrollment_challenge_id rejected",
            "23514",
            "ck_auth_totp_credentials_pending_requires_challenge",
            0,
            0,
        )
        # Duplicate pending test runs with exactly 1 pending credential.
        assert by_case["second pending TOTP credential rejected"] == (
            "second pending TOTP credential rejected",
            "23505",
            "ux_auth_totp_credentials_user_pending",
            1,
            0,
        )
        # Duplicate active test runs with exactly 1 active credential and 0 pending.
        assert by_case["second active TOTP credential rejected"] == (
            "second active TOTP credential rejected",
            "23505",
            "ux_auth_totp_credentials_user_active",
            0,
            1,
        )
    finally:
        engine.dispose()
