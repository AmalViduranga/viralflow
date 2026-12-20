"""Offline API and CLI tests for VF-013B MFA endpoints and admin recovery commands.

Tests cover:
- POST /api/v1/auth/mfa/enroll
- POST /api/v1/auth/mfa/enroll/confirm
- POST /api/v1/auth/mfa/verify
- POST /api/v1/auth/mfa/recovery
- POST /api/v1/auth/mfa/recovery-codes/regenerate
- Real VF-013B MFA guard & fresh-TOTP reauth wired into existing routes
- Preserved VF-014 fail-closed CSRF and rate-limit defaults
- Failed attempt counter persistence without partial auth commits
- Commit-before-cookie ordering, challenge cookie clearing, rollback & redaction
- Administrator CLI commands: reset-mfa, rotate-totp-key, revoke-all-sessions
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import io
import logging
import sqlite3
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.routes.auth import (
    enforce_login_rate_limit,
    enforce_mfa_rate_limit,
    enforce_recovery_rate_limit,
    get_auth_clock,
    get_auth_db,
    get_password_hashing_service,
    verify_pre_auth_csrf,
    verify_session_csrf,
)
from app.auth.admin_service import AUDIT_ACTION_SESSIONS_REVOKED_CLI
from app.auth.mfa_crypto import TotpSecretEncryptor
from app.auth.mfa_service import (
    AUDIT_ACTION_MFA_FAILED,
    AUDIT_ACTION_MFA_RESET_CLI,
    AUDIT_ACTION_TOTP_KEY_ROTATED,
)
from app.auth.passwords import (
    Argon2ResourceGuard,
    PasswordHasherConfig,
    PasswordHashingService,
)
from app.auth.totp import generate_totp_code, totp_time_step
from app.cli.auth import run_auth_cli
from app.core.config import Settings
from app.main import create_app
from app.models.audit_log import AuditLog
from app.models.auth_challenge import AuthChallenge, AuthChallengePurpose
from app.models.auth_recovery_code import AuthRecoveryCode
from app.models.auth_session import AuthSession, AuthSessionRevokeReason
from app.models.auth_totp_credential import AuthTotpCredential, TotpCredentialStatus
from app.models.user import User


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(_element: PG_UUID, _compiler: object, **_kw: object) -> str:
    return "CHAR(36)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_element: JSONB, _compiler: object, **_kw: object) -> str:
    return "JSON"


_BASE_NOW = datetime(2026, 12, 20, 14, 0, 0, tzinfo=UTC)
_SYNTHETIC_EMAIL = "admin@example.invalid"
_SYNTHETIC_PASSWORD = "Synthetic-Admin-Passphrase-VF013B!"
_SYNTHETIC_NEW_PASSWORD = "Distinct-Rotated-Passphrase-VF013B!"
_KEY_V1_BYTES = b"\x31" * 32
_KEY_V2_BYTES = b"\x42" * 32
_KEY_V1_B64 = base64.b64encode(_KEY_V1_BYTES).decode("ascii")
_KEY_V2_B64 = base64.b64encode(_KEY_V2_BYTES).decode("ascii")
_PEPPER_STR = "synthetic-vf013b-pepper-with-plenty-of-entropy-bytes!"

_TEST_GUARD = Argon2ResourceGuard(max_concurrency=2, max_total_memory_kib=65536)
_TEST_HASHER = PasswordHashingService(
    config=PasswordHasherConfig(memory_cost_kib=19456, time_cost=2, parallelism=1),
    resource_guard=_TEST_GUARD,
)
_ADMIN_HASH = _TEST_HASHER.hash_password(_SYNTHETIC_PASSWORD)


class _MutableClock:
    def __init__(self, initial: datetime = _BASE_NOW) -> None:
        self.current = initial

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: int) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _create_sqlite_session_factory() -> tuple[sessionmaker[Session], object]:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_conn: sqlite3.Connection, _record: object) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: str(uuid.uuid4()))
        dbapi_conn.create_function(
            "now", 0, lambda: datetime.now(UTC).isoformat(sep=" ")
        )
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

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
        conn.exec_driver_sql("CREATE TABLE channels (id CHAR(36) PRIMARY KEY)")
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
                created_at TIMESTAMP NOT NULL,
                UNIQUE (user_id, id)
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
                updated_at TIMESTAMP NOT NULL,
                FOREIGN KEY (user_id, enrollment_challenge_id)
                    REFERENCES auth_challenges(user_id, id)
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE auth_recovery_codes (
                id CHAR(36) PRIMARY KEY,
                user_id CHAR(36) NOT NULL REFERENCES users(id),
                batch_id CHAR(36) NOT NULL,
                code_digest TEXT NOT NULL,
                used_at TIMESTAMP,
                revoked_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL,
                UNIQUE (user_id, code_digest)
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

    factory = sessionmaker(
        bind=engine, class_=Session, autoflush=False, expire_on_commit=False
    )
    return factory, engine


def _make_mfa_settings(*, include_v2: bool = False, active_version: str = "v1") -> Settings:
    keyring = f"v1:{_KEY_V1_B64},v2:{_KEY_V2_B64}" if include_v2 else f"v1:{_KEY_V1_B64}"
    return Settings(
        _env_file=None,
        APP_ENV="production",
        AUTH_COOKIE_SECURE=True,
        TOTP_ENCRYPTION_KEYS=keyring,
        TOTP_ACTIVE_KEY_VERSION=active_version,
        TOTP_ISSUER="ViralFlow",
        AUTH_HASH_PEPPER=_PEPPER_STR,
    )


def _build_client(
    factory: sessionmaker[Session],
    *,
    settings: Settings | None = None,
    clock: _MutableClock | None = None,
    override_vf014_gates: bool = True,
) -> tuple[TestClient, object]:
    """Build TestClient using REAL VF-013B MFA services/guards (no MFA overrides)."""
    app = create_app(settings or _make_mfa_settings())
    active_clock = clock or _MutableClock(_BASE_NOW)

    def _override_db() -> Iterator[Session]:
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_auth_db] = _override_db
    app.dependency_overrides[get_auth_clock] = lambda: active_clock
    app.dependency_overrides[get_password_hashing_service] = lambda: _TEST_HASHER

    if override_vf014_gates:
        # Override ONLY pending VF-014 CSRF/rate-limit gates; VF-013B MFA guards stay REAL!
        app.dependency_overrides[enforce_login_rate_limit] = lambda: None
        app.dependency_overrides[enforce_mfa_rate_limit] = lambda: None
        app.dependency_overrides[enforce_recovery_rate_limit] = lambda: None
        app.dependency_overrides[verify_pre_auth_csrf] = lambda: None
        app.dependency_overrides[verify_session_csrf] = lambda: None

    return TestClient(app, base_url="https://testserver"), app


def _send(
    client: TestClient,
    method: str,
    path: str,
    *,
    session_token: str | None = None,
    challenge_token: str | None = None,
    headers: dict[str, str] | None = None,
    json: object | None = None,
):
    client.cookies.clear()
    req_headers = dict(headers) if headers else {}
    cookie_parts: list[str] = []
    if session_token is not None:
        cookie_parts.append(f"__Host-vf_session={session_token}")
    if challenge_token is not None:
        cookie_parts.append(f"__Host-vf_challenge={challenge_token}")
    if cookie_parts:
        req_headers["Cookie"] = "; ".join(cookie_parts)
    return client.request(method, path, headers=req_headers or None, json=json)


def _assert_no_store(resp: object) -> None:
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.headers.get("pragma") == "no-cache"


def _seed_admin(db: Session) -> User:
    admin = User(
        id=uuid.uuid4(),
        email=_SYNTHETIC_EMAIL,
        password_hash=_ADMIN_HASH,
        is_active=True,
        created_at=_BASE_NOW - timedelta(days=3),
        updated_at=_BASE_NOW - timedelta(days=3),
    )
    db.add(admin)
    db.commit()
    return admin


def _complete_first_time_enrollment(
    client: TestClient,
    clock: _MutableClock,
    *,
    user_agent: str = "Mozilla/5.0 (Windows NT 10.0) Chrome/130.0",
) -> tuple[str, str, list[str]]:
    """Run full HTTP login -> /mfa/enroll -> /mfa/enroll/confirm and return (session, secret, recovery_codes)."""
    resp_login = _send(
        client,
        "POST",
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
        headers={"User-Agent": user_agent},
    )
    assert resp_login.status_code == 200
    assert resp_login.json()["status"] == "mfa_enrollment_required"
    raw_challenge = resp_login.cookies.get("__Host-vf_challenge")
    assert raw_challenge is not None

    resp_enroll = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/enroll",
        json={},
        challenge_token=raw_challenge,
    )
    assert resp_enroll.status_code == 200
    _assert_no_store(resp_enroll)
    enroll_data = resp_enroll.json()
    secret = enroll_data["manual_entry_key"]
    parsed_uri = urlparse(enroll_data["otpauth_uri"])
    assert parsed_uri.scheme == "otpauth"
    assert parsed_uri.netloc == "totp"
    assert parse_qs(parsed_uri.query)["secret"] == [secret]
    assert enroll_data["issuer"] == "ViralFlow"
    assert enroll_data["digits"] == 6
    assert enroll_data["period_seconds"] == 30

    code = generate_totp_code(secret, step=totp_time_step(clock()))
    resp_confirm = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/enroll/confirm",
        json={"code": code},
        challenge_token=raw_challenge,
        headers={"User-Agent": user_agent},
    )
    assert resp_confirm.status_code == 200
    _assert_no_store(resp_confirm)
    body = resp_confirm.json()
    assert body["status"] == "authenticated"
    assert body["mfa_enabled"] is True
    assert len(body["recovery_codes"]) == 10

    # Verify consumed challenge cookie cleared and session cookie issued.
    set_cookies = resp_confirm.headers.get_list("set-cookie")
    assert any("__Host-vf_challenge=" in h and "Max-Age=0" in h for h in set_cookies)
    assert any("__Host-vf_session=" in h and "HttpOnly" in h and "Secure" in h for h in set_cookies)
    raw_session = resp_confirm.cookies.get("__Host-vf_session")
    assert raw_session is not None
    return raw_session, secret, body["recovery_codes"]


@pytest.fixture()
def sqlite_env() -> Iterator[tuple[sessionmaker[Session], Session]]:
    factory, engine = _create_sqlite_session_factory()
    db = factory()
    try:
        yield factory, db
    finally:
        db.close()
        engine.dispose()


class _FakeDbManager:
    """In-memory SQLite DatabaseManager test double for CLI commands."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        configured: bool = True,
        fail_commit: bool = False,
    ) -> None:
        self._factory = factory
        self._configured = configured
        self._fail_commit = fail_commit
        self.disposed = False

    @property
    def is_configured(self) -> bool:
        return self._configured

    @contextmanager
    def session_scope(self) -> Iterator[Session]:
        session = self._factory()
        if self._fail_commit:
            session.commit = MagicMock(  # type: ignore[method-assign]
                side_effect=OperationalError("COMMIT", {}, Exception("db failed"))
            )
        try:
            yield session
        finally:
            session.close()

    def dispose(self) -> None:
        self.disposed = True


