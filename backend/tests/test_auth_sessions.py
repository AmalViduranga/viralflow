"""Offline behavioral tests for server-side multi-device session services.

Note on database scope:
These tests execute real SQLAlchemy 2.x ORM statements against an isolated
in-memory SQLite database (with test-only dialect compilation shims for
PostgreSQL UUID/JSONB types) alongside PostgreSQL dialect SQL compilation checks
and mocked DB-failure paths. Live PostgreSQL 17 multi-connection row-locking
concurrency verification remains scheduled for VF-015.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
import sqlite3
from unittest.mock import MagicMock
import uuid

import pytest
from sqlalchemy import create_engine, event, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker

from app.auth.exceptions import (
    AuthStorageUnavailableError,
    InactiveAdministratorError,
    InvalidSessionError,
    SessionExpiredError,
    SessionNotFoundError,
    SessionRevokedError,
    UnauthenticatedError,
)
from app.auth.sessions import (
    AUDIT_ACTION_LOGIN_SUCCEEDED,
    AUDIT_ACTION_LOGOUT,
    AUDIT_ACTION_LOGOUT_ALL,
    AUDIT_ACTION_SESSION_REVOKED,
    AUDIT_ACTION_SESSION_ROTATED,
    MfaCompletionMethod,
    MfaVerificationProof,
    SessionConfig,
    SessionService,
    minimize_ip_prefix,
    sanitize_device_label,
)
from app.auth.tokens import digest_session_token, generate_challenge_token
from app.models.audit_log import AuditLog
from app.models.auth_challenge import AuthChallenge, AuthChallengePurpose
from app.models.auth_session import AuthSession, AuthSessionRevokeReason
from app.models.auth_totp_credential import AuthTotpCredential, TotpCredentialStatus
from app.models.user import User

# Test-only SQLite compilation shims so real ORM queries run offline without
# modifying production PostgreSQL models or Alembic migrations.
@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(_element: PG_UUID, _compiler: object, **_kw: object) -> str:
    return "CHAR(36)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_element: JSONB, _compiler: object, **_kw: object) -> str:
    return "JSON"


_BASE_NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)


@pytest.fixture()
def sqlite_session() -> Iterator[Session]:
    """Provide an isolated in-memory SQLite session with auth tables created."""
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_conn: sqlite3.Connection, _record: object) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: str(uuid.uuid4()))
        dbapi_conn.create_function(
            "now",
            0,
            lambda: datetime.now(UTC).isoformat(sep=" "),
        )
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    tables = [
        User.__table__,
        AuthSession.__table__,
        AuthChallenge.__table__,
        AuthTotpCredential.__table__,
        AuditLog.__table__,
    ]
    # Create tables in SQLite with a minimal DDL subset (skip PG-only JSONB literal defaults).
    for table in tables:
        for col in table.columns:
            if col.server_default is not None and "jsonb" in str(col.server_default.arg).lower():
                pass
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE users (
                id CHAR(36) PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                is_active BOOLEAN NOT NULL DEFAULT 1,
                last_login_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE channels (
                id CHAR(36) PRIMARY KEY
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE auth_sessions (
                id CHAR(36) PRIMARY KEY,
                user_id CHAR(36) NOT NULL REFERENCES users(id),
                token_digest TEXT NOT NULL UNIQUE,
                csrf_token TEXT NOT NULL,
                device_label TEXT NOT NULL,
                ip_prefix TEXT,
                created_at TIMESTAMP NOT NULL,
                last_activity_at TIMESTAMP NOT NULL,
                idle_expires_at TIMESTAMP NOT NULL,
                absolute_expires_at TIMESTAMP NOT NULL,
                revoked_at TIMESTAMP,
                revoke_reason TEXT
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE auth_challenges (
                id CHAR(36) PRIMARY KEY,
                user_id CHAR(36) NOT NULL REFERENCES users(id),
                token_digest TEXT NOT NULL UNIQUE,
                purpose TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 5,
                device_label TEXT NOT NULL,
                ip_prefix TEXT,
                expires_at TIMESTAMP NOT NULL,
                consumed_at TIMESTAMP,
                revoked_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE auth_totp_credentials (
                id CHAR(36) PRIMARY KEY,
                user_id CHAR(36) NOT NULL REFERENCES users(id),
                enrollment_challenge_id CHAR(36),
                secret_ciphertext TEXT NOT NULL,
                key_version TEXT NOT NULL,
                algorithm TEXT NOT NULL DEFAULT 'SHA1',
                digits INTEGER NOT NULL DEFAULT 6,
                period_seconds INTEGER NOT NULL DEFAULT 30,
                status TEXT NOT NULL DEFAULT 'pending',
                last_used_step BIGINT,
                confirmed_at TIMESTAMP,
                disabled_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE audit_logs (
                id CHAR(36) PRIMARY KEY,
                actor_id CHAR(36) REFERENCES users(id),
                channel_id CHAR(36) REFERENCES channels(id),
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id CHAR(36),
                details JSON NOT NULL,
                created_at TIMESTAMP NOT NULL
            )
            """
        )

    factory = sessionmaker(bind=engine, class_=Session, autoflush=False, expire_on_commit=False)
    session = factory()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _seed_admin(
    db: Session,
    *,
    email: str = "admin@example.invalid",
    is_active: bool = True,
) -> User:
    admin = User(
        id=uuid.uuid4(),
        email=email,
        password_hash="$argon2id$v=19$m=19456,t=2,p=1$synthetic$synthetic",
        is_active=is_active,
        created_at=_BASE_NOW - timedelta(days=30),
        updated_at=_BASE_NOW - timedelta(days=30),
    )
    db.add(admin)
    db.commit()
    return admin


def _mfa_proof() -> MfaVerificationProof:
    return MfaVerificationProof(
        method=MfaCompletionMethod.MFA_TOTP,
        challenge_id=uuid.uuid4(),
    )


# ---------------------------------------------------------------------------
# Device metadata minimization
# ---------------------------------------------------------------------------


def test_device_label_sanitization_and_ip_prefix_minimization() -> None:
    """Device labels are concise and sanitized; IPs are reduced to /24 or /48 prefixes."""
    assert (
        sanitize_device_label(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        )
        == "Chrome on Windows"
    )
    assert (
        sanitize_device_label(
            user_agent=(
                "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1"
            )
        )
        == "Safari on iOS"
    )
    assert (
        sanitize_device_label(
            user_agent="Mozilla/5.0 (Linux; Android 15; Pixel 9) Chrome/131.0 Mobile Safari/537.36"
        )
        == "Chrome on Android"
    )
    assert (
        sanitize_device_label(explicit_label="  Work\nLaptop\x00  " + "x" * 100)
        == ("Work Laptop " + "x" * 100)[:64]
    )
    assert sanitize_device_label(user_agent="") == "Unknown device"

    assert minimize_ip_prefix("203.0.113.42") == "203.0.113.0/24"
    assert minimize_ip_prefix("2001:db8:abcd:1234::5") == "2001:db8:abcd::/48"
    assert minimize_ip_prefix("not-an-ip") is None
    assert minimize_ip_prefix(None) is None


# ---------------------------------------------------------------------------
# Session lifecycle, digest-only storage, and expiration boundaries
# ---------------------------------------------------------------------------


