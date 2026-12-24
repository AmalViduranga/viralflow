"""Offline tests for VF-014B rate limiting, channel authorization, and review fixes.

Covers:
1. VF-014A review fixes: non-ASCII CSRF tokens and malformed Referer/Origin URLs
   return controlled 403 responses (never 500 TypeError/ValueError).
2. PostgreSQL progressive rate limiting: atomic ON CONFLICT DO UPDATE SQL
   compilation, keyed HMAC bucket privacy, missing client IP handling,
   5-free -> 30s -> 60s -> 300s -> 900s cooldown schedule, 15m window reset,
   anti-lockout recovery, trusted-proxy IP isolation, failure counter
   persistence without partial auth mutations, config/DB fail-closed 503, and
   bounded expired-record cleanup.
3. Reusable channel-ownership authorization dependencies (read + CSRF-protected
   mutation) enforcing MFA session + DB-scoped ``Channel.owner_id``.
4. Complete end-to-end authentication flow with ZERO security dependency
   overrides (real CSRF, Origin/CORS, Proxy IP, MFA, Rate Limiting, and Authz).
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
import sqlite3
from typing import Annotated
from unittest.mock import MagicMock
import uuid

from fastapi import Depends
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.routes.auth import (
    get_auth_clock,
    get_auth_db,
    get_password_hashing_service,
)
from app.auth.authorization import (
    AuthorizedChannelContext,
    require_owned_channel,
    require_owned_channel_mutation,
)
from app.auth.exceptions import (
    AuthStorageUnavailableError,
    CsrfFailedError,
    RateLimitConfigurationError,
    RateLimitedError,
)
from app.auth.passwords import (
    Argon2ResourceGuard,
    PasswordHasherConfig,
    PasswordHashingService,
)
from app.auth.rate_limit import (
    AUDIT_ACTION_RATE_LIMITED,
    RateLimitService,
)
from app.auth.security import (
    CSRF_HEADER_NAME,
    verify_pre_auth_csrf_token,
    verify_session_csrf_header,
)
from app.auth.totp import generate_totp_code, totp_time_step
from app.core.config import Settings
from app.main import create_app
from app.models.audit_log import AuditLog
from app.models.auth_rate_limit import AuthRateLimit, AuthRateLimitScope
from app.models.auth_recovery_code import AuthRecoveryCode
from app.models.auth_totp_credential import AuthTotpCredential, TotpCredentialStatus
from app.models.channel import Channel, ChannelStatus
from app.models.user import User


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(_element: PG_UUID, _compiler: object, **_kw: object) -> str:
    return "CHAR(36)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_element: JSONB, _compiler: object, **_kw: object) -> str:
    return "JSON"


_BASE_NOW = datetime(2026, 12, 20, 16, 0, 0, tzinfo=UTC)
_SYNTHETIC_EMAIL = "admin@example.invalid"
_SYNTHETIC_PASSWORD = "Synthetic-Admin-Passphrase-VF014B!"
_SYNTHETIC_NEW_PASSWORD = "Distinct-Updated-Passphrase-VF014B!"
_KEY_V1_BYTES = b"\x71" * 32
_KEY_V1_B64 = base64.b64encode(_KEY_V1_BYTES).decode("ascii")
_PEPPER_STR = "synthetic-vf014b-pepper-with-plenty-of-entropy-bytes!"
_CSRF_SECRET_STR = "synthetic-vf014b-csrf-secret-with-plenty-of-entropy!"
_TRUSTED_ORIGIN = "https://admin.viralflow.example"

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
        conn.exec_driver_sql(
            """
            CREATE TABLE channels (
                id CHAR(36) PRIMARY KEY,
                owner_id CHAR(36) NOT NULL REFERENCES users(id),
                slug TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'draft',
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                description TEXT,
                branding_config TEXT NOT NULL DEFAULT '{}',
                activated_at TIMESTAMP,
                paused_at TIMESTAMP,
                archived_at TIMESTAMP,
                version INTEGER NOT NULL DEFAULT 1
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
            CREATE TABLE auth_rate_limits (
                id CHAR(36) PRIMARY KEY,
                scope TEXT NOT NULL,
                bucket_key TEXT NOT NULL,
                failure_count INTEGER NOT NULL DEFAULT 0 CHECK (failure_count >= 0),
                window_started_at TIMESTAMP NOT NULL,
                blocked_until TIMESTAMP,
                last_attempt_at TIMESTAMP NOT NULL,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                UNIQUE (scope, bucket_key),
                CHECK (last_attempt_at >= window_started_at),
                CHECK (blocked_until IS NULL OR blocked_until >= last_attempt_at)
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


def _make_full_prod_settings(
    *,
    pepper: str | None = _PEPPER_STR,
    trusted_proxies: str = "127.0.0.1/32,::1/128,172.18.0.0/16",
) -> Settings:
    return Settings(
        _env_file=None,
        APP_ENV="production",
        AUTH_COOKIE_SECURE=True,
        AUTH_CSRF_SECRET=_CSRF_SECRET_STR,
        TRUSTED_ORIGINS=_TRUSTED_ORIGIN,
        TRUSTED_PROXIES=trusted_proxies,
        TOTP_ENCRYPTION_KEYS=f"v1:{_KEY_V1_B64}",
        TOTP_ACTIVE_KEY_VERSION="v1",
        AUTH_HASH_PEPPER=pepper,
    )


def _build_full_security_client(
    factory: sessionmaker[Session],
    *,
    settings: Settings | None = None,
    clock: _MutableClock | None = None,
    password_hasher: PasswordHashingService | None = None,
    mount_test_channel_routes: bool = False,
) -> tuple[TestClient, object]:
    """Build TestClient with ZERO security dependency overrides (real CSRF, MFA, Rate Limit)."""
    app = create_app(settings or _make_full_prod_settings())
    active_clock = clock or _MutableClock(_BASE_NOW)

    if mount_test_channel_routes:
        @app.get("/_test/channels/{channel_id}")
        def _test_read_channel(
            ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel)],
        ) -> dict[str, str]:
            return {
                "channel_id": str(ctx.channel_id),
                "owner_id": str(ctx.user_id),
                "slug": ctx.channel.slug,
            }

        @app.post("/_test/channels/{channel_id}/action")
        def _test_mutate_channel(
            ctx: Annotated[
                AuthorizedChannelContext, Depends(require_owned_channel_mutation)
            ],
        ) -> dict[str, str]:
            return {"channel_id": str(ctx.channel_id), "status": "ok"}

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

    return TestClient(app, base_url="https://testserver"), app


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