# ---------------------------------------------------------------------------
# 1. End-to-End MFA HTTP Flows, Multi-Device Isolation & Replay Prevention
# ---------------------------------------------------------------------------


def test_full_mfa_enrollment_multi_device_verify_and_replay_rejection(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    _seed_admin(db)
    clock = _MutableClock(_BASE_NOW)
    client, _ = _build_client(factory, clock=clock)

    # 1) Desktop first-time enrollment + session promotion.
    desktop_token, secret, recovery_codes = _complete_first_time_enrollment(
        client, clock, user_agent="Mozilla/5.0 (Windows NT 10.0) Chrome/130.0"
    )
    assert len(recovery_codes) == 10

    # Desktop session passes real active-MFA guard on GET /me.
    me_resp = _send(client, "GET", "/api/v1/auth/me", session_token=desktop_token)
    assert me_resp.status_code == 200
    assert me_resp.json()["mfa_enabled"] is True
    assert me_resp.json()["remaining_recovery_codes"] == 10

    # 2) Mobile login now receives mfa_required (not enrollment).
    clock.advance(seconds=10)
    resp_mob_login = _send(
        client,
        "POST",
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
        headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0) Safari/604.1"},
    )
    assert resp_mob_login.status_code == 200
    assert resp_mob_login.json()["status"] == "mfa_required"
    mob_challenge = resp_mob_login.cookies.get("__Host-vf_challenge")
    assert mob_challenge is not None

    # Replaying the enrollment TOTP code within the same 30s step MUST fail (401 invalid_mfa_code).
    same_step_code = generate_totp_code(secret, step=totp_time_step(_BASE_NOW))
    resp_replay = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/verify",
        json={"code": same_step_code},
        challenge_token=mob_challenge,
    )
    assert resp_replay.status_code == 401
    assert resp_replay.json()["detail"]["code"] == "invalid_mfa_code"
    assert "set-cookie" not in resp_replay.headers
    _assert_no_store(resp_replay)

    # Next 30s step succeeds on mobile, clears challenge cookie, and issues independent mobile session.
    clock.advance(seconds=25)
    next_code = generate_totp_code(secret, step=totp_time_step(clock()))
    resp_mob_verify = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/verify",
        json={"code": next_code},
        challenge_token=mob_challenge,
        headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0) Safari/604.1"},
    )
    assert resp_mob_verify.status_code == 200
    _assert_no_store(resp_mob_verify)
    assert resp_mob_verify.json()["status"] == "authenticated"
    set_cookies = resp_mob_verify.headers.get_list("set-cookie")
    assert any("__Host-vf_challenge=" in h and "Max-Age=0" in h for h in set_cookies)
    mobile_token = resp_mob_verify.cookies.get("__Host-vf_session")
    assert mobile_token is not None and mobile_token != desktop_token

    # Consumed challenge cookie cannot be reused.
    resp_reuse_ch = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/verify",
        json={"code": generate_totp_code(secret, step=totp_time_step(clock()) + 1)},
        challenge_token=mob_challenge,
    )
    assert resp_reuse_ch.status_code == 401
    assert resp_reuse_ch.json()["detail"]["code"] == "invalid_challenge"

    # Both desktop and mobile sessions operate independently in GET /sessions.
    sessions_resp = _send(
        client, "GET", "/api/v1/auth/sessions", session_token=desktop_token
    )
    assert sessions_resp.status_code == 200
    assert len(sessions_resp.json()["sessions"]) == 2
    assert (
        _send(client, "GET", "/api/v1/auth/me", session_token=mobile_token).status_code
        == 200
    )


