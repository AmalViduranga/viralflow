"""Comprehensive offline FastAPI integration & security tests for VF-043 (/api/v1/jobs)."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
import json
import sqlite3
from typing import Any
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.routes.auth import (
    BACKGROUND_POLL_HEADER,
    get_auth_clock,
    get_auth_db,
    get_password_hashing_service,
)
from app.api.routes.jobs import IDEMPOTENCY_KEY_HEADER
from app.auth.passwords import (
    Argon2ResourceGuard,
    PasswordHasherConfig,
    PasswordHashingService,
)
from app.auth.security import CSRF_HEADER_NAME
from app.auth.totp import generate_totp_code, totp_time_step
from app.core.config import AppEnvironment, Settings
from app.jobs.contracts import (
    ClaimJobCommand,
    CompleteJobCommand,
    EnqueueJobCommand,
    FailJobCommand,
    QueueActorContext,
    QueuePolicyConfig,
    UpsertWorkerHeartbeatCommand,
    WorkerLeaseProof,
)
from app.jobs.lifecycle import FailureKind
from app.jobs.repository import JobQueueRepository
from app.jobs.service import JobLifecycleService
from app.main import create_app
from app.models.audit_log import AuditLog
from app.models.auth_session import AuthSession
from app.models.channel import Channel, ChannelStatus
from app.models.channel_settings import ChannelSettings
from app.models.job import Job, JobStatus
from app.models.job_attempt import JobAttempt
from app.models.user import User
from app.models.worker_heartbeat import WorkerStatus

_BASE_NOW = datetime(2026, 12, 31, 8, 0, 0, tzinfo=UTC)
_TRUSTED_ORIGIN = "https://studio.viralflow.invalid"
_UNTRUSTED_ORIGIN = "https://evil.example.invalid"
_SYNTHETIC_EMAIL = "jobs-admin@example.invalid"
_SYNTHETIC_EMAIL_2 = "jobs-admin-2@example.invalid"
_SYNTHETIC_PASSWORD = "Synthetic-VF043-Admin-Passphrase-1!"
_SYNTHETIC_CSRF_SECRET = "vf043-synthetic-csrf-secret-key-with-plenty-of-entropy-bytes"
_SYNTHETIC_PEPPER = "vf043-synthetic-hash-pepper-key-with-plenty-of-entropy-bytes"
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
    orig_bind = postgresql.ARRAY.bind_processor
    orig_result = postgresql.ARRAY.result_processor

    def _patched_bind(self: postgresql.ARRAY[Any], dialect: Any) -> Any:
        if getattr(dialect, "name", "") == "sqlite":
            return lambda value: json.dumps(list(value)) if value is not None else None
        return orig_bind(self, dialect)

    def _patched_result(self: postgresql.ARRAY[Any], dialect: Any, coltype: Any) -> Any:
        if getattr(dialect, "name", "") == "sqlite":
            return lambda value: json.loads(value) if isinstance(value, str) else value
        return orig_result(self, dialect, coltype)

    with (
        patch.object(postgresql.ARRAY, "bind_processor", _patched_bind),
        patch.object(postgresql.ARRAY, "result_processor", _patched_result),
    ):
        yield


def _create_sqlite_factory() -> tuple[sessionmaker[Session], Any]:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_conn: sqlite3.Connection, _record: Any) -> None:
        dbapi_conn.isolation_level = None
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: str(uuid.uuid4()))
        dbapi_conn.create_function(
            "now", 0, lambda: datetime.now(UTC).isoformat(sep=" ")
        )
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    @event.listens_for(engine, "begin")
    def _do_begin(conn: Any) -> None:
        conn.exec_driver_sql("BEGIN")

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
        conn.exec_driver_sql(
            """
            CREATE TABLE job_attempts (
                id CHAR(36) PRIMARY KEY,
                job_id CHAR(36) NOT NULL REFERENCES jobs(id) ON DELETE RESTRICT,
                channel_id CHAR(36) NOT NULL REFERENCES channels(id) ON DELETE RESTRICT,
                attempt_number INTEGER NOT NULL,
                worker_id TEXT NOT NULL,
                worker_name TEXT NOT NULL,
                lease_token CHAR(36) NOT NULL,
                status TEXT NOT NULL DEFAULT 'running',
                started_at TIMESTAMP NOT NULL,
                finished_at TIMESTAMP,
                duration_ms INTEGER,
                error_code TEXT,
                error_message TEXT,
                retryable BOOLEAN,
                result_summary JSON,
                created_at TIMESTAMP NOT NULL,
                UNIQUE (job_id, attempt_number),
                UNIQUE (job_id, lease_token)
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE worker_heartbeats (
                worker_id TEXT PRIMARY KEY,
                worker_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'idle',
                current_job_id CHAR(36) REFERENCES jobs(id) ON DELETE SET NULL,
                concurrency_limit INTEGER NOT NULL DEFAULT 1,
                supported_job_types TEXT NOT NULL DEFAULT '[]',
                runtime_metadata JSON NOT NULL DEFAULT '{}',
                started_at TIMESTAMP NOT NULL,
                last_heartbeat_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL
            )
            """
        )

    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    return factory, engine


def _make_settings(
    *,
    app_env: AppEnvironment = AppEnvironment.TESTING,
    enable_mock_jobs: bool = True,
    max_queued_per_channel: int = 25,
    max_queued_global: int = 200,
    rate_limit_max: int = 30,
    rate_limit_window: int = 60,
    stale_threshold: int = 90,
) -> Settings:
    return Settings(
        _env_file=None,
        app_env=app_env,
        auth_cookie_secure=True,
        auth_csrf_secret=_SYNTHETIC_CSRF_SECRET,
        auth_hash_pepper=_SYNTHETIC_PEPPER,
        totp_encryption_keys=f"v1:{_SYNTHETIC_TOTP_KEY_B64}",
        totp_active_key_version="v1",
        trusted_origins=_TRUSTED_ORIGIN,
        enable_mock_jobs=enable_mock_jobs,
        jobs_max_queued_per_channel=max_queued_per_channel,
        jobs_max_queued_global=max_queued_global,
        jobs_mutation_rate_limit_max_requests=rate_limit_max,
        jobs_mutation_rate_limit_window_seconds=rate_limit_window,
        jobs_worker_stale_threshold_seconds=stale_threshold,
    )


def _create_app_with_sqlite(
    *,
    factory: sessionmaker[Session],
    clock: _MutableClock,
    settings: Settings,
) -> tuple[Any, TestClient]:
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
    return app, client


def _authenticate_admin(
    client: TestClient,
    clock: _MutableClock,
    *,
    email: str = _SYNTHETIC_EMAIL,
) -> str:
    """Complete full password + TOTP MFA enrollment and return the session CSRF token."""
    csrf_resp = client.get("/api/v1/auth/csrf")
    assert csrf_resp.status_code == 200
    pre_csrf = csrf_resp.json()["csrf_token"]

    login_resp = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": _SYNTHETIC_PASSWORD},
        headers={
            "Origin": _TRUSTED_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
            CSRF_HEADER_NAME: pre_csrf,
        },
    )
    assert login_resp.status_code == 200
    assert login_resp.json()["status"] == "mfa_enrollment_required"

    enroll_resp = client.post(
        "/api/v1/auth/mfa/enroll",
        json={},
        headers={
            "Origin": _TRUSTED_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
            CSRF_HEADER_NAME: pre_csrf,
        },
    )
    assert enroll_resp.status_code == 200
    secret_b32 = enroll_resp.json()["manual_entry_key"]

    code = generate_totp_code(secret_b32, step=totp_time_step(clock()))
    confirm_resp = client.post(
        "/api/v1/auth/mfa/enroll/confirm",
        json={"code": code},
        headers={
            "Origin": _TRUSTED_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
            CSRF_HEADER_NAME: pre_csrf,
        },
    )
    assert confirm_resp.status_code == 200

    # Read rotated session-bound CSRF token.
    sess_csrf_resp = client.get("/api/v1/auth/csrf")
    assert sess_csrf_resp.status_code == 200
    return str(sess_csrf_resp.json()["csrf_token"])


def _seed_user_and_channel(
    db: Session,
    *,
    email: str,
    slug: str,
    display_name: str,
    status_val: str = ChannelStatus.ACTIVE.value,
    now: datetime = _BASE_NOW,
) -> tuple[User, Channel]:
    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is None:
        user = User(
            id=uuid.uuid4(),
            email=email,
            password_hash=_ADMIN_HASH,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        db.add(user)
        db.flush()

    channel = Channel(
        id=uuid.uuid4(),
        owner_id=user.id,
        slug=slug,
        display_name=display_name,
        status=status_val,
        activated_at=now if status_val == ChannelStatus.ACTIVE.value else None,
        paused_at=now if status_val == ChannelStatus.PAUSED.value else None,
        archived_at=now if status_val == ChannelStatus.ARCHIVED.value else None,
        created_at=now,
        updated_at=now,
        version=1,
    )
    settings_row = ChannelSettings(
        channel_id=channel.id,
        categories=["comedy_memes"],
        created_at=now,
        updated_at=now,
    )
    db.add_all([channel, settings_row])
    db.commit()
    return user, channel


def _mutation_headers(csrf_token: str, **extra: str) -> dict[str, str]:
    headers = {
        "Origin": _TRUSTED_ORIGIN,
        "Sec-Fetch-Site": "same-origin",
        CSRF_HEADER_NAME: csrf_token,
    }
    headers.update(extra)
    return headers


def _assert_no_store(resp: Any) -> None:
    assert resp.headers.get("Cache-Control") == "no-store"
    assert resp.headers.get("Pragma") == "no-cache"


# ---------------------------------------------------------------------------
# 1. Configuration & Production Lockout Tests
# ---------------------------------------------------------------------------


def test_settings_mock_jobs_default_false_and_production_lockout() -> None:
    dev = Settings(_env_file=None, app_env=AppEnvironment.DEVELOPMENT)
    assert dev.enable_mock_jobs is False
    assert dev.mock_jobs_allowed is False
    assert dev.db_pool_size == 2
    assert dev.db_max_overflow == 1
    assert dev.jobs_max_queued_per_channel == 25
    assert dev.jobs_max_queued_global == 200
    assert dev.jobs_max_active_per_channel == 1
    assert dev.jobs_worker_stale_threshold_seconds == 90
    assert dev.jobs_mutation_rate_limit_max_requests == 30
    assert dev.jobs_mutation_rate_limit_window_seconds == 60
    assert dev.jobs_terminal_retention_days == 30

    with pytest.raises(ValidationError, match="ENABLE_MOCK_JOBS"):
        Settings(
            _env_file=None,
            app_env=AppEnvironment.PRODUCTION,
            enable_mock_jobs=True,
        )

    with pytest.raises(ValidationError, match="JOBS_MAX_QUEUED_GLOBAL"):
        Settings(
            _env_file=None,
            jobs_max_queued_per_channel=50,
            jobs_max_queued_global=25,
        )


def test_no_generic_arbitrary_job_submission_endpoint_exists() -> None:
    factory, engine = _create_sqlite_factory()
    clock = _MutableClock()
    try:
        with factory() as db:
            _seed_user_and_channel(db, email=_SYNTHETIC_EMAIL, slug="ch-generic", display_name="Ch")
        _app, client = _create_app_with_sqlite(
            factory=factory, clock=clock, settings=_make_settings()
        )
        csrf = _authenticate_admin(client, clock)
        resp = client.post(
            "/api/v1/jobs",
            json={"job_type": "arbitrary_cmd"},
            headers=_mutation_headers(csrf),
        )
        assert resp.status_code == 405
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 2. Authentication, MFA Expiration, CSRF, Origin & No-Store Enforcement
# ---------------------------------------------------------------------------


def test_all_six_endpoints_reject_unauthenticated_and_expired_sessions() -> None:
    factory, engine = _create_sqlite_factory()
    clock = _MutableClock()
    try:
        with factory() as db:
            _user, ch = _seed_user_and_channel(
                db, email=_SYNTHETIC_EMAIL, slug="ch-auth", display_name="Auth Ch"
            )
        _app, client = _create_app_with_sqlite(
            factory=factory, clock=clock, settings=_make_settings()
        )
        fake_job_id = str(uuid.uuid4())
        # Unauthenticated requests fail closed with 401 + no-store on all 6 endpoints.
        for method, path, body in (
            ("GET", "/api/v1/jobs", None),
            ("GET", "/api/v1/jobs/summary", None),
            ("GET", f"/api/v1/jobs/{fake_job_id}", None),
            ("POST", f"/api/v1/jobs/{fake_job_id}/cancel", {"version": 1}),
            ("POST", f"/api/v1/jobs/{fake_job_id}/retry", {"version": 1}),
            (
                "POST",
                "/api/v1/jobs/mock",
                {
                    "channel_id": str(ch.id),
                    "job_type": "mock_noop",
                    "idempotency_key": "k-unauth",
                },
            ),
        ):
            r = client.request(method, path, json=body)
            assert r.status_code == 401
            _assert_no_store(r)

        # Authenticate, then expire idle timeout (>30 min) -> 401 session_expired.
        csrf = _authenticate_admin(client, clock)
        clock.advance(minutes=35)
        r_exp = client.get("/api/v1/jobs")
        assert r_exp.status_code == 401
        assert r_exp.json()["detail"]["code"] == "session_expired"
        _assert_no_store(r_exp)

        r_exp_mut = client.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch.id),
                "job_type": "mock_noop",
                "idempotency_key": "k-exp",
            },
            headers=_mutation_headers(csrf),
        )
        assert r_exp_mut.status_code == 401
        _assert_no_store(r_exp_mut)
    finally:
        engine.dispose()


def test_mutations_enforce_csrf_and_trusted_origin() -> None:
    factory, engine = _create_sqlite_factory()
    clock = _MutableClock()
    try:
        with factory() as db:
            _user, ch = _seed_user_and_channel(
                db, email=_SYNTHETIC_EMAIL, slug="ch-csrf", display_name="CSRF Ch"
            )
        _app, client = _create_app_with_sqlite(
            factory=factory, clock=clock, settings=_make_settings()
        )
        csrf = _authenticate_admin(client, clock)
        fake_id = str(uuid.uuid4())
        cases = [
            (
                "/api/v1/jobs/mock",
                {
                    "channel_id": str(ch.id),
                    "job_type": "mock_noop",
                    "idempotency_key": "k-csrf-1",
                },
            ),
            (f"/api/v1/jobs/{fake_id}/cancel", {"version": 1}),
            (f"/api/v1/jobs/{fake_id}/retry", {"version": 1}),
        ]
        for path, body in cases:
            # Missing CSRF -> 403 csrf_failed
            r_no_csrf = client.post(
                path,
                json=body,
                headers={"Origin": _TRUSTED_ORIGIN, "Sec-Fetch-Site": "same-origin"},
            )
            assert r_no_csrf.status_code == 403
            assert r_no_csrf.json()["detail"]["code"] == "csrf_failed"
            _assert_no_store(r_no_csrf)

            # Invalid CSRF -> 403 csrf_failed
            r_bad_csrf = client.post(
                path,
                json=body,
                headers=_mutation_headers("wrong-token-value"),
            )
            assert r_bad_csrf.status_code == 403
            assert r_bad_csrf.json()["detail"]["code"] == "csrf_failed"
            _assert_no_store(r_bad_csrf)

            # Untrusted cross-origin -> 403 origin_not_allowed
            r_bad_origin = client.post(
                path,
                json=body,
                headers={
                    "Origin": _UNTRUSTED_ORIGIN,
                    "Sec-Fetch-Site": "cross-site",
                    CSRF_HEADER_NAME: csrf,
                },
            )
            assert r_bad_origin.status_code == 403
            assert r_bad_origin.json()["detail"]["code"] == "origin_not_allowed"
            _assert_no_store(r_bad_origin)
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 3. Empty State, Listing, Filtering, Pagination, Sorting & Summary Workers
# ---------------------------------------------------------------------------


def test_empty_queue_and_empty_worker_fleet() -> None:
    factory, engine = _create_sqlite_factory()
    clock = _MutableClock()
    try:
        with factory() as db:
            _seed_user_and_channel(
                db, email=_SYNTHETIC_EMAIL, slug="ch-empty", display_name="Empty Ch"
            )
        _app, client = _create_app_with_sqlite(
            factory=factory, clock=clock, settings=_make_settings(enable_mock_jobs=False)
        )
        _authenticate_admin(client, clock)

        r_list = client.get("/api/v1/jobs")
        assert r_list.status_code == 200
        _assert_no_store(r_list)
        body = r_list.json()
        assert body["items"] == []
        assert body["pagination"] == {"total": 0, "limit": 20, "offset": 0}
        assert all(v == 0 for v in body["counts_by_status"].values())

        r_sum = client.get("/api/v1/jobs/summary")
        assert r_sum.status_code == 200
        _assert_no_store(r_sum)
        s = r_sum.json()
        assert s["scope"] == {"channel_id": None}
        assert s["active_jobs_count"] == 0
        assert s["unclaimable_queued_count"] == 0
        assert s["mock_jobs_enabled"] is False
        assert s["workers"]["online_count"] == 0
        assert s["workers"]["busy_count"] == 0
        assert s["workers"]["idle_count"] == 0
        assert s["workers"]["items"] == []
    finally:
        engine.dispose()


def test_list_pagination_filters_sorting_and_summary_worker_classification() -> None:
    factory, engine = _create_sqlite_factory()
    clock = _MutableClock()
    try:
        with factory() as db:
            owner, ch_active = _seed_user_and_channel(
                db,
                email=_SYNTHETIC_EMAIL,
                slug="twistloop",
                display_name="TwistLoop",
                status_val=ChannelStatus.ACTIVE.value,
            )
            _, ch_paused = _seed_user_and_channel(
                db,
                email=_SYNTHETIC_EMAIL,
                slug="paused-ch",
                display_name="Paused Ch",
                status_val=ChannelStatus.PAUSED.value,
            )
            policy = QueuePolicyConfig(app_env="testing", enable_mock_jobs=True)
            repo = JobQueueRepository(policy=policy, now_fn=clock)

            # Enqueue 3 jobs at distinct timestamps & priorities.
            j1 = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner.id),
                    channel_id=ch_active.id,
                    job_type="mock_noop",
                    idempotency_key="list-1",
                    priority=20,
                    input_payload={"label": "first"},
                ),
            ).job
            clock.advance(seconds=10)
            j2 = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner.id),
                    channel_id=ch_active.id,
                    job_type="mock_pipeline_simulation",
                    idempotency_key="list-2",
                    priority=90,
                    input_payload={"scenario": "succeed", "step_delay_ms": 0},
                ),
            ).job
            clock.advance(seconds=10)
            j3 = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner.id),
                    channel_id=ch_paused.id,
                    job_type="mock_noop",
                    idempotency_key="list-3",
                    priority=50,
                    input_payload={"label": "paused-channel-job"},
                ),
            ).job

            # Claim j2 (highest priority on active channel) so it becomes running.
            claimed = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="internal-host-10.0.0.5:pid=999",
                    worker_name="viralflow-worker-1",
                    supported_job_types=("mock_pipeline_simulation", "mock_noop"),
                ),
            )
            assert claimed is not None and claimed.job_id == j2.id

            # Register 3 workers: 1 online busy, 1 online idle, 1 stale busy, 1 offline.
            repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="internal-host-10.0.0.5:pid=999",
                    worker_name="worker-busy",
                    status=WorkerStatus.BUSY.value,
                    current_job_id=j2.id,
                    supported_job_types=("mock_pipeline_simulation",),
                    runtime_metadata={"python": "3.13", "arch": "arm64"},
                ),
            )
            repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="internal-host-10.0.0.6:pid=100",
                    worker_name="worker-idle",
                    status=WorkerStatus.IDLE.value,
                    supported_job_types=("mock_noop",),
                ),
            )
            repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="internal-host-10.0.0.7:pid=101",
                    worker_name="worker-offline",
                    status=WorkerStatus.OFFLINE.value,
                    supported_job_types=("mock_noop",),
                ),
            )
            # Stale worker (heartbeat 120s ago > 90s stale threshold).
            old_repo = JobQueueRepository(
                policy=policy, now_fn=lambda: clock() - timedelta(seconds=120)
            )
            old_repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="internal-host-10.0.0.8:pid=102",
                    worker_name="worker-stale",
                    status=WorkerStatus.IDLE.value,
                    supported_job_types=("mock_noop",),
                ),
            )
            db.commit()

        _app, client = _create_app_with_sqlite(
            factory=factory, clock=clock, settings=_make_settings(enable_mock_jobs=True)
        )
        _authenticate_admin(client, clock)

        # Default sort created_at_desc + pagination.
        r1 = client.get("/api/v1/jobs?limit=2&offset=0")
        assert r1.status_code == 200
        d1 = r1.json()
        assert [x["id"] for x in d1["items"]] == [str(j3.id), str(j2.id)]
        assert d1["pagination"] == {"total": 3, "limit": 2, "offset": 0}
        assert d1["counts_by_status"]["queued"] == 2
        assert d1["counts_by_status"]["running"] == 1

        # Sort priority_desc.
        r_prio = client.get("/api/v1/jobs?sort=priority_desc")
        assert r_prio.status_code == 200
        assert [x["id"] for x in r_prio.json()["items"]] == [
            str(j2.id),
            str(j3.id),
            str(j1.id),
        ]

        # Filters: status, job_type, channel_id, created_after/created_before.
        r_filt = client.get(
            f"/api/v1/jobs?channel_id={ch_active.id}&status=running,completed&job_type=mock_pipeline_simulation"
        )
        assert r_filt.status_code == 200
        assert [x["id"] for x in r_filt.json()["items"]] == [str(j2.id)]

        # Limit > 50 -> sanitized 422 with no-store.
        r_bad_lim = client.get("/api/v1/jobs?limit=51")
        assert r_bad_lim.status_code == 422
        _assert_no_store(r_bad_lim)

        # Invalid status filter -> 422.
        r_bad_st = client.get("/api/v1/jobs?status=bogus_state")
        assert r_bad_st.status_code == 422

        # Summary verification: worker liveness + unclaimable queued (j3 on paused channel) + zero internal leaks.
        r_sum = client.get("/api/v1/jobs/summary")
        assert r_sum.status_code == 200
        summary = r_sum.json()
        assert summary["active_jobs_count"] == 3
        assert summary["unclaimable_queued_count"] == 1  # j3 is on paused channel
        assert summary["mock_jobs_enabled"] is True
        w = summary["workers"]
        assert w["online_count"] == 2
        assert w["busy_count"] == 1
        assert w["idle_count"] == 1
        assert w["offline_count"] == 1
        assert w["stale_count"] == 1
        raw_text = r_sum.text
        assert "10.0.0.5" not in raw_text
        assert "pid=999" not in raw_text
        assert "runtime_metadata" not in raw_text
        assert "worker_id" not in raw_text
        assert "lease_token" not in raw_text
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 4. Cross-Owner Isolation & Non-Disclosure (Including Shared Worker Masking)
# ---------------------------------------------------------------------------


def test_cross_owner_isolation_and_worker_current_job_id_masking() -> None:
    factory, engine = _create_sqlite_factory()
    clock = _MutableClock()
    try:
        with factory() as db:
            owner1, ch1 = _seed_user_and_channel(
                db, email=_SYNTHETIC_EMAIL, slug="owner1-ch", display_name="Owner1 Ch"
            )
            _owner2, _ch2 = _seed_user_and_channel(
                db, email=_SYNTHETIC_EMAIL_2, slug="owner2-ch", display_name="Owner2 Ch"
            )
            policy = QueuePolicyConfig(app_env="testing", enable_mock_jobs=True)
            repo = JobQueueRepository(policy=policy, now_fn=clock)
            enq = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner1.id),
                    channel_id=ch1.id,
                    job_type="mock_noop",
                    idempotency_key="owner1-secret-job",
                ),
            )
            claimed = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="w-shared-1",
                    worker_name="shared-worker",
                    supported_job_types=("mock_noop",),
                ),
            )
            assert claimed is not None
            repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="w-shared-1",
                    worker_name="shared-worker",
                    status=WorkerStatus.BUSY.value,
                    current_job_id=claimed.job_id,
                    supported_job_types=("mock_noop",),
                ),
            )
            db.commit()

        _app, client2 = _create_app_with_sqlite(
            factory=factory, clock=clock, settings=_make_settings(enable_mock_jobs=True)
        )
        csrf2 = _authenticate_admin(client2, clock, email=_SYNTHETIC_EMAIL_2)

        # Owner2 sees zero jobs in list & zero counts in summary AND Owner1's current_job_id is MASKED!
        r_list = client2.get("/api/v1/jobs")
        assert r_list.status_code == 200
        assert r_list.json()["items"] == []

        r_sum = client2.get("/api/v1/jobs/summary")
        assert r_sum.status_code == 200
        assert r_sum.json()["active_jobs_count"] == 0
        assert r_sum.json()["capacity"]["queued_global"] == 0
        assert r_sum.json()["workers"]["items"][0]["current_job_id"] is None
        assert str(enq.job.id) not in r_sum.text

        # Owner2 gets 404 channel_not_found when filtering or mocking on Owner1's channel.
        assert client2.get(f"/api/v1/jobs?channel_id={ch1.id}").status_code == 404
        assert client2.get(f"/api/v1/jobs/summary?channel_id={ch1.id}").status_code == 404
        r_mock = client2.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch1.id),
                "job_type": "mock_noop",
                "idempotency_key": "foreign-ch-attempt",
            },
            headers=_mutation_headers(csrf2),
        )
        assert r_mock.status_code == 404
        assert r_mock.json()["detail"]["code"] == "channel_not_found"

        # Owner2 gets 404 job_not_found on detail, cancel, and retry of Owner1's job.
        assert client2.get(f"/api/v1/jobs/{enq.job.id}").status_code == 404
        assert (
            client2.post(
                f"/api/v1/jobs/{enq.job.id}/cancel",
                json={"version": 2},
                headers=_mutation_headers(csrf2),
            ).status_code
            == 404
        )
        assert (
            client2.post(
                f"/api/v1/jobs/{enq.job.id}/retry",
                json={"version": 2},
                headers=_mutation_headers(csrf2),
            ).status_code
            == 404
        )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 5. Detail + Attempt History, Cancel, Retry, Idempotency & Mock Endpoints
# ---------------------------------------------------------------------------


def test_job_detail_attempts_cancel_retry_and_idempotency_lifecycle() -> None:
    factory, engine = _create_sqlite_factory()
    clock = _MutableClock()
    try:
        with factory() as db:
            owner, ch = _seed_user_and_channel(
                db, email=_SYNTHETIC_EMAIL, slug="twistloop-life", display_name="TwistLoop"
            )
            policy = QueuePolicyConfig(app_env="testing", enable_mock_jobs=True)
            repo = JobQueueRepository(policy=policy, now_fn=clock)
            svc = JobLifecycleService(
                policy=policy, now_fn=clock, jitter_fn=lambda _a, _b: 1.0
            )

            # Create a job, run attempt 1 -> transient fail, attempt 2 -> permanent fail.
            enq = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner.id),
                    channel_id=ch.id,
                    job_type="mock_pipeline_simulation",
                    idempotency_key="life-orig-1",
                    max_attempts=2,
                    input_payload={"scenario": "permanent_fail", "step_delay_ms": 0},
                ),
            )
            c1 = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="raw-secret-worker-id-1",
                    worker_name="vf-worker-alpha",
                    supported_job_types=("mock_pipeline_simulation",),
                ),
            )
            assert c1 is not None
            clock.advance(seconds=3)
            svc.fail_job(
                db,
                FailJobCommand(
                    lease=WorkerLeaseProof(c1.job_id, c1.attempt_id, c1.lease_token),
                    error_code="simulated_transient",
                    error_message="Temporary error on attempt 1",
                    failure_kind=FailureKind.TRANSIENT,
                ),
            )
            clock.advance(seconds=35)
            c2 = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="raw-secret-worker-id-2",
                    worker_name="vf-worker-beta",
                    supported_job_types=("mock_pipeline_simulation",),
                ),
            )
            assert c2 is not None
            clock.advance(seconds=2)
            svc.fail_job(
                db,
                FailJobCommand(
                    lease=WorkerLeaseProof(c2.job_id, c2.attempt_id, c2.lease_token),
                    error_code="simulated_permanent",
                    error_message="Permanent failure on attempt 2",
                    failure_kind=FailureKind.PERMANENT,
                ),
            )
            db.commit()
            orig_id = enq.job.id

        _app, client = _create_app_with_sqlite(
            factory=factory, clock=clock, settings=_make_settings(enable_mock_jobs=True)
        )
        csrf = _authenticate_admin(client, clock)

        # GET /api/v1/jobs/{job_id}: ordered attempt history + zero sensitive tokens.
        r_det = client.get(f"/api/v1/jobs/{orig_id}")
        assert r_det.status_code == 200
        _assert_no_store(r_det)
        det = r_det.json()
        assert det["status"] == "failed"
        assert [a["attempt_number"] for a in det["attempts"]] == [1, 2]
        assert det["attempts"][0]["worker_name"] == "vf-worker-alpha"
        assert det["attempts"][1]["worker_name"] == "vf-worker-beta"
        assert det["latest_retry_job_id"] is None
        assert "lease_token" not in r_det.text
        assert "raw-secret-worker-id" not in r_det.text
        assert "request_fingerprint" not in r_det.text

        # Cancel on terminal failed job -> 409 invalid_job_state.
        r_can_term = client.post(
            f"/api/v1/jobs/{orig_id}/cancel",
            json={"version": det["version"]},
            headers=_mutation_headers(csrf),
        )
        assert r_can_term.status_code == 409
        assert r_can_term.json()["detail"]["code"] == "invalid_job_state"

        # Retry with stale version -> 409 version_conflict.
        r_stale = client.post(
            f"/api/v1/jobs/{orig_id}/retry",
            json={"version": det["version"] + 99},
            headers=_mutation_headers(csrf),
        )
        assert r_stale.status_code == 409
        assert r_stale.json()["detail"]["code"] == "version_conflict"

        # Retry with mismatched header and body idempotency keys -> 422.
        r_mismatch = client.post(
            f"/api/v1/jobs/{orig_id}/retry",
            json={"version": det["version"], "idempotency_key": "body-key"},
            headers=_mutation_headers(csrf, **{IDEMPOTENCY_KEY_HEADER: "header-key"}),
        )
        assert r_mismatch.status_code == 422

        # Retry with non-ASCII / space idempotency key -> 422.
        r_non_ascii = client.post(
            f"/api/v1/jobs/{orig_id}/retry",
            json={"version": det["version"], "idempotency_key": "bad key 🚀"},
            headers=_mutation_headers(csrf),
        )
        assert r_non_ascii.status_code == 422

        # Successful manual retry (omitted key uses deterministic default) -> 201 Created!
        r_retry1 = client.post(
            f"/api/v1/jobs/{orig_id}/retry",
            json={"version": det["version"]},
            headers=_mutation_headers(csrf),
        )
        assert r_retry1.status_code == 201
        _assert_no_store(r_retry1)
        retry_body = r_retry1.json()
        assert retry_body["idempotent_replay"] is False
        child_id = retry_body["job"]["id"]
        assert child_id != str(orig_id)
        assert retry_body["job"]["retried_from_job_id"] == str(orig_id)
        assert retry_body["job"]["status"] == "queued"

        # Replay of omitted-key manual retry -> 200 OK, idempotent_replay=True, ZERO duplicate audit!
        with factory() as db:
            audits_before = len(
                db.execute(select(AuditLog).where(AuditLog.action == "job.retried")).scalars().all()
            )
        r_retry_replay = client.post(
            f"/api/v1/jobs/{orig_id}/retry",
            json={"version": det["version"]},
            headers=_mutation_headers(csrf),
        )
        assert r_retry_replay.status_code == 200
        assert r_retry_replay.json()["idempotent_replay"] is True
        assert r_retry_replay.json()["job"]["id"] == child_id
        with factory() as db:
            audits_after = len(
                db.execute(select(AuditLog).where(AuditLog.action == "job.retried")).scalars().all()
            )
        assert audits_after == audits_before == 1

        # Concurrent/repeated retry with DIFFERENT key while child is active -> 409 active_retry_already_exists!
        r_dup_key = client.post(
            f"/api/v1/jobs/{orig_id}/retry",
            json={"version": det["version"], "idempotency_key": "different-retry-key"},
            headers=_mutation_headers(csrf),
        )
        assert r_dup_key.status_code == 409
        assert r_dup_key.json()["detail"]["code"] == "active_retry_already_exists"
        assert r_dup_key.json()["detail"]["existing_retry_job_id"] == child_id

        # Original job detail now exposes latest_retry_job_id == child_id and preserves attempts!
        r_det2 = client.get(f"/api/v1/jobs/{orig_id}")
        assert r_det2.json()["latest_retry_job_id"] == child_id
        assert len(r_det2.json()["attempts"]) == 2

        # Cancel queued child job -> immediate cancelled (200 OK).
        r_cancel = client.post(
            f"/api/v1/jobs/{child_id}/cancel",
            json={"version": 1, "reason": "Operator cancelled retry"},
            headers=_mutation_headers(csrf),
        )
        assert r_cancel.status_code == 200
        assert r_cancel.json()["status"] == "cancelled"
        assert r_cancel.json()["cancel_reason"] == "Operator cancelled retry"
    finally:
        engine.dispose()


def test_cancel_running_job_sets_cancel_requested_and_is_idempotent() -> None:
    factory, engine = _create_sqlite_factory()
    clock = _MutableClock()
    try:
        with factory() as db:
            owner, ch = _seed_user_and_channel(
                db, email=_SYNTHETIC_EMAIL, slug="ch-run-cancel", display_name="Run Cancel"
            )
            policy = QueuePolicyConfig(app_env="testing", enable_mock_jobs=True)
            repo = JobQueueRepository(policy=policy, now_fn=clock)
            enq = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner.id),
                    channel_id=ch.id,
                    job_type="mock_noop",
                    idempotency_key="running-cancel-1",
                ),
            )
            claimed = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="w-1",
                    worker_name="worker-1",
                    supported_job_types=("mock_noop",),
                ),
            )
            assert claimed is not None
            db.commit()
            job_id = enq.job.id

        _app, client = _create_app_with_sqlite(
            factory=factory, clock=clock, settings=_make_settings(enable_mock_jobs=True)
        )
        csrf = _authenticate_admin(client, clock)

        # Running job transitions to cancel_requested.
        r1 = client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            json={"version": 2, "reason": "Stop running job"},
            headers=_mutation_headers(csrf),
        )
        assert r1.status_code == 200
        assert r1.json()["status"] == "cancel_requested"
        v3 = r1.json()["version"]
        assert v3 == 3

        # Repeat cancel on cancel_requested with matching version -> idempotent 200 OK.
        r2 = client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            json={"version": v3},
            headers=_mutation_headers(csrf),
        )
        assert r2.status_code == 200
        assert r2.json()["status"] == "cancel_requested"
        assert r2.json()["version"] == v3
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 6. Mock Submission, Production Lockout, Archived Channels, Capacity & Rate Limits
# ---------------------------------------------------------------------------


def test_mock_endpoint_submission_replay_conflict_archived_and_production_lockout() -> None:
    factory, engine = _create_sqlite_factory()
    clock = _MutableClock()
    try:
        with factory() as db:
            _owner, ch_active = _seed_user_and_channel(
                db, email=_SYNTHETIC_EMAIL, slug="mock-active", display_name="Mock Active"
            )
            _, ch_archived = _seed_user_and_channel(
                db,
                email=_SYNTHETIC_EMAIL,
                slug="mock-archived",
                display_name="Mock Archived",
                status_val=ChannelStatus.ARCHIVED.value,
            )
            _, ch_draft = _seed_user_and_channel(
                db,
                email=_SYNTHETIC_EMAIL,
                slug="mock-draft",
                display_name="Mock Draft",
                status_val=ChannelStatus.DRAFT.value,
            )

        # A) Disabled by default -> 403 mock_jobs_disabled.
        _app_off, client_off = _create_app_with_sqlite(
            factory=factory, clock=clock, settings=_make_settings(enable_mock_jobs=False)
        )
        csrf_off = _authenticate_admin(client_off, clock)
        r_off = client_off.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch_active.id),
                "job_type": "mock_noop",
                "idempotency_key": "k-disabled",
            },
            headers=_mutation_headers(csrf_off),
        )
        assert r_off.status_code == 403
        assert r_off.json()["detail"]["code"] == "mock_jobs_disabled"

        # B) Independent runtime production guard even if flag were forced in memory -> 403!
        prod_settings = _make_settings(
            app_env=AppEnvironment.PRODUCTION, enable_mock_jobs=False
        )
        object.__setattr__(prod_settings, "enable_mock_jobs", True)
        _app_prod, client_prod = _create_app_with_sqlite(
            factory=factory, clock=clock, settings=prod_settings
        )
        client_prod.cookies.update(client_off.cookies)
        r_prod = client_prod.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch_active.id),
                "job_type": "mock_noop",
                "idempotency_key": "k-prod-blocked",
            },
            headers=_mutation_headers(csrf_off),
        )
        assert r_prod.status_code == 403
        assert r_prod.json()["detail"]["code"] == "mock_jobs_disabled"

        # C) Enabled in testing -> 201 Created, replay 200 OK, conflict 409, archived 409, draft warning.
        _app_on, client_on = _create_app_with_sqlite(
            factory=factory, clock=clock, settings=_make_settings(enable_mock_jobs=True)
        )
        client_on.cookies.update(client_off.cookies)
        csrf_on = csrf_off

        # Header-only Idempotency-Key works.
        r_create = client_on.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch_active.id),
                "job_type": "mock_pipeline_simulation",
                "input_payload": {"scenario": "succeed", "step_delay_ms": 100},
            },
            headers=_mutation_headers(csrf_on, **{IDEMPOTENCY_KEY_HEADER: "mock-hdr-1"}),
        )
        assert r_create.status_code == 201
        _assert_no_store(r_create)
        assert r_create.json()["idempotent_replay"] is False
        assert r_create.json()["job"]["is_simulated"] is True
        created_id = r_create.json()["job"]["id"]

        # Exact replay -> 200 OK, same job ID, zero duplicate audit.
        r_replay = client_on.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch_active.id),
                "job_type": "mock_pipeline_simulation",
                "idempotency_key": "mock-hdr-1",
                "input_payload": {"scenario": "succeed", "step_delay_ms": 100},
            },
            headers=_mutation_headers(csrf_on),
        )
        assert r_replay.status_code == 200
        assert r_replay.json()["idempotent_replay"] is True
        assert r_replay.json()["job"]["id"] == created_id

        # Same key + different payload -> 409 job_idempotency_conflict.
        r_conflict = client_on.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch_active.id),
                "job_type": "mock_pipeline_simulation",
                "idempotency_key": "mock-hdr-1",
                "input_payload": {"scenario": "permanent_fail", "step_delay_ms": 100},
            },
            headers=_mutation_headers(csrf_on),
        )
        assert r_conflict.status_code == 409
        assert r_conflict.json()["detail"]["code"] == "job_idempotency_conflict"

        # Archived channel -> 409 channel_archived.
        r_arch = client_on.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch_archived.id),
                "job_type": "mock_noop",
                "idempotency_key": "mock-arch-1",
            },
            headers=_mutation_headers(csrf_on),
        )
        assert r_arch.status_code == 409
        assert r_arch.json()["detail"]["code"] == "channel_archived"

        # Draft channel -> 201 with channel_status_warning.
        r_draft = client_on.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch_draft.id),
                "job_type": "mock_noop",
                "idempotency_key": "mock-draft-1",
            },
            headers=_mutation_headers(csrf_on),
        )
        assert r_draft.status_code == 201
        assert r_draft.json()["channel_status_warning"] is not None

        # Sanitized 422 on unexpected extra field never echoes secret value!
        r_422 = client_on.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch_active.id),
                "job_type": "mock_noop",
                "idempotency_key": "mock-extra",
                "unexpected_secret_field": "TOP_SECRET_VALUE_MUST_NOT_ECHO",
            },
            headers=_mutation_headers(csrf_on),
        )
        assert r_422.status_code == 422
        _assert_no_store(r_422)
        assert "TOP_SECRET_VALUE_MUST_NOT_ECHO" not in r_422.text
    finally:
        engine.dispose()


def test_queue_capacity_limits_and_per_admin_rate_limiting() -> None:
    factory, engine = _create_sqlite_factory()
    clock = _MutableClock()
    try:
        with factory() as db:
            _owner, ch1 = _seed_user_and_channel(
                db, email=_SYNTHETIC_EMAIL, slug="cap-ch-1", display_name="Cap 1"
            )
            _, ch2 = _seed_user_and_channel(
                db, email=_SYNTHETIC_EMAIL, slug="cap-ch-2", display_name="Cap 2"
            )
        _app, client = _create_app_with_sqlite(
            factory=factory,
            clock=clock,
            settings=_make_settings(
                enable_mock_jobs=True,
                max_queued_per_channel=2,
                max_queued_global=3,
                rate_limit_max=5,
                rate_limit_window=60,
            ),
        )
        csrf = _authenticate_admin(client, clock)

        # Fill channel 1 to its limit of 2.
        for idx in (1, 2):
            r = client.post(
                "/api/v1/jobs/mock",
                json={
                    "channel_id": str(ch1.id),
                    "job_type": "mock_noop",
                    "idempotency_key": f"cap-ch1-{idx}",
                },
                headers=_mutation_headers(csrf),
            )
            assert r.status_code == 201

        # 3rd on channel 1 -> 429 channel_queue_limit_reached.
        r_ch_cap = client.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch1.id),
                "job_type": "mock_noop",
                "idempotency_key": "cap-ch1-3",
            },
            headers=_mutation_headers(csrf),
        )
        assert r_ch_cap.status_code == 429
        assert r_ch_cap.json()["detail"]["code"] == "channel_queue_limit_reached"

        # Fill channel 2 with 1 job -> global reaches 3.
        r_ch2_1 = client.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch2.id),
                "job_type": "mock_noop",
                "idempotency_key": "cap-ch2-1",
            },
            headers=_mutation_headers(csrf),
        )
        assert r_ch2_1.status_code == 201

        # 2nd on channel 2 -> 429 queue_capacity_exceeded (5th mutation in window).
        r_glob_cap = client.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch2.id),
                "job_type": "mock_noop",
                "idempotency_key": "cap-ch2-2",
            },
            headers=_mutation_headers(csrf),
        )
        assert r_glob_cap.status_code == 429
        assert r_glob_cap.json()["detail"]["code"] == "queue_capacity_exceeded"

        # 6th mutation inside 60s window -> 429 rate_limited with Retry-After header!
        r_rl = client.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch1.id),
                "job_type": "mock_noop",
                "idempotency_key": "cap-ch1-1",
            },
            headers=_mutation_headers(csrf),
        )
        assert r_rl.status_code == 429
        assert r_rl.json()["detail"]["code"] == "rate_limited"
        assert int(r_rl.headers["Retry-After"]) >= 1
        _assert_no_store(r_rl)

        # Advance clock past 60s window -> idempotent replay succeeds even at full capacity!
        clock.advance(seconds=61)
        r_replay_full = client.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch1.id),
                "job_type": "mock_noop",
                "idempotency_key": "cap-ch1-1",
            },
            headers=_mutation_headers(csrf),
        )
        assert r_replay_full.status_code == 200
        assert r_replay_full.json()["idempotent_replay"] is True
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 7. Background Poll Session Non-Extension, Interactive Extension & Rollback Safety
# ---------------------------------------------------------------------------


def test_background_poll_does_not_extend_session_and_failed_mutations_do_not_extend() -> None:
    factory, engine = _create_sqlite_factory()
    clock = _MutableClock()
    try:
        with factory() as db:
            _owner, ch = _seed_user_and_channel(
                db, email=_SYNTHETIC_EMAIL, slug="sess-ch", display_name="Sess Ch"
            )
        _app, client = _create_app_with_sqlite(
            factory=factory, clock=clock, settings=_make_settings(enable_mock_jobs=True)
        )
        csrf = _authenticate_admin(client, clock)

        with factory() as db:
            sess0 = db.execute(select(AuthSession)).scalar_one()
            initial_idle = sess0.idle_expires_at
            initial_abs = sess0.absolute_expires_at

        # Advance 5 minutes (> 60s activity throttle).
        clock.advance(minutes=5)

        # Background polls on GET /jobs and GET /jobs/summary MUST NOT extend idle_expires_at!
        r_bg1 = client.get("/api/v1/jobs", headers={BACKGROUND_POLL_HEADER: "1"})
        assert r_bg1.status_code == 200
        r_bg2 = client.get("/api/v1/jobs/summary", headers={BACKGROUND_POLL_HEADER: "1"})
        assert r_bg2.status_code == 200

        with factory() as db:
            sess_after_bg = db.execute(select(AuthSession)).scalar_one()
            assert sess_after_bg.idle_expires_at == initial_idle
            assert sess_after_bg.absolute_expires_at == initial_abs

        # Failed mutation (404 job_not_found) MUST NOT extend idle_expires_at!
        r_fail = client.post(
            f"/api/v1/jobs/{uuid.uuid4()}/cancel",
            json={"version": 1},
            headers=_mutation_headers(csrf),
        )
        assert r_fail.status_code == 404
        with factory() as db:
            sess_after_fail = db.execute(select(AuthSession)).scalar_one()
            assert sess_after_fail.idle_expires_at == initial_idle

        # Successful interactive mutation DOES extend idle_expires_at while preserving 24h absolute_expires_at!
        r_ok = client.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch.id),
                "job_type": "mock_noop",
                "idempotency_key": "sess-extend-1",
            },
            headers=_mutation_headers(csrf),
        )
        assert r_ok.status_code == 201
        with factory() as db:
            sess_after_ok = db.execute(select(AuthSession)).scalar_one()
            assert sess_after_ok.idle_expires_at > initial_idle
            assert sess_after_ok.absolute_expires_at == initial_abs
            extended_idle = sess_after_ok.idle_expires_at

        # Interactive GET (without background poll header) after another 5 min extends idle_expires_at.
        clock.advance(minutes=5)
        r_int = client.get("/api/v1/jobs")
        assert r_int.status_code == 200
        with factory() as db:
            sess_after_int = db.execute(select(AuthSession)).scalar_one()
            assert sess_after_int.idle_expires_at > extended_idle
            assert sess_after_int.absolute_expires_at == initial_abs
    finally:
        engine.dispose()


def test_mutation_commit_failure_rolls_back_atomically_and_returns_503() -> None:
    factory, engine = _create_sqlite_factory()
    clock = _MutableClock()
    try:
        with factory() as db:
            _owner, ch = _seed_user_and_channel(
                db, email=_SYNTHETIC_EMAIL, slug="rb-ch", display_name="Rollback Ch"
            )
        _app, client = _create_app_with_sqlite(
            factory=factory, clock=clock, settings=_make_settings(enable_mock_jobs=True)
        )
        csrf = _authenticate_admin(client, clock)

        with patch.object(
            Session,
            "commit",
            side_effect=OperationalError("COMMIT", {}, Exception("simulated db drop")),
        ):
            r = client.post(
                "/api/v1/jobs/mock",
                json={
                    "channel_id": str(ch.id),
                    "job_type": "mock_noop",
                    "idempotency_key": "rb-job-1",
                },
                headers=_mutation_headers(csrf),
            )
        assert r.status_code == 503
        assert r.json()["detail"]["code"] == "service_unavailable"
        _assert_no_store(r)

        with factory() as db:
            assert db.execute(select(Job)).scalars().all() == []
            assert (
                db.execute(select(AuditLog).where(AuditLog.action == "job.enqueued"))
                .scalars()
                .all()
                == []
            )
    finally:
        engine.dispose()


def test_retry_mock_job_blocked_when_mocks_disabled_and_date_range_sort_filters() -> None:
    factory, engine = _create_sqlite_factory()
    clock = _MutableClock()
    try:
        with factory() as db:
            owner, ch = _seed_user_and_channel(
                db, email=_SYNTHETIC_EMAIL, slug="mock-off-retry", display_name="Mock Off Retry"
            )
            policy_on = QueuePolicyConfig(app_env="testing", enable_mock_jobs=True)
            repo = JobQueueRepository(policy=policy_on, now_fn=clock)
            svc = JobLifecycleService(policy=policy_on, now_fn=clock)

            j1 = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner.id),
                    channel_id=ch.id,
                    job_type="mock_noop",
                    idempotency_key="edge-1",
                    scheduled_for=clock() + timedelta(minutes=5),
                ),
            ).job
            clock.advance(minutes=1)
            j2 = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner.id),
                    channel_id=ch.id,
                    job_type="mock_noop",
                    idempotency_key="edge-2",
                    scheduled_for=clock() + timedelta(minutes=1),
                ),
            ).job
            # Cancel j1 so it is terminal cancelled.
            svc.cancel_job(
                db,
                __import__("app.jobs.contracts", fromlist=["CancelJobCommand"]).CancelJobCommand(
                    actor=QueueActorContext(owner_id=owner.id),
                    job_id=j1.id,
                    expected_version=1,
                ),
            )
            db.commit()

        # App has ENABLE_MOCK_JOBS=false -> retrying cancelled mock job returns 403 mock_jobs_disabled!
        _app, client = _create_app_with_sqlite(
            factory=factory, clock=clock, settings=_make_settings(enable_mock_jobs=False)
        )
        csrf = _authenticate_admin(client, clock)

        r_retry_blocked = client.post(
            f"/api/v1/jobs/{j1.id}/retry",
            json={"version": 2},
            headers=_mutation_headers(csrf),
        )
        assert r_retry_blocked.status_code == 403
        assert r_retry_blocked.json()["detail"]["code"] == "mock_jobs_disabled"

        # Sort created_at_asc and scheduled_for_asc.
        r_asc = client.get("/api/v1/jobs?sort=created_at_asc")
        assert r_asc.status_code == 200
        assert [x["id"] for x in r_asc.json()["items"]] == [str(j1.id), str(j2.id)]

        r_sched = client.get("/api/v1/jobs?sort=scheduled_for_asc")
        assert r_sched.status_code == 200
        assert [x["id"] for x in r_sched.json()["items"]] == [str(j2.id), str(j1.id)]

        # Date range filtering + invalid range (created_after > created_before) -> 422.
        t_after = (_BASE_NOW + timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
        t_before = (_BASE_NOW + timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
        r_range = client.get(f"/api/v1/jobs?created_after={t_after}&created_before={t_before}")
        assert r_range.status_code == 200
        assert [x["id"] for x in r_range.json()["items"]] == [str(j2.id)]

        r_bad_range = client.get(f"/api/v1/jobs?created_after={t_before}&created_before={t_after}")
        assert r_bad_range.status_code == 422
        _assert_no_store(r_bad_range)
    finally:
        engine.dispose()