def test_create_lookup_validate_and_redaction_lifecycle(sqlite_session: Session) -> None:
    """Full session creation stores only SHA-256 digest, writes audit, and validates."""
    admin = _seed_admin(sqlite_session)
    service = SessionService()

    created = service.create_session_after_mfa(
        sqlite_session,
        user_id=admin.id,
        mfa_proof=_mfa_proof(),
        user_agent="Mozilla/5.0 (Windows NT 10.0) Chrome/131.0 Safari/537.36",
        client_ip="198.51.100.77",
        now=_BASE_NOW,
    )
    sqlite_session.commit()

    # Persisted DB row stores ONLY digest (never raw token).
    persisted = service.lookup_session_by_token(sqlite_session, created.raw_session_token)
    assert persisted is not None
    assert persisted.id == created.session.id
    assert persisted.token_digest != created.raw_session_token
    assert created.raw_session_token not in persisted.token_digest
    assert persisted.device_label == "Chrome on Windows"
    assert persisted.ip_prefix == "198.51.100.0/24"
    assert persisted.csrf_token == created.csrf_token

    # Redaction across repr/str and audit logs.
    for rendered in (repr(created), str(created), repr(persisted)):
        assert created.raw_session_token not in rendered
        assert created.csrf_token not in rendered
        assert persisted.token_digest not in rendered

    audits = list(sqlite_session.execute(select(AuditLog)).scalars())
    assert len(audits) == 1
    assert audits[0].action == AUDIT_ACTION_LOGIN_SUCCEEDED
    assert audits[0].actor_id == admin.id
    assert audits[0].channel_id is None
    assert created.raw_session_token not in str(audits[0].details)
    assert created.csrf_token not in str(audits[0].details)

    # Validation succeeds before expiration and redacts CSRF token in repr.
    validated = service.validate_session(
        sqlite_session,
        raw_token=created.raw_session_token,
        now=_BASE_NOW + timedelta(seconds=10),
    )
    assert validated.user_id == admin.id
    assert validated.user_email == admin.email
    assert validated.session.id == created.session.id
    assert validated.activity_extended is False
    assert created.csrf_token not in repr(validated)
    assert created.raw_session_token not in repr(validated)


def test_create_session_rejects_missing_mfa_proof_and_inactive_admin(
    sqlite_session: Session,
) -> None:
    """Full session creation refuses non-MFA proofs and deactivated accounts."""
    active_admin = _seed_admin(sqlite_session, email="active@example.invalid", is_active=True)
    service = SessionService()

    with pytest.raises(ValueError, match="MfaVerificationProof"):
        service.create_session_after_mfa(
            sqlite_session,
            user_id=active_admin.id,
            mfa_proof="password_only",  # type: ignore[arg-type]
            now=_BASE_NOW,
        )

    with pytest.raises(ValueError, match="challenge_id must be a valid UUID"):
        MfaVerificationProof(
            method=MfaCompletionMethod.MFA_TOTP,
            challenge_id=None,  # type: ignore[arg-type]
        )

    # Deactivate admin -> creation and validation both rejected.
    created = service.create_session_after_mfa(
        sqlite_session,
        user_id=active_admin.id,
        mfa_proof=_mfa_proof(),
        now=_BASE_NOW,
    )
    active_admin.is_active = False
    sqlite_session.commit()

    with pytest.raises(InactiveAdministratorError):
        service.create_session_after_mfa(
            sqlite_session,
            user_id=active_admin.id,
            mfa_proof=_mfa_proof(),
            now=_BASE_NOW,
        )

    with pytest.raises(InactiveAdministratorError):
        service.validate_session(
            sqlite_session,
            raw_token=created.raw_session_token,
            now=_BASE_NOW + timedelta(seconds=5),
        )


def test_missing_malformed_unknown_and_challenge_tokens_rejected(
    sqlite_session: Session,
) -> None:
    """Validation distinguishes missing vs invalid tokens and rejects challenge tokens."""
    _seed_admin(sqlite_session)
    service = SessionService()

    with pytest.raises(UnauthenticatedError) as missing_exc:
        service.validate_session(sqlite_session, raw_token=None, now=_BASE_NOW)
    assert missing_exc.value.code == "unauthenticated"

    with pytest.raises(InvalidSessionError):
        service.validate_session(sqlite_session, raw_token="too-short", now=_BASE_NOW)

    # A valid 256-bit challenge token stored only in auth_challenges is rejected as session.
    challenge_tok = generate_challenge_token()
    with pytest.raises(InvalidSessionError):
        service.validate_session(
            sqlite_session,
            raw_token=challenge_tok.raw_token,
            now=_BASE_NOW,
        )
    assert service.lookup_session_by_token(sqlite_session, "malformed") is None


def test_exact_idle_and_absolute_expiration_boundaries(sqlite_session: Session) -> None:
    """Sessions expire exactly at >= idle_expires_at and >= absolute_expires_at."""
    admin = _seed_admin(sqlite_session)
    service = SessionService(
        SessionConfig(
            idle_timeout_seconds=1800,
            absolute_lifetime_seconds=3600,
            activity_update_interval_seconds=60,
        )
    )
    created = service.create_session_after_mfa(
        sqlite_session,
        user_id=admin.id,
        mfa_proof=_mfa_proof(),
        now=_BASE_NOW,
    )
    sqlite_session.commit()

    # 1 second before idle expiry (non-extending check) is still valid.
    info = service.get_current_session_info(
        sqlite_session,
        raw_token=created.raw_session_token,
        now=_BASE_NOW + timedelta(seconds=1799),
    )
    assert info.id == created.session.id

    # Exact idle expiry boundary (>=) fails with SessionExpiredError.
    with pytest.raises(SessionExpiredError) as idle_exc:
        service.validate_session(
            sqlite_session,
            raw_token=created.raw_session_token,
            now=_BASE_NOW + timedelta(seconds=1800),
        )
    assert idle_exc.value.code == "session_expired"

    # Interactive extension at 25m pushes idle to 55m, then interactive activity at 50m
    # clamps idle_expires_at strictly to absolute_expires_at (60m).
    t_25m = _BASE_NOW + timedelta(minutes=25)
    v1 = service.validate_session(
        sqlite_session,
        raw_token=created.raw_session_token,
        now=t_25m,
    )
    sqlite_session.commit()
    assert v1.activity_extended is True
    assert v1.session.idle_expires_at == t_25m + timedelta(seconds=1800)

    t_50m = _BASE_NOW + timedelta(minutes=50)
    v2 = service.validate_session(
        sqlite_session,
        raw_token=created.raw_session_token,
        now=t_50m,
    )
    sqlite_session.commit()
    assert v2.activity_extended is True
    assert v2.session.idle_expires_at == _BASE_NOW + timedelta(seconds=3600)
    assert v2.session.idle_expires_at == v2.session.absolute_expires_at

    # 1 second before absolute expiry is still valid.
    service.validate_session(
        sqlite_session,
        raw_token=created.raw_session_token,
        allow_idle_extension=False,
        now=_BASE_NOW + timedelta(seconds=3599),
    )

    # Exact absolute expiry boundary (>=) expires cleanly.
    with pytest.raises(SessionExpiredError):
        service.validate_session(
            sqlite_session,
            raw_token=created.raw_session_token,
            now=_BASE_NOW + timedelta(seconds=3600),
        )


# ---------------------------------------------------------------------------
# Activity throttling, non-extending polling, and anti-resurrection
# ---------------------------------------------------------------------------


def test_activity_throttling_and_non_extending_background_polling(
    sqlite_session: Session,
) -> None:
    """Interactive writes throttle to >= 60s; polling routes never extend idle timeout."""
    admin = _seed_admin(sqlite_session)
    service = SessionService()
    created = service.create_session_after_mfa(
        sqlite_session,
        user_id=admin.id,
        mfa_proof=_mfa_proof(),
        now=_BASE_NOW,
    )
    sqlite_session.commit()
    initial_idle = created.session.idle_expires_at

    # 59s interactive request: throttled (no DB update).
    v_59s = service.validate_session(
        sqlite_session,
        raw_token=created.raw_session_token,
        now=_BASE_NOW + timedelta(seconds=59),
    )
    assert v_59s.activity_extended is False
    assert v_59s.session.last_activity_at == _BASE_NOW
    assert v_59s.session.idle_expires_at == initial_idle

    # 5m request on a server-classified non-extending route (allow_idle_extension=False):
    # NEVER extends even though background_poll_opt_out=False.
    v_poll_server = service.validate_session(
        sqlite_session,
        raw_token=created.raw_session_token,
        allow_idle_extension=False,
        background_poll_opt_out=False,
        now=_BASE_NOW + timedelta(minutes=5),
    )
    assert v_poll_server.activity_extended is False
    assert v_poll_server.session.idle_expires_at == initial_idle

    # 10m request with client opt-out (background_poll_opt_out=True): does not extend.
    v_poll_client = service.validate_session(
        sqlite_session,
        raw_token=created.raw_session_token,
        allow_idle_extension=True,
        background_poll_opt_out=True,
        now=_BASE_NOW + timedelta(minutes=10),
    )
    assert v_poll_client.activity_extended is False
    assert v_poll_client.session.idle_expires_at == initial_idle

    # get_current_session_info at 15m: never extends.
    info = service.get_current_session_info(
        sqlite_session,
        raw_token=created.raw_session_token,
        now=_BASE_NOW + timedelta(minutes=15),
    )
    assert info.idle_expires_at == initial_idle

    # Interactive request at 16m (>= 60s): extends idle_expires_at cleanly.
    t_16m = _BASE_NOW + timedelta(minutes=16)
    v_interactive = service.validate_session(
        sqlite_session,
        raw_token=created.raw_session_token,
        now=t_16m,
    )
    sqlite_session.commit()
    assert v_interactive.activity_extended is True
    assert v_interactive.session.last_activity_at == t_16m
    assert v_interactive.session.idle_expires_at == t_16m + timedelta(seconds=1800)