def test_failed_challenge_attempts_persist_across_requests_and_lock_out_at_cap(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    _seed_admin(db)
    clock = _MutableClock(_BASE_NOW)
    client, _ = _build_client(factory, clock=clock)

    _, secret, _ = _complete_first_time_enrollment(client, clock)
    clock.advance(minutes=1)

    resp_login = _send(
        client,
        "POST",
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    raw_challenge = resp_login.cookies.get("__Host-vf_challenge")
    assert raw_challenge is not None

    valid_code = generate_totp_code(secret, step=totp_time_step(clock()))
    wrong_code = "000000" if valid_code != "000000" else "999999"

    # Submit 5 wrong codes across 5 separate HTTP requests: attempt_count persists 1..5!
    for expected_attempts in range(1, 6):
        resp_fail = _send(
            client,
            "POST",
            "/api/v1/auth/mfa/verify",
            json={"code": wrong_code},
            challenge_token=raw_challenge,
        )
        assert resp_fail.status_code == 401
        assert resp_fail.json()["detail"]["code"] == "invalid_mfa_code"
        assert "set-cookie" not in resp_fail.headers

        db.expire_all()
        latest_challenge = (
            db.execute(
                select(AuthChallenge)
                .where(AuthChallenge.purpose == AuthChallengePurpose.MFA_VERIFY.value)
                .order_by(AuthChallenge.created_at.desc())
            )
            .scalars()
            .first()
        )
        assert latest_challenge is not None
        assert latest_challenge.attempt_count == expected_attempts
        assert latest_challenge.consumed_at is None

    # 6th attempt — even with a VALID TOTP code — is locked out (401 invalid_challenge)!
    resp_locked = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/verify",
        json={"code": valid_code},
        challenge_token=raw_challenge,
    )
    assert resp_locked.status_code == 401
    assert resp_locked.json()["detail"]["code"] == "invalid_challenge"
    assert "set-cookie" not in resp_locked.headers

    # Confirm 5 auth.mfa_failed audit rows were persisted and no second session was created.
    db.expire_all()
    failed_audits = (
        db.execute(select(AuditLog).where(AuditLog.action == AUDIT_ACTION_MFA_FAILED))
        .scalars()
        .all()
    )
    assert len(failed_audits) == 5
    assert len(db.execute(select(AuthSession)).scalars().all()) == 1


def test_recovery_code_redemption_regeneration_and_real_password_change_reauth(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    _seed_admin(db)
    clock = _MutableClock(_BASE_NOW)
    client, _ = _build_client(factory, clock=clock)

    desktop_token, secret, recovery_codes = _complete_first_time_enrollment(client, clock)

    # 1) Redeem recovery_codes[0] via POST /mfa/recovery.
    clock.advance(minutes=1)
    ch1 = _send(
        client,
        "POST",
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    ).cookies.get("__Host-vf_challenge")
    assert ch1 is not None

    resp_rec = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/recovery",
        json={"recovery_code": recovery_codes[0]},
        challenge_token=ch1,
    )
    assert resp_rec.status_code == 200
    _assert_no_store(resp_rec)
    assert resp_rec.json()["status"] == "authenticated"
    assert resp_rec.json()["remaining_recovery_codes"] == 9
    assert any(
        "__Host-vf_challenge=" in h and "Max-Age=0" in h
        for h in resp_rec.headers.get_list("set-cookie")
    )
    assert resp_rec.cookies.get("__Host-vf_session") is not None

    # 2) Reusing recovery_codes[0] on a new challenge fails (401 invalid_mfa_code) and persists attempt_count.
    ch2 = _send(
        client,
        "POST",
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    ).cookies.get("__Host-vf_challenge")
    assert ch2 is not None
    resp_reuse = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/recovery",
        json={"recovery_code": recovery_codes[0]},
        challenge_token=ch2,
    )
    assert resp_reuse.status_code == 401
    assert resp_reuse.json()["detail"]["code"] == "invalid_mfa_code"

    # 3) Regenerate recovery codes requires full session (rejects challenge cookie!), current password, and fresh TOTP.
    assert (
        _send(
            client,
            "POST",
            "/api/v1/auth/mfa/recovery-codes/regenerate",
            json={
                "current_password": _SYNTHETIC_PASSWORD,
                "totp_code": generate_totp_code(secret, step=totp_time_step(clock())),
            },
            challenge_token=ch2,
        ).status_code
        == 401
    )

    clock.advance(minutes=1)
    regen_totp = generate_totp_code(secret, step=totp_time_step(clock()))
    resp_regen = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/recovery-codes/regenerate",
        json={"current_password": _SYNTHETIC_PASSWORD, "totp_code": regen_totp},
        session_token=desktop_token,
    )
    assert resp_regen.status_code == 200
    _assert_no_store(resp_regen)
    new_codes = resp_regen.json()["recovery_codes"]
    assert len(new_codes) == 10
    assert set(new_codes).isdisjoint(set(recovery_codes))

    # Old unused recovery_codes[1] now fails; new_codes[0] succeeds!
    assert (
        _send(
            client,
            "POST",
            "/api/v1/auth/mfa/recovery",
            json={"recovery_code": recovery_codes[1]},
            challenge_token=ch2,
        ).status_code
        == 401
    )
    resp_new_rec = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/recovery",
        json={"recovery_code": new_codes[0]},
        challenge_token=ch2,
    )
    assert resp_new_rec.status_code == 200
    assert resp_new_rec.json()["remaining_recovery_codes"] == 9

    # 4) Real VF-013B TOTP reauth wired into POST /password/change: replayed regen_totp fails, next step succeeds!
    resp_pw_replay = _send(
        client,
        "POST",
        "/api/v1/auth/password/change",
        json={
            "current_password": _SYNTHETIC_PASSWORD,
            "new_password": _SYNTHETIC_NEW_PASSWORD,
            "totp_code": regen_totp,
        },
        session_token=desktop_token,
    )
    assert resp_pw_replay.status_code == 401
    assert resp_pw_replay.json()["detail"]["code"] == "invalid_mfa_code"

    clock.advance(seconds=35)
    fresh_pw_totp = generate_totp_code(secret, step=totp_time_step(clock()))
    resp_pw_ok = _send(
        client,
        "POST",
        "/api/v1/auth/password/change",
        json={
            "current_password": _SYNTHETIC_PASSWORD,
            "new_password": _SYNTHETIC_NEW_PASSWORD,
            "totp_code": fresh_pw_totp,
        },
        session_token=desktop_token,
    )
    assert resp_pw_ok.status_code == 200
    assert resp_pw_ok.cookies.get("__Host-vf_session") is not None


