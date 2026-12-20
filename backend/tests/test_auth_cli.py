"""Offline behavioral tests for admin bootstrap and CLI password reset."""

from __future__ import annotations

from contextlib import contextmanager
import getpass
import io
import logging
import subprocess
import sys
from unittest.mock import MagicMock
import uuid
import warnings

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.auth.admin_service import (
    AUDIT_ACTION_ADMIN_BOOTSTRAPPED,
    AUDIT_ACTION_PASSWORD_RESET_CLI,
    AdminAlreadyExistsError,
    AdminNotFoundError,
    bootstrap_admin,
    reset_admin_password,
)
from app.auth.passwords import PasswordHashingService
from app.cli.auth import run_auth_cli
from app.core.config import BACKEND_DIR, Settings
from app.models.audit_log import AuditLog
from app.models.user import User

FAKE_DB_URL = (
    "postgresql://fakeuser:FAKE_CLI_DB_SECRET@db.example.invalid:5432/"
    "viralflow_test?sslmode=require"
)
SYNTHETIC_EMAIL = "  Admin.Owner@Example.INVALID  "
NORMALIZED_EMAIL = "admin.owner@example.invalid"
SYNTHETIC_PASSWORD = "amber-compass-73-velvet-harbor"
SYNTHETIC_NEW_PASSWORD = "cobalt-lantern-91-cedar-horizon"


def _compile_pg(statement: object) -> str:
    """Compile a SQLAlchemy statement with PostgreSQL dialect and literal binds."""
    compiled = statement.compile(  # type: ignore[attr-defined]
        dialect=postgresql.dialect(),
        compile_kwargs={"literal_binds": True},
    )
    return str(compiled)


def _make_settings() -> Settings:
    return Settings(database_url=FAKE_DB_URL, _env_file=None)


class _FakeDatabaseManager:
    """Offline test double for DatabaseManager tracking session/dispose lifecycle."""

    def __init__(self, session: MagicMock, *, is_configured: bool = True) -> None:
        self._session = session
        self.is_configured = is_configured
        self.disposed = False
        self.session_closed = False

    @contextmanager
    def session_scope(self):
        try:
            yield self._session
        except Exception:
            self._session.rollback()
            raise
        finally:
            self._session.close()
            self.session_closed = True

    def dispose(self) -> None:
        self.disposed = True


class _FakePsycopgUniqueViolation(Exception):
    """Minimal Psycopg-like unique constraint error without live DB dependency."""

    def __init__(self, constraint_name: str, sqlstate: str = "23505") -> None:
        super().__init__(f'duplicate key value violates unique constraint "{constraint_name}"')
        self.sqlstate = sqlstate
        self.diag = type("Diag", (), {"constraint_name": constraint_name})()


# ---------------------------------------------------------------------------
# Service-layer tests: bootstrap_admin
# ---------------------------------------------------------------------------


def test_bootstrap_admin_persists_argon2id_hash_and_audit_event_atomically() -> None:
    """Successful bootstrap inserts single admin with Argon2id hash and audit record."""
    session = MagicMock(spec=Session)
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = None
    session.execute.return_value = existing_result

    hasher = PasswordHashingService()
    result = bootstrap_admin(
        session,
        email=SYNTHETIC_EMAIL,
        password=SYNTHETIC_PASSWORD,
        password_hasher=hasher,
    )

    assert result.email == NORMALIZED_EMAIL
    assert isinstance(result.user_id, uuid.UUID)

    added_objects = [call.args[0] for call in session.add.call_args_list]
    assert len(added_objects) == 2
    user_obj, audit_obj = added_objects
    assert isinstance(user_obj, User)
    assert isinstance(audit_obj, AuditLog)

    assert user_obj.id == result.user_id
    assert user_obj.email == NORMALIZED_EMAIL
    assert user_obj.is_active is True
    assert user_obj.password_hash.startswith("$argon2id$")
    assert SYNTHETIC_PASSWORD not in user_obj.password_hash
    assert hasher.verify_password(SYNTHETIC_PASSWORD, user_obj.password_hash) is True

    assert audit_obj.actor_id == user_obj.id
    assert audit_obj.channel_id is None
    assert audit_obj.action == AUDIT_ACTION_ADMIN_BOOTSTRAPPED
    assert audit_obj.entity_type == "user"
    assert audit_obj.entity_id == user_obj.id
    assert audit_obj.details == {"method": "cli"}
    assert SYNTHETIC_PASSWORD not in str(audit_obj.details)
    assert user_obj.password_hash not in str(audit_obj.details)

    session.flush.assert_called_once()
    session.commit.assert_called_once()
    session.rollback.assert_not_called()