def test_racing_activity_update_cannot_resurrect_revoked_or_move_backwards() -> None:
    """Guarded activity UPDATE predicates block resurrection/regression and trigger revalidation."""
    initial_row, admin = _make_mock_session_and_admin()
    revoked_row, _ = _make_mock_session_and_admin(
        user_id=admin.id,
        session_id=initial_row.id,
        revoked_at=_BASE_NOW + timedelta(minutes=4),
    )

    select_result = MagicMock()
    select_result.one_or_none.return_value = (initial_row, admin.email, admin.is_active)
    # Simulate a racing revoke causing 0 rows updated, followed by authoritative re-read.
    touch_result = MagicMock(rowcount=0)
    revalidation_result = MagicMock()
    revalidation_result.one_or_none.return_value = (
        revoked_row,
        admin.email,
        admin.is_active,
    )

    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = [select_result, touch_result, revalidation_result]

    service = SessionService()
    with pytest.raises(SessionRevokedError):
        service.validate_session(
            mock_db,
            raw_token="A" * 43,
            now=_BASE_NOW + timedelta(minutes=5),
        )

    assert mock_db.execute.call_count == 3
    update_stmt = mock_db.execute.call_args_list[1].args[0]
    pg_sql = str(update_stmt.compile(dialect=postgresql.dialect()))
    assert "auth_sessions.revoked_at IS NULL" in pg_sql
    assert "auth_sessions.idle_expires_at >" in pg_sql
    assert "auth_sessions.absolute_expires_at >" in pg_sql
    assert "auth_sessions.last_activity_at <=" in pg_sql
    assert "auth_sessions.last_activity_at <" in pg_sql
    assert "CASE WHEN" in pg_sql


# ---------------------------------------------------------------------------
# Multi-device sessions, capacity cap (10), eviction, logout, and rotation
# ---------------------------------------------------------------------------


def test_multi_device_laptop_and_mobile_independence_and_revocation(
    sqlite_session: Session,
) -> None:
    """Laptop and mobile sessions stay independent; single logout preserves the other."""
    admin = _seed_admin(sqlite_session)
    service = SessionService()

    laptop = service.create_session_after_mfa(
        sqlite_session,
        user_id=admin.id,
        mfa_proof=_mfa_proof(),
        device_label="Chrome on Windows",
        client_ip="198.51.100.10",
        now=_BASE_NOW,
    )
    mobile = service.create_session_after_mfa(
        sqlite_session,
        user_id=admin.id,
        mfa_proof=_mfa_proof(),
        device_label="Safari on iOS",
        client_ip="203.0.113.88",
        now=_BASE_NOW + timedelta(minutes=2),
    )
    sqlite_session.commit()

    # Independent IDs, tokens, CSRF tokens, and active list ordering.
    assert laptop.session.id != mobile.session.id
    assert laptop.raw_session_token != mobile.raw_session_token
    assert laptop.csrf_token != mobile.csrf_token

    listed = service.list_active_sessions(
        sqlite_session,
        user_id=admin.id,
        current_session_id=laptop.session.id,
        now=_BASE_NOW + timedelta(minutes=3),
    )
    assert len(listed) == 2
    assert {s.id for s in listed} == {laptop.session.id, mobile.session.id}
    assert next(s for s in listed if s.id == laptop.session.id).is_current is True
    assert next(s for s in listed if s.id == mobile.session.id).is_current is False

    # Current-device logout on laptop leaves mobile active.
    logout_res = service.revoke_current_session(
        sqlite_session,
        user_id=admin.id,
        current_session_id=laptop.session.id,
        now=_BASE_NOW + timedelta(minutes=4),
    )
    sqlite_session.commit()
    assert logout_res.revoked is True
    assert logout_res.reason is AuthSessionRevokeReason.LOGOUT

    with pytest.raises(SessionRevokedError):
        service.validate_session(
            sqlite_session,
            raw_token=laptop.raw_session_token,
            now=_BASE_NOW + timedelta(minutes=5),
        )

    mobile_valid = service.validate_session(
        sqlite_session,
        raw_token=mobile.raw_session_token,
        now=_BASE_NOW + timedelta(minutes=5),
    )
    assert mobile_valid.session.id == mobile.session.id

    # Remote revocation of missing or cross-user session raises SessionNotFoundError.
    with pytest.raises(SessionNotFoundError):
        service.revoke_session(
            sqlite_session,
            user_id=admin.id,
            session_id=uuid.uuid4(),
            now=_BASE_NOW + timedelta(minutes=6),
        )

    # Re-revoking already-revoked laptop session is idempotent.
    second_revoke = service.revoke_session(
        sqlite_session,
        user_id=admin.id,
        session_id=laptop.session.id,
        now=_BASE_NOW + timedelta(minutes=6),
    )
    assert second_revoke.revoked is False
    assert second_revoke.already_revoked is True


def test_max_ten_active_sessions_evicts_oldest_and_excludes_expired_sessions(
    sqlite_session: Session,
) -> None:
    """11th active session deterministically evicts oldest; expired/revoked do not count."""
    admin = _seed_admin(sqlite_session)
    service = SessionService()  # default max_active_sessions = 10

    # Insert 2 already-expired and 1 already-revoked sessions; they must NOT count toward cap.
    expired_row = AuthSession(
        id=uuid.uuid4(),
        user_id=admin.id,
        token_digest="1" * 64,
        csrf_token="c" * 43,
        device_label="Expired device",
        created_at=_BASE_NOW - timedelta(hours=3),
        last_activity_at=_BASE_NOW - timedelta(hours=3),
        idle_expires_at=_BASE_NOW - timedelta(hours=2),
        absolute_expires_at=_BASE_NOW - timedelta(hours=1),
    )
    revoked_row = AuthSession(
        id=uuid.uuid4(),
        user_id=admin.id,
        token_digest="2" * 64,
        csrf_token="d" * 43,
        device_label="Revoked device",
        created_at=_BASE_NOW - timedelta(minutes=10),
        last_activity_at=_BASE_NOW - timedelta(minutes=10),
        idle_expires_at=_BASE_NOW + timedelta(minutes=20),
        absolute_expires_at=_BASE_NOW + timedelta(hours=23),
        revoked_at=_BASE_NOW - timedelta(minutes=5),
        revoke_reason=AuthSessionRevokeReason.LOGOUT.value,
    )
    sqlite_session.add_all([expired_row, revoked_row])
    sqlite_session.commit()

    # Create 10 active sessions at 1-minute intervals -> zero evictions.
    created_sessions = []
    for idx in range(10):
        created = service.create_session_after_mfa(
            sqlite_session,
            user_id=admin.id,
            mfa_proof=_mfa_proof(),
            device_label=f"Device {idx}",
            now=_BASE_NOW + timedelta(minutes=idx),
        )
        assert created.evicted_session_ids == ()
        created_sessions.append(created)
    sqlite_session.commit()

    # Touch Device 0 so its last_activity_at becomes newest; now Device 1 is oldest!
    service.validate_session(
        sqlite_session,
        raw_token=created_sessions[0].raw_session_token,
        now=_BASE_NOW + timedelta(minutes=12),
    )
    sqlite_session.commit()

    # 11th session must evict Device 1 (oldest last_activity_at), NOT Device 0!
    eleventh = service.create_session_after_mfa(
        sqlite_session,
        user_id=admin.id,
        mfa_proof=_mfa_proof(),
        device_label="Device 10",
        now=_BASE_NOW + timedelta(minutes=13),
    )
    sqlite_session.commit()

    assert eleventh.evicted_session_ids == (created_sessions[1].session.id,)

    evicted_db_row = sqlite_session.get(AuthSession, created_sessions[1].session.id)
    assert evicted_db_row is not None
    assert evicted_db_row.revoked_at is not None
    assert evicted_db_row.revoke_reason == AuthSessionRevokeReason.SESSION_LIMIT_EXCEEDED.value

    active_list = service.list_active_sessions(
        sqlite_session,
        user_id=admin.id,
        now=_BASE_NOW + timedelta(minutes=14),
    )
    assert len(active_list) == 10
    active_ids = {s.id for s in active_list}
    assert created_sessions[0].session.id in active_ids
    assert created_sessions[1].session.id not in active_ids
    assert eleventh.session.id in active_ids

    eviction_audits = list(
        sqlite_session.execute(
            select(AuditLog).where(
                AuditLog.action == AUDIT_ACTION_SESSION_REVOKED,
                AuditLog.entity_id == created_sessions[1].session.id,
            )
        ).scalars()
    )
    assert len(eviction_audits) == 1
    assert eviction_audits[0].details["reason"] == AuthSessionRevokeReason.SESSION_LIMIT_EXCEEDED.value