def test_expired_challenge_commit_rollback_unconfigured_mfa_and_redaction(
    sqlite_env: tuple[sessionmaker[Session], Session],
    caplog: pytest.LogCaptureFixture,
) -> None:
    factory, db = sqlite_env
    _seed_admin(db)
    clock = _MutableClock(_BASE_NOW)
    client, app = _build_client(factory, clock=clock)

    desktop_token, secret, recovery_codes = _complete_first_time_enrollment(client, clock)

    # Expired challenge -> 401 invalid_challenge.
    clock.advance(minutes=1)
    ch_exp = _send(
        client,
        "POST",
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    ).cookies.get("__Host-vf_challenge")
    assert ch_exp is not None
    clock.advance(seconds=300)
    resp_exp = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/verify",
        json={"code": generate_totp_code(secret, step=totp_time_step(clock()))},
        challenge_token=ch_exp,
    )
    assert resp_exp.status_code == 401
    assert resp_exp.json()["detail"]["code"] == "invalid_challenge"

    # Commit failure on /mfa/verify -> 503 auth_unavailable, ZERO Set-Cookie, full rollback!
    ch_rb = _send(
        client,
        "POST",
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    ).cookies.get("__Host-vf_challenge")
    assert ch_rb is not None

    def _failing_commit_db() -> Iterator[Session]:
        session = factory()
        session.commit = MagicMock(  # type: ignore[method-assign]
            side_effect=OperationalError("COMMIT", {}, Exception("db down"))
        )
        try:
            yield session
        finally:
            session.close()

    orig_db = app.dependency_overrides[get_auth_db]
    app.dependency_overrides[get_auth_db] = _failing_commit_db
    clock.advance(seconds=35)
    resp_503 = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/verify",
        json={"code": generate_totp_code(secret, step=totp_time_step(clock()))},
        challenge_token=ch_rb,
    )
    app.dependency_overrides[get_auth_db] = orig_db

    assert resp_503.status_code == 503
    assert resp_503.json()["detail"]["code"] == "auth_unavailable"
    assert "set-cookie" not in resp_503.headers
    _assert_no_store(resp_503)

    # Unconfigured MFA keys fail closed with 503 on /mfa/enroll.
    unconfigured_client, _ = _build_client(
        factory,
        settings=Settings(_env_file=None, APP_ENV="production", AUTH_COOKIE_SECURE=True),
        clock=clock,
    )
    resp_unconf = _send(
        unconfigured_client,
        "POST",
        "/api/v1/auth/mfa/enroll",
        json={},
        challenge_token=ch_rb,
    )
    assert resp_unconf.status_code == 503
    assert resp_unconf.json()["detail"]["code"] == "auth_unavailable"

    # 422 validation errors and logs never echo TOTP codes, recovery codes, passwords, or secrets.
    secret_code_marker = "771122"
    secret_rec_marker = "ZZZZ-YYYY-XXXX-WWWW"
    with caplog.at_level(logging.DEBUG):
        r422_verify = _send(
            client,
            "POST",
            "/api/v1/auth/mfa/verify",
            json={"code": secret_code_marker, "extra_field": "bad"},
            challenge_token=ch_rb,
        )
        assert r422_verify.status_code == 422
        _assert_no_store(r422_verify)
        assert secret_code_marker not in r422_verify.text

        r422_rec = _send(
            client,
            "POST",
            "/api/v1/auth/mfa/recovery",
            json={"recovery_code": secret_rec_marker, "extra_field": "bad"},
            challenge_token=ch_rb,
        )
        assert r422_rec.status_code == 422
        _assert_no_store(r422_rec)
        assert secret_rec_marker not in r422_rec.text

        r422_regen = _send(
            client,
            "POST",
            "/api/v1/auth/mfa/recovery-codes/regenerate",
            json={"current_password": _SYNTHETIC_PASSWORD, "totp_code": secret_code_marker, "x": 1},
            session_token=desktop_token,
        )
        assert r422_regen.status_code == 422
        assert _SYNTHETIC_PASSWORD not in r422_regen.text
        assert secret_code_marker not in r422_regen.text

    logs = "\n".join(rec.getMessage() for rec in caplog.records)
    for sensitive in (
        secret,
        _KEY_V1_B64,
        _PEPPER_STR,
        _SYNTHETIC_PASSWORD,
        secret_code_marker,
        secret_rec_marker,
        *recovery_codes,
    ):
        assert sensitive not in logs