def test_bootstrap_admin_rejects_when_administrator_already_exists() -> None:
    """Repeated bootstrap fails safely and never inserts or overwrites the existing admin."""
    session = MagicMock(spec=Session)
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = uuid.uuid4()
    session.execute.return_value = existing_result

    with pytest.raises(AdminAlreadyExistsError, match="already exists"):
        bootstrap_admin(
            session,
            email=SYNTHETIC_EMAIL,
            password=SYNTHETIC_PASSWORD,
            password_hasher=PasswordHashingService(),
        )

    session.add.assert_not_called()
    session.commit.assert_not_called()
    session.rollback.assert_called_once()


def test_bootstrap_admin_handles_concurrent_single_admin_constraint_conflict() -> None:
    """Concurrent bootstrap hitting ux_users_single_admin rolls back cleanly."""
    session = MagicMock(spec=Session)
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = None
    session.execute.return_value = existing_result
    session.flush.side_effect = IntegrityError(
        "INSERT INTO users ...",
        {},
        _FakePsycopgUniqueViolation("ux_users_single_admin"),
    )

    with pytest.raises(AdminAlreadyExistsError) as exc_info:
        bootstrap_admin(
            session,
            email=SYNTHETIC_EMAIL,
            password=SYNTHETIC_PASSWORD,
            password_hasher=PasswordHashingService(),
        )

    assert "already exists" in str(exc_info.value)
    assert SYNTHETIC_PASSWORD not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    session.rollback.assert_called_once()
    session.commit.assert_not_called()


def test_bootstrap_admin_rolls_back_completely_on_commit_failure() -> None:
    """Any failure during audit insert/commit triggers full transaction rollback."""
    session = MagicMock(spec=Session)
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = None
    session.execute.return_value = existing_result
    session.commit.side_effect = OperationalError(
        "COMMIT", {}, Exception("connection dropped")
    )

    with pytest.raises(OperationalError):
        bootstrap_admin(
            session,
            email=SYNTHETIC_EMAIL,
            password=SYNTHETIC_PASSWORD,
            password_hasher=PasswordHashingService(),
        )

    session.rollback.assert_called_once()


# ---------------------------------------------------------------------------
# Service-layer tests: reset_admin_password
# ---------------------------------------------------------------------------