def test_logout_all_revokes_all_sessions_and_open_challenges_preserving_active_mfa(
    sqlite_session: Session,
) -> None:
    """Logout-all revokes every active device, open challenges, and pending TOTP only."""
    admin = _seed_admin(sqlite_session)
    service = SessionService()

    s1 = service.create_session_after_mfa(
        sqlite_session, user_id=admin.id, mfa_proof=_mfa_proof(), device_label="Laptop", now=_BASE_NOW
    )
    s2 = service.create_session_after_mfa(
        sqlite_session, user_id=admin.id, mfa_proof=_mfa_proof(), device_label="Phone", now=_BASE_NOW
    )

    open_challenge = AuthChallenge(
        id=uuid.uuid4(),
        user_id=admin.id,
        token_digest="3" * 64,
        purpose=AuthChallengePurpose.MFA_ENROLL.value,
        device_label="Tablet",
        expires_at=_BASE_NOW + timedelta(minutes=5),
        created_at=_BASE_NOW,
    )
    consumed_challenge = AuthChallenge(
        id=uuid.uuid4(),
        user_id=admin.id,
        token_digest="4" * 64,
        purpose=AuthChallengePurpose.MFA_VERIFY.value,
        device_label="Laptop",
        expires_at=_BASE_NOW + timedelta(minutes=5),
        consumed_at=_BASE_NOW + timedelta(seconds=15),
        created_at=_BASE_NOW,
    )
    pending_totp = AuthTotpCredential(
        id=uuid.uuid4(),
        user_id=admin.id,
        enrollment_challenge_id=open_challenge.id,
        secret_ciphertext="enc-pending",
        key_version="v1",
        status=TotpCredentialStatus.PENDING.value,
        created_at=_BASE_NOW,
        updated_at=_BASE_NOW,
    )
    active_totp = AuthTotpCredential(
        id=uuid.uuid4(),
        user_id=admin.id,
        enrollment_challenge_id=None,
        secret_ciphertext="enc-active",
        key_version="v1",
        status=TotpCredentialStatus.ACTIVE.value,
        confirmed_at=_BASE_NOW - timedelta(days=1),
        created_at=_BASE_NOW - timedelta(days=1),
        updated_at=_BASE_NOW - timedelta(days=1),
    )
    sqlite_session.add_all([open_challenge, consumed_challenge, pending_totp, active_totp])
    sqlite_session.commit()

    res = service.revoke_all_sessions(
        sqlite_session,
        user_id=admin.id,
        now=_BASE_NOW + timedelta(minutes=2),
    )
    sqlite_session.commit()

    assert res.revoked_sessions_count == 2
    assert res.revoked_challenges_count == 1
    assert res.disabled_pending_totp_count == 1

    # Both devices are now rejected.
    for tok in (s1.raw_session_token, s2.raw_session_token):
        with pytest.raises(SessionRevokedError):
            service.validate_session(
                sqlite_session,
                raw_token=tok,
                now=_BASE_NOW + timedelta(minutes=3),
            )

    sqlite_session.expire_all()
    assert sqlite_session.get(AuthChallenge, open_challenge.id).revoked_at is not None  # type: ignore[union-attr]
    consumed_after = sqlite_session.get(AuthChallenge, consumed_challenge.id)
    assert consumed_after is not None and consumed_after.revoked_at is None
    pending_after = sqlite_session.get(AuthTotpCredential, pending_totp.id)
    assert pending_after is not None
    assert pending_after.status == TotpCredentialStatus.DISABLED.value
    assert pending_after.enrollment_challenge_id is None
    active_after = sqlite_session.get(AuthTotpCredential, active_totp.id)
    assert active_after is not None
    assert active_after.status == TotpCredentialStatus.ACTIVE.value

    logout_all_audits = list(
        sqlite_session.execute(
            select(AuditLog).where(AuditLog.action == AUDIT_ACTION_LOGOUT_ALL)
        ).scalars()
    )
    assert len(logout_all_audits) == 1
    assert logout_all_audits[0].details["revoked_sessions_count"] == 2


def test_session_rotation_invalidates_old_token_and_optionally_revokes_other_devices(
    sqlite_session: Session,
) -> None:
    """Rotation replaces token/CSRF immediately and optionally revokes peer devices."""
    admin = _seed_admin(sqlite_session)
    service = SessionService()

    laptop = service.create_session_after_mfa(
        sqlite_session, user_id=admin.id, mfa_proof=_mfa_proof(), device_label="Laptop", now=_BASE_NOW
    )
    phone = service.create_session_after_mfa(
        sqlite_session, user_id=admin.id, mfa_proof=_mfa_proof(), device_label="Phone", now=_BASE_NOW
    )
    sqlite_session.commit()

    rotated = service.rotate_session(
        sqlite_session,
        user_id=admin.id,
        current_session_id=laptop.session.id,
        revoke_other_sessions=True,
        invalidate_challenges=True,
        now=_BASE_NOW + timedelta(minutes=5),
    )
    sqlite_session.commit()

    assert rotated.previous_session_id == laptop.session.id
    assert rotated.created.session.id != laptop.session.id
    assert rotated.created.raw_session_token != laptop.raw_session_token
    assert rotated.created.csrf_token != laptop.csrf_token
    assert rotated.revoked_other_sessions_count == 1
    assert rotated.created.raw_session_token not in repr(rotated)

    # Old laptop token & phone token are immediately revoked; new laptop token works.
    with pytest.raises(SessionRevokedError):
        service.validate_session(
            sqlite_session,
            raw_token=laptop.raw_session_token,
            now=_BASE_NOW + timedelta(minutes=6),
        )
    with pytest.raises(SessionRevokedError):
        service.validate_session(
            sqlite_session,
            raw_token=phone.raw_session_token,
            now=_BASE_NOW + timedelta(minutes=6),
        )
    validated_new = service.validate_session(
        sqlite_session,
        raw_token=rotated.created.raw_session_token,
        now=_BASE_NOW + timedelta(minutes=6),
    )
    assert validated_new.session.id == rotated.created.session.id

    rotated_audits = list(
        sqlite_session.execute(
            select(AuditLog).where(AuditLog.action == AUDIT_ACTION_SESSION_ROTATED)
        ).scalars()
    )
    assert len(rotated_audits) == 1