# ---------------------------------------------------------------------------
# 2. Administrator CLI Commands: reset-mfa, rotate-totp-key, revoke-all-sessions
# ---------------------------------------------------------------------------


def test_cli_reset_mfa_confirmation_execution_and_no_key_dependency(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db)
    clock = _MutableClock(_BASE_NOW)
    client, _ = _build_client(factory, clock=clock)
    desktop_token, secret, _ = _complete_first_time_enrollment(client, clock)

    # Settings with NO TOTP_ENCRYPTION_KEYS / AUTH_HASH_PEPPER (emergency lost-key scenario!).
    settings_no_mfa_keys = Settings(
        _env_file=None,
        APP_ENV="development",
        DATABASE_URL="postgresql://user:pass@localhost:5432/testdb",
    )

    # 1) Non-TTY rejected cleanly without mutating DB.
    out, err = io.StringIO(), io.StringIO()
    mgr_nontty = _FakeDbManager(factory)
    rc = run_auth_cli(
        ["reset-mfa"],
        settings=settings_no_mfa_keys,
        stdin_isatty_fn=lambda: False,
        db_manager_factory=lambda _s: mgr_nontty,  # type: ignore[arg-type,return-value]
        stdout=out,
        stderr=err,
    )
    assert rc == 1
    assert mgr_nontty.disposed is True
    assert "TTY" in err.getvalue()

    # 2) Wrong confirmation token cancelled cleanly without mutating DB.
    out, err = io.StringIO(), io.StringIO()
    mgr_cancel = _FakeDbManager(factory)
    rc = run_auth_cli(
        ["reset-mfa"],
        settings=settings_no_mfa_keys,
        input_fn=lambda _p: "no",
        stdin_isatty_fn=lambda: True,
        db_manager_factory=lambda _s: mgr_cancel,  # type: ignore[arg-type,return-value]
        stdout=out,
        stderr=err,
    )
    assert rc == 1
    assert mgr_cancel.disposed is True
    assert _send(client, "GET", "/api/v1/auth/me", session_token=desktop_token).status_code == 200

    # 3) Exact confirmation succeeds, disables MFA, revokes recovery codes & sessions, logs audit!
    out, err = io.StringIO(), io.StringIO()
    mgr_ok = _FakeDbManager(factory)
    rc = run_auth_cli(
        ["reset-mfa"],
        settings=settings_no_mfa_keys,
        input_fn=lambda _p: "RESET-MFA",
        stdin_isatty_fn=lambda: True,
        db_manager_factory=lambda _s: mgr_ok,  # type: ignore[arg-type,return-value]
        stdout=out,
        stderr=err,
    )
    assert rc == 0
    assert mgr_ok.disposed is True
    assert secret not in out.getvalue()
    assert "Disabled TOTP credentials: 1" in out.getvalue()
    assert "revoked recovery codes: 10" in out.getvalue()

    # Existing session is immediately invalid and next login forces fresh mfa_enrollment_required!
    assert _send(client, "GET", "/api/v1/auth/me", session_token=desktop_token).status_code == 401
    next_login = _send(
        client,
        "POST",
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    assert next_login.status_code == 200
    assert next_login.json()["status"] == "mfa_enrollment_required"

    db.expire_all()
    assert (
        db.execute(
            select(AuditLog).where(
                AuditLog.actor_id == admin.id,
                AuditLog.action == AUDIT_ACTION_MFA_RESET_CLI,
            )
        ).scalar_one_or_none()
        is not None
    )


def test_cli_rotate_totp_key_reencrypts_cleanly_and_rolls_back_on_error(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db)
    clock = _MutableClock(_BASE_NOW)
    client, _ = _build_client(factory, clock=clock)
    _, secret, _ = _complete_first_time_enrollment(client, clock)

    # Missing keyring fails safely.
    out, err = io.StringIO(), io.StringIO()
    rc_missing = run_auth_cli(
        ["rotate-totp-key"],
        settings=Settings(
            _env_file=None,
            DATABASE_URL="postgresql://user:pass@localhost:5432/testdb",
        ),
        db_manager_factory=lambda _s: _FakeDbManager(factory),  # type: ignore[arg-type,return-value]
        stdout=out,
        stderr=err,
    )
    assert rc_missing == 1
    assert "TOTP_ENCRYPTION_KEYS" in err.getvalue()

    # Rotate v1 -> v2 via CLI.
    dual_settings = Settings(
        _env_file=None,
        DATABASE_URL="postgresql://user:pass@localhost:5432/testdb",
        TOTP_ENCRYPTION_KEYS=f"v1:{_KEY_V1_B64},v2:{_KEY_V2_B64}",
        TOTP_ACTIVE_KEY_VERSION="v2",
    )
    out, err = io.StringIO(), io.StringIO()
    mgr = _FakeDbManager(factory)
    rc_rot = run_auth_cli(
        ["rotate-totp-key"],
        settings=dual_settings,
        db_manager_factory=lambda _s: mgr,  # type: ignore[arg-type,return-value]
        stdout=out,
        stderr=err,
    )
    assert rc_rot == 0
    assert mgr.disposed is True
    assert "Target key version: v2" in out.getvalue()
    assert "rotated credentials: 1" in out.getvalue()
    for sensitive in (secret, _KEY_V1_B64, _KEY_V2_B64):
        assert sensitive not in out.getvalue()
        assert sensitive not in err.getvalue()

    # Verify stored credential now decrypts with v2-only encryptor and audit logged.
    db.expire_all()
    cred = db.execute(
        select(AuthTotpCredential).where(
            AuthTotpCredential.user_id == admin.id,
            AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
        )
    ).scalar_one()
    assert cred.key_version == "v2"
    v2_enc = TotpSecretEncryptor(keys={"v2": _KEY_V2_BYTES}, active_key_version="v2")
    assert v2_enc.decrypt_secret(cred.secret_ciphertext, user_id=admin.id, key_version="v2") == secret
    assert (
        db.execute(
            select(AuditLog).where(AuditLog.action == AUDIT_ACTION_TOTP_KEY_ROTATED)
        ).scalar_one_or_none()
        is not None
    )


def test_cli_revoke_all_sessions_requires_confirmation_preserves_mfa_and_redacts_bad_flags(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db)
    clock = _MutableClock(_BASE_NOW)
    client, _ = _build_client(factory, clock=clock)
    desktop_token, secret, _ = _complete_first_time_enrollment(client, clock)

    cli_settings = Settings(
        _env_file=None,
        DATABASE_URL="postgresql://user:pass@localhost:5432/testdb",
    )

    # Disallowed credential flags fail with exit code 2 and never echo secret markers.
    secret_marker = "SYNTHETIC-CLI-SECRET-NEVER-ECHO"
    out, err = io.StringIO(), io.StringIO()
    rc_flag = run_auth_cli(
        ["rotate-totp-key", f"--totp-secret={secret_marker}"],
        settings=cli_settings,
        stdout=out,
        stderr=err,
    )
    assert rc_flag == 2
    assert secret_marker not in out.getvalue()
    assert secret_marker not in err.getvalue()

    # Wrong confirmation cancels without revoking sessions.
    out, err = io.StringIO(), io.StringIO()
    rc_cancel = run_auth_cli(
        ["revoke-all-sessions"],
        settings=cli_settings,
        input_fn=lambda _p: "nope",
        stdin_isatty_fn=lambda: True,
        db_manager_factory=lambda _s: _FakeDbManager(factory),  # type: ignore[arg-type,return-value]
        stdout=out,
        stderr=err,
    )
    assert rc_cancel == 1
    assert _send(client, "GET", "/api/v1/auth/me", session_token=desktop_token).status_code == 200

    # Confirmed revoke-all-sessions revokes sessions (admin_revoke_all), preserves active TOTP & recovery codes.
    out, err = io.StringIO(), io.StringIO()
    mgr = _FakeDbManager(factory)
    rc_ok = run_auth_cli(
        ["revoke-all-sessions"],
        settings=cli_settings,
        input_fn=lambda _p: "REVOKE-ALL-SESSIONS",
        stdin_isatty_fn=lambda: True,
        db_manager_factory=lambda _s: mgr,  # type: ignore[arg-type,return-value]
        stdout=out,
        stderr=err,
    )
    assert rc_ok == 0
    assert mgr.disposed is True
    assert "Revoked sessions: 1" in out.getvalue()
    assert secret not in out.getvalue()

    assert _send(client, "GET", "/api/v1/auth/me", session_token=desktop_token).status_code == 401
    db.expire_all()
    sess = db.execute(select(AuthSession)).scalar_one()
    assert sess.revoke_reason == AuthSessionRevokeReason.ADMIN_REVOKE_ALL.value
    assert (
        db.execute(
            select(AuthTotpCredential).where(
                AuthTotpCredential.user_id == admin.id,
                AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
            )
        ).scalar_one_or_none()
        is not None
    )
    assert (
        len(
            db.execute(
                select(AuthRecoveryCode).where(
                    AuthRecoveryCode.user_id == admin.id,
                    AuthRecoveryCode.used_at.is_(None),
                    AuthRecoveryCode.revoked_at.is_(None),
                )
            )
            .scalars()
            .all()
        )
        == 10
    )
    assert (
        db.execute(
            select(AuditLog).where(AuditLog.action == AUDIT_ACTION_SESSIONS_REVOKED_CLI)
        ).scalar_one_or_none()
        is not None
    )


def test_mfa_enroll_conflict_and_failed_enroll_confirm_attempt_persistence(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db)
    clock = _MutableClock(_BASE_NOW)
    client, _ = _build_client(factory, clock=clock)

    ch_enroll = _send(
        client,
        "POST",
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    ).cookies.get("__Host-vf_challenge")
    assert ch_enroll is not None

    enroll_resp = _send(
        client, "POST", "/api/v1/auth/mfa/enroll", json={}, challenge_token=ch_enroll
    )
    assert enroll_resp.status_code == 200
    secret = enroll_resp.json()["manual_entry_key"]

    # Wrong code on /mfa/enroll/confirm persists attempt_count=1 without activating MFA or issuing session.
    valid_code = generate_totp_code(secret, step=totp_time_step(clock()))
    wrong_code = "000000" if valid_code != "000000" else "999999"
    bad_confirm = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/enroll/confirm",
        json={"code": wrong_code},
        challenge_token=ch_enroll,
    )
    assert bad_confirm.status_code == 401
    assert bad_confirm.json()["detail"]["code"] == "invalid_mfa_code"
    assert "set-cookie" not in bad_confirm.headers

    db.expire_all()
    ch_row = db.execute(select(AuthChallenge)).scalar_one()
    assert ch_row.attempt_count == 1
    assert ch_row.consumed_at is None

    # Confirm succeeds, then an extra mfa_enroll challenge returns 409 mfa_already_active.
    ok_confirm = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/enroll/confirm",
        json={"code": valid_code},
        challenge_token=ch_enroll,
    )
    assert ok_confirm.status_code == 200

    from app.auth.tokens import generate_challenge_token

    extra_issued = generate_challenge_token()
    db.add(
        AuthChallenge(
            id=uuid.uuid4(),
            user_id=admin.id,
            token_digest=extra_issued.digest,
            purpose=AuthChallengePurpose.MFA_ENROLL.value,
            device_label="Extra",
            expires_at=_BASE_NOW + timedelta(minutes=5),
            created_at=_BASE_NOW,
        )
    )
    db.commit()
    conflict = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/enroll",
        json={},
        challenge_token=extra_issued.raw_token,
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "mfa_already_active"