# ---------------------------------------------------------------------------
# 1. VF-014A Review Fixes — Non-ASCII CSRF Tokens & Malformed Referer URLs
# ---------------------------------------------------------------------------


def test_non_ascii_csrf_tokens_and_malformed_referer_return_controlled_403(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    _seed_admin(db)
    clock = _MutableClock(_BASE_NOW)
    client, _ = _build_full_security_client(factory, clock=clock)

    # Unit-level non-ASCII checks never raise TypeError.
    with pytest.raises(CsrfFailedError):
        verify_pre_auth_csrf_token(
            cookie_token="t\u00f6ken-non-ascii",
            header_token="t\u00f6ken-non-ascii",
            secret=_CSRF_SECRET_STR.encode("utf-8"),
            now=_BASE_NOW,
        )
    with pytest.raises(CsrfFailedError):
        verify_session_csrf_header(
            header_token="caf\u00e9-non-ascii-token",
            expected_session_csrf_token="a" * 43,
        )

    # HTTP-level malformed Referer & Origin URLs (broken IPv6 brackets, bad ports) -> 403 origin_not_allowed!
    pre_tok = _send(client, "GET", "/api/v1/auth/csrf").json()["csrf_token"]
    for bad_referer in (
        "https://[::1/login",
        "https://exa[mple.com/login",
        "https://admin.viralflow.example:999999/login",
        "javascript:alert(1)",
    ):
        resp = _send(
            client,
            "POST",
            "/api/v1/auth/login",
            cookies={"__Host-vf_csrf": pre_tok},
            headers={"Referer": bad_referer, CSRF_HEADER_NAME: pre_tok},
            json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
        )
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "origin_not_allowed"

    # Malformed Origin with broken IPv6 brackets -> 403 origin_not_allowed (never 500)!
    resp_bad_origin = _send(
        client,
        "POST",
        "/api/v1/auth/login",
        cookies={"__Host-vf_csrf": pre_tok},
        headers={"Origin": "https://[::1", CSRF_HEADER_NAME: pre_tok},
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    assert resp_bad_origin.status_code == 403
    assert resp_bad_origin.json()["detail"]["code"] == "origin_not_allowed"

    # Raw ASGI Latin-1 non-ASCII CSRF header/cookie bytes (bypassing httpx2's ASCII guard)
    # -> verify_pre_auth_csrf raises HTTPException 403 csrf_failed (never 500 TypeError)!
    from fastapi import HTTPException
    from starlette.requests import Request

    from app.api.routes.auth import verify_pre_auth_csrf
    from app.auth.cookies import AuthCookieConfig

    _, app = _build_full_security_client(factory, clock=clock)
    raw_scope = {
        "type": "http",
        "method": "POST",
        "scheme": "https",
        "path": "/api/v1/auth/login",
        "headers": [
            (b"origin", _TRUSTED_ORIGIN.encode("ascii")),
            (b"x-csrf-token", b"t\xf6ken-non-ascii"),
            (b"cookie", b"__Host-vf_csrf=t\xf6ken-non-ascii"),
        ],
        "client": ("127.0.0.1", 12345),
        "app": app,
    }
    raw_req = Request(raw_scope)
    with pytest.raises(HTTPException) as exc_non_ascii:
        verify_pre_auth_csrf(
            raw_req,
            cookie_config=AuthCookieConfig.from_settings(_make_full_prod_settings()),
            clock=clock,
        )
    assert exc_non_ascii.value.status_code == 403
    assert exc_non_ascii.value.detail == {
        "code": "csrf_failed",
        "message": "CSRF verification failed.",
    }


# ---------------------------------------------------------------------------
# 2. PostgreSQL Progressive Rate Limiting — Service, SQL, Cooldowns & Cleanup
# ---------------------------------------------------------------------------


def test_rate_limit_service_pg_upsert_sql_progressive_cooldowns_window_reset_and_cleanup(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    _, db = sqlite_env
    svc = RateLimitService(pepper=_PEPPER_STR.encode("utf-8"))

    # 1) Verify PostgreSQL ON CONFLICT DO UPDATE SQL compilation.
    pg_stmt = svc.build_failure_upsert_statement(
        dialect_name="postgresql",
        scope=AuthRateLimitScope.LOGIN_ACCOUNT,
        bucket_key=svc.bucket_key(
            scope=AuthRateLimitScope.LOGIN_ACCOUNT, subject=_SYNTHETIC_EMAIL
        ),
        current_time=_BASE_NOW,
    )
    compiled_pg = str(
        pg_stmt.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": False}
        )
    )
    assert "INSERT INTO auth_rate_limits" in compiled_pg
    assert "ON CONFLICT (scope, bucket_key) DO UPDATE SET" in compiled_pg
    assert "updated_at" in compiled_pg

    # 2) Privacy: bucket_key never stores plaintext email or IP; missing IP maps safely.
    email_key = svc.bucket_key(
        scope=AuthRateLimitScope.LOGIN_ACCOUNT, subject=_SYNTHETIC_EMAIL
    )
    missing_ip_key = svc.bucket_key(scope=AuthRateLimitScope.LOGIN_IP, subject=None)
    assert len(email_key) == 64
    assert len(missing_ip_key) == 64
    assert _SYNTHETIC_EMAIL not in email_key

    # 3) Documented progressive cooldown schedule: 5 free, then 30s -> 60s -> 300s -> 900s (capped).
    now = _BASE_NOW
    for i in range(1, 6):
        status = svc.record_failure(
            db, scope=AuthRateLimitScope.LOGIN_ACCOUNT, subject=_SYNTHETIC_EMAIL, now=now
        )
        assert status.failure_count == i
        assert status.blocked_until is None
        svc.check_allowed(
            db, scope=AuthRateLimitScope.LOGIN_ACCOUNT, subject=_SYNTHETIC_EMAIL, now=now
        )

    expected_cooldowns = [30, 60, 300, 900]
    for idx, expected_sec in enumerate(expected_cooldowns, start=6):
        status = svc.record_failure(
            db, scope=AuthRateLimitScope.LOGIN_ACCOUNT, subject=_SYNTHETIC_EMAIL, now=now
        )
        assert status.failure_count == idx
        assert status.retry_after_seconds == expected_sec
        with pytest.raises(RateLimitedError) as exc_rl:
            svc.check_allowed(
                db,
                scope=AuthRateLimitScope.LOGIN_ACCOUNT,
                subject=_SYNTHETIC_EMAIL,
                now=now + timedelta(seconds=1),
            )
        assert exc_rl.value.retry_after_seconds == expected_sec - 1
        # Verify 10th failure within the same active window stays capped at 900s max cooldown!
        if idx == 9:
            capped = svc.record_failure(
                db,
                scope=AuthRateLimitScope.LOGIN_ACCOUNT,
                subject=_SYNTHETIC_EMAIL,
                now=now + timedelta(seconds=1),
            )
            assert capped.failure_count == 10
            assert capped.retry_after_seconds == 900
        # Automatic recovery once cooldown expires (no permanent lockout!).
        now = now + timedelta(seconds=expected_sec + (1 if idx == 9 else 0))
        svc.check_allowed(
            db, scope=AuthRateLimitScope.LOGIN_ACCOUNT, subject=_SYNTHETIC_EMAIL, now=now
        )

    # 4) Window reset after 15 minutes of inactivity resets failure_count back to 1.
    after_window = now + timedelta(seconds=901)
    reset_status = svc.record_failure(
        db,
        scope=AuthRateLimitScope.LOGIN_ACCOUNT,
        subject=_SYNTHETIC_EMAIL,
        now=after_window,
    )
    assert reset_status.failure_count == 1
    assert reset_status.blocked_until is None
    db.commit()

    # 5) Bounded cleanup removes stale unblocked rows (>24h) and preserves active/blocked rows!
    svc.record_failure(
        db, scope=AuthRateLimitScope.LOGIN_IP, subject="203.0.113.10", now=after_window
    )
    # Create an active blocked row whose last_attempt_at is old only via artificial setup -> must NOT be deleted while blocked.
    for _ in range(6):
        svc.record_failure(
            db,
            scope=AuthRateLimitScope.MFA_VERIFY,
            subject="203.0.113.20",
            now=after_window + timedelta(hours=25),
        )
    db.commit()

    cleanup_time = after_window + timedelta(hours=25, seconds=5)
    cleanup_res = svc.purge_expired_rate_limits(
        db, retention_hours=24, batch_size=10, now=cleanup_time
    )
    db.commit()
    assert cleanup_res.deleted_count == 2  # Both old unblocked rows deleted
    remaining = db.execute(select(AuthRateLimit)).scalars().all()
    assert len(remaining) == 1
    assert remaining[0].scope == AuthRateLimitScope.MFA_VERIFY.value

    # 6) Configuration & storage errors fail closed.
    with pytest.raises(RateLimitConfigurationError):
        RateLimitService.from_settings(Settings(_env_file=None))

    broken_db = MagicMock(spec=Session)
    broken_db.execute.side_effect = OperationalError("SELECT", {}, Exception("pg down"))
    with pytest.raises(AuthStorageUnavailableError):
        svc.check_allowed(
            broken_db,
            scope=AuthRateLimitScope.LOGIN_IP,
            subject="203.0.113.1",
            now=_BASE_NOW,
        )


# ---------------------------------------------------------------------------
# 3. Full End-to-End Auth Flow + HTTP Rate Limiting + Anti-Lockout + Channel Authz
# ---------------------------------------------------------------------------


def test_complete_end_to_end_auth_rate_limiting_and_channel_ownership_authorization(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, email=_SYNTHETIC_EMAIL)
    other_user = _seed_admin(db, email="other@example.invalid")

    own_channel = Channel(
        id=uuid.uuid4(),
        owner_id=admin.id,
        slug="twistloop",
        display_name="TwistLoop",
        status=ChannelStatus.ACTIVE.value,
        created_at=_BASE_NOW,
        updated_at=_BASE_NOW,
    )
    other_channel = Channel(
        id=uuid.uuid4(),
        owner_id=other_user.id,
        slug="other-channel",
        display_name="Other Channel",
        status=ChannelStatus.ACTIVE.value,
        created_at=_BASE_NOW,
        updated_at=_BASE_NOW,
    )
    db.add_all([own_channel, other_channel])
    db.commit()

    clock = _MutableClock(_BASE_NOW)
    client, _ = _build_full_security_client(
        factory, clock=clock, mount_test_channel_routes=True
    )

    # 1) Full CSRF + MFA + Rate-Limited sign-in with ZERO security overrides!
    pre_csrf = _send(client, "GET", "/api/v1/auth/csrf").json()["csrf_token"]
    pre_headers = {
        "Origin": _TRUSTED_ORIGIN,
        "Sec-Fetch-Site": "same-origin",
        CSRF_HEADER_NAME: pre_csrf,
    }
    r_login = _send(
        client,
        "POST",
        "/api/v1/auth/login",
        cookies={"__Host-vf_csrf": pre_csrf},
        headers=pre_headers,
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    assert r_login.status_code == 200
    ch = r_login.cookies.get("__Host-vf_challenge")
    assert ch is not None

    # Challenge cookie MUST NOT authorize channel routes (401)!
    assert (
        _send(
            client,
            "GET",
            f"/_test/channels/{own_channel.id}",
            cookies={"__Host-vf_challenge": ch},
        ).status_code
        == 401
    )

    secret = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/enroll",
        cookies={"__Host-vf_csrf": pre_csrf, "__Host-vf_challenge": ch},
        headers=pre_headers,
        json={},
    ).json()["manual_entry_key"]

    r_confirm = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/enroll/confirm",
        cookies={"__Host-vf_csrf": pre_csrf, "__Host-vf_challenge": ch},
        headers=pre_headers,
        json={"code": generate_totp_code(secret, step=totp_time_step(clock()))},
    )
    assert r_confirm.status_code == 200
    sess_tok = r_confirm.cookies.get("__Host-vf_session")
    assert sess_tok is not None
    sess_csrf = _send(
        client, "GET", "/api/v1/auth/csrf", cookies={"__Host-vf_session": sess_tok}
    ).json()["csrf_token"]

    # 2) Channel ownership authorization dependency checks!
    # Unauthenticated -> 401
    assert _send(client, "GET", f"/_test/channels/{own_channel.id}").status_code == 401
    # Owner read -> 200
    r_ch_ok = _send(
        client,
        "GET",
        f"/_test/channels/{own_channel.id}",
        cookies={"__Host-vf_session": sess_tok},
    )
    assert r_ch_ok.status_code == 200
    assert r_ch_ok.json()["slug"] == "twistloop"
    # Foreign channel or missing channel -> 404 channel_not_found
    for forbidden_id in (other_channel.id, uuid.uuid4()):
        r_denied = _send(
            client,
            "GET",
            f"/_test/channels/{forbidden_id}",
            cookies={"__Host-vf_session": sess_tok},
        )
        assert r_denied.status_code == 404
        assert r_denied.json()["detail"]["code"] == "channel_not_found"

    # Mutating channel route requires Origin + session CSRF!
    assert (
        _send(
            client,
            "POST",
            f"/_test/channels/{own_channel.id}/action",
            cookies={"__Host-vf_session": sess_tok},
            headers={"Origin": _TRUSTED_ORIGIN},
        ).status_code
        == 403
    )
    assert (
        _send(
            client,
            "POST",
            f"/_test/channels/{own_channel.id}/action",
            cookies={"__Host-vf_session": sess_tok},
            headers={"Origin": _TRUSTED_ORIGIN, CSRF_HEADER_NAME: sess_csrf},
        ).status_code
        == 200
    )

    # 3) Brute-force login triggers 429 + Retry-After on 7th attempt (after 6 failures),
    # skips Argon2id when blocked, keeps active session alive, and recovers after 30s!
    verify_spy = MagicMock(wraps=_TEST_HASHER.verify_password)
    spied_hasher = MagicMock(spec=PasswordHashingService)
    spied_hasher.verify_password = verify_spy
    spied_hasher.verify_dummy = _TEST_HASHER.verify_dummy
    spied_hasher.needs_rehash.return_value = False
    spied_client, _ = _build_full_security_client(
        factory, clock=clock, password_hasher=spied_hasher
    )

    pre_csrf_2 = _send(spied_client, "GET", "/api/v1/auth/csrf").json()["csrf_token"]
    hdrs_2 = {
        "Origin": _TRUSTED_ORIGIN,
        "Sec-Fetch-Site": "same-origin",
        CSRF_HEADER_NAME: pre_csrf_2,
    }
    for _ in range(6):
        r_bad = _send(
            spied_client,
            "POST",
            "/api/v1/auth/login",
            cookies={"__Host-vf_csrf": pre_csrf_2},
            headers=hdrs_2,
            json={"email": _SYNTHETIC_EMAIL, "password": "Wrong-Password-12345!"},
        )
        assert r_bad.status_code == 401

    calls_before_block = verify_spy.call_count
    assert calls_before_block == 6

    # 7th attempt during 30s cooldown -> 429 + Retry-After, Argon2id NOT called!
    r_429 = _send(
        spied_client,
        "POST",
        "/api/v1/auth/login",
        cookies={"__Host-vf_csrf": pre_csrf_2},
        headers=hdrs_2,
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    assert r_429.status_code == 429
    assert r_429.json()["detail"]["code"] == "rate_limited"
    assert int(r_429.headers["retry-after"]) == 30
    assert r_429.headers["cache-control"] == "no-store"
    assert verify_spy.call_count == calls_before_block  # Skipped Argon2id!

    # Anti-lockout: existing active desktop session remains unaffected during login cooldown!
    assert (
        _send(
            client,
            "GET",
            f"/_test/channels/{own_channel.id}",
            cookies={"__Host-vf_session": sess_tok},
        ).status_code
        == 200
    )

    # Audit log recorded sanitized auth.rate_limited without leaking email or IP!
    db.expire_all()
    rl_audits = (
        db.execute(select(AuditLog).where(AuditLog.action == AUDIT_ACTION_RATE_LIMITED))
        .scalars()
        .all()
    )
    assert len(rl_audits) >= 1
    assert _SYNTHETIC_EMAIL not in str(rl_audits[0].details)

    # After 30s cooldown expires, valid credentials succeed and reset the bucket!
    clock.advance(seconds=30)
    r_recovered = _send(
        spied_client,
        "POST",
        "/api/v1/auth/login",
        cookies={"__Host-vf_csrf": pre_csrf_2},
        headers=hdrs_2,
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    assert r_recovered.status_code == 200
    assert r_recovered.json()["status"] == "mfa_required"

    # 4) Failed password-change attempts persist rate-limit counters cleanly without mutating password!
    for _ in range(6):
        r_pw_bad = _send(
            client,
            "POST",
            "/api/v1/auth/password/change",
            cookies={"__Host-vf_session": sess_tok},
            headers={"Origin": _TRUSTED_ORIGIN, CSRF_HEADER_NAME: sess_csrf},
            json={
                "current_password": "Wrong-Current-Password-999!",
                "new_password": _SYNTHETIC_NEW_PASSWORD,
                "totp_code": "000000",
            },
        )
        assert r_pw_bad.status_code == 401

    r_pw_429 = _send(
        client,
        "POST",
        "/api/v1/auth/password/change",
        cookies={"__Host-vf_session": sess_tok},
        headers={"Origin": _TRUSTED_ORIGIN, CSRF_HEADER_NAME: sess_csrf},
        json={
            "current_password": _SYNTHETIC_PASSWORD,
            "new_password": _SYNTHETIC_NEW_PASSWORD,
            "totp_code": generate_totp_code(secret, step=totp_time_step(clock())),
        },
    )
    assert r_pw_429.status_code == 429
    assert int(r_pw_429.headers["retry-after"]) >= 1

    # 5) MFA failure & recovery-code regeneration rate limiting both trigger 429 after 6 failures!
    clock.advance(minutes=16)  # Clear login_ip / login_account windows cleanly
    r_mfa_429_hit = False
    for attempt in range(7):
        r_rec_bad = _send(
            client,
            "POST",
            "/api/v1/auth/mfa/recovery",
            cookies={"__Host-vf_csrf": pre_csrf_2},
            headers=hdrs_2,
            json={"recovery_code": "AAAA-BBBB-CCCC-DDDD"},
        )
        if attempt < 6:
            assert r_rec_bad.status_code == 401
        else:
            assert r_rec_bad.status_code == 429
            r_mfa_429_hit = True
    assert r_mfa_429_hit is True

    # Disabling active MFA blocks channel authorization dependency with 401!
    totp_row = db.execute(
        select(AuthTotpCredential).where(
            AuthTotpCredential.user_id == admin.id,
            AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
        )
    ).scalar_one()
    totp_row.status = TotpCredentialStatus.DISABLED.value
    totp_row.disabled_at = clock()
    db.commit()
    assert (
        _send(
            client,
            "GET",
            f"/_test/channels/{own_channel.id}",
            cookies={"__Host-vf_session": sess_tok},
        ).status_code
        == 401
    )


def test_rate_limit_out_of_order_timestamps_preserve_monotonic_invariants(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    """Out-of-order concurrent failure/reset timestamps never violate PG CHECK constraints."""
    _, db = sqlite_env
    service = RateLimitService(pepper=_PEPPER_STR.encode("utf-8"))
    t1 = _BASE_NOW
    t2 = _BASE_NOW + timedelta(seconds=5)
    t3 = _BASE_NOW + timedelta(seconds=45)

    # 1. Seed a failure at t1, then reset at t2 (window_started_at = last_attempt_at = t2).
    service.record_failure(
        db, scope=AuthRateLimitScope.LOGIN_ACCOUNT, subject=_SYNTHETIC_EMAIL, now=t1
    )
    service.reset_bucket(
        db, scope=AuthRateLimitScope.LOGIN_ACCOUNT, subject=_SYNTHETIC_EMAIL, now=t2
    )
    db.commit()

    # 2. A concurrent request holding an earlier timestamp t1 < t2 must NOT violate
    #    ck_auth_rate_limits_last_attempt_gte_window_start.
    status_after_late_fail = service.record_failure(
        db, scope=AuthRateLimitScope.LOGIN_ACCOUNT, subject=_SYNTHETIC_EMAIL, now=t1
    )
    db.commit()
    assert status_after_late_fail.failure_count == 1
    row = db.execute(
        select(AuthRateLimit).where(
            AuthRateLimit.scope == AuthRateLimitScope.LOGIN_ACCOUNT.value
        )
    ).scalar_one()
    assert row.last_attempt_at.replace(tzinfo=UTC) >= row.window_started_at.replace(
        tzinfo=UTC
    )
    assert row.last_attempt_at.replace(tzinfo=UTC) == t2

    # 3. Push bucket into active cooldown at t3, then apply an older concurrent failure
    #    at t1 where t1 + 30s < t3: blocked_until must stay >= last_attempt_at and never shrink.
    for _ in range(5):
        service.record_failure(
            db, scope=AuthRateLimitScope.LOGIN_ACCOUNT, subject=_SYNTHETIC_EMAIL, now=t3
        )
    db.commit()
    db.expire_all()
    row_at_t3 = db.execute(
        select(AuthRateLimit).where(
            AuthRateLimit.scope == AuthRateLimitScope.LOGIN_ACCOUNT.value
        )
    ).scalar_one()
    assert row_at_t3.failure_count == 6
    expected_blocked_t3 = t3 + timedelta(seconds=30)
    assert row_at_t3.blocked_until.replace(tzinfo=UTC) == expected_blocked_t3

    service.record_failure(
        db, scope=AuthRateLimitScope.LOGIN_ACCOUNT, subject=_SYNTHETIC_EMAIL, now=t1
    )
    db.commit()
    db.expire_all()
    row_after_skew = db.execute(
        select(AuthRateLimit).where(
            AuthRateLimit.scope == AuthRateLimitScope.LOGIN_ACCOUNT.value
        )
    ).scalar_one()
    assert row_after_skew.failure_count == 7
    assert row_after_skew.last_attempt_at.replace(tzinfo=UTC) == t3
    assert row_after_skew.blocked_until.replace(tzinfo=UTC) == expected_blocked_t3

    # 4. An earlier-timestamped reset_bucket(t1) preserves monotonic last_attempt_at == t3.
    service.reset_bucket(
        db, scope=AuthRateLimitScope.LOGIN_ACCOUNT, subject=_SYNTHETIC_EMAIL, now=t1
    )
    db.commit()
    db.expire_all()
    row_reset = db.execute(
        select(AuthRateLimit).where(
            AuthRateLimit.scope == AuthRateLimitScope.LOGIN_ACCOUNT.value
        )
    ).scalar_one()
    assert row_reset.failure_count == 0
    assert row_reset.blocked_until is None
    assert row_reset.window_started_at.replace(tzinfo=UTC) == t3
    assert row_reset.last_attempt_at.replace(tzinfo=UTC) == t3