# ---------------------------------------------------------------------------
# Bounded session cleanup
# ---------------------------------------------------------------------------


def test_bounded_session_cleanup_respects_retention_batch_size_and_preserves_active_and_audits(
    sqlite_session: Session,
) -> None:
    """Cleanup removes only past-retention expired/revoked rows in bounded batches."""
    admin = _seed_admin(sqlite_session)
    service = SessionService()

    # Active session (must NEVER be deleted).
    active = service.create_session_after_mfa(
        sqlite_session, user_id=admin.id, mfa_proof=_mfa_proof(), device_label="Active", now=_BASE_NOW
    )
    # Recently revoked (2 days ago, within 7-day retention -> keep).
    recent_revoked = AuthSession(
        id=uuid.uuid4(),
        user_id=admin.id,
        token_digest="a1" * 32,
        csrf_token="x" * 43,
        device_label="Recent revoked",
        created_at=_BASE_NOW - timedelta(days=3),
        last_activity_at=_BASE_NOW - timedelta(days=3),
        idle_expires_at=_BASE_NOW - timedelta(days=2),
        absolute_expires_at=_BASE_NOW - timedelta(days=2),
        revoked_at=_BASE_NOW - timedelta(days=2),
        revoke_reason=AuthSessionRevokeReason.LOGOUT.value,
    )
    # 3 old expired/revoked rows (> 7 days old -> eligible for cleanup).
    old_rows = [
        AuthSession(
            id=uuid.uuid4(),
            user_id=admin.id,
            token_digest=f"b{i}" * 32,
            csrf_token="y" * 43,
            device_label=f"Old {i}",
            created_at=_BASE_NOW - timedelta(days=12 - i),
            last_activity_at=_BASE_NOW - timedelta(days=12 - i),
            idle_expires_at=_BASE_NOW - timedelta(days=11 - i),
            absolute_expires_at=_BASE_NOW - timedelta(days=10 - i),
        )
        for i in range(3)
    ]
    sqlite_session.add_all([recent_revoked, *old_rows])
    sqlite_session.commit()

    audits_before = len(list(sqlite_session.execute(select(AuditLog)).scalars()))

    # Batch 1 (batch_size=2): deletes 2 oldest, reports has_more=True.
    batch1 = service.purge_expired_and_revoked_sessions(
        sqlite_session,
        batch_size=2,
        now=_BASE_NOW,
    )
    sqlite_session.commit()
    assert batch1.deleted_sessions_count == 2
    assert batch1.has_more is True

    # Batch 2 (batch_size=2): deletes remaining 1, reports has_more=False.
    batch2 = service.purge_expired_and_revoked_sessions(
        sqlite_session,
        batch_size=2,
        now=_BASE_NOW,
    )
    sqlite_session.commit()
    assert batch2.deleted_sessions_count == 1
    assert batch2.has_more is False

    # Active session, recent-revoked session, and all audit logs remain intact.
    assert sqlite_session.get(AuthSession, active.session.id) is not None
    assert sqlite_session.get(AuthSession, recent_revoked.id) is not None
    audits_after = len(list(sqlite_session.execute(select(AuditLog)).scalars()))
    assert audits_after == audits_before


# ---------------------------------------------------------------------------
# Transaction atomicity, PostgreSQL FOR UPDATE, and fail-closed DB outages
# ---------------------------------------------------------------------------


def test_outer_transaction_rollback_reverts_session_and_audit_atomically(
    sqlite_session: Session,
) -> None:
    """Service methods perform no hidden commits; outer rollback reverts all writes."""
    admin = _seed_admin(sqlite_session)
    service = SessionService()

    created = service.create_session_after_mfa(
        sqlite_session,
        user_id=admin.id,
        mfa_proof=_mfa_proof(),
        device_label="Rolled back",
        now=_BASE_NOW,
    )
    # Caller rolls back instead of committing.
    sqlite_session.rollback()

    assert sqlite_session.get(AuthSession, created.session.id) is None
    assert list(sqlite_session.execute(select(AuditLog)).scalars()) == []


def test_session_creation_uses_postgresql_for_update_locks_and_never_commits() -> None:
    """Compiled PostgreSQL queries lock users (scalar projection) and auth_sessions FOR UPDATE."""
    admin_id = uuid.uuid4()
    user_result = MagicMock()
    user_result.one_or_none.return_value = (admin_id, True)
    active_result = MagicMock()
    active_result.scalars.return_value = []
    update_user_result = MagicMock(rowcount=1)

    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = [user_result, active_result, update_user_result]

    service = SessionService()
    service.create_session_after_mfa(
        mock_db,
        user_id=admin_id,
        mfa_proof=_mfa_proof(),
        now=_BASE_NOW,
    )

    mock_db.commit.assert_not_called()
    mock_db.flush.assert_called_once()

    user_lock_sql = str(
        mock_db.execute.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    )
    active_lock_sql = str(
        mock_db.execute.call_args_list[1].args[0].compile(dialect=postgresql.dialect())
    )
    assert "SELECT users.id, users.is_active" in user_lock_sql
    assert "FROM users" in user_lock_sql and "FOR UPDATE" in user_lock_sql
    assert "FROM auth_sessions" in active_lock_sql and "FOR UPDATE" in active_lock_sql
    assert "ORDER BY auth_sessions.last_activity_at ASC" in active_lock_sql


def test_database_outage_fails_closed_without_leaking_db_details() -> None:
    """SQLAlchemy errors raise AuthStorageUnavailableError with zero raw DB details."""
    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = OperationalError(
        "SELECT ...",
        {},
        Exception("FATAL: password auth failed for FAKE_DB_SECRET at db.invalid"),
    )
    service = SessionService()

    with pytest.raises(AuthStorageUnavailableError) as exc_info:
        service.validate_session(mock_db, raw_token="A" * 43, now=_BASE_NOW)

    assert exc_info.value.code == "auth_unavailable"
    assert exc_info.value.__cause__ is None
    assert "FAKE_DB_SECRET" not in str(exc_info.value)
    assert "db.invalid" not in str(exc_info.value)


def test_capacity_eviction_tie_breaks_by_created_at_then_id(
    sqlite_session: Session,
) -> None:
    """When last_activity_at ties, eviction breaks ties deterministically by created_at then id."""
    admin = _seed_admin(sqlite_session)
    service = SessionService(SessionConfig(max_active_sessions=2))

    # Two active sessions sharing identical last_activity_at but different created_at.
    older_created = AuthSession(
        id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        user_id=admin.id,
        token_digest="c1" * 32,
        csrf_token="e" * 43,
        device_label="Older created",
        created_at=_BASE_NOW - timedelta(minutes=5),
        last_activity_at=_BASE_NOW,
        idle_expires_at=_BASE_NOW + timedelta(minutes=30),
        absolute_expires_at=_BASE_NOW + timedelta(hours=24),
    )
    newer_created = AuthSession(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        user_id=admin.id,
        token_digest="c2" * 32,
        csrf_token="f" * 43,
        device_label="Newer created",
        created_at=_BASE_NOW - timedelta(minutes=1),
        last_activity_at=_BASE_NOW,
        idle_expires_at=_BASE_NOW + timedelta(minutes=30),
        absolute_expires_at=_BASE_NOW + timedelta(hours=24),
    )
    sqlite_session.add_all([older_created, newer_created])
    sqlite_session.commit()

    created = service.create_session_after_mfa(
        sqlite_session,
        user_id=admin.id,
        mfa_proof=_mfa_proof(),
        device_label="Third device",
        now=_BASE_NOW + timedelta(seconds=10),
    )
    sqlite_session.commit()

    assert created.evicted_session_ids == (older_created.id,)


