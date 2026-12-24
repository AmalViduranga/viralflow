"""Offline tests for VF-014A CSRF, CORS, Origin, Trusted Proxy, and review fixes.

Covers:
1. Review Finding 1: Recovery-code regeneration revalidates current session
   ownership, revocation, and expiration under transaction row locks.
2. Review Finding 2: Single-administrator CLI commands fail safely when
   multiple users exist instead of silently selecting the oldest user.
3. Settings validation for AUTH_CSRF_SECRET, TRUSTED_ORIGINS, and TRUSTED_PROXIES.
4. GET /api/v1/auth/csrf (unauthenticated pre-auth rotation & authenticated
   non-extending session token return).
5. End-to-end pre-auth CSRF and session-bound CSRF enforcement with zero CSRF
   dependency overrides, across desktop and mobile sessions.
6. Strict CORS allowlist, Origin/Referer/Sec-Fetch-Site validation.
7. Trusted reverse-proxy client IP / proto resolution and untrusted XFF spoofing
   rejection (EC2 + Caddy compatible).
8. Preserved VF-014B fail-closed PostgreSQL rate-limit gates and secret redaction.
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
import uuid

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from app.api.routes.auth import (
    enforce_login_rate_limit,
    enforce_mfa_rate_limit,
    enforce_recovery_rate_limit,
    get_auth_clock,
    get_auth_db,
    get_password_hashing_service,
)
from app.auth.exceptions import (
    CsrfFailedError,
    InvalidSessionError,
    SessionExpiredError,
    SessionRevokedError,
)
from app.auth.mfa_crypto import TotpSecretEncryptor
from app.auth.mfa_service import MfaService
from app.auth.passwords import (
    Argon2ResourceGuard,
    PasswordHasherConfig,
    PasswordHashingService,
)
from app.auth.security import (
    CSRF_HEADER_NAME,
    DEV_DEFAULT_TRUSTED_ORIGINS,
    issue_pre_auth_csrf_token,
    parse_trusted_proxies,
    resolve_client_ip,
    resolve_client_proto,
    verify_pre_auth_csrf_token,
)
from app.auth.sessions import SessionService
from app.auth.totp import generate_totp_code, totp_time_step
from app.cli.auth import run_auth_cli
from app.core.config import Settings
from app.main import create_app
from app.models.auth_challenge import AuthChallenge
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


_BASE_NOW = datetime(2026, 12, 20, 15, 0, 0, tzinfo=UTC)
_SYNTHETIC_EMAIL = "admin@example.invalid"
_SYNTHETIC_PASSWORD = "Synthetic-Admin-Passphrase-VF014A!"
_SYNTHETIC_NEW_PASSWORD = "Distinct-New-Passphrase-VF014A!!"
_KEY_V1_BYTES = b"\x51" * 32
_KEY_V2_BYTES = b"\x62" * 32
_KEY_V1_B64 = base64.b64encode(_KEY_V1_BYTES).decode("ascii")
_KEY_V2_B64 = base64.b64encode(_KEY_V2_BYTES).decode("ascii")
_PEPPER_STR = "synthetic-vf014a-pepper-with-over-32-bytes-entropy!"
_CSRF_SECRET_STR = "synthetic-vf014a-csrf-signing-secret-over-32-bytes!"
_TRUSTED_ORIGIN = "https://admin.viralflow.example"
_UNTRUSTED_ORIGIN = "https://evil.example"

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


def _make_prod_settings(
    *,
    trusted_origins: str = _TRUSTED_ORIGIN,
    trusted_proxies: str = "127.0.0.1/32,::1/128,172.18.0.0/16",
    csrf_secret: str | None = _CSRF_SECRET_STR,
) -> Settings:
    return Settings(
        _env_file=None,
        APP_ENV="production",
        AUTH_COOKIE_SECURE=True,
        AUTH_CSRF_SECRET=csrf_secret,
        TRUSTED_ORIGINS=trusted_origins,
        TRUSTED_PROXIES=trusted_proxies,
        TOTP_ENCRYPTION_KEYS=f"v1:{_KEY_V1_B64}",
        TOTP_ACTIVE_KEY_VERSION="v1",
        AUTH_HASH_PEPPER=_PEPPER_STR,
    )


def _build_client(
    factory: sessionmaker[Session],
    *,
    settings: Settings | None = None,
    clock: _MutableClock | None = None,
    override_rate_limits: bool = True,
    password_hasher: PasswordHashingService | None = None,
    base_url: str = "https://testserver",
) -> tuple[TestClient, object]:
    """Build TestClient with REAL VF-014A CSRF/Origin/CORS/Proxy & REAL VF-013B MFA."""
    app = create_app(settings or _make_prod_settings())
    active_clock = clock or _MutableClock(_BASE_NOW)

    def _override_db() -> Iterator[Session]:
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_auth_db] = _override_db
    app.dependency_overrides[get_auth_clock] = lambda: active_clock
    app.dependency_overrides[get_password_hashing_service] = (
        lambda: password_hasher or _TEST_HASHER
    )

    if override_rate_limits:
        # Override ONLY pending VF-014B rate limits; CSRF, Origin, CORS, Proxy & MFA stay REAL!
        app.dependency_overrides[enforce_login_rate_limit] = lambda: None
        app.dependency_overrides[enforce_mfa_rate_limit] = lambda: None
        app.dependency_overrides[enforce_recovery_rate_limit] = lambda: None

    return TestClient(app, base_url=base_url), app


def _send(
    client: TestClient,
    method: str,
    path: str,
    *,
    cookies: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    json: object | None = None,
):
    client.cookies.clear()
    req_headers = dict(headers) if headers else {}
    if cookies:
        req_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    return client.request(method, path, headers=req_headers or None, json=json)


def _seed_admin(db: Session, *, email: str = _SYNTHETIC_EMAIL) -> User:
    admin = User(
        id=uuid.uuid4(),
        email=email,
        password_hash=_ADMIN_HASH,
        is_active=True,
        created_at=_BASE_NOW - timedelta(days=2),
        updated_at=_BASE_NOW - timedelta(days=2),
    )
    db.add(admin)
    db.commit()
    return admin


@pytest.fixture()
def sqlite_env() -> Iterator[tuple[sessionmaker[Session], Session]]:
    factory, engine = _create_sqlite_session_factory()
    db = factory()
    try:
        yield factory, db
    finally:
        db.close()
        engine.dispose()


def _bootstrap_authenticated_device(
    client: TestClient,
    clock: _MutableClock,
    *,
    origin: str = _TRUSTED_ORIGIN,
    user_agent: str = "Mozilla/5.0 (Windows NT 10.0) Chrome/130.0",
) -> tuple[str, str, str, list[str]]:
    """Run real CSRF-protected login -> enroll -> confirm; return (session_tok, csrf_tok, totp_secret, recovery_codes)."""
    r_csrf = _send(client, "GET", "/api/v1/auth/csrf")
    assert r_csrf.status_code == 200
    pre_csrf = r_csrf.json()["csrf_token"]
    assert r_csrf.cookies.get("__Host-vf_csrf") == pre_csrf

    common_headers = {
        "Origin": origin,
        "Sec-Fetch-Site": "same-origin",
        CSRF_HEADER_NAME: pre_csrf,
        "User-Agent": user_agent,
    }
    r_login = _send(
        client,
        "POST",
        "/api/v1/auth/login",
        cookies={"__Host-vf_csrf": pre_csrf},
        headers=common_headers,
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    assert r_login.status_code == 200
    ch = r_login.cookies.get("__Host-vf_challenge")
    assert ch is not None

    r_enroll = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/enroll",
        cookies={"__Host-vf_csrf": pre_csrf, "__Host-vf_challenge": ch},
        headers=common_headers,
        json={},
    )
    assert r_enroll.status_code == 200
    secret = r_enroll.json()["manual_entry_key"]

    code = generate_totp_code(secret, step=totp_time_step(clock()))
    r_confirm = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/enroll/confirm",
        cookies={"__Host-vf_csrf": pre_csrf, "__Host-vf_challenge": ch},
        headers=common_headers,
        json={"code": code},
    )
    assert r_confirm.status_code == 200
    set_cookies = r_confirm.headers.get_list("set-cookie")
    assert any("__Host-vf_csrf=" in h and "Max-Age=0" in h for h in set_cookies)
    assert any("__Host-vf_challenge=" in h and "Max-Age=0" in h for h in set_cookies)
    sess_tok = r_confirm.cookies.get("__Host-vf_session")
    assert sess_tok is not None

    r_sess_csrf = _send(
        client,
        "GET",
        "/api/v1/auth/csrf",
        cookies={"__Host-vf_session": sess_tok},
    )
    assert r_sess_csrf.status_code == 200
    assert "set-cookie" not in r_sess_csrf.headers
    sess_csrf = r_sess_csrf.json()["csrf_token"]
    assert sess_csrf != pre_csrf
    return sess_tok, sess_csrf, secret, r_confirm.json()["recovery_codes"]


# ---------------------------------------------------------------------------
# 1. Review Finding 1 — Session Revalidation Under Lock on Recovery Regeneration
# ---------------------------------------------------------------------------


def test_recovery_regeneration_rejects_concurrently_revoked_expired_and_foreign_sessions(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db)
    clock = _MutableClock(_BASE_NOW)
    client, _ = _build_client(factory, clock=clock)
    sess_tok, sess_csrf, secret, initial_codes = _bootstrap_authenticated_device(
        client, clock
    )

    # 1) Simulate concurrent session revocation during Argon2id password check!
    clock.advance(minutes=1)
    regen_step = totp_time_step(clock())
    regen_totp = generate_totp_code(secret, step=regen_step)

    def _verify_while_revoking_session(password: str, encoded_hash: str) -> bool:
        ok = _TEST_HASHER.verify_password(password, encoded_hash)
        concurrent_db = factory()
        try:
            sess = concurrent_db.execute(select(AuthSession)).scalar_one()
            sess.revoked_at = clock()
            sess.revoke_reason = AuthSessionRevokeReason.REMOTE_REVOKE.value
            concurrent_db.commit()
        finally:
            concurrent_db.close()
        return ok

    racing_hasher = MagicMock(spec=PasswordHashingService)
    racing_hasher.verify_password.side_effect = _verify_while_revoking_session

    racing_client, _ = _build_client(
        factory, clock=clock, password_hasher=racing_hasher
    )
    resp = _send(
        racing_client,
        "POST",
        "/api/v1/auth/mfa/recovery-codes/regenerate",
        cookies={"__Host-vf_session": sess_tok},
        headers={
            "Origin": _TRUSTED_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
            CSRF_HEADER_NAME: sess_csrf,
        },
        json={"current_password": _SYNTHETIC_PASSWORD, "totp_code": regen_totp},
    )
    assert resp.status_code == 401
    assert resp.json()["detail"]["code"] == "unauthenticated"

    # Existing recovery codes AND TOTP last_used_step MUST remain untouched!
    db.expire_all()
    unused_codes = (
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
    assert len(unused_codes) == len(initial_codes)
    active_totp = db.execute(
        select(AuthTotpCredential).where(
            AuthTotpCredential.user_id == admin.id,
            AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
        )
    ).scalar_one()
    assert active_totp.last_used_step == totp_time_step(_BASE_NOW)

    # 2) Direct MfaService checks for revoked, expired, and foreign/missing session IDs.
    mfa_svc = MfaService(
        encryptor=TotpSecretEncryptor(keys={"v1": _KEY_V1_BYTES}, active_key_version="v1"),
        recovery_pepper=_PEPPER_STR.encode("utf-8"),
    )
    sess_row = db.execute(select(AuthSession)).scalar_one()
    with pytest.raises(SessionRevokedError):
        mfa_svc.regenerate_recovery_codes(
            db,
            user_id=admin.id,
            current_session_id=sess_row.id,
            current_password=_SYNTHETIC_PASSWORD,
            totp_code=regen_totp,
            password_hasher=_TEST_HASHER,
            now=clock(),
        )

    # Un-revoke but mark idle-expired -> SessionExpiredError.
    sess_row.revoked_at = None
    sess_row.revoke_reason = None
    sess_row.idle_expires_at = clock()
    db.commit()
    with pytest.raises(SessionExpiredError):
        mfa_svc.regenerate_recovery_codes(
            db,
            user_id=admin.id,
            current_session_id=sess_row.id,
            current_password=_SYNTHETIC_PASSWORD,
            totp_code=regen_totp,
            password_hasher=_TEST_HASHER,
            now=clock(),
        )

    # Foreign / unknown session ID -> InvalidSessionError.
    with pytest.raises(InvalidSessionError):
        mfa_svc.regenerate_recovery_codes(
            db,
            user_id=admin.id,
            current_session_id=uuid.uuid4(),
            current_password=_SYNTHETIC_PASSWORD,
            totp_code=regen_totp,
            password_hasher=_TEST_HASHER,
            now=clock(),
        )


# ---------------------------------------------------------------------------
# 2. Review Finding 2 — CLI Fails Safely When Multiple Users Exist
# ---------------------------------------------------------------------------


def test_admin_cli_commands_fail_safely_when_multiple_users_exist(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    user1 = _seed_admin(db, email="first@example.invalid")
    user2 = _seed_admin(db, email="second@example.invalid")

    class _FakeMgr:
        def __init__(self) -> None:
            self.disposed = False

        @property
        def is_configured(self) -> bool:
            return True

        @contextmanager
        def session_scope(self) -> Iterator[Session]:
            s = factory()
            try:
                yield s
            finally:
                s.close()

        def dispose(self) -> None:
            self.disposed = True

    cli_settings = Settings(
        _env_file=None,
        DATABASE_URL="postgresql://user:pass@localhost:5432/testdb",
        TOTP_ENCRYPTION_KEYS=f"v1:{_KEY_V1_B64},v2:{_KEY_V2_B64}",
        TOTP_ACTIVE_KEY_VERSION="v2",
    )

    for argv, confirm_input in (
        (["reset-password"], ""),
        (["reset-mfa"], "RESET-MFA"),
        (["rotate-totp-key"], ""),
        (["revoke-all-sessions"], "REVOKE-ALL-SESSIONS"),
    ):
        mgr = _FakeMgr()
        out, err = io.StringIO(), io.StringIO()
        rc = run_auth_cli(
            argv,
            settings=cli_settings,
            input_fn=lambda _p, c=confirm_input: c,
            getpass_fn=lambda _p: "Valid-New-Passphrase-12345!",
            stdin_isatty_fn=lambda: True,
            db_manager_factory=lambda _s, m=mgr: m,  # type: ignore[arg-type,return-value]
            stdout=out,
            stderr=err,
        )
        assert rc == 1
        assert mgr.disposed is True
        assert "Multiple user accounts detected" in err.getvalue()

    # Confirm neither user was modified.
    db.expire_all()
    assert db.get(User, user1.id).password_hash == _ADMIN_HASH  # type: ignore[union-attr]
    assert db.get(User, user2.id).password_hash == _ADMIN_HASH  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# 3. Settings Validation (CSRF Secret, TRUSTED_ORIGINS, TRUSTED_PROXIES)
# ---------------------------------------------------------------------------


def test_settings_validate_csrf_secret_trusted_origins_and_trusted_proxies() -> None:
    # Development defaults to safe local origins without wildcard.
    dev = Settings(_env_file=None, APP_ENV="development")
    assert dev.trusted_origins_list == DEV_DEFAULT_TRUSTED_ORIGINS
    assert "*" not in dev.trusted_origins_list
    assert dev.trusted_proxy_networks == ()

    # Production without TRUSTED_ORIGINS defaults to empty (fail-closed).
    prod_empty = Settings(_env_file=None, APP_ENV="production")
    assert prod_empty.trusted_origins_list == ()

    # Production rejects http:// origins, wildcard '*', 'null', paths, and short CSRF secret.
    for bad_origin in (
        "http://admin.example.com",
        "*",
        "null",
        "https://admin.example.com/path",
        "https://user:pass@admin.example.com",
    ):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, APP_ENV="production", TRUSTED_ORIGINS=bad_origin)

    short_secret = "too-short-csrf-secret"
    with pytest.raises(ValidationError) as exc_short:
        Settings(_env_file=None, AUTH_CSRF_SECRET=short_secret)
    assert short_secret not in str(exc_short.value)

    # TRUSTED_PROXIES rejects catch-all CIDRs and wildcards, accepts EC2/Caddy CIDRs.
    for bad_proxy in ("*", "0.0.0.0/0", "::/0", "not-an-ip"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, TRUSTED_PROXIES=bad_proxy)

    valid_prod = Settings(
        _env_file=None,
        APP_ENV="production",
        AUTH_CSRF_SECRET=_CSRF_SECRET_STR,
        TRUSTED_ORIGINS='["https://Admin.Example.com/", "https://app.example.com:8443"]',
        TRUSTED_PROXIES="127.0.0.1/32, ::1/128, 172.18.0.0/16",
    )
    assert valid_prod.trusted_origins_list == (
        "https://admin.example.com",
        "https://app.example.com:8443",
    )
    assert len(valid_prod.trusted_proxy_networks) == 3
    assert _CSRF_SECRET_STR not in repr(valid_prod)


# ---------------------------------------------------------------------------
# 4. GET /csrf, Pre-Auth & Session CSRF, Rotation, Origin, CORS & Multi-Device
# ---------------------------------------------------------------------------


def test_csrf_end_to_end_pre_auth_and_session_boundaries_and_multi_device(
    sqlite_env: tuple[sessionmaker[Session], Session],
    caplog: pytest.LogCaptureFixture,
) -> None:
    factory, db = sqlite_env
    _seed_admin(db)
    clock = _MutableClock(_BASE_NOW)
    client, _ = _build_client(factory, clock=clock)

    with caplog.at_level(logging.DEBUG):
        # 1) Unauthenticated GET /csrf issues signed cookie + token; calling again rotates token.
        r1 = _send(client, "GET", "/api/v1/auth/csrf")
        assert r1.status_code == 200
        assert r1.headers["cache-control"] == "no-store"
        assert r1.headers["pragma"] == "no-cache"
        tok1 = r1.json()["csrf_token"]
        cookie_hdr = r1.headers["set-cookie"]
        assert "__Host-vf_csrf=" in cookie_hdr
        assert "Secure" in cookie_hdr
        assert "Path=/" in cookie_hdr
        assert "HttpOnly" not in cookie_hdr
        assert "Max-Age=3600" in cookie_hdr

        r2 = _send(client, "GET", "/api/v1/auth/csrf")
        tok2 = r2.json()["csrf_token"]
        assert tok2 != tok1

        # 2) Pre-auth CSRF rejects missing header, wrong header, expired token, untrusted origin, cross-site.
        assert (
            _send(
                client,
                "POST",
                "/api/v1/auth/login",
                cookies={"__Host-vf_csrf": tok2},
                headers={"Origin": _TRUSTED_ORIGIN},
                json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
            ).status_code
            == 403
        )
        assert (
            _send(
                client,
                "POST",
                "/api/v1/auth/login",
                cookies={"__Host-vf_csrf": tok2},
                headers={"Origin": _TRUSTED_ORIGIN, CSRF_HEADER_NAME: tok1},
                json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
            ).json()["detail"]["code"]
            == "csrf_failed"
        )
        assert (
            _send(
                client,
                "POST",
                "/api/v1/auth/login",
                cookies={"__Host-vf_csrf": tok2},
                headers={"Origin": _UNTRUSTED_ORIGIN, CSRF_HEADER_NAME: tok2},
                json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
            ).json()["detail"]["code"]
            == "origin_not_allowed"
        )
        assert (
            _send(
                client,
                "POST",
                "/api/v1/auth/login",
                cookies={"__Host-vf_csrf": tok2},
                headers={
                    "Origin": _TRUSTED_ORIGIN,
                    "Sec-Fetch-Site": "cross-site",
                    CSRF_HEADER_NAME: tok2,
                },
                json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
            ).json()["detail"]["code"]
            == "origin_not_allowed"
        )

        # Pre-auth token expiration check (server-side HMAC TTL).
        with pytest.raises(CsrfFailedError):
            verify_pre_auth_csrf_token(
                cookie_token=tok2,
                header_token=tok2,
                secret=_CSRF_SECRET_STR.encode("utf-8"),
                ttl_seconds=3600,
                now=_BASE_NOW + timedelta(seconds=3600),
            )

        # 3) Complete full CSRF-protected desktop enrollment + mobile verification!
        desktop_tok, desktop_csrf, secret, _ = _bootstrap_authenticated_device(
            client, clock, user_agent="Mozilla/5.0 (Windows NT 10.0) Chrome/130.0"
        )

        # Pre-auth CSRF token MUST be rejected on authenticated routes!
        resp_preauth_on_logout = _send(
            client,
            "POST",
            "/api/v1/auth/logout",
            cookies={"__Host-vf_session": desktop_tok, "__Host-vf_csrf": tok2},
            headers={"Origin": _TRUSTED_ORIGIN, CSRF_HEADER_NAME: tok2},
        )
        assert resp_preauth_on_logout.status_code == 403
        assert resp_preauth_on_logout.json()["detail"]["code"] == "csrf_failed"

        # Authenticated GET /csrf does NOT extend idle expiry!
        clock.advance(minutes=5)
        r_csrf_auth = _send(
            client, "GET", "/api/v1/auth/csrf", cookies={"__Host-vf_session": desktop_tok}
        )
        assert r_csrf_auth.status_code == 200
        assert r_csrf_auth.json()["csrf_token"] == desktop_csrf
        sess_info = _send(
            client,
            "GET",
            "/api/v1/auth/session",
            cookies={"__Host-vf_session": desktop_tok},
        ).json()
        assert datetime.fromisoformat(sess_info["last_activity_at"]) == _BASE_NOW

        # Sign in mobile device independently using Referer fallback (when Origin omitted).
        r_mob_csrf = _send(client, "GET", "/api/v1/auth/csrf")
        mob_pre_csrf = r_mob_csrf.json()["csrf_token"]
        mob_headers = {
            "Referer": f"{_TRUSTED_ORIGIN}/login",
            CSRF_HEADER_NAME: mob_pre_csrf,
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0) Safari/604.1",
        }
        r_mob_login = _send(
            client,
            "POST",
            "/api/v1/auth/login",
            cookies={"__Host-vf_csrf": mob_pre_csrf},
            headers=mob_headers,
            json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
        )
        assert r_mob_login.status_code == 200
        mob_ch = r_mob_login.cookies.get("__Host-vf_challenge")
        assert mob_ch is not None
        r_mob_verify = _send(
            client,
            "POST",
            "/api/v1/auth/mfa/verify",
            cookies={"__Host-vf_csrf": mob_pre_csrf, "__Host-vf_challenge": mob_ch},
            headers=mob_headers,
            json={"code": generate_totp_code(secret, step=totp_time_step(clock()))},
        )
        assert r_mob_verify.status_code == 200
        mobile_tok = r_mob_verify.cookies.get("__Host-vf_session")
        assert mobile_tok is not None
        mobile_csrf = _send(
            client, "GET", "/api/v1/auth/csrf", cookies={"__Host-vf_session": mobile_tok}
        ).json()["csrf_token"]
        assert mobile_csrf != desktop_csrf

        # Cross-device CSRF token isolation: desktop's CSRF token cannot log out mobile!
        assert (
            _send(
                client,
                "POST",
                "/api/v1/auth/logout",
                cookies={"__Host-vf_session": mobile_tok},
                headers={"Origin": _TRUSTED_ORIGIN, CSRF_HEADER_NAME: desktop_csrf},
            ).status_code
            == 403
        )

        # Password change with valid session CSRF rotates BOTH session AND csrf_token!
        clock.advance(seconds=35)
        r_pw = _send(
            client,
            "POST",
            "/api/v1/auth/password/change",
            cookies={"__Host-vf_session": desktop_tok},
            headers={"Origin": _TRUSTED_ORIGIN, CSRF_HEADER_NAME: desktop_csrf},
            json={
                "current_password": _SYNTHETIC_PASSWORD,
                "new_password": _SYNTHETIC_NEW_PASSWORD,
                "totp_code": generate_totp_code(secret, step=totp_time_step(clock())),
            },
        )
        assert r_pw.status_code == 200
        rotated_tok = r_pw.cookies.get("__Host-vf_session")
        assert rotated_tok is not None
        rotated_csrf = _send(
            client, "GET", "/api/v1/auth/csrf", cookies={"__Host-vf_session": rotated_tok}
        ).json()["csrf_token"]
        assert rotated_csrf != desktop_csrf

        # Valid logout with rotated CSRF succeeds (204).
        assert (
            _send(
                client,
                "POST",
                "/api/v1/auth/logout",
                cookies={"__Host-vf_session": rotated_tok},
                headers={"Origin": _TRUSTED_ORIGIN, CSRF_HEADER_NAME: rotated_csrf},
            ).status_code
            == 204
        )

    # Confirm zero CSRF secrets or tokens leaked into logs!
    logs = "\n".join(rec.getMessage() for rec in caplog.records)
    for sensitive in (_CSRF_SECRET_STR, tok1, tok2, desktop_csrf, mobile_csrf, rotated_csrf):
        assert sensitive not in logs


def test_strict_cors_allowlist_dev_http_csrf_cookie_and_vf014b_rate_limit_gates(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    _seed_admin(db)

    # 1) Production strict CORS allowlist + fail-closed VF-014B rate limits.
    client_prod, _ = _build_client(factory, override_rate_limits=False)

    preflight_ok = client_prod.options(
        "/api/v1/auth/login",
        headers={
            "Origin": _TRUSTED_ORIGIN,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type, X-CSRF-Token",
        },
    )
    assert preflight_ok.headers.get("access-control-allow-origin") == _TRUSTED_ORIGIN
    assert preflight_ok.headers.get("access-control-allow-credentials") == "true"

    preflight_bad = client_prod.options(
        "/api/v1/auth/login",
        headers={
            "Origin": _UNTRUSTED_ORIGIN,
            "Access-Control-Request-Method": "POST",
        },
    )
    assert preflight_bad.headers.get("access-control-allow-origin") is None

    # Without AUTH_HASH_PEPPER, rate limiting fails closed (503) even with valid CSRF & Origin!
    client_no_pepper, _ = _build_client(
        factory,
        settings=Settings(
            _env_file=None,
            APP_ENV="production",
            AUTH_COOKIE_SECURE=True,
            AUTH_CSRF_SECRET=_CSRF_SECRET_STR,
            TRUSTED_ORIGINS=_TRUSTED_ORIGIN,
            TOTP_ENCRYPTION_KEYS=f"v1:{_KEY_V1_B64}",
            TOTP_ACTIVE_KEY_VERSION="v1",
            AUTH_HASH_PEPPER=None,
        ),
        override_rate_limits=False,
    )
    pre_tok = _send(client_no_pepper, "GET", "/api/v1/auth/csrf").json()["csrf_token"]
    r_login_503 = _send(
        client_no_pepper,
        "POST",
        "/api/v1/auth/login",
        cookies={"__Host-vf_csrf": pre_tok},
        headers={"Origin": _TRUSTED_ORIGIN, CSRF_HEADER_NAME: pre_tok},
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    assert r_login_503.status_code == 503
    assert r_login_503.json()["detail"]["code"] == "auth_unavailable"

    # Unconfigured AUTH_CSRF_SECRET fails closed (503) on GET /csrf.
    client_no_csrf, _ = _build_client(
        factory,
        settings=_make_prod_settings(csrf_secret=None),
        override_rate_limits=True,
    )
    assert _send(client_no_csrf, "GET", "/api/v1/auth/csrf").status_code == 503

    # 2) Local HTTP development mode uses unprefixed vf_csrf without Secure flag.
    dev_settings = Settings(
        _env_file=None,
        APP_ENV="development",
        AUTH_COOKIE_SECURE=False,
        AUTH_CSRF_SECRET=_CSRF_SECRET_STR,
    )
    client_dev, _ = _build_client(
        factory,
        settings=dev_settings,
        override_rate_limits=True,
        base_url="http://127.0.0.1:8000",
    )
    r_dev = _send(client_dev, "GET", "/api/v1/auth/csrf")
    assert r_dev.status_code == 200
    assert "vf_csrf=" in r_dev.headers["set-cookie"]
    assert "__Host-vf_csrf" not in r_dev.headers["set-cookie"]
    assert "Secure" not in r_dev.headers["set-cookie"]


# ---------------------------------------------------------------------------
# 5. Trusted Reverse Proxy IP/Proto Handling & Untrusted XFF Spoofing Rejection
# ---------------------------------------------------------------------------


def _make_starlette_request(
    *,
    peer_ip: str,
    headers: dict[str, str] | None = None,
    scheme: str = "http",
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "scheme": scheme,
        "path": "/api/v1/auth/login",
        "headers": raw_headers,
        "client": (peer_ip, 54321),
    }
    return Request(scope)


def test_trusted_proxy_resolution_and_untrusted_xff_spoofing_rejection() -> None:
    caddy_proxies = parse_trusted_proxies("127.0.0.1/32,::1/128,172.18.0.0/16")

    # 1) Untrusted external peer spoofing X-Forwarded-For & X-Forwarded-Proto -> IGNORED!
    spoofed_req = _make_starlette_request(
        peer_ip="198.51.100.99",
        headers={
            "X-Forwarded-For": "203.0.113.1",
            "X-Real-IP": "203.0.113.2",
            "X-Forwarded-Proto": "https",
        },
        scheme="http",
    )
    assert resolve_client_ip(spoofed_req, trusted_proxies=caddy_proxies) == "198.51.100.99"
    assert resolve_client_proto(spoofed_req, trusted_proxies=caddy_proxies) == "http"

    # 2) Empty TRUSTED_PROXIES ignores forwarded headers even from loopback.
    loopback_req = _make_starlette_request(
        peer_ip="127.0.0.1",
        headers={"X-Forwarded-For": "203.0.113.44", "X-Forwarded-Proto": "https"},
    )
    assert resolve_client_ip(loopback_req, trusted_proxies=()) == "127.0.0.1"
    assert resolve_client_proto(loopback_req, trusted_proxies=()) == "http"

    # 3) Trusted Caddy proxy on Docker bridge (172.18.0.2) with attacker-spoofed leftmost XFF:
    # Right-to-left walk picks real client IP 203.0.113.55 appended by Caddy!
    caddy_req = _make_starlette_request(
        peer_ip="172.18.0.2",
        headers={
            "X-Forwarded-For": "1.2.3.4, 203.0.113.55, 172.18.0.1",
            "X-Forwarded-Proto": "https",
        },
    )
    assert resolve_client_ip(caddy_req, trusted_proxies=caddy_proxies) == "203.0.113.55"
    assert resolve_client_proto(caddy_req, trusted_proxies=caddy_proxies) == "https"

    # 4) IPv6 loopback proxy forwarding an IPv6 client works cleanly.
    ipv6_req = _make_starlette_request(
        peer_ip="::1",
        headers={"X-Forwarded-For": "2001:db8:abcd::1"},
    )
    assert resolve_client_ip(ipv6_req, trusted_proxies=caddy_proxies) == "2001:db8:abcd::1"