def test_reset_admin_password_updates_hash_revokes_sessions_and_challenges_preserves_mfa() -> None:
    """CLI reset atomically updates password, revokes sessions/challenges, and preserves MFA."""
    admin_id = uuid.uuid4()
    admin = User(
        id=admin_id,
        email=NORMALIZED_EMAIL,
        password_hash="$argon2id$v=19$m=19456,t=2,p=1$old$old",
        is_active=True,
    )

    select_result = MagicMock()
    select_result.scalars.return_value.all.return_value = [admin]

    user_update_result = MagicMock(rowcount=1)
    sessions_update_result = MagicMock(rowcount=3)  # e.g. desktop + mobile + tablet
    pending_totp_result = MagicMock(rowcount=1)
    challenges_update_result = MagicMock(rowcount=2)

    session = MagicMock(spec=Session)
    session.execute.side_effect = [
        select_result,
        user_update_result,
        sessions_update_result,
        pending_totp_result,
        challenges_update_result,
    ]

    hasher = PasswordHashingService()
    result = reset_admin_password(
        session,
        new_password=SYNTHETIC_NEW_PASSWORD,
        password_hasher=hasher,
    )

    assert result.user_id == admin_id
    assert result.email == NORMALIZED_EMAIL
    assert result.revoked_sessions_count == 3
    assert result.revoked_challenges_count == 2
    assert result.disabled_pending_totp_count == 1

    # Verify exact SQL behavior compiled for PostgreSQL 17.
    statements = [call.args[0] for call in session.execute.call_args_list]
    assert len(statements) == 5

    # 1. Lock existing admin row with SELECT ... FOR UPDATE.
    select_sql = _compile_pg(statements[0])
    assert "FROM users" in select_sql
    assert "FOR UPDATE" in select_sql

    # 2. Update users.password_hash with Argon2id hash and updated_at = now().
    user_update_sql = _compile_pg(statements[1])
    assert "UPDATE users SET" in user_update_sql
    assert "updated_at=now()" in user_update_sql
    assert "$argon2id$" in user_update_sql
    assert SYNTHETIC_NEW_PASSWORD not in user_update_sql
    # Extract compiled hash value and confirm it verifies against new password.
    compiled_params = statements[1].compile(dialect=postgresql.dialect()).params
    new_hash = compiled_params["password_hash"]
    assert hasher.verify_password(SYNTHETIC_NEW_PASSWORD, new_hash) is True

    # 3. Revoke all active sessions (revoked_at IS NULL) across all devices.
    sessions_sql = _compile_pg(statements[2])
    assert "UPDATE auth_sessions SET" in sessions_sql
    assert "revoked_at=now()" in sessions_sql
    assert "revoke_reason='password_reset'" in sessions_sql
    assert "auth_sessions.revoked_at IS NULL" in sessions_sql

    # 4. Disable ONLY abandoned pending TOTP rows tied to open challenges (never active MFA!).
    pending_totp_sql = _compile_pg(statements[3])
    assert "UPDATE auth_totp_credentials SET" in pending_totp_sql
    assert "status='disabled'" in pending_totp_sql
    assert "disabled_at=now()" in pending_totp_sql
    assert "enrollment_challenge_id=NULL" in pending_totp_sql
    assert "updated_at=now()" in pending_totp_sql
    assert "auth_totp_credentials.status = 'pending'" in pending_totp_sql
    assert "auth_challenges.consumed_at IS NULL" in pending_totp_sql
    assert "auth_challenges.revoked_at IS NULL" in pending_totp_sql

    # 5. Revoke ONLY outstanding unconsumed/unrevoked challenges (preserving history).
    challenges_sql = _compile_pg(statements[4])
    assert "UPDATE auth_challenges SET revoked_at=now()" in challenges_sql
    assert "auth_challenges.consumed_at IS NULL" in challenges_sql
    assert "auth_challenges.revoked_at IS NULL" in challenges_sql

    # Ensure auth_recovery_codes is never touched in any SQL statement.
    all_sql = "\n".join(_compile_pg(stmt) for stmt in statements)
    assert "auth_recovery_codes" not in all_sql

    # Verify audit event created in same transaction.
    session.add.assert_called_once()
    audit_obj = session.add.call_args.args[0]
    assert isinstance(audit_obj, AuditLog)
    assert audit_obj.actor_id == admin_id
    assert audit_obj.channel_id is None
    assert audit_obj.action == AUDIT_ACTION_PASSWORD_RESET_CLI
    assert audit_obj.entity_type == "user"
    assert audit_obj.entity_id == admin_id
    assert audit_obj.details == {
        "method": "cli",
        "revoked_sessions_count": 3,
        "revoked_challenges_count": 2,
        "disabled_pending_totp_count": 1,
        "mfa_preserved": True,
    }
    assert SYNTHETIC_NEW_PASSWORD not in str(audit_obj.details)
    assert new_hash not in str(audit_obj.details)

    session.commit.assert_called_once()
    session.rollback.assert_not_called()


def test_reset_admin_password_handles_missing_administrator_safely() -> None:
    """Missing administrator raises AdminNotFoundError and rolls back cleanly."""
    select_result = MagicMock()
    select_result.scalars.return_value.all.return_value = []
    session = MagicMock(spec=Session)
    session.execute.return_value = select_result

    with pytest.raises(AdminNotFoundError, match="No administrator account exists"):
        reset_admin_password(
            session,
            new_password=SYNTHETIC_NEW_PASSWORD,
            password_hasher=PasswordHashingService(),
        )

    assert session.execute.call_count == 1
    session.add.assert_not_called()
    session.commit.assert_not_called()
    session.rollback.assert_called()


def test_reset_admin_password_rolls_back_everything_on_mid_transaction_failure() -> None:
    """Failure after updating users/sessions rolls back the entire transaction."""
    admin = User(
        id=uuid.uuid4(),
        email=NORMALIZED_EMAIL,
        password_hash="$argon2id$v=19$m=19456,t=2,p=1$old$old",
        is_active=True,
    )
    select_result = MagicMock()
    select_result.scalars.return_value.all.return_value = [admin]

    session = MagicMock(spec=Session)
    session.execute.side_effect = [
        select_result,
        MagicMock(rowcount=1),
        MagicMock(rowcount=2),
        OperationalError("UPDATE auth_totp_credentials", {}, Exception("simulated DB failure")),
    ]

    with pytest.raises(OperationalError):
        reset_admin_password(
            session,
            new_password=SYNTHETIC_NEW_PASSWORD,
            password_hasher=PasswordHashingService(),
        )

    session.commit.assert_not_called()
    session.rollback.assert_called_once()