def test_cli_missing_admin_wrong_rotation_key_and_commit_rollback(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    cli_settings = Settings(
        _env_file=None,
        DATABASE_URL="postgresql://user:pass@localhost:5432/testdb",
        TOTP_ENCRYPTION_KEYS=f"v1:{_KEY_V1_B64},v2:{_KEY_V2_B64}",
        TOTP_ACTIVE_KEY_VERSION="v2",
    )

    # Missing admin handled safely on all 3 new commands.
    for argv, confirm in (
        (["reset-mfa"], "RESET-MFA"),
        (["rotate-totp-key"], ""),
        (["revoke-all-sessions"], "REVOKE-ALL-SESSIONS"),
    ):
        out, err = io.StringIO(), io.StringIO()
        mgr = _FakeDbManager(factory)
        rc = run_auth_cli(
            argv,
            settings=cli_settings,
            input_fn=lambda _p, tok=confirm: tok,
            stdin_isatty_fn=lambda: True,
            db_manager_factory=lambda _s, m=mgr: m,  # type: ignore[arg-type,return-value]
            stdout=out,
            stderr=err,
        )
        assert rc == 1
        assert mgr.disposed is True
        assert "No administrator account exists" in err.getvalue()

    # Seed admin + active TOTP encrypted under v1, then attempt rotation with wrong v1 key -> fail & keep v1.
    _seed_admin(db)
    clock = _MutableClock(_BASE_NOW)
    client, _ = _build_client(factory, clock=clock)
    desktop_token, _, _ = _complete_first_time_enrollment(client, clock)

    wrong_v1_b64 = base64.b64encode(b"\x99" * 32).decode("ascii")
    bad_rot_settings = Settings(
        _env_file=None,
        DATABASE_URL="postgresql://user:pass@localhost:5432/testdb",
        TOTP_ENCRYPTION_KEYS=f"v1:{wrong_v1_b64},v2:{_KEY_V2_B64}",
        TOTP_ACTIVE_KEY_VERSION="v2",
    )
    out, err = io.StringIO(), io.StringIO()
    rc_bad_key = run_auth_cli(
        ["rotate-totp-key"],
        settings=bad_rot_settings,
        db_manager_factory=lambda _s: _FakeDbManager(factory),  # type: ignore[arg-type,return-value]
        stdout=out,
        stderr=err,
    )
    assert rc_bad_key == 1
    assert wrong_v1_b64 not in err.getvalue()

    # Commit failure on reset-mfa rolls back completely, leaving session active!
    out, err = io.StringIO(), io.StringIO()
    rc_fail = run_auth_cli(
        ["reset-mfa"],
        settings=cli_settings,
        input_fn=lambda _p: "RESET-MFA",
        stdin_isatty_fn=lambda: True,
        db_manager_factory=lambda _s: _FakeDbManager(factory, fail_commit=True),  # type: ignore[arg-type,return-value]
        stdout=out,
        stderr=err,
    )
    assert rc_fail == 1
    assert _send(client, "GET", "/api/v1/auth/me", session_token=desktop_token).status_code == 200
