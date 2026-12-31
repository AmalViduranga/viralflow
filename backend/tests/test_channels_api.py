"""Offline end-to-end API, service, concurrency, and security tests for VF-029 (/api/v1/channels)."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
import json
import sqlite3
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.routes.auth import (
    BACKGROUND_POLL_HEADER,
    get_auth_clock,
    get_auth_db,
    get_password_hashing_service,
)
from app.auth.passwords import (
    Argon2ResourceGuard,
    PasswordHasherConfig,
    PasswordHashingService,
)
from app.auth.security import CSRF_HEADER_NAME
from app.auth.totp import generate_totp_code, totp_time_step
from app.channels.exceptions import ChannelSlugConflictError
from app.channels.schemas import CreateChannelRequest
from app.channels.service import create_channel
from app.core.config import Settings
from app.main import create_app
from app.models.audit_log import AuditLog
from app.models.auth_session import AuthSession
from app.models.channel import Channel, ChannelStatus
from app.models.channel_settings import AutomationMode, ChannelSettings
from app.models.job import Job, JobStatus
from app.models.social_account import SocialAccount, SocialAccountStatus
from app.models.user import User

_BASE_NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
_TRUSTED_ORIGIN = "https://studio.viralflow.invalid"
_SYNTHETIC_EMAIL = "channels-admin@example.invalid"
_SYNTHETIC_PASSWORD = "Synthetic-VF029-Admin-Passphrase-1!"
_SYNTHETIC_CSRF_SECRET = "vf029-synthetic-csrf-secret-key-with-plenty-of-entropy-bytes"
_SYNTHETIC_PEPPER = "vf029-synthetic-hash-pepper-key-with-plenty-of-entropy-bytes"
_SYNTHETIC_TOTP_KEY_B64 = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="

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


@pytest.fixture(autouse=True)
def _sqlite_pg_array_shim() -> Generator[None, None, None]:
    """Allow PostgreSQL ARRAY(Text) columns to serialize as JSON on SQLite test engines."""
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

    with (
        patch.object(postgresql.ARRAY, "bind_processor", _patched_bind),
        patch.object(postgresql.ARRAY, "result_processor", _patched_result),
    ):
        yield


def _create_sqlite_factory() -> tuple[sessionmaker[Session], object]:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_conn: sqlite3.Connection, _record: object) -> None:
        dbapi_conn.isolation_level = None
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: str(uuid.uuid4()))
        dbapi_conn.create_function(
            "now", 0, lambda: datetime.now(UTC).isoformat(sep=" ")
        )
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    @event.listens_for(engine, "begin")
    def _do_begin(conn: object) -> None:
        conn.exec_driver_sql("BEGIN")  # type: ignore[attr-defined]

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
                owner_id CHAR(36) NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                slug TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'draft',
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                description TEXT,
                branding_config JSON NOT NULL DEFAULT '{}',
                activated_at TIMESTAMP,
                paused_at TIMESTAMP,
                archived_at TIMESTAMP,
                version INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE channel_settings (
                channel_id CHAR(36) PRIMARY KEY REFERENCES channels(id) ON DELETE RESTRICT,
                language TEXT NOT NULL DEFAULT 'en',
                timezone TEXT NOT NULL DEFAULT 'Asia/Colombo',
                categories TEXT NOT NULL,
                daily_target INTEGER NOT NULL DEFAULT 2,
                time_windows JSON NOT NULL DEFAULT '[]',
                retention_hours INTEGER NOT NULL DEFAULT 24,
                auto_publish BOOLEAN NOT NULL DEFAULT 0,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                target_regions TEXT NOT NULL DEFAULT '["US"]',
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
        conn.exec_driver_sql(
            """
            CREATE TABLE channel_schedule_slots (
                id CHAR(36) PRIMARY KEY,
                channel_id CHAR(36) NOT NULL REFERENCES channels(id) ON DELETE RESTRICT,
                day_of_week SMALLINT NOT NULL,
                slot_time_local TIME NOT NULL,
                enabled BOOLEAN NOT NULL DEFAULT 1,
                source TEXT NOT NULL DEFAULT 'manual',
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                UNIQUE (channel_id, day_of_week, slot_time_local)
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE social_accounts (
                id CHAR(36) PRIMARY KEY,
                channel_id CHAR(36) NOT NULL REFERENCES channels(id) ON DELETE RESTRICT,
                platform TEXT NOT NULL,
                external_account_id TEXT,
                display_name TEXT NOT NULL,
                credential_ref TEXT,
                token_expires_at TIMESTAMP,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                external_handle TEXT,
                platform_config JSON NOT NULL DEFAULT '{}',
                daily_publish_limit INTEGER NOT NULL DEFAULT 2,
                last_verified_at TIMESTAMP,
                last_error_code TEXT,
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
            CREATE TABLE auth_rate_limits (
                id CHAR(36) PRIMARY KEY,
                scope TEXT NOT NULL,
                bucket_key TEXT NOT NULL,
                failure_count INTEGER NOT NULL DEFAULT 0,
                window_started_at TIMESTAMP NOT NULL,
                blocked_until TIMESTAMP,
                last_attempt_at TIMESTAMP NOT NULL,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                UNIQUE (scope, bucket_key)
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE audit_logs (
                id CHAR(36) PRIMARY KEY,
                actor_id CHAR(36),
                channel_id CHAR(36),
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id CHAR(36),
                details JSON NOT NULL DEFAULT '{}',
                created_at TIMESTAMP NOT NULL
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE jobs (
                id CHAR(36) PRIMARY KEY,
                channel_id CHAR(36) NOT NULL REFERENCES channels(id) ON DELETE RESTRICT,
                created_by_user_id CHAR(36) REFERENCES users(id) ON DELETE RESTRICT,
                retried_from_job_id CHAR(36),
                job_type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                priority INTEGER NOT NULL DEFAULT 50,
                idempotency_key TEXT NOT NULL,
                request_fingerprint TEXT NOT NULL,
                input_payload JSON NOT NULL DEFAULT '{}',
                result_payload JSON,
                progress_percent INTEGER NOT NULL DEFAULT 0,
                progress_message TEXT,
                scheduled_for TIMESTAMP NOT NULL,
                expires_at TIMESTAMP,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                timeout_seconds INTEGER NOT NULL DEFAULT 300,
                locked_by TEXT,
                lease_token CHAR(36),
                lease_expires_at TIMESTAMP,
                execution_deadline_at TIMESTAMP,
                last_heartbeat_at TIMESTAMP,
                last_error_code TEXT,
                last_error_message TEXT,
                cancel_requested_at TIMESTAMP,
                cancel_requested_by CHAR(36),
                cancel_reason TEXT,
                started_at TIMESTAMP,
                completed_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                UNIQUE (channel_id, id),
                UNIQUE (channel_id, idempotency_key)
            )
            """
        )

    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    return factory, engine


@pytest.fixture
def env() -> Generator[tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User], None, None]:
    factory, engine = _create_sqlite_factory()
    db = factory()
    admin = User(
        id=uuid.uuid4(),
        email=_SYNTHETIC_EMAIL,
        password_hash=_ADMIN_HASH,
        is_active=True,
        created_at=_BASE_NOW,
        updated_at=_BASE_NOW,
    )
    db.add(admin)
    db.commit()

    clock = _MutableClock(_BASE_NOW)
    settings = Settings(
        app_env="testing",
        auth_csrf_secret=_SYNTHETIC_CSRF_SECRET,
        auth_hash_pepper=_SYNTHETIC_PEPPER,
        totp_encryption_keys=json.dumps({"v1": _SYNTHETIC_TOTP_KEY_B64}),
        totp_active_key_version="v1",
        trusted_origins=_TRUSTED_ORIGIN,
        trusted_proxies="127.0.0.1/32",
        _env_file=None,
    )
    app = create_app(settings=settings)

    def _override_db() -> Generator[Session, None, None]:
        sess = factory()
        try:
            yield sess
        finally:
            sess.close()

    app.dependency_overrides[get_auth_db] = _override_db
    app.dependency_overrides[get_auth_clock] = lambda: clock
    app.dependency_overrides[get_password_hashing_service] = lambda: _TEST_HASHER

    client = TestClient(app, base_url=_TRUSTED_ORIGIN)
    try:
        yield factory, db, client, clock, admin
    finally:
        client.close()
        db.close()
        engine.dispose()


def _send(
    client: TestClient,
    method: str,
    url: str,
    *,
    cookies: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    json_body: dict[str, object] | None = None,
) -> object:
    merged_headers = dict(headers) if headers else {}
    if cookies:
        merged_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    client.cookies.clear()
    return client.request(method, url, headers=merged_headers, json=json_body)


def _sign_in_full_mfa(
    client: TestClient,
    clock: _MutableClock,
) -> tuple[str, str]:
    """Perform real CSRF + password + TOTP enrollment sign-in; return (session_cookie, csrf_token)."""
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
        json_body={"email": _SYNTHETIC_EMAIL, "password": _SYNTHETIC_PASSWORD},
    )
    assert r_login.status_code == 200
    challenge_cookie = r_login.cookies.get("__Host-vf_challenge")
    assert challenge_cookie is not None

    secret = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/enroll",
        cookies={"__Host-vf_csrf": pre_csrf, "__Host-vf_challenge": challenge_cookie},
        headers=pre_headers,
        json_body={},
    ).json()["manual_entry_key"]

    r_confirm = _send(
        client,
        "POST",
        "/api/v1/auth/mfa/enroll/confirm",
        cookies={"__Host-vf_csrf": pre_csrf, "__Host-vf_challenge": challenge_cookie},
        headers=pre_headers,
        json_body={"code": generate_totp_code(secret, step=totp_time_step(clock()))},
    )
    assert r_confirm.status_code == 200
    session_cookie = r_confirm.cookies.get("__Host-vf_session")
    assert session_cookie is not None

    session_csrf = _send(
        client,
        "GET",
        "/api/v1/auth/csrf",
        cookies={"__Host-vf_session": session_cookie},
    ).json()["csrf_token"]
    return session_cookie, session_csrf


def _auth_headers(csrf_token: str) -> dict[str, str]:
    return {
        "Origin": _TRUSTED_ORIGIN,
        "Sec-Fetch-Site": "same-origin",
        CSRF_HEADER_NAME: csrf_token,
    }


def test_channel_creation_safe_defaults_audit_and_auth_csrf_guards(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    factory, _, client, clock, admin = env

    # 1. Unauthenticated requests rejected with 401 + no-store.
    r_unauth = _send(client, "GET", "/api/v1/channels")
    assert r_unauth.status_code == 401
    assert r_unauth.headers.get("cache-control") == "no-store"

    session_cookie, csrf_token = _sign_in_full_mfa(client, clock)

    # 2. Missing CSRF token or untrusted Origin rejected with 403.
    r_no_csrf = _send(
        client,
        "POST",
        "/api/v1/channels",
        cookies={"__Host-vf_session": session_cookie},
        headers={"Origin": _TRUSTED_ORIGIN, "Sec-Fetch-Site": "same-origin"},
        json_body={"display_name": "TwistLoop", "slug": "twistloop"},
    )
    assert r_no_csrf.status_code == 403
    assert r_no_csrf.json()["detail"]["code"] == "csrf_failed"

    r_bad_origin = _send(
        client,
        "POST",
        "/api/v1/channels",
        cookies={"__Host-vf_session": session_cookie},
        headers={
            "Origin": "https://evil.invalid",
            "Sec-Fetch-Site": "cross-site",
            CSRF_HEADER_NAME: csrf_token,
        },
        json_body={"display_name": "TwistLoop", "slug": "twistloop"},
    )
    assert r_bad_origin.status_code == 403

    # 3. Protected fields / mass-assignment attempts rejected with 422 + no-store.
    r_mass = _send(
        client,
        "POST",
        "/api/v1/channels",
        cookies={"__Host-vf_session": session_cookie},
        headers=_auth_headers(csrf_token),
        json_body={
            "display_name": "TwistLoop",
            "slug": "twistloop",
            "owner_id": str(uuid.uuid4()),
            "status": "active",
            "auto_publish": True,
        },
    )
    assert r_mass.status_code == 422
    assert r_mass.headers.get("cache-control") == "no-store"
    assert all("input" not in err for err in r_mass.json()["detail"])

    # 4. Successful channel creation with normalized slug, custom niche, and safe defaults.
    r_create = _send(
        client,
        "POST",
        "/api/v1/channels",
        cookies={"__Host-vf_session": session_cookie},
        headers=_auth_headers(csrf_token),
        json_body={
            "display_name": "  TwistLoop  Studio ",
            "slug": "  TwistLoop-Main ",
            "description": "Original comedy and mystery vertical shorts.",
            "categories": ["comedy_memes", "Deep Sea Mysteries"],
            "custom_niches": [
                {
                    "slug": "Deep-Sea Mysteries",
                    "label": "Deep Sea Mysteries",
                    "description": "Verified marine science facts.",
                }
            ],
            "language": "en",
            "target_regions": ["us", "gb"],
            "timezone": "America/New_York",
            "branding_config": {
                "tagline": "Quick twists in under a minute.",
                "accent_color": "#7443ee",
            },
        },
    )
    assert r_create.status_code == 201
    assert r_create.headers.get("cache-control") == "no-store"
    body = r_create.json()
    assert body["slug"] == "twistloop-main"
    assert body["display_name"] == "TwistLoop Studio"
    assert body["status"] == "draft"
    assert body["version"] == 1
    assert body["activated_at"] is None
    assert body["branding_config"] == {
        "tagline": "Quick twists in under a minute.",
        "accent_color": "#7443EE",
    }
    assert body["destinations"] == []
    assert body["settings"]["automation_mode"] == "manual"
    assert body["settings"]["auto_generate"] is False
    assert body["settings"]["auto_publish"] is False
    assert body["settings"]["require_manual_review"] is True
    assert body["settings"]["schedule_optimization_enabled"] is False
    assert body["settings"]["daily_target"] == 2
    assert body["settings"]["daily_generation_limit"] == 3
    assert body["settings"]["categories"] == ["comedy_memes", "deep_sea_mysteries"]
    assert body["settings"]["target_regions"] == ["US", "GB"]

    # 5. Confirm DB ownership derived strictly from admin, zero social accounts, atomic audit log.
    with factory() as verify_db:
        ch = verify_db.get(Channel, uuid.UUID(body["id"]))
        assert ch is not None and ch.owner_id == admin.id
        accts = verify_db.execute(select(SocialAccount)).scalars().all()
        assert accts == []
        audits = (
            verify_db.execute(
                select(AuditLog).where(
                    AuditLog.channel_id == ch.id, AuditLog.action == "channel.created"
                )
            )
            .scalars()
            .all()
        )
        assert len(audits) == 1
        assert audits[0].actor_id == admin.id
        assert audits[0].details["slug"] == "twistloop-main"

    # 6. No permanent DELETE endpoint exists (405 Method Not Allowed).
    r_del = _send(
        client,
        "DELETE",
        f"/api/v1/channels/{body['id']}",
        cookies={"__Host-vf_session": session_cookie},
        headers=_auth_headers(csrf_token),
    )
    assert r_del.status_code == 405


def test_duplicate_slugs_slug_immutability_and_complete_lifecycle_matrix(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    factory, _, client, clock, _ = env
    session_cookie, csrf_token = _sign_in_full_mfa(client, clock)
    headers = _auth_headers(csrf_token)
    cookies = {"__Host-vf_session": session_cookie}

    # Create draft channel.
    r1 = _send(
        client,
        "POST",
        "/api/v1/channels",
        cookies=cookies,
        headers=headers,
        json_body={"display_name": "TwistLoop", "slug": "twistloop"},
    )
    assert r1.status_code == 201
    ch_id = r1.json()["id"]

    # Duplicate slug (different case) -> 409 slug_already_exists.
    r_dup = _send(
        client,
        "POST",
        "/api/v1/channels",
        cookies=cookies,
        headers=headers,
        json_body={"display_name": "TwistLoop Copy", "slug": "TWISTLOOP"},
    )
    assert r_dup.status_code == 409
    assert r_dup.json()["detail"]["code"] == "slug_already_exists"

    # Slug IS editable while in draft before first activation.
    r_rename = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}",
        cookies=cookies,
        headers=headers,
        json_body={"version": 1, "slug": "twistloop-v1", "display_name": "TwistLoop V1"},
    )
    assert r_rename.status_code == 200
    assert r_rename.json()["slug"] == "twistloop-v1"
    assert r_rename.json()["version"] == 2

    # Stale optimistic version -> 409 version_conflict.
    r_stale = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}",
        cookies=cookies,
        headers=headers,
        json_body={"version": 1, "display_name": "Stale Edit"},
    )
    assert r_stale.status_code == 409
    assert r_stale.json()["detail"]["code"] == "version_conflict"

    # Invalid transitions from draft: pause, resume, reactivate all rejected with 409.
    for invalid_action in ("pause", "resume", "reactivate"):
        r_bad = _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_id}/{invalid_action}",
            cookies=cookies,
            headers=headers,
            json_body={"version": 2},
        )
        assert r_bad.status_code == 409
        assert r_bad.json()["detail"]["code"] == "invalid_state_transition"

    # Activate: draft -> active (sets activated_at).
    clock.advance(minutes=2)
    r_act = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/activate",
        cookies=cookies,
        headers=headers,
        json_body={"version": 2, "reason": "Initial launch"},
    )
    assert r_act.status_code == 200
    assert r_act.json()["status"] == "active"
    assert r_act.json()["version"] == 3
    first_activated_at = r_act.json()["activated_at"]
    assert first_activated_at is not None

    # After activation, slug is IMMUTABLE (409), while display_name remains editable.
    r_slug_blocked = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}",
        cookies=cookies,
        headers=headers,
        json_body={"version": 3, "slug": "twistloop-v2"},
    )
    assert r_slug_blocked.status_code == 409
    assert r_slug_blocked.json()["detail"]["code"] == "slug_immutable_after_activation"

    r_name_ok = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}",
        cookies=cookies,
        headers=headers,
        json_body={"version": 3, "display_name": "TwistLoop Live"},
    )
    assert r_name_ok.status_code == 200
    assert r_name_ok.json()["display_name"] == "TwistLoop Live"
    assert r_name_ok.json()["version"] == 4

    # Invalid transitions from active: activate, resume, reactivate.
    for invalid_action in ("activate", "resume", "reactivate"):
        assert (
            _send(
                client,
                "POST",
                f"/api/v1/channels/{ch_id}/{invalid_action}",
                cookies=cookies,
                headers=headers,
                json_body={"version": 4},
            ).status_code
            == 409
        )

    # Pause: active -> paused (sets paused_at, preserves activated_at).
    clock.advance(minutes=2)
    r_pause = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/pause",
        cookies=cookies,
        headers=headers,
        json_body={"version": 4},
    )
    assert r_pause.status_code == 200
    assert r_pause.json()["status"] == "paused"
    assert r_pause.json()["paused_at"] is not None
    assert r_pause.json()["activated_at"] == first_activated_at
    assert r_pause.json()["version"] == 5

    # Slug remains immutable while paused.
    assert (
        _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_id}",
            cookies=cookies,
            headers=headers,
            json_body={"version": 5, "slug": "paused-rename"},
        ).json()["detail"]["code"]
        == "slug_immutable_after_activation"
    )

    # Resume: paused -> active (clears paused_at, preserves original activated_at).
    clock.advance(minutes=2)
    r_resume = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/resume",
        cookies=cookies,
        headers=headers,
        json_body={"version": 5},
    )
    assert r_resume.status_code == 200
    assert r_resume.json()["status"] == "active"
    assert r_resume.json()["paused_at"] is None
    assert r_resume.json()["activated_at"] == first_activated_at
    assert r_resume.json()["version"] == 6

    # Simulate enabled automation before archive to prove archive disables automation atomically.
    with factory() as setup_db:
        cs = setup_db.get(ChannelSettings, uuid.UUID(ch_id))
        assert cs is not None
        cs.automation_mode = AutomationMode.FULL_AUTO.value
        cs.auto_generate = True
        cs.auto_publish = True
        cs.require_manual_review = False
        setup_db.commit()

    # Archive: active -> archived (sets archived_at, disables automation atomically).
    clock.advance(minutes=2)
    r_arch = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/archive",
        cookies=cookies,
        headers=headers,
        json_body={"version": 6, "reason": "Seasonal hiatus"},
    )
    assert r_arch.status_code == 200
    arch_body = r_arch.json()
    assert arch_body["status"] == "archived"
    assert arch_body["archived_at"] is not None
    assert arch_body["activated_at"] == first_activated_at
    assert arch_body["version"] == 7
    assert arch_body["settings"]["automation_mode"] == "manual"
    assert arch_body["settings"]["auto_generate"] is False
    assert arch_body["settings"]["auto_publish"] is False
    assert arch_body["settings"]["require_manual_review"] is True
    assert arch_body["settings"]["version"] == 2

    # Editing an archived channel is rejected with 409 channel_archived.
    r_arch_edit = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}",
        cookies=cookies,
        headers=headers,
        json_body={"version": 7, "display_name": "Should Fail"},
    )
    assert r_arch_edit.status_code == 409
    assert r_arch_edit.json()["detail"]["code"] == "channel_archived"

    # Reactivate: archived -> paused (never directly active, publishing stays disabled, preserves activated_at).
    clock.advance(minutes=2)
    r_react = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/reactivate",
        cookies=cookies,
        headers=headers,
        json_body={"version": 7},
    )
    assert r_react.status_code == 200
    react_body = r_react.json()
    assert react_body["status"] == "paused"
    assert react_body["archived_at"] is None
    assert react_body["paused_at"] is not None
    assert react_body["activated_at"] == first_activated_at
    assert react_body["settings"]["auto_publish"] is False
    assert react_body["version"] == 8

    # Verify all lifecycle audit events were written atomically.
    with factory() as audit_db:
        actions = [
            row[0]
            for row in audit_db.execute(
                select(AuditLog.action)
                .where(AuditLog.channel_id == uuid.UUID(ch_id))
                .order_by(AuditLog.created_at.asc())
            ).all()
        ]
    assert actions == [
        "channel.created",
        "channel.updated",
        "channel.activated",
        "channel.updated",
        "channel.paused",
        "channel.resumed",
        "channel.archived",
        "channel.reactivated",
    ]


def test_ownership_isolation_pagination_filtering_and_destination_redaction(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    factory, _, client, clock, admin = env
    session_cookie, csrf_token = _sign_in_full_mfa(client, clock)
    cookies = {"__Host-vf_session": session_cookie}
    headers = _auth_headers(csrf_token)

    # Seed a foreign user's channel directly to prove strict owner_id scoping.
    with factory() as seed_db:
        other_user = User(
            id=uuid.uuid4(),
            email="foreign-owner@example.invalid",
            password_hash=_ADMIN_HASH,
            is_active=True,
            created_at=_BASE_NOW,
            updated_at=_BASE_NOW,
        )
        foreign_ch = Channel(
            id=uuid.uuid4(),
            owner_id=other_user.id,
            slug="foreign-brand",
            display_name="Foreign Brand",
            status=ChannelStatus.ACTIVE.value,
            activated_at=_BASE_NOW,
            version=1,
            created_at=_BASE_NOW,
            updated_at=_BASE_NOW,
        )
        foreign_settings = ChannelSettings(
            channel_id=foreign_ch.id,
            categories=["comedy_memes"],
            created_at=_BASE_NOW,
            updated_at=_BASE_NOW,
        )
        seed_db.add_all([other_user, foreign_ch, foreign_settings])
        seed_db.commit()
        foreign_id = str(foreign_ch.id)

    # Foreign channel returns 404 channel_not_found on read, update, and lifecycle routes.
    assert _send(client, "GET", f"/api/v1/channels/{foreign_id}", cookies=cookies).status_code == 404
    assert (
        _send(
            client,
            "PATCH",
            f"/api/v1/channels/{foreign_id}",
            cookies=cookies,
            headers=headers,
            json_body={"version": 1, "display_name": "Hijack"},
        ).status_code
        == 404
    )
    assert (
        _send(
            client,
            "POST",
            f"/api/v1/channels/{foreign_id}/pause",
            cookies=cookies,
            headers=headers,
            json_body={"version": 1},
        ).status_code
        == 404
    )

    # Create 3 owned channels across statuses and niches.
    clock.advance(seconds=10)
    c1 = _send(
        client,
        "POST",
        "/api/v1/channels",
        cookies=cookies,
        headers=headers,
        json_body={
            "display_name": "Alpha Comedy",
            "slug": "alpha-comedy",
            "categories": ["comedy_memes"],
        },
    ).json()
    clock.advance(seconds=10)
    c2 = _send(
        client,
        "POST",
        "/api/v1/channels",
        cookies=cookies,
        headers=headers,
        json_body={
            "display_name": "Beta Mystery",
            "slug": "beta-mystery",
            "categories": ["mystery_horror"],
        },
    ).json()
    clock.advance(seconds=10)
    c3 = _send(
        client,
        "POST",
        "/api/v1/channels",
        cookies=cookies,
        headers=headers,
        json_body={
            "display_name": "Gamma Archive",
            "slug": "gamma-archive",
            "categories": ["trending_topics"],
        },
    ).json()

    # Attach a social_account with credential_ref to c1 to verify credential_ref is NEVER exposed.
    with factory() as acct_db:
        acct_db.add(
            SocialAccount(
                id=uuid.uuid4(),
                channel_id=uuid.UUID(c1["id"]),
                platform="youtube",
                external_account_id="UC_SAFE_1",
                display_name="Alpha YT",
                credential_ref="secret-vault://NEVER-EXPOSE-ME",
                status=SocialAccountStatus.ACTIVE.value,
                created_at=_BASE_NOW,
                updated_at=_BASE_NOW,
            )
        )
        acct_db.commit()

    # Activate c2, archive c3.
    _send(
        client,
        "POST",
        f"/api/v1/channels/{c2['id']}/activate",
        cookies=cookies,
        headers=headers,
        json_body={"version": 1},
    )
    _send(
        client,
        "POST",
        f"/api/v1/channels/{c3['id']}/archive",
        cookies=cookies,
        headers=headers,
        json_body={"version": 1},
    )

    # Default listing excludes archived and omits foreign channel; deterministic newest-first order.
    r_list = _send(client, "GET", "/api/v1/channels", cookies=cookies)
    assert r_list.status_code == 200
    data = r_list.json()
    assert [item["slug"] for item in data["items"]] == ["beta-mystery", "alpha-comedy"]
    assert data["pagination"] == {"total": 2, "limit": 20, "offset": 0}
    assert data["counts_by_status"] == {"draft": 1, "active": 1, "paused": 0, "archived": 1}

    # include_archived=true + pagination limit/offset.
    r_page = _send(
        client,
        "GET",
        "/api/v1/channels?include_archived=true&limit=2&offset=1",
        cookies=cookies,
    )
    assert r_page.status_code == 200
    assert [item["slug"] for item in r_page.json()["items"]] == [
        "beta-mystery",
        "alpha-comedy",
    ]
    assert r_page.json()["pagination"] == {"total": 3, "limit": 2, "offset": 1}

    # Filter by status, niche, and search (including wildcard escaping).
    r_st = _send(client, "GET", "/api/v1/channels?status=active", cookies=cookies)
    assert [i["slug"] for i in r_st.json()["items"]] == ["beta-mystery"]

    r_niche = _send(client, "GET", "/api/v1/channels?niche=comedy_memes", cookies=cookies)
    assert [i["slug"] for i in r_niche.json()["items"]] == ["alpha-comedy"]

    r_search = _send(client, "GET", "/api/v1/channels?search=Alpha", cookies=cookies)
    assert [i["slug"] for i in r_search.json()["items"]] == ["alpha-comedy"]

    r_wildcard = _send(client, "GET", "/api/v1/channels?search=%25", cookies=cookies)
    assert r_wildcard.json()["items"] == []

    # Detail response never leaks credential_ref.
    r_detail = _send(client, "GET", f"/api/v1/channels/{c1['id']}", cookies=cookies)
    assert r_detail.status_code == 200
    assert "NEVER-EXPOSE-ME" not in r_detail.text
    assert "credential_ref" not in r_detail.text
    assert r_detail.json()["destinations"][0]["oauth_connected"] is True


def test_session_activity_extension_and_atomic_rollback(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    factory, _, client, clock, admin = env
    session_cookie, csrf_token = _sign_in_full_mfa(client, clock)
    cookies = {"__Host-vf_session": session_cookie}
    headers = _auth_headers(csrf_token)

    def _get_session_row() -> AuthSession:
        with factory() as sdb:
            row = sdb.execute(select(AuthSession)).scalar_one()
            return row

    initial = _get_session_row()

    # Advance 5 minutes (past 60s throttle): background poll MUST NOT extend idle activity.
    clock.advance(minutes=5)
    r_bg = _send(
        client,
        "GET",
        "/api/v1/channels",
        cookies=cookies,
        headers={BACKGROUND_POLL_HEADER: "1"},
    )
    assert r_bg.status_code == 200
    after_bg = _get_session_row()
    assert after_bg.last_activity_at == initial.last_activity_at
    assert after_bg.idle_expires_at == initial.idle_expires_at

    # Failed mutation (bad CSRF 403) MUST NOT extend idle activity.
    r_bad_csrf = _send(
        client,
        "POST",
        "/api/v1/channels",
        cookies=cookies,
        headers={"Origin": _TRUSTED_ORIGIN, "Sec-Fetch-Site": "same-origin"},
        json_body={"display_name": "No Extend", "slug": "no-extend"},
    )
    assert r_bad_csrf.status_code == 403
    after_fail = _get_session_row()
    assert after_fail.last_activity_at == initial.last_activity_at

    # Successful interactive mutation DOES extend idle activity while preserving 24h absolute expiry.
    r_ok = _send(
        client,
        "POST",
        "/api/v1/channels",
        cookies=cookies,
        headers=headers,
        json_body={"display_name": "Activity Channel", "slug": "activity-channel"},
    )
    assert r_ok.status_code == 201
    after_ok = _get_session_row()
    assert after_ok.last_activity_at > initial.last_activity_at
    assert after_ok.idle_expires_at > initial.idle_expires_at
    assert after_ok.absolute_expires_at == initial.absolute_expires_at

    # Simulated commit failure rolls back channel + audit atomically and returns 503.
    with patch.object(
        Session,
        "commit",
        side_effect=OperationalError("COMMIT", {}, Exception("simulated db drop")),
    ):
        r_fail_commit = _send(
            client,
            "POST",
            "/api/v1/channels",
            cookies=cookies,
            headers=headers,
            json_body={"display_name": "Rollback Test", "slug": "rollback-test"},
        )
    assert r_fail_commit.status_code == 503
    assert r_fail_commit.json()["detail"]["code"] == "service_unavailable"

    with factory() as check_db:
        assert (
            check_db.execute(
                select(Channel).where(Channel.slug == "rollback-test")
            ).scalar_one_or_none()
            is None
        )
        slugs = [
            a.details.get("slug")
            for a in check_db.execute(
                select(AuditLog).where(AuditLog.action == "channel.created")
            )
            .scalars()
            .all()
        ]
        assert slugs == ["activity-channel"]

    # Concurrent duplicate slug IntegrityError inside service maps to ChannelSlugConflictError.
    with factory() as race_db:
        payload = CreateChannelRequest(
            display_name="Race Channel", slug="race-channel"
        )
        with patch.object(
            race_db,
            "flush",
            side_effect=IntegrityError(
                "INSERT",
                {},
                Exception("UNIQUE constraint failed: channels.slug"),
            ),
        ):
            with pytest.raises(ChannelSlugConflictError):
                create_channel(race_db, owner_id=admin.id, payload=payload, now=clock())


def test_archive_channel_atomically_cancels_queued_and_flags_running_jobs(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    """VF-040: Archiving a channel via API cancels queued/retry jobs and flags running jobs."""
    factory, _db, client, clock, admin = env
    session_cookie, csrf_token = _sign_in_full_mfa(client, clock)
    cookies = {"__Host-vf_session": session_cookie}
    headers = _auth_headers(csrf_token)

    created = _send(
        client,
        "POST",
        "/api/v1/channels",
        cookies=cookies,
        headers=headers,
        json_body={"display_name": "Archive Jobs Brand", "slug": "archive-jobs-brand"},
    )
    assert created.status_code == 201
    ch_id = uuid.UUID(created.json()["id"])

    activated = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/activate",
        cookies=cookies,
        headers=headers,
        json_body={"version": 1},
    )
    assert activated.status_code == 200
    assert activated.json()["version"] == 2

    # Seed queued, retry_scheduled, running, and completed jobs on this channel.
    now = clock()
    fp = "a" * 64
    with factory() as seed_db:
        j_queued = Job(
            id=uuid.uuid4(),
            channel_id=ch_id,
            created_by_user_id=admin.id,
            job_type="mock_noop",
            status=JobStatus.QUEUED.value,
            priority=50,
            idempotency_key="arch-q",
            request_fingerprint=fp,
            input_payload={},
            scheduled_for=now,
            created_at=now,
            updated_at=now,
        )
        j_retry = Job(
            id=uuid.uuid4(),
            channel_id=ch_id,
            created_by_user_id=admin.id,
            job_type="mock_noop",
            status=JobStatus.RETRY_SCHEDULED.value,
            priority=50,
            idempotency_key="arch-r",
            request_fingerprint=fp,
            input_payload={},
            attempt_count=1,
            scheduled_for=now + timedelta(minutes=2),
            created_at=now,
            updated_at=now,
        )
        j_running = Job(
            id=uuid.uuid4(),
            channel_id=ch_id,
            created_by_user_id=admin.id,
            job_type="mock_noop",
            status=JobStatus.RUNNING.value,
            priority=50,
            idempotency_key="arch-run",
            request_fingerprint=fp,
            input_payload={},
            attempt_count=1,
            locked_by="w-1",
            lease_token=uuid.uuid4(),
            lease_expires_at=now + timedelta(seconds=90),
            execution_deadline_at=now + timedelta(seconds=300),
            started_at=now,
            scheduled_for=now,
            created_at=now,
            updated_at=now,
        )
        j_done = Job(
            id=uuid.uuid4(),
            channel_id=ch_id,
            created_by_user_id=admin.id,
            job_type="mock_noop",
            status=JobStatus.COMPLETED.value,
            priority=50,
            idempotency_key="arch-done",
            request_fingerprint=fp,
            input_payload={},
            result_payload={"ok": True},
            progress_percent=100,
            attempt_count=1,
            started_at=now,
            completed_at=now,
            scheduled_for=now,
            created_at=now,
            updated_at=now,
        )
        seed_db.add_all([j_queued, j_retry, j_running, j_done])
        seed_db.commit()
        ids = (j_queued.id, j_retry.id, j_running.id, j_done.id)

    archived = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/archive",
        cookies=cookies,
        headers=headers,
        json_body={"version": 2},
    )
    assert archived.status_code == 200
    assert archived.json()["status"] == "archived"

    with factory() as check_db:
        q_row = check_db.get(Job, ids[0])
        r_row = check_db.get(Job, ids[1])
        run_row = check_db.get(Job, ids[2])
        done_row = check_db.get(Job, ids[3])
        assert q_row is not None and q_row.status == JobStatus.CANCELLED.value
        assert q_row.cancel_reason == "channel_archived" and q_row.completed_at is not None
        assert r_row is not None and r_row.status == JobStatus.CANCELLED.value
        assert r_row.cancel_reason == "channel_archived"
        assert run_row is not None and run_row.status == JobStatus.CANCEL_REQUESTED.value
        assert run_row.cancel_reason == "channel_archived" and run_row.lease_token is not None
        assert done_row is not None and done_row.status == JobStatus.COMPLETED.value