# ---------------------------------------------------------------------------
# CLI-layer tests: bootstrap-admin & reset-password
# ---------------------------------------------------------------------------


def test_cli_bootstrap_admin_success_and_no_secret_leakage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CLI bootstrap succeeds, closes/disposes DB resources, and leaks no secrets."""
    session = MagicMock(spec=Session)
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = None
    session.execute.return_value = existing_result
    fake_manager = _FakeDatabaseManager(session)

    prompts = iter([SYNTHETIC_PASSWORD, SYNTHETIC_PASSWORD])
    out = io.StringIO()
    err = io.StringIO()

    with caplog.at_level(logging.DEBUG):
        rc = run_auth_cli(
            ["bootstrap-admin"],
            settings=_make_settings(),
            input_fn=lambda _: SYNTHETIC_EMAIL,
            getpass_fn=lambda _: next(prompts),
            stdin_isatty_fn=lambda: True,
            db_manager_factory=lambda _: fake_manager,  # type: ignore[arg-type]
            stdout=out,
            stderr=err,
        )

    assert rc == 0
    assert NORMALIZED_EMAIL in out.getvalue()
    assert err.getvalue() == ""
    assert fake_manager.session_closed is True
    assert fake_manager.disposed is True

    combined = out.getvalue() + err.getvalue() + caplog.text
    assert SYNTHETIC_PASSWORD not in combined
    assert "$argon2id$" not in combined
    assert "FAKE_CLI_DB_SECRET" not in combined


def test_cli_bootstrap_admin_rejects_password_confirmation_mismatch() -> None:
    """Mismatched password confirmation aborts before touching the database."""
    session = MagicMock(spec=Session)
    fake_manager = _FakeDatabaseManager(session)
    prompts = iter([SYNTHETIC_PASSWORD, SYNTHETIC_NEW_PASSWORD])
    out = io.StringIO()
    err = io.StringIO()

    rc = run_auth_cli(
        ["bootstrap-admin"],
        settings=_make_settings(),
        input_fn=lambda _: SYNTHETIC_EMAIL,
        getpass_fn=lambda _: next(prompts),
        stdin_isatty_fn=lambda: True,
        db_manager_factory=lambda _: fake_manager,  # type: ignore[arg-type]
        stdout=out,
        stderr=err,
    )

    assert rc == 1
    assert "does not match" in err.getvalue()
    assert SYNTHETIC_PASSWORD not in err.getvalue()
    assert SYNTHETIC_NEW_PASSWORD not in err.getvalue()
    session.execute.assert_not_called()
    assert fake_manager.disposed is True


@pytest.mark.parametrize(
    "command",
    ["bootstrap-admin", "reset-password"],
)
def test_cli_fails_safely_when_stdin_is_not_a_tty(command: str) -> None:
    """Non-interactive stdin refuses hidden password entry before calling getpass."""
    session = MagicMock(spec=Session)
    fake_manager = _FakeDatabaseManager(session)
    getpass_called = False

    def fail_if_called(_prompt: str) -> str:
        nonlocal getpass_called
        getpass_called = True
        return SYNTHETIC_PASSWORD

    out = io.StringIO()
    err = io.StringIO()

    rc = run_auth_cli(
        [command],
        settings=_make_settings(),
        input_fn=lambda _: SYNTHETIC_EMAIL,
        getpass_fn=fail_if_called,
        stdin_isatty_fn=lambda: False,
        db_manager_factory=lambda _: fake_manager,  # type: ignore[arg-type]
        stdout=out,
        stderr=err,
    )

    assert rc == 1
    assert getpass_called is False
    assert "interactive terminal" in err.getvalue()
    session.execute.assert_not_called()
    assert fake_manager.disposed is True


def test_cli_fails_safely_when_getpass_emits_echo_warning() -> None:
    """If getpass emits GetPassWarning (echo fallback), CLI fails closed safely."""
    session = MagicMock(spec=Session)
    fake_manager = _FakeDatabaseManager(session)

    def echoing_getpass(_prompt: str) -> str:
        warnings.warn("Can not control echo on the terminal.", getpass.GetPassWarning)
        return SYNTHETIC_PASSWORD

    out = io.StringIO()
    err = io.StringIO()

    rc = run_auth_cli(
        ["bootstrap-admin"],
        settings=_make_settings(),
        input_fn=lambda _: SYNTHETIC_EMAIL,
        getpass_fn=echoing_getpass,
        stdin_isatty_fn=lambda: True,
        db_manager_factory=lambda _: fake_manager,  # type: ignore[arg-type]
        stdout=out,
        stderr=err,
    )

    assert rc == 1
    assert "hidden password entry is unavailable" in err.getvalue()
    assert SYNTHETIC_PASSWORD not in err.getvalue()
    session.execute.assert_not_called()
    assert fake_manager.disposed is True


@pytest.mark.parametrize(
    "argv",
    [
        ["bootstrap-admin", "--password", "CliLeakSecret-123456"],
        ["bootstrap-admin", "-p", "CliLeakSecret-123456"],
        ["bootstrap-admin", "--password=CliLeakSecret-123456"],
        ["reset-password", "--new-password", "CliLeakSecret-123456"],
        ["bootstrap-admin", "CliLeakSecret-123456"],
    ],
)
def test_cli_rejects_command_line_password_arguments_without_echoing_secret(
    argv: list[str],
) -> None:
    """Command-line password flags or extra args exit 2 and never echo the secret."""
    out = io.StringIO()
    err = io.StringIO()

    rc = run_auth_cli(
        argv,
        settings=_make_settings(),
        stdout=out,
        stderr=err,
    )

    combined = out.getvalue() + err.getvalue()
    assert rc == 2
    assert "CliLeakSecret-123456" not in combined


def test_cli_reset_password_success_and_sanitized_output(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CLI reset-password succeeds, reports counts, disposes engine, and leaks no secrets."""
    admin = User(
        id=uuid.uuid4(),
        email=NORMALIZED_EMAIL,
        password_hash="$argon2id$v=19$m=19456,t=2,p=1$old$old",
        is_active=True,
    )
    select_result = MagicMock()
    select_result.scalars.return_value.all.return_value = [admin]

    session = MagicMock(spec=Session)
    session.execute.side_effect = [
        select_result,
        MagicMock(rowcount=1),
        MagicMock(rowcount=2),
        MagicMock(rowcount=0),
        MagicMock(rowcount=1),
    ]
    fake_manager = _FakeDatabaseManager(session)
    prompts = iter([SYNTHETIC_NEW_PASSWORD, SYNTHETIC_NEW_PASSWORD])
    out = io.StringIO()
    err = io.StringIO()

    with caplog.at_level(logging.DEBUG):
        rc = run_auth_cli(
            ["reset-password"],
            settings=_make_settings(),
            getpass_fn=lambda _: next(prompts),
            stdin_isatty_fn=lambda: True,
            db_manager_factory=lambda _: fake_manager,  # type: ignore[arg-type]
            stdout=out,
            stderr=err,
        )

    assert rc == 0
    assert "Revoked sessions: 2" in out.getvalue()
    assert "revoked challenges: 1" in out.getvalue()
    assert "Active TOTP MFA enrollment and recovery codes were preserved." in out.getvalue()
    assert err.getvalue() == ""
    assert fake_manager.session_closed is True
    assert fake_manager.disposed is True

    combined = out.getvalue() + err.getvalue() + caplog.text
    assert SYNTHETIC_NEW_PASSWORD not in combined
    assert "$argon2id$" not in combined
    assert "FAKE_CLI_DB_SECRET" not in combined