def test_rotate_session_rejects_revoked_and_expired_sessions(
    sqlite_session: Session,
) -> None:
    """rotate_session refuses already-revoked or expired sessions cleanly."""
    admin = _seed_admin(sqlite_session)
    service = SessionService()

    s_revoked = service.create_session_after_mfa(
        sqlite_session, user_id=admin.id, mfa_proof=_mfa_proof(), device_label="A", now=_BASE_NOW
    )
    s_expired = service.create_session_after_mfa(
        sqlite_session, user_id=admin.id, mfa_proof=_mfa_proof(), device_label="B", now=_BASE_NOW
    )
    service.revoke_current_session(
        sqlite_session,
        user_id=admin.id,
        current_session_id=s_revoked.session.id,
        now=_BASE_NOW + timedelta(seconds=5),
    )
    sqlite_session.commit()

    with pytest.raises(SessionRevokedError):
        service.rotate_session(
            sqlite_session,
            user_id=admin.id,
            current_session_id=s_revoked.session.id,
            now=_BASE_NOW + timedelta(seconds=10),
        )

    with pytest.raises(SessionExpiredError):
        service.rotate_session(
            sqlite_session,
            user_id=admin.id,
            current_session_id=s_expired.session.id,
            now=_BASE_NOW + timedelta(minutes=30),
        )


def test_naive_timestamp_is_rejected_by_session_service(sqlite_session: Session) -> None:
    """Passing a naive datetime (without tzinfo) fails fast instead of mixing timezones."""
    admin = _seed_admin(sqlite_session)
    service = SessionService()

    with pytest.raises(ValueError, match="timezone-aware UTC"):
        service.list_active_sessions(
            sqlite_session,
            user_id=admin.id,
            now=datetime(2026, 12, 18, 12, 0, 0),
        )


# ---------------------------------------------------------------------------
# VF-012A.1 regression tests: revalidation, admin freshness & MFA boundaries
# ---------------------------------------------------------------------------


def _make_mock_session_and_admin(
    *,
    admin_active: bool = True,
    revoked_at: datetime | None = None,
    last_activity_at: datetime = _BASE_NOW,
    idle_expires_at: datetime | None = None,
    absolute_expires_at: datetime | None = None,
    user_id: uuid.UUID | None = None,
    session_id: uuid.UUID | None = None,
) -> tuple[AuthSession, User]:
    uid = user_id or uuid.uuid4()
    sid = session_id or uuid.uuid4()
    admin = User(
        id=uid,
        email="admin@example.invalid",
        password_hash="$argon2id$v=19$m=19456,t=2,p=1$s$h",
        is_active=admin_active,
    )
    row = AuthSession(
        id=sid,
        user_id=uid,
        token_digest=digest_session_token("A" * 43),
        csrf_token="b" * 43,
        device_label="Chrome on Windows",
        ip_prefix="203.0.113.0/24",
        created_at=_BASE_NOW,
        last_activity_at=last_activity_at,
        idle_expires_at=(
            idle_expires_at
            if idle_expires_at is not None
            else _BASE_NOW + timedelta(minutes=30)
        ),
        absolute_expires_at=(
            absolute_expires_at
            if absolute_expires_at is not None
            else _BASE_NOW + timedelta(hours=24)
        ),
        revoked_at=revoked_at,
        revoke_reason=(
            AuthSessionRevokeReason.LOGOUT.value if revoked_at is not None else None
        ),
    )
    return row, admin


def test_validate_session_revalidates_and_rejects_concurrent_revocation_on_zero_rowcount() -> None:
    """When guarded activity UPDATE returns 0 rows due to concurrent revoke, reject."""
    initial_row, admin = _make_mock_session_and_admin()
    revoked_row, _ = _make_mock_session_and_admin(
        user_id=admin.id,
        session_id=initial_row.id,
        revoked_at=_BASE_NOW + timedelta(minutes=4),
    )

    first_select = MagicMock()
    first_select.one_or_none.return_value = (initial_row, admin.email, admin.is_active)
    touch_zero = MagicMock(rowcount=0)
    revalidation_select = MagicMock()
    revalidation_select.one_or_none.return_value = (
        revoked_row,
        admin.email,
        admin.is_active,
    )

    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = [first_select, touch_zero, revalidation_select]

    service = SessionService()
    with pytest.raises(SessionRevokedError):
        service.validate_session(
            mock_db,
            raw_token="A" * 43,
            now=_BASE_NOW + timedelta(minutes=5),
        )
    assert mock_db.execute.call_count == 3


def test_validate_session_revalidates_and_rejects_concurrent_deletion_on_zero_rowcount() -> None:
    """When guarded activity UPDATE returns 0 rows due to concurrent deletion, reject."""
    initial_row, admin = _make_mock_session_and_admin()

    first_select = MagicMock()
    first_select.one_or_none.return_value = (initial_row, admin.email, admin.is_active)
    touch_zero = MagicMock(rowcount=0)
    revalidation_select = MagicMock()
    revalidation_select.one_or_none.return_value = None

    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = [first_select, touch_zero, revalidation_select]

    service = SessionService()
    with pytest.raises(InvalidSessionError):
        service.validate_session(
            mock_db,
            raw_token="A" * 43,
            now=_BASE_NOW + timedelta(minutes=5),
        )
    assert mock_db.execute.call_count == 3


def test_validate_session_revalidates_and_rejects_concurrent_expiration_on_zero_rowcount() -> None:
    """When guarded activity UPDATE returns 0 rows and session is expired, reject."""
    initial_row, admin = _make_mock_session_and_admin()
    expired_row, _ = _make_mock_session_and_admin(
        user_id=admin.id,
        session_id=initial_row.id,
        idle_expires_at=_BASE_NOW + timedelta(minutes=5),
    )

    first_select = MagicMock()
    first_select.one_or_none.return_value = (initial_row, admin.email, admin.is_active)
    touch_zero = MagicMock(rowcount=0)
    revalidation_select = MagicMock()
    revalidation_select.one_or_none.return_value = (
        expired_row,
        admin.email,
        admin.is_active,
    )

    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = [first_select, touch_zero, revalidation_select]

    service = SessionService()
    with pytest.raises(SessionExpiredError):
        service.validate_session(
            mock_db,
            raw_token="A" * 43,
            now=_BASE_NOW + timedelta(minutes=5),
        )
    assert mock_db.execute.call_count == 3


def test_validate_session_revalidates_and_rejects_concurrent_admin_deactivation() -> None:
    """When guarded activity UPDATE returns 0 rows and admin was deactivated, reject."""
    initial_row, admin = _make_mock_session_and_admin(admin_active=True)

    first_select = MagicMock()
    first_select.one_or_none.return_value = (initial_row, admin.email, True)
    touch_zero = MagicMock(rowcount=0)
    revalidation_select = MagicMock()
    revalidation_select.one_or_none.return_value = (initial_row, admin.email, False)

    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = [first_select, touch_zero, revalidation_select]

    service = SessionService()
    with pytest.raises(InactiveAdministratorError):
        service.validate_session(
            mock_db,
            raw_token="A" * 43,
            now=_BASE_NOW + timedelta(minutes=5),
        )
    assert mock_db.execute.call_count == 3


def test_validate_session_returns_refreshed_state_after_concurrent_activity_extension() -> None:
    """When another request concurrently extended activity, return refreshed state without second UPDATE."""
    initial_row, admin = _make_mock_session_and_admin(last_activity_at=_BASE_NOW)
    concurrent_time = _BASE_NOW + timedelta(minutes=4, seconds=30)
    refreshed_row, _ = _make_mock_session_and_admin(
        user_id=admin.id,
        session_id=initial_row.id,
        last_activity_at=concurrent_time,
        idle_expires_at=concurrent_time + timedelta(minutes=30),
    )

    first_select = MagicMock()
    first_select.one_or_none.return_value = (initial_row, admin.email, True)
    touch_zero = MagicMock(rowcount=0)
    revalidation_select = MagicMock()
    revalidation_select.one_or_none.return_value = (refreshed_row, admin.email, True)

    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = [first_select, touch_zero, revalidation_select]

    service = SessionService()
    validated = service.validate_session(
        mock_db,
        raw_token="A" * 43,
        now=_BASE_NOW + timedelta(minutes=5),
    )

    assert mock_db.execute.call_count == 3
    assert validated.activity_extended is False
    assert validated.session.last_activity_at == concurrent_time
    assert validated.session.idle_expires_at == concurrent_time + timedelta(minutes=30)


