"""Offline HTTP/API tests for VF-012B /api/v1/auth endpoints.

Tests exercise the real FastAPI router, Pydantic validation redaction, cookie
helpers, PasswordHashingService (Argon2id), SessionService, and SQLAlchemy 2.x
ORM queries against an isolated in-memory SQLite database.

Production-readiness gate verification:
- Default VF-013 MFA runtime guards and VF-014 CSRF/rate-limit dependencies are
  tested WITHOUT overrides to prove fail-closed (HTTP 503) behavior.
- Functional endpoint tests apply explicit ``app.dependency_overrides`` for
  those pending seams only.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
import logging
import sqlite3
from unittest.mock import MagicMock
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
    BACKGROUND_POLL_HEADER,
    check_active_totp_enrolled,
    enforce_login_rate_limit,
    get_auth_clock,
    get_auth_db,
    get_mfa_session_guard,
    get_password_hashing_service,
    get_reauth_totp_verifier,
    verify_pre_auth_csrf,
    verify_session_csrf,
)
from app.auth.exceptions import CsrfFailedError, InvalidMfaCodeError
from app.auth.login_service import (
    AUDIT_ACTION_LOGIN_CHALLENGE_CREATED,
    AUDIT_ACTION_LOGIN_FAILED,
    AUDIT_ACTION_PASSWORD_CHANGED,
)
from app.auth.passwords import (
    Argon2ResourceGuard,
    PasswordHasherConfig,
    PasswordHashingConcurrencyError,
    PasswordHashingService,
)
from app.auth.sessions import (
    MfaCompletionMethod,
    MfaVerificationProof,
    SessionService,
)
from app.auth.tokens import digest_challenge_token, digest_session_token, generate_challenge_token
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


_BASE_NOW = datetime(2026, 12, 19, 10, 0, 0, tzinfo=UTC)
_SYNTHETIC_EMAIL = "admin@example.invalid"
_SYNTHETIC_PASSWORD = "Synthetic-Admin-Passphrase-9876!"
_SYNTHETIC_NEW_PASSWORD = "Distinct-Updated-Passphrase-4321!"
_SYNTHETIC_TOTP_CODE = "654321"

# Isolated Argon2id hasher for fast offline tests (never touches process-wide guard).
_TEST_GUARD = Argon2ResourceGuard(max_concurrency=2, max_total_memory_kib=65536)
_TEST_HASHER = PasswordHashingService(
    config=PasswordHasherConfig(memory_cost_kib=19456, time_cost=2, parallelism=1),
    resource_guard=_TEST_GUARD,
)
_ADMIN_PASSWORD_HASH = _TEST_HASHER.hash_password(_SYNTHETIC_PASSWORD)


class _MutableClock:
    def __init__(self, initial: datetime = _BASE_NOW) -> None:
        self.current = initial

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: int) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _create_sqlite_session_factory() -> tuple[sessionmaker[Session], object]:
    """Create an isolated in-memory SQLite engine & session factory with auth schema."""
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
            CREATE TABLE auth_recovery_codes (
                id CHAR(36) PRIMARY KEY,
                user_id CHAR(36) NOT NULL REFERENCES users(id),
                batch_id CHAR(36) NOT NULL,
                code_digest TEXT NOT NULL,
                used_at TIMESTAMP,
                revoked_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL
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


def _seed_admin(
    db: Session,
    *,
    email: str = _SYNTHETIC_EMAIL,
    password_hash: str = _ADMIN_PASSWORD_HASH,
    is_active: bool = True,
    with_active_totp: bool = True,
    recovery_code_count: int = 3,
    last_login_at: datetime | None = None,
) -> User:
    admin = User(
        id=uuid.uuid4(),
        email=email,
        password_hash=password_hash,
        is_active=is_active,
        last_login_at=last_login_at,
        created_at=_BASE_NOW - timedelta(days=10),
        updated_at=_BASE_NOW - timedelta(days=10),
    )
    db.add(admin)
    db.flush()

    if with_active_totp:
        db.add(
            AuthTotpCredential(
                id=uuid.uuid4(),
                user_id=admin.id,
                secret_ciphertext="synthetic-ciphertext-v1",
                key_version="v1",
                status=TotpCredentialStatus.ACTIVE.value,
                confirmed_at=_BASE_NOW - timedelta(days=9),
                created_at=_BASE_NOW - timedelta(days=9),
                updated_at=_BASE_NOW - timedelta(days=9),
            )
        )

    batch_id = uuid.uuid4()
    for idx in range(recovery_code_count):
        db.add(
            AuthRecoveryCode(
                id=uuid.uuid4(),
                user_id=admin.id,
                batch_id=batch_id,
                code_digest=f"synthetic-recovery-digest-{idx}",
                created_at=_BASE_NOW - timedelta(days=9),
            )
        )
    db.commit()
    return admin


def _create_device_session(
    db: Session,
    session_service: SessionService,
    user_id: uuid.UUID,
    *,
    device_label: str,
    client_ip: str = "203.0.113.42",
    now: datetime = _BASE_NOW,
) -> tuple[uuid.UUID, str]:
    created = session_service.create_session_after_mfa(
        db,
        user_id=user_id,
        mfa_proof=MfaVerificationProof(
            method=MfaCompletionMethod.MFA_TOTP,
            challenge_id=uuid.uuid4(),
        ),
        device_label=device_label,
        client_ip=client_ip,
        now=now,
    )
    db.commit()
    return created.session.id, created.raw_session_token


def _make_prod_settings() -> Settings:
    return Settings(
        _env_file=None,
        APP_ENV="production",
        AUTH_COOKIE_SECURE=True,
    )


def _make_dev_http_settings() -> Settings:
    return Settings(
        _env_file=None,
        APP_ENV="development",
        AUTH_COOKIE_SECURE=False,
    )


def _build_test_client(
    session_factory: sessionmaker[Session],
    *,
    settings: Settings | None = None,
    clock: _MutableClock | None = None,
    override_gates: bool = True,
    password_hasher: PasswordHashingService | None = None,
    totp_verifier: object | None = None,
    mfa_guard: object | None = None,
    session_csrf_override: object | None = None,
    pre_auth_csrf_override: object | None = None,
    rate_limit_override: object | None = None,
    base_url: str = "https://testserver",
) -> tuple[TestClient, object]:
    app = create_app(settings or _make_prod_settings())
    active_clock = clock or _MutableClock(_BASE_NOW)

    def _override_db() -> Iterator[Session]:
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_auth_db] = _override_db
    app.dependency_overrides[get_auth_clock] = lambda: active_clock
    app.dependency_overrides[get_password_hashing_service] = (
        lambda: password_hasher or _TEST_HASHER
    )

    if override_gates:
        app.dependency_overrides[enforce_login_rate_limit] = (
            rate_limit_override or (lambda: None)
        )
        app.dependency_overrides[verify_pre_auth_csrf] = (
            pre_auth_csrf_override or (lambda: None)
        )
        app.dependency_overrides[verify_session_csrf] = (
            session_csrf_override or (lambda: None)
        )
        app.dependency_overrides[get_mfa_session_guard] = lambda: (
            mfa_guard or check_active_totp_enrolled
        )
        if totp_verifier is not None:
            app.dependency_overrides[get_reauth_totp_verifier] = lambda: totp_verifier
        else:
            def _accept_synthetic_totp(
                _db: Session,
                _user_id: uuid.UUID,
                code: str,
                _current_time: datetime,
            ) -> None:
                if code != _SYNTHETIC_TOTP_CODE:
                    raise InvalidMfaCodeError()

            app.dependency_overrides[get_reauth_totp_verifier] = (
                lambda: _accept_synthetic_totp
            )

    client = TestClient(app, base_url=base_url)
    return client, app


def _assert_no_store_headers(resp: object) -> None:
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.headers.get("pragma") == "no-cache"


def _cookie_headers(
    name: str, value: str, extra: dict[str, str] | None = None
) -> dict[str, str]:
    """Build explicit Cookie header (avoids httpx2 per-request cookies deprecation)."""
    headers = {"Cookie": f"{name}={value}"}
    if extra:
        headers.update(extra)
    return headers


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
    """Send an isolated request without client cookie-jar bleed or deprecation warnings."""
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
# 1. Fail-closed VF-013 / VF-014 production-readiness gates (NO overrides)
# ---------------------------------------------------------------------------


def test_fail_closed_defaults_block_login_and_authenticated_routes_without_overrides(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, with_active_totp=True)
    client, app = _build_test_client(factory, override_gates=False)
    sid, raw_token = _create_device_session(
        db, app.state.session_service, admin.id, device_label="Chrome on Windows"
    )

    # POST /login fails closed (503) because VF-014 rate limit / pre-auth CSRF are pending.
    resp_login = client.post(
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    assert resp_login.status_code == 503
    assert resp_login.json()["detail"]["code"] == "auth_unavailable"
    assert "set-cookie" not in resp_login.headers
    _assert_no_store_headers(resp_login)

    # Missing cookie on GET /me returns 401 unauthenticated.
    resp_no_cookie = client.get("/api/v1/auth/me")
    assert resp_no_cookie.status_code == 401
    assert resp_no_cookie.json()["detail"]["code"] == "unauthenticated"
    _assert_no_store_headers(resp_no_cookie)

    # Valid session cookie on GET /me, /session, /sessions now uses the real VF-013B
    # active-TOTP guard: succeeds (200) when TOTP is active, fails (401) if disabled.
    for path in ("/api/v1/auth/me", "/api/v1/auth/session", "/api/v1/auth/sessions"):
        resp = _send(client, "GET", path, session_token=raw_token)
        assert resp.status_code == 200
        _assert_no_store_headers(resp)

    # Logout / session revocation routes enforce real VF-014A Origin/CSRF checks (403 without headers).
    for method, path in (
        ("POST", "/api/v1/auth/logout"),
        ("POST", "/api/v1/auth/logout-all"),
        ("DELETE", f"/api/v1/auth/sessions/{sid}"),
    ):
        resp = _send(client, method, path, session_token=raw_token)
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "origin_not_allowed"
        assert "set-cookie" not in resp.headers
        _assert_no_store_headers(resp)

    # Rate-limited credential & MFA endpoints remain fail-closed (503) pending VF-014B.
    for method, path, body in (
        (
            "POST",
            "/api/v1/auth/password/change",
            {
                "current_password": _SYNTHETIC_PASSWORD,
                "new_password": _SYNTHETIC_NEW_PASSWORD,
                "totp_code": _SYNTHETIC_TOTP_CODE,
            },
        ),
        ("POST", "/api/v1/auth/mfa/enroll", {}),
        ("POST", "/api/v1/auth/mfa/enroll/confirm", {"code": _SYNTHETIC_TOTP_CODE}),
        ("POST", "/api/v1/auth/mfa/verify", {"code": _SYNTHETIC_TOTP_CODE}),
        (
            "POST",
            "/api/v1/auth/mfa/recovery",
            {"recovery_code": "AAAA-BBBB-CCCC-DDDD"},
        ),
        (
            "POST",
            "/api/v1/auth/mfa/recovery-codes/regenerate",
            {
                "current_password": _SYNTHETIC_PASSWORD,
                "totp_code": _SYNTHETIC_TOTP_CODE,
            },
        ),
    ):
        resp = _send(client, method, path, json=body, session_token=raw_token)
        assert resp.status_code == 503
        assert resp.json()["detail"]["code"] == "auth_unavailable"
        assert "set-cookie" not in resp.headers
        _assert_no_store_headers(resp)

    # Disabling active TOTP causes GET /me to reject with 401 via real VF-013B guard (no overrides).
    totp = db.execute(select(AuthTotpCredential)).scalar_one()
    totp.status = TotpCredentialStatus.DISABLED.value
    totp.disabled_at = _BASE_NOW
    db.commit()
    denied = _send(client, "GET", "/api/v1/auth/me", session_token=raw_token)
    assert denied.status_code == 401
    assert denied.json()["detail"]["code"] == "unauthenticated"
    _assert_no_store_headers(denied)


def test_password_change_fails_closed_when_only_reauth_totp_is_not_overridden(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, with_active_totp=True)
    client, app = _build_test_client(factory, override_gates=True)
    # Remove ONLY the TOTP reauth override to verify default VF-013 fail-closed behavior.
    del app.dependency_overrides[get_reauth_totp_verifier]

    _, raw_token = _create_device_session(
        db, app.state.session_service, admin.id, device_label="Chrome on Windows"
    )
    resp = _send(
        client,
        "POST",
        "/api/v1/auth/password/change",
        json={
            "current_password": _SYNTHETIC_PASSWORD,
            "new_password": _SYNTHETIC_NEW_PASSWORD,
            "totp_code": _SYNTHETIC_TOTP_CODE,
        },
        session_token=raw_token,
    )
    assert resp.status_code == 503
    assert resp.json()["detail"]["code"] == "auth_unavailable"
    assert "set-cookie" not in resp.headers
    _assert_no_store_headers(resp)


def test_unconfigured_database_fails_closed_with_503() -> None:
    app = create_app(_make_prod_settings())
    client = TestClient(app, base_url="https://testserver")
    resp = client.get("/api/v1/auth/me")
    assert resp.status_code == 503
    assert resp.json()["detail"]["code"] == "auth_unavailable"
    _assert_no_store_headers(resp)


# ---------------------------------------------------------------------------
# 2. POST /api/v1/auth/login — challenge issuance, security & failure paths
# ---------------------------------------------------------------------------


def test_login_with_active_totp_issues_challenge_cookie_only_and_never_session(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, with_active_totp=True)
    clock = _MutableClock(_BASE_NOW)
    client, _ = _build_test_client(factory, clock=clock)

    resp = client.post(
        "/api/v1/auth/login",
        json={
            "email": f"  {_SYNTHETIC_EMAIL.upper()}  ",
            "password": _SYNTHETIC_PASSWORD,
        },
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/130.0"},
    )
    assert resp.status_code == 200
    _assert_no_store_headers(resp)
    body = resp.json()
    assert body["status"] == "mfa_required"
    assert datetime.fromisoformat(body["challenge_expires_at"]) == _BASE_NOW + timedelta(
        seconds=300
    )

    set_cookies = resp.headers.get_list("set-cookie")
    assert len(set_cookies) == 1
    challenge_header = set_cookies[0]
    assert "__Host-vf_challenge=" in challenge_header
    assert "__Host-vf_session" not in challenge_header
    assert "HttpOnly" in challenge_header
    assert "Secure" in challenge_header
    assert "SameSite=strict" in challenge_header.lower() or "samesite=strict" in challenge_header.lower()
    assert "Path=/" in challenge_header
    assert "Max-Age=300" in challenge_header
    assert "Domain=" not in challenge_header

    raw_challenge = resp.cookies.get("__Host-vf_challenge")
    assert raw_challenge is not None

    # Verify DB state: challenge digest persisted, ZERO auth_sessions created, audit logged.
    db.expire_all()
    sessions = db.execute(select(AuthSession)).scalars().all()
    assert sessions == []

    challenges = db.execute(select(AuthChallenge)).scalars().all()
    assert len(challenges) == 1
    assert challenges[0].user_id == admin.id
    assert challenges[0].purpose == AuthChallengePurpose.MFA_VERIFY.value
    assert challenges[0].token_digest == digest_challenge_token(raw_challenge)
    assert challenges[0].token_digest != raw_challenge

    audits = db.execute(select(AuditLog)).scalars().all()
    assert len(audits) == 1
    assert audits[0].action == AUDIT_ACTION_LOGIN_CHALLENGE_CREATED
    assert audits[0].actor_id == admin.id
    assert raw_challenge not in str(audits[0].details)
    assert _SYNTHETIC_PASSWORD not in str(audits[0].details)

    # Challenge cookie MUST NEVER authorize protected endpoints.
    for method, path in (
        ("GET", "/api/v1/auth/me"),
        ("GET", "/api/v1/auth/session"),
        ("GET", "/api/v1/auth/sessions"),
        ("POST", "/api/v1/auth/logout"),
        ("POST", "/api/v1/auth/logout-all"),
    ):
        denied = _send(client, method, path, challenge_token=raw_challenge)
        assert denied.status_code == 401
        assert denied.json()["detail"]["code"] == "unauthenticated"
        _assert_no_store_headers(denied)


def test_login_without_active_totp_returns_mfa_enrollment_required(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    _seed_admin(db, with_active_totp=False, recovery_code_count=0)
    client, _ = _build_test_client(factory)

    resp = client.post(
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "mfa_enrollment_required"

    db.expire_all()
    challenge = db.execute(select(AuthChallenge)).scalar_one()
    assert challenge.purpose == AuthChallengePurpose.MFA_ENROLL.value


def test_login_revokes_stale_incoming_challenge_and_pending_totp(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, with_active_totp=False, recovery_code_count=0)
    stale_issued = generate_challenge_token()
    stale_challenge = AuthChallenge(
        id=uuid.uuid4(),
        user_id=admin.id,
        token_digest=stale_issued.digest,
        purpose=AuthChallengePurpose.MFA_ENROLL.value,
        device_label="Prior Browser",
        expires_at=_BASE_NOW + timedelta(minutes=4),
        created_at=_BASE_NOW - timedelta(minutes=1),
    )
    pending_totp = AuthTotpCredential(
        id=uuid.uuid4(),
        user_id=admin.id,
        enrollment_challenge_id=stale_challenge.id,
        secret_ciphertext="pending-cipher",
        key_version="v1",
        status=TotpCredentialStatus.PENDING.value,
        created_at=_BASE_NOW - timedelta(minutes=1),
        updated_at=_BASE_NOW - timedelta(minutes=1),
    )
    db.add_all([stale_challenge, pending_totp])
    db.commit()

    client, _ = _build_test_client(factory)
    resp = _send(
        client,
        "POST",
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
        challenge_token=stale_issued.raw_token,
    )
    assert resp.status_code == 200

    db.expire_all()
    refreshed_stale = db.get(AuthChallenge, stale_challenge.id)
    refreshed_pending = db.get(AuthTotpCredential, pending_totp.id)
    assert refreshed_stale is not None and refreshed_stale.revoked_at is not None
    assert refreshed_pending is not None
    assert refreshed_pending.status == TotpCredentialStatus.DISABLED.value
    assert refreshed_pending.enrollment_challenge_id is None


@pytest.mark.parametrize(
    "case",
    ["wrong_password", "unknown_email", "malformed_email", "inactive_admin"],
)
def test_login_failures_return_identical_generic_error_and_run_dummy_check(
    sqlite_env: tuple[sessionmaker[Session], Session],
    case: str,
) -> None:
    factory, db = sqlite_env
    _seed_admin(db, is_active=(case != "inactive_admin"))

    dummy_spy = MagicMock(wraps=_TEST_HASHER.verify_dummy)
    verify_spy = MagicMock(wraps=_TEST_HASHER.verify_password)
    spied_hasher = MagicMock(spec=PasswordHashingService)
    spied_hasher.verify_dummy = dummy_spy
    spied_hasher.verify_password = verify_spy
    spied_hasher.needs_rehash.return_value = False

    client, _ = _build_test_client(factory, password_hasher=spied_hasher)

    payload_map = {
        "wrong_password": {
            "email": _SYNTHETIC_EMAIL,
            "password": "Wrong-Synthetic-Passphrase-1111!",
        },
        "unknown_email": {
            "email": "nobody@example.invalid",
            "password": _SYNTHETIC_PASSWORD,
        },
        "malformed_email": {
            "email": "not-an-email",
            "password": _SYNTHETIC_PASSWORD,
        },
        "inactive_admin": {
            "email": _SYNTHETIC_EMAIL,
            "password": _SYNTHETIC_PASSWORD,
        },
    }
    resp = client.post("/api/v1/auth/login", json=payload_map[case])
    assert resp.status_code == 401
    assert resp.json() == {
        "detail": {
            "code": "invalid_credentials",
            "message": "Invalid email or password.",
        }
    }
    assert "set-cookie" not in resp.headers
    _assert_no_store_headers(resp)

    if case == "wrong_password":
        assert verify_spy.call_count == 1
        assert dummy_spy.call_count == 0
    else:
        assert dummy_spy.call_count == 1
        assert verify_spy.call_count == 0

    db.expire_all()
    assert db.execute(select(AuthChallenge)).scalars().all() == []
    audits = db.execute(select(AuditLog)).scalars().all()
    assert len(audits) == 1
    assert audits[0].action == AUDIT_ACTION_LOGIN_FAILED
    assert payload_map[case]["password"] not in str(audits[0].details)


@pytest.mark.parametrize("mutation", ["deactivate", "change_password_hash"])
def test_login_rechecks_admin_and_password_hash_under_row_lock(
    sqlite_env: tuple[sessionmaker[Session], Session],
    mutation: str,
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, is_active=True)

    # Mutate the user row in a separate DB session during verify_password() to
    # simulate a concurrent CLI reset or deactivation before FOR UPDATE lock.
    def _verify_with_concurrent_mutation(password: str, encoded_hash: str) -> bool:
        ok = _TEST_HASHER.verify_password(password, encoded_hash)
        concurrent_db = factory()
        try:
            row = concurrent_db.get(User, admin.id)
            assert row is not None
            if mutation == "deactivate":
                row.is_active = False
            else:
                row.password_hash = _TEST_HASHER.hash_password(_SYNTHETIC_NEW_PASSWORD)
            concurrent_db.commit()
        finally:
            concurrent_db.close()
        return ok

    racing_hasher = MagicMock(spec=PasswordHashingService)
    racing_hasher.verify_password.side_effect = _verify_with_concurrent_mutation
    racing_hasher.needs_rehash.return_value = False

    client, _ = _build_test_client(factory, password_hasher=racing_hasher)
    resp = client.post(
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    assert resp.status_code == 401
    assert resp.json()["detail"]["code"] == "invalid_credentials"
    assert "set-cookie" not in resp.headers

    db.expire_all()
    assert db.execute(select(AuthChallenge)).scalars().all() == []


def test_login_commit_failure_rolls_back_and_sets_no_cookie(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    _seed_admin(db, with_active_totp=True)
    client, app = _build_test_client(factory)

    def _failing_commit_db() -> Iterator[Session]:
        session = factory()
        session.commit = MagicMock(  # type: ignore[method-assign]
            side_effect=OperationalError("COMMIT", {}, Exception("db down"))
        )
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_auth_db] = _failing_commit_db

    resp = client.post(
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    assert resp.status_code == 503
    assert resp.json()["detail"]["code"] == "auth_unavailable"
    assert "set-cookie" not in resp.headers
    _assert_no_store_headers(resp)

    db.expire_all()
    assert db.execute(select(AuthChallenge)).scalars().all() == []


def test_login_argon2_concurrency_exhaustion_returns_429_with_retry_after(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    _seed_admin(db)
    busy_hasher = MagicMock(spec=PasswordHashingService)
    busy_hasher.verify_password.side_effect = PasswordHashingConcurrencyError("busy")

    client, _ = _build_test_client(factory, password_hasher=busy_hasher)
    resp = client.post(
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    assert resp.status_code == 429
    assert resp.json()["detail"]["code"] == "rate_limited"
    assert int(resp.headers["retry-after"]) >= 1
    _assert_no_store_headers(resp)


# ---------------------------------------------------------------------------
# 3. GET /me, GET /session (non-extending), GET /sessions, DELETE, logout
# ---------------------------------------------------------------------------


def test_get_me_returns_profile_and_rejects_missing_active_totp(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, with_active_totp=True, recovery_code_count=4)
    # Mark one recovery code used and one revoked so remaining should be 2.
    codes = db.execute(select(AuthRecoveryCode)).scalars().all()
    codes[0].used_at = _BASE_NOW - timedelta(hours=1)
    codes[1].revoked_at = _BASE_NOW - timedelta(hours=1)
    db.commit()

    client, app = _build_test_client(factory)
    _, raw_token = _create_device_session(
        db,
        app.state.session_service,
        admin.id,
        device_label="Chrome on Windows",
        now=_BASE_NOW,
    )

    resp = _send(client, "GET", "/api/v1/auth/me", session_token=raw_token)
    assert resp.status_code == 200
    _assert_no_store_headers(resp)
    data = resp.json()
    assert data == {
        "id": str(admin.id),
        "email": _SYNTHETIC_EMAIL,
        "is_active": True,
        "mfa_enabled": True,
        "remaining_recovery_codes": 2,
        "last_login_at": _BASE_NOW.isoformat().replace("+00:00", "Z"),
    }
    assert "password_hash" not in data

    # Disable active TOTP -> check_active_totp_enrolled must reject with 401.
    totp = db.execute(select(AuthTotpCredential)).scalar_one()
    totp.status = TotpCredentialStatus.DISABLED.value
    totp.disabled_at = _BASE_NOW
    db.commit()

    denied = _send(client, "GET", "/api/v1/auth/me", session_token=raw_token)
    assert denied.status_code == 401
    assert denied.json()["detail"]["code"] == "unauthenticated"


def test_get_session_never_extends_idle_expiry_and_enforces_expiry(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, with_active_totp=True)
    clock = _MutableClock(_BASE_NOW)
    client, app = _build_test_client(factory, clock=clock)

    sid, raw_token = _create_device_session(
        db,
        app.state.session_service,
        admin.id,
        device_label="Safari on iOS",
        now=_BASE_NOW,
    )

    # Advance 10 minutes (well past 60s throttle); polling GET /session MUST NOT extend idle expiry.
    clock.advance(minutes=10)
    resp = _send(client, "GET", "/api/v1/auth/session", session_token=raw_token)
    assert resp.status_code == 200
    _assert_no_store_headers(resp)
    payload = resp.json()
    assert payload["id"] == str(sid)
    assert payload["device_label"] == "Safari on iOS"
    assert datetime.fromisoformat(payload["last_activity_at"]) == _BASE_NOW
    assert datetime.fromisoformat(payload["idle_expires_at"]) == _BASE_NOW + timedelta(
        seconds=1800
    )

    db.expire_all()
    row = db.get(AuthSession, sid)
    assert row is not None
    assert row.last_activity_at.replace(tzinfo=UTC) == _BASE_NOW

    # Advance to exact 30-minute idle expiry boundary -> 401 session_expired.
    clock.advance(minutes=20)
    expired = _send(client, "GET", "/api/v1/auth/session", session_token=raw_token)
    assert expired.status_code == 401
    assert expired.json()["detail"]["code"] == "session_expired"
    _assert_no_store_headers(expired)


def test_session_absolute_expiry_enforced_even_with_recent_activity(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, with_active_totp=True)
    clock = _MutableClock(_BASE_NOW)
    client, app = _build_test_client(factory, clock=clock)

    sid, raw_token = _create_device_session(
        db,
        app.state.session_service,
        admin.id,
        device_label="Desktop",
        now=_BASE_NOW,
    )

    # Simulate an active session kept alive near the 24h absolute ceiling.
    row = db.get(AuthSession, sid)
    assert row is not None
    row.last_activity_at = _BASE_NOW + timedelta(hours=23, minutes=40)
    row.idle_expires_at = _BASE_NOW + timedelta(hours=24)
    db.commit()

    # Touch interactively at 23h50m: succeeds, idle_expires_at stays clamped to 24h absolute cap.
    clock.advance(hours=23, minutes=50)
    assert _send(client, "GET", "/api/v1/auth/me", session_token=raw_token).status_code == 200
    info = _send(client, "GET", "/api/v1/auth/session", session_token=raw_token)
    assert info.status_code == 200
    assert datetime.fromisoformat(info.json()["idle_expires_at"]) == _BASE_NOW + timedelta(
        hours=24
    )

    # At exact 24h absolute expiry boundary -> 401 session_expired.
    clock.advance(minutes=10)
    expired = _send(client, "GET", "/api/v1/auth/session", session_token=raw_token)
    assert expired.status_code == 401
    assert expired.json()["detail"]["code"] == "session_expired"
    _assert_no_store_headers(expired)


def test_logout_commit_failure_rolls_back_and_sets_no_cookie(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, with_active_totp=True)
    client, app = _build_test_client(factory)
    _, raw_token = _create_device_session(
        db, app.state.session_service, admin.id, device_label="Desktop"
    )

    def _failing_commit_db() -> Iterator[Session]:
        session = factory()
        session.commit = MagicMock(  # type: ignore[method-assign]
            side_effect=OperationalError("COMMIT", {}, Exception("commit fail"))
        )
        try:
            yield session
        finally:
            session.close()

    original_db = app.dependency_overrides[get_auth_db]
    app.dependency_overrides[get_auth_db] = _failing_commit_db
    resp = _send(client, "POST", "/api/v1/auth/logout", session_token=raw_token)
    app.dependency_overrides[get_auth_db] = original_db

    assert resp.status_code == 503
    assert resp.json()["detail"]["code"] == "auth_unavailable"
    assert "set-cookie" not in resp.headers
    _assert_no_store_headers(resp)
    assert _send(client, "GET", "/api/v1/auth/me", session_token=raw_token).status_code == 200


def test_multi_device_sessions_list_background_poll_and_isolated_revocation(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, with_active_totp=True)
    clock = _MutableClock(_BASE_NOW)
    client, app = _build_test_client(factory, clock=clock)

    desktop_id, desktop_token = _create_device_session(
        db,
        app.state.session_service,
        admin.id,
        device_label="Chrome on Windows",
        now=_BASE_NOW,
    )
    mobile_id, mobile_token = _create_device_session(
        db,
        app.state.session_service,
        admin.id,
        device_label="Safari on iOS",
        now=_BASE_NOW,
    )

    # Advance 2 minutes; background poll header suppresses idle extension on GET /sessions.
    clock.advance(minutes=2)
    resp_bg = _send(
        client,
        "GET",
        "/api/v1/auth/sessions",
        session_token=desktop_token,
        headers={BACKGROUND_POLL_HEADER: "1"},
    )
    assert resp_bg.status_code == 200
    _assert_no_store_headers(resp_bg)
    items = resp_bg.json()["sessions"]
    assert len(items) == 2
    by_id = {item["id"]: item for item in items}
    assert by_id[str(desktop_id)]["is_current"] is True
    assert by_id[str(mobile_id)]["is_current"] is False
    assert datetime.fromisoformat(by_id[str(desktop_id)]["last_activity_at"]) == _BASE_NOW
    for item in items:
        assert "token_digest" not in item
        assert "csrf_token" not in item

    # Interactive GET /sessions (no poll opt-out) extends desktop activity.
    resp_interactive = _send(
        client,
        "GET",
        "/api/v1/auth/sessions",
        session_token=desktop_token,
    )
    assert resp_interactive.status_code == 200
    by_id_after = {item["id"]: item for item in resp_interactive.json()["sessions"]}
    assert datetime.fromisoformat(
        by_id_after[str(desktop_id)]["last_activity_at"]
    ) == _BASE_NOW + timedelta(minutes=2)

    # Desktop remotely revokes mobile: 204, desktop cookie NOT cleared, mobile becomes 401.
    resp_del = _send(
        client,
        "DELETE",
        f"/api/v1/auth/sessions/{mobile_id}",
        session_token=desktop_token,
    )
    assert resp_del.status_code == 204
    assert "set-cookie" not in resp_del.headers
    _assert_no_store_headers(resp_del)

    assert _send(client, "GET", "/api/v1/auth/me", session_token=desktop_token).status_code == 200
    assert _send(client, "GET", "/api/v1/auth/me", session_token=mobile_token).status_code == 401

    # Unknown session UUID returns 404 session_not_found.
    resp_404 = _send(
        client,
        "DELETE",
        f"/api/v1/auth/sessions/{uuid.uuid4()}",
        session_token=desktop_token,
    )
    assert resp_404.status_code == 404
    assert resp_404.json()["detail"]["code"] == "session_not_found"

    # Revoking own session via DELETE clears cookie.
    resp_self = _send(
        client,
        "DELETE",
        f"/api/v1/auth/sessions/{desktop_id}",
        session_token=desktop_token,
    )
    assert resp_self.status_code == 204
    assert "__Host-vf_session=" in resp_self.headers["set-cookie"]
    assert "Max-Age=0" in resp_self.headers["set-cookie"]


def test_delete_session_enforces_user_ownership(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, email="admin@example.invalid", with_active_totp=True)
    other = _seed_admin(db, email="other@example.invalid", with_active_totp=True)
    client, app = _build_test_client(factory)

    _, admin_token = _create_device_session(
        db, app.state.session_service, admin.id, device_label="Admin Laptop"
    )
    other_sid, other_token = _create_device_session(
        db, app.state.session_service, other.id, device_label="Other Device"
    )

    resp = _send(
        client,
        "DELETE",
        f"/api/v1/auth/sessions/{other_sid}",
        session_token=admin_token,
    )
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "session_not_found"

    # Other user's session remains active.
    assert _send(client, "GET", "/api/v1/auth/me", session_token=other_token).status_code == 200


def test_logout_revokes_only_current_device_and_logout_all_revokes_all_and_challenges(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, with_active_totp=True)
    client, app = _build_test_client(factory)

    desktop_id, desktop_token = _create_device_session(
        db, app.state.session_service, admin.id, device_label="Desktop"
    )
    mobile_id, mobile_token = _create_device_session(
        db, app.state.session_service, admin.id, device_label="Mobile"
    )
    tablet_id, tablet_token = _create_device_session(
        db, app.state.session_service, admin.id, device_label="Tablet"
    )

    # Open MFA challenge + pending TOTP should be revoked on logout-all (active TOTP preserved).
    open_challenge = AuthChallenge(
        id=uuid.uuid4(),
        user_id=admin.id,
        token_digest=generate_challenge_token().digest,
        purpose=AuthChallengePurpose.MFA_VERIFY.value,
        device_label="New Phone",
        expires_at=_BASE_NOW + timedelta(minutes=5),
        created_at=_BASE_NOW,
    )
    db.add(open_challenge)
    db.commit()

    # Single-device logout revokes desktop only.
    resp_out = _send(client, "POST", "/api/v1/auth/logout", session_token=desktop_token)
    assert resp_out.status_code == 204
    assert "__Host-vf_session=" in resp_out.headers["set-cookie"]
    assert "Max-Age=0" in resp_out.headers["set-cookie"]
    _assert_no_store_headers(resp_out)

    assert _send(client, "GET", "/api/v1/auth/me", session_token=desktop_token).status_code == 401
    assert _send(client, "GET", "/api/v1/auth/me", session_token=mobile_token).status_code == 200

    # Logout-all from mobile revokes mobile, tablet, AND open challenge.
    resp_all = _send(
        client, "POST", "/api/v1/auth/logout-all", session_token=mobile_token
    )
    assert resp_all.status_code == 204
    assert "Max-Age=0" in resp_all.headers["set-cookie"]
    _assert_no_store_headers(resp_all)

    for tok in (mobile_token, tablet_token):
        assert _send(client, "GET", "/api/v1/auth/me", session_token=tok).status_code == 401

    db.expire_all()
    assert db.get(AuthSession, desktop_id).revoke_reason == AuthSessionRevokeReason.LOGOUT.value  # type: ignore[union-attr]
    assert db.get(AuthSession, mobile_id).revoke_reason == AuthSessionRevokeReason.LOGOUT_ALL.value  # type: ignore[union-attr]
    assert db.get(AuthSession, tablet_id).revoke_reason == AuthSessionRevokeReason.LOGOUT_ALL.value  # type: ignore[union-attr]
    assert db.get(AuthChallenge, open_challenge.id).revoked_at is not None  # type: ignore[union-attr]

    # Active TOTP must remain untouched.
    active_totps = (
        db.execute(
            select(AuthTotpCredential).where(
                AuthTotpCredential.user_id == admin.id,
                AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
            )
        )
        .scalars()
        .all()
    )
    assert len(active_totps) == 1


def test_local_http_development_cookie_names_work_without_secure_flag(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    _seed_admin(db, with_active_totp=True)
    client, _ = _build_test_client(
        factory,
        settings=_make_dev_http_settings(),
        base_url="http://127.0.0.1:8000",
    )
    resp = client.post(
        "/api/v1/auth/login",
        json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    assert resp.status_code == 200
    cookie_header = resp.headers["set-cookie"]
    assert "vf_challenge=" in cookie_header
    assert "__Host-vf_challenge" not in cookie_header
    assert "Secure" not in cookie_header


# ---------------------------------------------------------------------------
# 4. POST /api/v1/auth/password/change — atomic rotation & rollback
# ---------------------------------------------------------------------------


def test_password_change_atomically_updates_password_rotates_session_revokes_peers_and_preserves_mfa(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, with_active_totp=True, recovery_code_count=3)
    clock = _MutableClock(_BASE_NOW)
    client, app = _build_test_client(factory, clock=clock)

    desktop_id, desktop_token = _create_device_session(
        db, app.state.session_service, admin.id, device_label="Desktop"
    )
    mobile_id, mobile_token = _create_device_session(
        db, app.state.session_service, admin.id, device_label="Mobile"
    )
    open_challenge = AuthChallenge(
        id=uuid.uuid4(),
        user_id=admin.id,
        token_digest=generate_challenge_token().digest,
        purpose=AuthChallengePurpose.MFA_VERIFY.value,
        device_label="Pending Login",
        expires_at=_BASE_NOW + timedelta(minutes=5),
        created_at=_BASE_NOW,
    )
    db.add(open_challenge)
    db.commit()

    clock.advance(minutes=1)
    resp = _send(
        client,
        "POST",
        "/api/v1/auth/password/change",
        json={
            "current_password": _SYNTHETIC_PASSWORD,
            "new_password": _SYNTHETIC_NEW_PASSWORD,
            "totp_code": _SYNTHETIC_TOTP_CODE,
        },
        session_token=desktop_token,
    )
    assert resp.status_code == 200
    _assert_no_store_headers(resp)
    assert resp.json() == {
        "status": "password_changed",
        "other_sessions_revoked": True,
    }

    rotated_token = resp.cookies.get("__Host-vf_session")
    assert rotated_token is not None
    assert rotated_token != desktop_token

    # Old desktop token and peer mobile token are rejected; rotated token works!
    assert _send(client, "GET", "/api/v1/auth/me", session_token=desktop_token).status_code == 401
    assert _send(client, "GET", "/api/v1/auth/me", session_token=mobile_token).status_code == 401
    assert _send(client, "GET", "/api/v1/auth/me", session_token=rotated_token).status_code == 200

    # DB state verification: new Argon2id hash, revocations, preserved MFA & recovery codes, audit.
    db.expire_all()
    refreshed_admin = db.get(User, admin.id)
    assert refreshed_admin is not None
    assert _TEST_HASHER.verify_password(
        _SYNTHETIC_NEW_PASSWORD, refreshed_admin.password_hash
    )
    assert not _TEST_HASHER.verify_password(
        _SYNTHETIC_PASSWORD, refreshed_admin.password_hash
    )
    assert db.get(AuthSession, desktop_id).revoke_reason == AuthSessionRevokeReason.SESSION_ROTATED.value  # type: ignore[union-attr]
    assert db.get(AuthSession, mobile_id).revoke_reason == AuthSessionRevokeReason.PASSWORD_CHANGE.value  # type: ignore[union-attr]
    assert db.get(AuthChallenge, open_challenge.id).revoked_at is not None  # type: ignore[union-attr]

    # Active TOTP and unused recovery codes preserved.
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
        == 3
    )

    audits = (
        db.execute(
            select(AuditLog).where(AuditLog.action == AUDIT_ACTION_PASSWORD_CHANGED)
        )
        .scalars()
        .all()
    )
    assert len(audits) == 1
    assert audits[0].details["mfa_preserved"] is True
    assert audits[0].details["revoked_other_sessions_count"] == 1
    assert audits[0].details["revoked_challenges_count"] == 1


def test_password_change_failure_paths_roll_back_completely(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, with_active_totp=True)
    client, app = _build_test_client(factory)

    _, desktop_token = _create_device_session(
        db, app.state.session_service, admin.id, device_label="Desktop"
    )
    _, mobile_token = _create_device_session(
        db, app.state.session_service, admin.id, device_label="Mobile"
    )

    # 1) Wrong current password -> 401 invalid_credentials.
    resp_bad_pw = _send(
        client,
        "POST",
        "/api/v1/auth/password/change",
        json={
            "current_password": "Wrong-Current-Passphrase-999!",
            "new_password": _SYNTHETIC_NEW_PASSWORD,
            "totp_code": _SYNTHETIC_TOTP_CODE,
        },
        session_token=desktop_token,
    )
    assert resp_bad_pw.status_code == 401
    assert resp_bad_pw.json()["detail"]["code"] == "invalid_credentials"
    assert "set-cookie" not in resp_bad_pw.headers

    # 2) Invalid TOTP -> 401 invalid_mfa_code, password & sessions completely unchanged.
    resp_bad_totp = _send(
        client,
        "POST",
        "/api/v1/auth/password/change",
        json={
            "current_password": _SYNTHETIC_PASSWORD,
            "new_password": _SYNTHETIC_NEW_PASSWORD,
            "totp_code": "000000",
        },
        session_token=desktop_token,
    )
    assert resp_bad_totp.status_code == 401
    assert resp_bad_totp.json()["detail"]["code"] == "invalid_mfa_code"
    assert "set-cookie" not in resp_bad_totp.headers

    # 3) Weak new password -> 422 weak_password, password never echoed in body.
    weak_secret = "shortweak123"
    resp_weak = _send(
        client,
        "POST",
        "/api/v1/auth/password/change",
        json={
            "current_password": _SYNTHETIC_PASSWORD,
            "new_password": weak_secret,
            "totp_code": _SYNTHETIC_TOTP_CODE,
        },
        session_token=desktop_token,
    )
    assert resp_weak.status_code == 422
    assert resp_weak.json()["detail"]["code"] == "weak_password"
    assert weak_secret not in resp_weak.text
    assert _SYNTHETIC_PASSWORD not in resp_weak.text

    # 4) Commit failure -> 503 auth_unavailable, zero Set-Cookie, full rollback.
    def _failing_commit_db() -> Iterator[Session]:
        session = factory()
        session.commit = MagicMock(  # type: ignore[method-assign]
            side_effect=OperationalError("COMMIT", {}, Exception("commit fail"))
        )
        try:
            yield session
        finally:
            session.close()

    original_db_override = app.dependency_overrides[get_auth_db]
    app.dependency_overrides[get_auth_db] = _failing_commit_db
    resp_commit_fail = _send(
        client,
        "POST",
        "/api/v1/auth/password/change",
        json={
            "current_password": _SYNTHETIC_PASSWORD,
            "new_password": _SYNTHETIC_NEW_PASSWORD,
            "totp_code": _SYNTHETIC_TOTP_CODE,
        },
        session_token=desktop_token,
    )
    app.dependency_overrides[get_auth_db] = original_db_override

    assert resp_commit_fail.status_code == 503
    assert resp_commit_fail.json()["detail"]["code"] == "auth_unavailable"
    assert "set-cookie" not in resp_commit_fail.headers

    # Confirm original password hash and both device sessions remain intact.
    db.expire_all()
    refreshed_admin = db.get(User, admin.id)
    assert refreshed_admin is not None
    assert refreshed_admin.password_hash == _ADMIN_PASSWORD_HASH
    assert _send(client, "GET", "/api/v1/auth/me", session_token=desktop_token).status_code == 200
    assert _send(client, "GET", "/api/v1/auth/me", session_token=mobile_token).status_code == 200


def test_csrf_rejection_returns_403_csrf_failed(
    sqlite_env: tuple[sessionmaker[Session], Session],
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, with_active_totp=True)

    def _reject_csrf() -> None:
        from app.api.routes.auth import _raise_for_auth_exception

        _raise_for_auth_exception(CsrfFailedError())

    client, app = _build_test_client(factory, session_csrf_override=_reject_csrf)
    _, raw_token = _create_device_session(
        db, app.state.session_service, admin.id, device_label="Desktop"
    )
    resp = _send(client, "POST", "/api/v1/auth/logout", session_token=raw_token)
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "csrf_failed"
    _assert_no_store_headers(resp)


# ---------------------------------------------------------------------------
# 5. Secret redaction in 422 validation errors and application logs
# ---------------------------------------------------------------------------


def test_validation_errors_and_logs_never_leak_passwords_totp_or_tokens(
    sqlite_env: tuple[sessionmaker[Session], Session],
    caplog: pytest.LogCaptureFixture,
) -> None:
    factory, db = sqlite_env
    admin = _seed_admin(db, with_active_totp=True)
    client, app = _build_test_client(factory)
    _, raw_token = _create_device_session(
        db, app.state.session_service, admin.id, device_label="Desktop"
    )

    secret_pw_marker = "SECRET-PW-MARKER-NEVER-ECHO-9999!"
    secret_totp_marker = "887766"

    with caplog.at_level(logging.DEBUG):
        # 422 on /login via forbidden extra field MUST NOT echo submitted password.
        resp_422_login = _send(
            client,
            "POST",
            "/api/v1/auth/login",
            json={
                "email": _SYNTHETIC_EMAIL,
                "password": secret_pw_marker,
                "unexpected": "extra-value",
            },
        )
        assert resp_422_login.status_code == 422
        _assert_no_store_headers(resp_422_login)
        assert secret_pw_marker not in resp_422_login.text
        for err in resp_422_login.json()["detail"]:
            assert "input" not in err

        # 422 on /password/change (missing new_password) MUST NOT echo current_password or totp_code.
        resp_422_pw = _send(
            client,
            "POST",
            "/api/v1/auth/password/change",
            json={
                "current_password": secret_pw_marker,
                "totp_code": secret_totp_marker,
            },
            session_token=raw_token,
        )
        assert resp_422_pw.status_code == 422
        _assert_no_store_headers(resp_422_pw)
        assert secret_pw_marker not in resp_422_pw.text
        assert secret_totp_marker not in resp_422_pw.text

        # Execute valid login & failed login and inspect captured logs.
        resp_ok = client.post(
            "/api/v1/auth/login",
            json={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
        )
        assert resp_ok.status_code == 200
        raw_challenge = resp_ok.cookies.get("__Host-vf_challenge")
        assert raw_challenge is not None

        resp_fail = client.post(
            "/api/v1/auth/login",
            json={"email": _SYNTHETIC_EMAIL, "password": secret_pw_marker},
        )
        assert resp_fail.status_code == 401

    combined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    for sensitive in (
        _SYNTHETIC_PASSWORD,
        secret_pw_marker,
        secret_totp_marker,
        _ADMIN_PASSWORD_HASH,
        raw_token,
        digest_session_token(raw_token),
        raw_challenge,
        digest_challenge_token(raw_challenge),
    ):
        assert sensitive not in combined_logs