def test_cli_reset_password_sanitizes_database_errors_and_disposes() -> None:
    """Database failures during reset return exit code 1 without leaking credentials."""
    session = MagicMock(spec=Session)
    session.execute.side_effect = OperationalError(
        "SELECT ...",
        {},
        Exception("auth failed for FAKE_CLI_DB_SECRET on db.example.invalid"),
    )
    fake_manager = _FakeDatabaseManager(session)
    prompts = iter([SYNTHETIC_NEW_PASSWORD, SYNTHETIC_NEW_PASSWORD])
    out = io.StringIO()
    err = io.StringIO()

    rc = run_auth_cli(
        ["reset-password"],
        settings=_make_settings(),
        getpass_fn=lambda _: next(prompts),
        stdin_isatty_fn=lambda: True,
        db_manager_factory=lambda _: fake_manager,  # type: ignore[arg-type]
        stdout=out,
        stderr=err,
    )

    combined = out.getvalue() + err.getvalue()
    assert rc == 1
    assert "OperationalError" in combined
    assert "FAKE_CLI_DB_SECRET" not in combined
    assert "db.example.invalid" not in combined
    assert SYNTHETIC_NEW_PASSWORD not in combined
    assert fake_manager.session_closed is True
    assert fake_manager.disposed is True


def test_cli_unconfigured_database_aborts_before_prompting() -> None:
    """Missing DATABASE_URL aborts cleanly before prompting for credentials."""
    out = io.StringIO()
    err = io.StringIO()

    rc = run_auth_cli(
        ["bootstrap-admin"],
        settings=Settings(_env_file=None),
        input_fn=lambda _: pytest.fail("Should not prompt when DB is unconfigured"),
        stdout=out,
        stderr=err,
    )

    assert rc == 1
    assert "DATABASE_URL is not configured" in err.getvalue()