def test_validate_session_fails_closed_on_storage_error_during_revalidation() -> None:
    """Database outage during revalidation fails closed as AuthStorageUnavailableError."""
    initial_row, admin = _make_mock_session_and_admin()

    first_select = MagicMock()
    first_select.one_or_none.return_value = (initial_row, admin.email, True)
    touch_zero = MagicMock(rowcount=0)

    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = [
        first_select,
        touch_zero,
        OperationalError("SELECT ...", {}, Exception("revalidation DB down SECRET_XYZ")),
    ]

    service = SessionService()
    with pytest.raises(AuthStorageUnavailableError) as exc_info:
        service.validate_session(
            mock_db,
            raw_token="A" * 43,
            now=_BASE_NOW + timedelta(minutes=5),
        )
    assert "SECRET_XYZ" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def test_validate_session_successful_update_performs_no_redundant_revalidation() -> None:
    """When guarded UPDATE affects 1 row, no redundant third SELECT query is executed."""
    initial_row, admin = _make_mock_session_and_admin(last_activity_at=_BASE_NOW)
    first_select = MagicMock()
    first_select.one_or_none.return_value = (initial_row, admin.email, True)
    touch_one = MagicMock(rowcount=1)

    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = [first_select, touch_one]

    service = SessionService()
    t_5m = _BASE_NOW + timedelta(minutes=5)
    validated = service.validate_session(mock_db, raw_token="A" * 43, now=t_5m)

    assert mock_db.execute.call_count == 2
    assert validated.activity_extended is True
    assert validated.session.last_activity_at == t_5m


def test_validate_session_non_extending_polling_performs_single_read_without_writes() -> None:
    """Non-extending polling performs exactly one SELECT and zero UPDATE writes."""
    initial_row, admin = _make_mock_session_and_admin(last_activity_at=_BASE_NOW)
    first_select = MagicMock()
    first_select.one_or_none.return_value = (initial_row, admin.email, True)

    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = [first_select]

    service = SessionService()
    validated = service.validate_session(
        mock_db,
        raw_token="A" * 43,
        allow_idle_extension=False,
        now=_BASE_NOW + timedelta(minutes=10),
    )

    assert mock_db.execute.call_count == 1
    assert validated.activity_extended is False


def test_create_session_rejects_cached_active_admin_after_db_deactivation(
    sqlite_session: Session,
) -> None:
    """Previously cached active User in identity map cannot receive a session after DB deactivation."""
    admin = _seed_admin(sqlite_session, is_active=True)
    # Keep active User loaded in SQLAlchemy identity map (expire_on_commit=False).
    assert sqlite_session.get(User, admin.id) is admin
    assert admin.is_active is True

    # Simulate external/concurrent deactivation in the database without updating identity map.
    deactivate_res = sqlite_session.execute(
        update(User)
        .where(User.id == admin.id)
        .values(is_active=False)
        .execution_options(synchronize_session=False)
    )
    assert deactivate_res.rowcount == 1
    assert admin.is_active is True  # identity map still holds stale True!

    service = SessionService()
    with pytest.raises(InactiveAdministratorError):
        service.create_session_after_mfa(
            sqlite_session,
            user_id=admin.id,
            mfa_proof=_mfa_proof(),
            now=_BASE_NOW,
        )


def test_rotate_session_rejects_cached_active_admin_after_db_deactivation(
    sqlite_session: Session,
) -> None:
    """Previously cached active User cannot rotate an existing session after DB deactivation."""
    admin = _seed_admin(sqlite_session, is_active=True)
    service = SessionService()
    created = service.create_session_after_mfa(
        sqlite_session,
        user_id=admin.id,
        mfa_proof=_mfa_proof(),
        now=_BASE_NOW,
    )
    sqlite_session.commit()

    assert admin.is_active is True
    deactivate_res = sqlite_session.execute(
        update(User)
        .where(User.id == admin.id)
        .values(is_active=False)
        .execution_options(synchronize_session=False)
    )
    assert deactivate_res.rowcount == 1
    assert admin.is_active is True  # stale identity map

    with pytest.raises(InactiveAdministratorError):
        service.rotate_session(
            sqlite_session,
            user_id=admin.id,
            current_session_id=created.session.id,
            now=_BASE_NOW + timedelta(minutes=2),
        )


def test_lock_active_user_preserves_pending_caller_orm_changes_during_rotation(
    sqlite_session: Session,
) -> None:
    """Authoritative admin refresh must not discard pending caller ORM changes (e.g. password change)."""
    admin = _seed_admin(sqlite_session, is_active=True)
    service = SessionService()
    created = service.create_session_after_mfa(
        sqlite_session,
        user_id=admin.id,
        mfa_proof=_mfa_proof(),
        now=_BASE_NOW,
    )
    sqlite_session.commit()

    # Caller updates password_hash on the ORM instance inside the outer transaction before rotating.
    updated_hash = "$argon2id$v=19$m=19456,t=2,p=1$rotatedsalt$rotatedhash"
    admin.password_hash = updated_hash

    rotated = service.rotate_session(
        sqlite_session,
        user_id=admin.id,
        current_session_id=created.session.id,
        now=_BASE_NOW + timedelta(minutes=2),
    )
    sqlite_session.commit()

    sqlite_session.expire_all()
    reloaded = sqlite_session.get(User, admin.id)
    assert reloaded is not None
    assert reloaded.password_hash == updated_hash
    assert rotated.created.session.id != created.session.id


def test_revoke_all_sessions_works_for_disabled_admin_and_preserves_pending_disable(
    sqlite_session: Session,
) -> None:
    """Incident handling can revoke sessions for a disabled admin and preserve pending is_active=False."""
    admin = _seed_admin(sqlite_session, is_active=True)
    service = SessionService()
    service.create_session_after_mfa(
        sqlite_session,
        user_id=admin.id,
        mfa_proof=_mfa_proof(),
        now=_BASE_NOW,
    )
    sqlite_session.commit()

    # Disable admin in caller transaction and revoke all sessions atomically.
    admin.is_active = False
    res = service.revoke_all_sessions(
        sqlite_session,
        user_id=admin.id,
        reason=AuthSessionRevokeReason.ADMIN_DISABLED,
        now=_BASE_NOW + timedelta(minutes=1),
    )
    sqlite_session.commit()

    assert res.revoked_sessions_count == 1
    sqlite_session.expire_all()
    reloaded = sqlite_session.get(User, admin.id)
    assert reloaded is not None and reloaded.is_active is False

    # Missing administrator still fails safely.
    with pytest.raises(InactiveAdministratorError):
        service.revoke_all_sessions(
            sqlite_session,
            user_id=uuid.uuid4(),
            now=_BASE_NOW + timedelta(minutes=2),
        )


def test_mfa_completion_method_excludes_session_rotation_and_enforces_challenge_id() -> None:
    """SESSION_ROTATION is not an allowed MFA completion method; challenge_id is mandatory."""
    assert [m.value for m in MfaCompletionMethod] == [
        "mfa_totp",
        "mfa_enrollment",
        "mfa_recovery",
    ]
    assert not hasattr(MfaCompletionMethod, "SESSION_ROTATION")

    with pytest.raises(ValueError):
        MfaCompletionMethod("session_rotation")

    with pytest.raises(ValueError):
        MfaVerificationProof(
            method=MfaCompletionMethod.MFA_TOTP,
            challenge_id=None,  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError):
        MfaVerificationProof(
            method=MfaCompletionMethod.MFA_TOTP,
            challenge_id="not-a-uuid",  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError):
        MfaVerificationProof(
            method="mfa_totp",  # type: ignore[arg-type]
            challenge_id=uuid.uuid4(),
        )