def test_cli_module_entrypoint_rejects_password_flag_in_subprocess() -> None:
    """Invoking `python -m app.cli.auth bootstrap-admin --password ...` fails safely."""
    secret = "SubprocessSecretPass-99999!"
    result = subprocess.run(
        [sys.executable, "-m", "app.cli.auth", "bootstrap-admin", "--password", secret],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = result.stdout + result.stderr
    assert result.returncode == 2
    assert secret not in combined
    assert "command-line arguments" in combined


def test_cli_bootstrap_admin_refuses_existing_admin_and_disposes() -> None:
    """CLI bootstrap returns exit code 1 with sanitized refusal when admin exists."""
    session = MagicMock(spec=Session)
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = uuid.uuid4()
    session.execute.return_value = existing_result
    fake_manager = _FakeDatabaseManager(session)

    prompts = iter([SYNTHETIC_PASSWORD, SYNTHETIC_PASSWORD])
    out = io.StringIO()
    err = io.StringIO()

    rc = run_auth_cli(
        ["bootstrap-admin"],
        settings=_make_settings(),
        input_fn=lambda _: SYNTHETIC_EMAIL,
        getpass_fn=lambda _: next(prompts),
        stdin_isatty_fn=lambda: True,
        db_manager_factory=lambda _: fake_manager,  # type: ignore[arg-type]
        stdout=out,
        stderr=err,
    )

    assert rc == 1
    assert "already exists" in err.getvalue()
    assert SYNTHETIC_PASSWORD not in err.getvalue()
    assert fake_manager.session_closed is True
    assert fake_manager.disposed is True


def test_cli_reset_password_refuses_missing_admin_and_disposes() -> None:
    """CLI reset-password returns exit code 1 safely when no admin exists."""
    session = MagicMock(spec=Session)
    select_result = MagicMock()
    select_result.scalars.return_value.all.return_value = []
    session.execute.return_value = select_result
    fake_manager = _FakeDatabaseManager(session)

    prompts = iter([SYNTHETIC_NEW_PASSWORD, SYNTHETIC_NEW_PASSWORD])
    out = io.StringIO()
    err = io.StringIO()

    rc = run_auth_cli(
        ["reset-password"],
        settings=_make_settings(),
        getpass_fn=lambda _: next(prompts),
        stdin_isatty_fn=lambda: True,
        db_manager_factory=lambda _: fake_manager,  # type: ignore[arg-type]
        stdout=out,
        stderr=err,
    )

    assert rc == 1
    assert "No administrator account exists" in err.getvalue()
    assert SYNTHETIC_NEW_PASSWORD not in err.getvalue()
    assert fake_manager.session_closed is True
    assert fake_manager.disposed is True


def test_cli_reset_password_rejects_password_matching_admin_email() -> None:
    """CLI reset-password rejects passwords reusing the existing admin email."""
    admin = User(
        id=uuid.uuid4(),
        email=NORMALIZED_EMAIL,
        password_hash="$argon2id$v=19$m=19456,t=2,p=1$old$old",
        is_active=True,
    )
    select_result = MagicMock()
    select_result.scalars.return_value.all.return_value = [admin]
    session = MagicMock(spec=Session)
    session.execute.return_value = select_result
    fake_manager = _FakeDatabaseManager(session)

    prompts = iter([NORMALIZED_EMAIL, NORMALIZED_EMAIL])
    out = io.StringIO()
    err = io.StringIO()

    rc = run_auth_cli(
        ["reset-password"],
        settings=_make_settings(),
        getpass_fn=lambda _: next(prompts),
        stdin_isatty_fn=lambda: True,
        db_manager_factory=lambda _: fake_manager,  # type: ignore[arg-type]
        stdout=out,
        stderr=err,
    )

    assert rc == 1
    assert "too common or predictable" in err.getvalue()
    session.commit.assert_not_called()
    session.rollback.assert_called()
    assert fake_manager.disposed is True


@pytest.mark.parametrize("exc_type", [OSError, EOFError])
def test_cli_handles_getpass_os_and_eof_errors_safely(
    exc_type: type[Exception],
) -> None:
    """Hidden prompt I/O failures fail safely with exit code 1 and no DB contact."""
    session = MagicMock(spec=Session)
    fake_manager = _FakeDatabaseManager(session)

    def failing_getpass(_prompt: str) -> str:
        raise exc_type("simulated terminal failure")

    out = io.StringIO()
    err = io.StringIO()

    rc = run_auth_cli(
        ["reset-password"],
        settings=_make_settings(),
        getpass_fn=failing_getpass,
        stdin_isatty_fn=lambda: True,
        db_manager_factory=lambda _: fake_manager,  # type: ignore[arg-type]
        stdout=out,
        stderr=err,
    )

    assert rc == 1
    assert "Unable to read hidden password input" in err.getvalue()
    session.execute.assert_not_called()
    assert fake_manager.disposed is True


# ---------------------------------------------------------------------------
# VF-011.1 regression tests: CLI redaction & strict DB conflict classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "secret_marker"),
    [
        (["SYNTH_SECRET_ONLY_ARG_101"], "SYNTH_SECRET_ONLY_ARG_101"),
        (["SYNTH_SECRET_SUBCMD_102", "extra"], "SYNTH_SECRET_SUBCMD_102"),
        (["--SYNTH_SECRET_FLAG_103"], "SYNTH_SECRET_FLAG_103"),
        (["bootstrap-admin", "--token=SYNTH_SECRET_VAL_104"], "SYNTH_SECRET_VAL_104"),
        (["reset-password", "SYNTH_SECRET_POS_105"], "SYNTH_SECRET_POS_105"),
        (["reset-password", "--opt=SYNTH_SECRET_OPT_106"], "SYNTH_SECRET_OPT_106"),
    ],
)
def test_cli_invalid_arguments_produce_static_sanitized_errors_without_echoing_input(
    argv: list[str],
    secret_marker: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """All invalid CLI arguments exit 2 with static messages and never echo supplied tokens."""
    out = io.StringIO()
    err = io.StringIO()

    with caplog.at_level(logging.DEBUG):
        rc = run_auth_cli(
            argv,
            settings=_make_settings(),
            stdout=out,
            stderr=err,
        )

    combined = out.getvalue() + err.getvalue() + caplog.text
    assert rc == 2
    assert secret_marker not in combined
    assert err.getvalue().strip() != ""


@pytest.mark.parametrize(
    "argv",
    [
        ["--help"],
        ["bootstrap-admin", "--help"],
        ["reset-password", "--help"],
    ],
)
def test_cli_help_remains_available_with_zero_exit_code(argv: list[str]) -> None:
    """Legitimate --help output stays intact on stdout with exit code 0."""
    out = io.StringIO()
    err = io.StringIO()

    rc = run_auth_cli(argv, settings=_make_settings(), stdout=out, stderr=err)

    assert rc == 0
    assert "usage:" in out.getvalue().lower()
    assert err.getvalue() == ""


@pytest.mark.parametrize("command", ["bootstrap-admin", "reset-password"])
def test_cli_unexpected_value_error_does_not_leak_raw_exception_text(
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unexpected ValueError during setup must not echo raw exception text to stderr."""
    secret_marker = "SYNTH_RAW_VALUE_ERROR_SECRET_777"
    session = MagicMock(spec=Session)
    fake_manager = _FakeDatabaseManager(session)

    def explode(*_args: object, **_kwargs: object) -> PasswordHashingService:
        raise ValueError(f"unexpected config detail: {secret_marker}")

    monkeypatch.setattr("app.cli.auth.PasswordHashingService.from_settings", explode)
    prompts = iter([SYNTHETIC_PASSWORD, SYNTHETIC_PASSWORD])
    out = io.StringIO()
    err = io.StringIO()

    with caplog.at_level(logging.DEBUG):
        rc = run_auth_cli(
            [command],
            settings=_make_settings(),
            input_fn=lambda _: SYNTHETIC_EMAIL,
            getpass_fn=lambda _: next(prompts),
            stdin_isatty_fn=lambda: True,
            db_manager_factory=lambda _: fake_manager,  # type: ignore[arg-type]
            stdout=out,
            stderr=err,
        )

    combined = out.getvalue() + err.getvalue() + caplog.text
    assert rc == 1
    assert secret_marker not in combined
    assert fake_manager.disposed is True


def test_bootstrap_admin_handles_email_uniqueness_conflict_with_sqlstate_23505() -> None:
    """SQLSTATE 23505 with ux_users_email_lower maps to AdminAlreadyExistsError."""
    session = MagicMock(spec=Session)
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = None
    session.execute.return_value = existing_result
    session.flush.side_effect = IntegrityError(
        "INSERT INTO users ...",
        {},
        _FakePsycopgUniqueViolation("ux_users_email_lower", sqlstate="23505"),
    )

    with pytest.raises(AdminAlreadyExistsError, match="already exists"):
        bootstrap_admin(
            session,
            email=SYNTHETIC_EMAIL,
            password=SYNTHETIC_PASSWORD,
            password_hasher=PasswordHashingService(),
        )

    session.rollback.assert_called_once()
    session.commit.assert_not_called()


class _FakeDbOrigError(Exception):
    """Flexible synthetic DB-API error for strict conflict classification tests."""

    def __init__(
        self,
        message: str,
        *,
        sqlstate: str | None = None,
        constraint_name: str | None = None,
        include_diag: bool = True,
    ) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate
        if include_diag:
            self.diag = type("Diag", (), {"constraint_name": constraint_name})()


@pytest.mark.parametrize(
    "orig_error",
    [
        # Unrelated unique constraint with SQLSTATE 23505.
        _FakeDbOrigError(
            'duplicate key value violates unique constraint "uq_channels_slug"',
            sqlstate="23505",
            constraint_name="uq_channels_slug",
        ),
        # SQLSTATE 23505 with missing constraint metadata.
        _FakeDbOrigError(
            "duplicate key value violates unique constraint",
            sqlstate="23505",
            include_diag=False,
        ),
        # Recognized constraint name paired with non-23505 SQLSTATE.
        _FakeDbOrigError(
            "check violation referencing ux_users_single_admin",
            sqlstate="23514",
            constraint_name="ux_users_single_admin",
        ),
        # Misleading error message text without valid SQLSTATE + constraint diagnostics.
        _FakeDbOrigError(
            'duplicate key value violates unique constraint "ux_users_single_admin" on users',
            sqlstate="23502",
            constraint_name=None,
        ),
        # Misleading error message text with no SQLSTATE at all.
        _FakeDbOrigError(
            'unique constraint "ux_users_email_lower" failed on users table',
            sqlstate=None,
            include_diag=False,
        ),
    ],
)
def test_bootstrap_admin_does_not_misclassify_non_admin_integrity_errors(
    orig_error: Exception,
) -> None:
    """Only SQLSTATE 23505 + recognized admin constraint classifies as AdminAlreadyExistsError."""
    session = MagicMock(spec=Session)
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = None
    session.execute.return_value = existing_result
    session.flush.side_effect = IntegrityError("INSERT INTO users ...", {}, orig_error)

    with pytest.raises(IntegrityError):
        bootstrap_admin(
            session,
            email=SYNTHETIC_EMAIL,
            password=SYNTHETIC_PASSWORD,
            password_hasher=PasswordHashingService(),
        )

    session.rollback.assert_called_once()
    session.commit.assert_not_called()


def test_cli_bootstrap_admin_sanitizes_unclassified_integrity_error_and_rolls_back(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unclassified IntegrityError falls back to generic sanitized DB failure with rollback."""
    session = MagicMock(spec=Session)
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = None
    session.execute.return_value = existing_result
    session.flush.side_effect = IntegrityError(
        "INSERT INTO users ...",
        {},
        _FakeDbOrigError(
            "duplicate key on db.example.invalid FAKE_DB_LEAK_888",
            sqlstate="23505",
            include_diag=False,
        ),
    )
    fake_manager = _FakeDatabaseManager(session)
    prompts = iter([SYNTHETIC_PASSWORD, SYNTHETIC_PASSWORD])
    out = io.StringIO()
    err = io.StringIO()

    with caplog.at_level(logging.DEBUG):
        rc = run_auth_cli(
            ["bootstrap-admin"],
            settings=_make_settings(),
            input_fn=lambda _: SYNTHETIC_EMAIL,
            getpass_fn=lambda _: next(prompts),
            stdin_isatty_fn=lambda: True,
            db_manager_factory=lambda _: fake_manager,  # type: ignore[arg-type]
            stdout=out,
            stderr=err,
        )

    combined = out.getvalue() + err.getvalue() + caplog.text
    assert rc == 1
    assert "IntegrityError" in err.getvalue()
    assert "already exists" not in err.getvalue()
    assert "FAKE_DB_LEAK_888" not in combined
    assert "db.example.invalid" not in combined
    assert SYNTHETIC_PASSWORD not in combined
    session.rollback.assert_called()
    assert fake_manager.session_closed is True
    assert fake_manager.disposed is True