@pytest.mark.parametrize(
    "method",
    [
        MfaCompletionMethod.MFA_TOTP,
        MfaCompletionMethod.MFA_ENROLLMENT,
        MfaCompletionMethod.MFA_RECOVERY,
    ],
)
def test_all_approved_mfa_methods_issue_sessions_with_challenge_audit(
    sqlite_session: Session,
    method: MfaCompletionMethod,
) -> None:
    """All three approved MFA methods issue sessions and record auth.login_succeeded."""
    admin = _seed_admin(sqlite_session, email=f"{method.value}@example.invalid")
    service = SessionService()
    challenge_id = uuid.uuid4()

    created = service.create_session_after_mfa(
        sqlite_session,
        user_id=admin.id,
        mfa_proof=MfaVerificationProof(method=method, challenge_id=challenge_id),
        now=_BASE_NOW,
    )
    sqlite_session.commit()

    audits = list(
        sqlite_session.execute(
            select(AuditLog).where(AuditLog.entity_id == created.session.id)
        ).scalars()
    )
    assert len(audits) == 1
    assert audits[0].action == AUDIT_ACTION_LOGIN_SUCCEEDED
    assert audits[0].details["auth_method"] == method.value
    assert audits[0].details["challenge_id"] == str(challenge_id)


def test_rotate_session_rejects_missing_or_other_users_session(
    sqlite_session: Session,
) -> None:
    """rotate_session strictly requires an existing active session owned by the same admin."""
    admin_a = _seed_admin(sqlite_session, email="admin-a@example.invalid")
    admin_b = _seed_admin(sqlite_session, email="admin-b@example.invalid")
    service = SessionService()

    session_a = service.create_session_after_mfa(
        sqlite_session,
        user_id=admin_a.id,
        mfa_proof=_mfa_proof(),
        now=_BASE_NOW,
    )
    sqlite_session.commit()

    with pytest.raises(SessionNotFoundError):
        service.rotate_session(
            sqlite_session,
            user_id=admin_a.id,
            current_session_id=uuid.uuid4(),
            now=_BASE_NOW + timedelta(minutes=1),
        )

    with pytest.raises(SessionNotFoundError):
        service.rotate_session(
            sqlite_session,
            user_id=admin_b.id,
            current_session_id=session_a.session.id,
            now=_BASE_NOW + timedelta(minutes=1),
        )


def test_rotate_session_evaluates_expiration_after_lock_acquisition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When now=None, wall-clock expiration check runs AFTER acquiring FOR UPDATE locks."""
    admin_id = uuid.uuid4()
    session_row, _ = _make_mock_session_and_admin(
        user_id=admin_id,
        idle_expires_at=_BASE_NOW + timedelta(seconds=10),
    )
    clock_ticks = iter(
        [
            _BASE_NOW + timedelta(seconds=15),  # post-lock instant: already expired!
        ]
    )
    locks_acquired = False

    def fake_resolve_now(explicit: datetime | None) -> datetime:
        if explicit is not None:
            return explicit
        assert locks_acquired is True, "Clock must be read AFTER acquiring FOR UPDATE locks"
        return next(clock_ticks)

    user_result = MagicMock()
    user_result.one_or_none.return_value = (admin_id, True)
    session_result = MagicMock()
    session_result.scalar_one_or_none.return_value = session_row

    call_count = 0

    def execute_side_effect(*_args: object, **_kwargs: object) -> MagicMock:
        nonlocal call_count, locks_acquired
        call_count += 1
        if call_count == 1:
            return user_result
        locks_acquired = True
        return session_result

    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = execute_side_effect

    monkeypatch.setattr("app.auth.sessions._resolve_now", fake_resolve_now)

    service = SessionService()
    with pytest.raises(SessionExpiredError):
        service.rotate_session(
            mock_db,
            user_id=admin_id,
            current_session_id=session_row.id,
            now=None,
        )


def test_validate_session_revalidates_when_update_rowcount_is_unreliable() -> None:
    """An unreliable rowcount (-1 / None) triggers authoritative revalidation rather than assuming success."""
    initial_row, admin = _make_mock_session_and_admin()
    revoked_row, _ = _make_mock_session_and_admin(
        user_id=admin.id,
        session_id=initial_row.id,
        revoked_at=_BASE_NOW + timedelta(minutes=4),
    )

    first_select = MagicMock()
    first_select.one_or_none.return_value = (initial_row, admin.email, True)
    unreliable_touch = MagicMock(rowcount=-1)
    revalidation_select = MagicMock()
    revalidation_select.one_or_none.return_value = (revoked_row, admin.email, True)

    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = [first_select, unreliable_touch, revalidation_select]

    service = SessionService()
    with pytest.raises(SessionRevokedError):
        service.validate_session(
            mock_db,
            raw_token="A" * 43,
            now=_BASE_NOW + timedelta(minutes=5),
        )
    assert mock_db.execute.call_count == 3


def test_validate_session_revalidation_detects_in_place_orm_ownership_mutation() -> None:
    """Immutable original session/user IDs catch ownership drift even when ORM mutates in-place."""
    shared_row, admin = _make_mock_session_and_admin()
    other_user_id = uuid.uuid4()

    first_select = MagicMock()
    first_select.one_or_none.return_value = (shared_row, admin.email, True)
    touch_zero = MagicMock(rowcount=0)

    def mutate_in_place_and_return(*_args: object, **_kwargs: object) -> MagicMock:
        # Simulate SQLAlchemy populate_existing=True mutating the SAME ORM instance in-place.
        shared_row.user_id = other_user_id
        refreshed = MagicMock()
        refreshed.one_or_none.return_value = (shared_row, admin.email, True)
        return refreshed

    call_idx = 0

    def execute_side_effect(*args: object, **kwargs: object) -> MagicMock:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return first_select
        if call_idx == 2:
            return touch_zero
        return mutate_in_place_and_return(*args, **kwargs)

    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = execute_side_effect

    service = SessionService()
    with pytest.raises(InvalidSessionError):
        service.validate_session(
            mock_db,
            raw_token="A" * 43,
            now=_BASE_NOW + timedelta(minutes=5),
        )
    assert mock_db.execute.call_count == 3


def test_validate_session_revalidation_uses_fresh_time_after_waiting_and_preserves_explicit_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When now=None, revalidation re-checks expiry with a fresh clock; explicit clocks stay exact."""
    initial_row, admin = _make_mock_session_and_admin(
        last_activity_at=_BASE_NOW,
        idle_expires_at=_BASE_NOW + timedelta(minutes=30),
    )

    # Wall-clock mode (now=None): initial check at +29m55s (valid), UPDATE waits 10s,
    # revalidation reads fresh clock +30m05s -> expired!
    clock_ticks = iter(
        [
            _BASE_NOW + timedelta(minutes=29, seconds=55),
            _BASE_NOW + timedelta(minutes=30, seconds=5),
        ]
    )

    def fake_resolve_now(explicit: datetime | None) -> datetime:
        if explicit is not None:
            return explicit
        return next(clock_ticks)

    first_select = MagicMock()
    first_select.one_or_none.return_value = (initial_row, admin.email, True)
    touch_zero = MagicMock(rowcount=0)
    revalidation_select = MagicMock()
    revalidation_select.one_or_none.return_value = (initial_row, admin.email, True)

    mock_db = MagicMock(spec=Session)
    mock_db.execute.side_effect = [first_select, touch_zero, revalidation_select]
    monkeypatch.setattr("app.auth.sessions._resolve_now", fake_resolve_now)

    service = SessionService()
    with pytest.raises(SessionExpiredError):
        service.validate_session(mock_db, raw_token="A" * 43, now=None)

    # Explicit test clock mode: deterministic timestamp is preserved across revalidation.
    explicit_t = _BASE_NOW + timedelta(minutes=29, seconds=55)
    mock_db_explicit = MagicMock(spec=Session)
    mock_db_explicit.execute.side_effect = [first_select, touch_zero, revalidation_select]
    validated = service.validate_session(mock_db_explicit, raw_token="A" * 43, now=explicit_t)
    assert validated.session.id == initial_row.id
    assert validated.activity_extended is False
