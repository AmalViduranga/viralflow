"""End-to-end backend API, lifecycle, idempotency, lockout & sorting tests for VF-045."""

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
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.routes.auth import (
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
    FinalizeCancelledJobCommand,
    QueueActorContext,
    QueuePolicyConfig,
    RenewJobLeaseCommand,
    UpsertWorkerHeartbeatCommand,
    WorkerLeaseProof,
)
from app.jobs.exceptions import JobLeaseLostError
from app.jobs.lifecycle import FailureKind
from app.jobs.policies import (
    ChannelGenerationQuotaPolicy,
    DEFAULT_JOB_TYPE_REGISTRY,
    JobTypeSpec,
)
from app.jobs.repository import JobQueueRepository
from app.jobs.service import JobLifecycleService
from app.main import create_app
from app.models.audit_log import AuditLog
from app.models.channel import Channel, ChannelStatus
from app.models.channel_settings import ChannelSettings
from app.models.job import Job, JobStatus
from app.models.job_attempt import JobAttempt, JobAttemptStatus
from app.models.user import User
from app.models.worker_heartbeat import WorkerStatus

_BASE_NOW = datetime(2026, 12, 31, 10, 0, 0, tzinfo=UTC)
_TRUSTED_ORIGIN = "https://studio.viralflow.invalid"
_ADMIN_1_EMAIL = "vf045-admin1@example.invalid"
_ADMIN_2_EMAIL = "vf045-admin2@example.invalid"
_SYNTHETIC_PASSWORD = "Synthetic-VF045-Admin-Passphrase-1!"
_SYNTHETIC_CSRF_SECRET = "vf045-synthetic-csrf-secret-key-with-plenty-of-entropy-bytes"
_SYNTHETIC_PEPPER = "vf045-synthetic-hash-pepper-key-with-plenty-of-entropy-bytes"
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
    )


def _create_app(
    *,
    factory: sessionmaker[Session],
    clock: _MutableClock,
    settings: Settings,
) -> TestClient:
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
    return TestClient(app, base_url=_TRUSTED_ORIGIN)


def _seed_admin_and_channel(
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
        created_at=now,
        updated_at=now,
        activated_at=now if status_val == ChannelStatus.ACTIVE.value else None,
        version=1,
    )
    db.add(channel)
    db.flush()
    db.add(
        ChannelSettings(
            channel_id=channel.id,
            categories=["comedy_memes"],
            created_at=now,
            updated_at=now,
        )
    )
    db.commit()
    return user, channel


def _authenticate(client: TestClient, clock: _MutableClock, *, email: str) -> str:
    pre_csrf = client.get("/api/v1/auth/csrf").json()["csrf_token"]
    headers = {
        "Origin": _TRUSTED_ORIGIN,
        "Sec-Fetch-Site": "same-origin",
        CSRF_HEADER_NAME: pre_csrf,
    }
    assert (
        client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": _SYNTHETIC_PASSWORD},
            headers=headers,
        ).status_code
        == 200
    )
    enroll = client.post("/api/v1/auth/mfa/enroll", json={}, headers=headers)
    assert enroll.status_code == 200
    secret_b32 = enroll.json()["manual_entry_key"]
    code = generate_totp_code(secret_b32, step=totp_time_step(clock()))
    assert (
        client.post("/api/v1/auth/mfa/enroll/confirm", json={"code": code}, headers=headers).status_code
        == 200
    )
    return str(client.get("/api/v1/auth/csrf").json()["csrf_token"])


def _mut_headers(csrf: str, *, idempotency_key: str | None = None) -> dict[str, str]:
    headers = {
        "Origin": _TRUSTED_ORIGIN,
        "Sec-Fetch-Site": "same-origin",
        CSRF_HEADER_NAME: csrf,
    }
    if idempotency_key is not None:
        headers[IDEMPOTENCY_KEY_HEADER] = idempotency_key
    return headers


def test_e2e_mock_noop_and_pipeline_succeed_with_simulated_output_and_sorting() -> None:
    factory, _engine = _create_sqlite_factory()
    clock = _MutableClock()
    with factory() as db:
        _, ch = _seed_admin_and_channel(
            db, email=_ADMIN_1_EMAIL, slug="twistloop", display_name="TwistLoop"
        )

    settings = _make_settings(enable_mock_jobs=True)
    client = _create_app(factory=factory, clock=clock, settings=settings)
    csrf = _authenticate(client, clock, email=_ADMIN_1_EMAIL)

    # 1. Submit mock_noop (t=0)
    r1 = client.post(
        "/api/v1/jobs/mock",
        json={
            "channel_id": str(ch.id),
            "job_type": "mock_noop",
            "idempotency_key": "vf045-noop-1",
            "input_payload": {"label": "smoke-noop"},
        },
        headers=_mut_headers(csrf, idempotency_key="vf045-noop-1"),
    )
    assert r1.status_code == 201
    noop_id = uuid.UUID(r1.json()["job"]["id"])
    assert r1.json()["job"]["is_simulated"] is True

    # 2. Submit mock_pipeline_simulation succeed 60s later (verifies deterministic newest-first order)
    clock.advance(seconds=60)
    r2 = client.post(
        "/api/v1/jobs/mock",
        json={
            "channel_id": str(ch.id),
            "job_type": "mock_pipeline_simulation",
            "idempotency_key": "vf045-sim-1",
            "input_payload": {"scenario": "succeed", "step_delay_ms": 50, "label": "pipeline-ok"},
        },
        headers=_mut_headers(csrf, idempotency_key="vf045-sim-1"),
    )
    assert r2.status_code == 201
    sim_id = uuid.UUID(r2.json()["job"]["id"])

    # Verify deterministic created_at_desc & created_at_asc sorting via HTTP API.
    desc_items = client.get("/api/v1/jobs?sort=created_at_desc").json()["items"]
    assert [item["id"] for item in desc_items] == [str(sim_id), str(noop_id)]
    asc_items = client.get("/api/v1/jobs?sort=created_at_asc").json()["items"]
    assert [item["id"] for item in asc_items] == [str(noop_id), str(sim_id)]

    # Worker claims & completes both jobs cleanly.
    policy = settings.to_queue_policy_config()
    repo = JobQueueRepository(policy=policy, now_fn=clock)
    svc = JobLifecycleService(policy=policy, now_fn=clock)

    for expected_id, out_payload in (
        (noop_id, {"simulated": True, "job_type": "mock_noop", "status": "completed"}),
        (sim_id, {"simulated": True, "job_type": "mock_pipeline_simulation", "scenario": "succeed"}),
    ):
        with factory() as db:
            claimed = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="worker-e2e-1",
                    worker_name="vf-e2e-1",
                    supported_job_types=("mock_noop", "mock_pipeline_simulation"),
                ),
            )
            assert claimed is not None
            assert claimed.job_id == expected_id
            db.commit()
        with factory() as db:
            proof = WorkerLeaseProof(
                job_id=claimed.job_id, attempt_id=claimed.attempt_id, lease_token=claimed.lease_token
            )
            svc.renew_job_lease(
                db,
                RenewJobLeaseCommand(lease=proof, progress_percent=50, progress_message="Halfway"),
            )
            svc.complete_job(db, CompleteJobCommand(lease=proof, result_payload=out_payload))
            db.commit()

    detail = client.get(f"/api/v1/jobs/{sim_id}").json()
    assert detail["status"] == "completed"
    assert detail["progress_percent"] == 100
    assert detail["result_payload"]["simulated"] is True
    assert len(detail["attempts"]) == 1
    assert detail["attempts"][0]["status"] == "succeeded"
    _engine.dispose()


def test_e2e_transient_retry_permanent_fail_timeout_and_cooperative_cancel() -> None:
    factory, _engine = _create_sqlite_factory()
    clock = _MutableClock()
    with factory() as db:
        _, ch = _seed_admin_and_channel(
            db, email=_ADMIN_1_EMAIL, slug="twistloop", display_name="TwistLoop"
        )

    settings = _make_settings(enable_mock_jobs=True)
    client = _create_app(factory=factory, clock=clock, settings=settings)
    csrf = _authenticate(client, clock, email=_ADMIN_1_EMAIL)
    policy = settings.to_queue_policy_config()
    repo = JobQueueRepository(policy=policy, now_fn=clock)
    svc = JobLifecycleService(policy=policy, now_fn=clock, jitter_fn=lambda _lo, _hi: 1.0)

    # A. Transient fail on attempt 1 -> automatic retry -> succeed on attempt 2
    r_retry = client.post(
        "/api/v1/jobs/mock",
        json={
            "channel_id": str(ch.id),
            "job_type": "mock_pipeline_simulation",
            "idempotency_key": "vf045-transient-1",
            "max_attempts": 3,
            "input_payload": {"scenario": "transient_fail_then_succeed", "step_delay_ms": 0},
        },
        headers=_mut_headers(csrf, idempotency_key="vf045-transient-1"),
    )
    assert r_retry.status_code == 201
    transient_id = uuid.UUID(r_retry.json()["job"]["id"])

    with factory() as db:
        c1 = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="w1", worker_name="vf-1", supported_job_types=("mock_pipeline_simulation",)
            ),
        )
        assert c1 is not None and c1.attempt_number == 1
        db.commit()
    with factory() as db:
        res1 = svc.fail_job(
            db,
            FailJobCommand(
                lease=WorkerLeaseProof(c1.job_id, c1.attempt_id, c1.lease_token),
                error_code="mock_transient_failure",
                error_message="Simulated transient failure",
                failure_kind=FailureKind.TRANSIENT.value,
            ),
        )
        assert res1.status == JobStatus.RETRY_SCHEDULED.value
        db.commit()

    # Advance past backoff window and claim attempt 2 -> succeed.
    clock.advance(seconds=120)
    with factory() as db:
        c2 = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="w1", worker_name="vf-1", supported_job_types=("mock_pipeline_simulation",)
            ),
        )
        assert c2 is not None and c2.job_id == transient_id and c2.attempt_number == 2
        db.commit()
    with factory() as db:
        svc.complete_job(
            db,
            CompleteJobCommand(
                lease=WorkerLeaseProof(c2.job_id, c2.attempt_id, c2.lease_token),
                result_payload={"simulated": True, "scenario": "transient_fail_then_succeed"},
            ),
        )
        db.commit()

    detail_t = client.get(f"/api/v1/jobs/{transient_id}").json()
    assert detail_t["status"] == "completed"
    assert [a["status"] for a in detail_t["attempts"]] == ["retryable_failed", "succeeded"]

    # B. Permanent fail -> immediate failed -> manual retry deduplication
    r_perm = client.post(
        "/api/v1/jobs/mock",
        json={
            "channel_id": str(ch.id),
            "job_type": "mock_pipeline_simulation",
            "idempotency_key": "vf045-perm-1",
            "max_attempts": 3,
            "input_payload": {"scenario": "permanent_fail", "step_delay_ms": 0},
        },
        headers=_mut_headers(csrf, idempotency_key="vf045-perm-1"),
    )
    perm_id = uuid.UUID(r_perm.json()["job"]["id"])
    with factory() as db:
        cp = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="w1", worker_name="vf-1", supported_job_types=("mock_pipeline_simulation",)
            ),
        )
        assert cp is not None and cp.job_id == perm_id
        db.commit()
    with factory() as db:
        res_p = svc.fail_job(
            db,
            FailJobCommand(
                lease=WorkerLeaseProof(cp.job_id, cp.attempt_id, cp.lease_token),
                error_code="mock_permanent_failure",
                error_message="Simulated permanent failure",
                failure_kind=FailureKind.PERMANENT.value,
            ),
        )
        assert res_p.status == JobStatus.FAILED.value
        db.commit()

    perm_detail = client.get(f"/api/v1/jobs/{perm_id}").json()
    assert perm_detail["status"] == "failed"
    assert perm_detail["attempt_count"] == 1
    assert perm_detail["attempts"][0]["status"] == "permanent_failed"

    # Manual retry: 201 new -> 200 idempotent replay -> 409 active_retry_already_exists on distinct key
    retry_1 = client.post(
        f"/api/v1/jobs/{perm_id}/retry",
        json={"version": perm_detail["version"], "idempotency_key": "retry-key-1"},
        headers=_mut_headers(csrf, idempotency_key="retry-key-1"),
    )
    assert retry_1.status_code == 201
    assert retry_1.json()["idempotent_replay"] is False
    child_id = retry_1.json()["job"]["id"]
    assert retry_1.json()["job"]["retried_from_job_id"] == str(perm_id)

    retry_replay = client.post(
        f"/api/v1/jobs/{perm_id}/retry",
        json={"version": perm_detail["version"], "idempotency_key": "retry-key-1"},
        headers=_mut_headers(csrf, idempotency_key="retry-key-1"),
    )
    assert retry_replay.status_code == 200
    assert retry_replay.json()["idempotent_replay"] is True
    assert retry_replay.json()["job"]["id"] == child_id

    retry_dup_key = client.post(
        f"/api/v1/jobs/{perm_id}/retry",
        json={"version": perm_detail["version"], "idempotency_key": "retry-key-different"},
        headers=_mut_headers(csrf, idempotency_key="retry-key-different"),
    )
    assert retry_dup_key.status_code == 409
    assert retry_dup_key.json()["detail"]["code"] == "active_retry_already_exists"
    assert retry_dup_key.json()["detail"]["existing_retry_job_id"] == child_id

    # C. Cooperative cancel on running child job -> cancel_requested -> finalized cancelled
    with factory() as db:
        cc = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="w1", worker_name="vf-1", supported_job_types=("mock_pipeline_simulation",)
            ),
        )
        assert cc is not None and str(cc.job_id) == child_id
        db.commit()

    cancel_resp = client.post(
        f"/api/v1/jobs/{child_id}/cancel",
        json={"version": cc.version, "reason": "operator stop"},
        headers=_mut_headers(csrf),
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancel_requested"

    with factory() as db:
        proof_c = WorkerLeaseProof(cc.job_id, cc.attempt_id, cc.lease_token)
        hb = svc.renew_job_lease(db, RenewJobLeaseCommand(lease=proof_c))
        assert hb.cancel_requested is True
        final_c = svc.finalize_cancelled_job(db, FinalizeCancelledJobCommand(lease=proof_c))
        assert final_c.status == JobStatus.CANCELLED.value
        db.commit()

    cancelled_detail = client.get(f"/api/v1/jobs/{child_id}").json()
    assert cancelled_detail["status"] == "cancelled"
    assert cancelled_detail["attempts"][0]["status"] == "cancelled"
    _engine.dispose()


def test_e2e_idempotency_conflict_stale_lease_recovery_and_dual_worker_contention() -> None:
    factory, _engine = _create_sqlite_factory()
    clock = _MutableClock()
    with factory() as db:
        _, ch = _seed_admin_and_channel(
            db, email=_ADMIN_1_EMAIL, slug="twistloop", display_name="TwistLoop"
        )

    settings = _make_settings(enable_mock_jobs=True)
    client = _create_app(factory=factory, clock=clock, settings=settings)
    csrf = _authenticate(client, clock, email=_ADMIN_1_EMAIL)

    # 1. Identical key + identical payload -> 201 then 200 replay
    body = {
        "channel_id": str(ch.id),
        "job_type": "mock_pipeline_simulation",
        "idempotency_key": "vf045-idem-1",
        "input_payload": {"scenario": "succeed", "step_delay_ms": 100},
    }
    first = client.post("/api/v1/jobs/mock", json=body, headers=_mut_headers(csrf, idempotency_key="vf045-idem-1"))
    assert first.status_code == 201
    assert first.json()["idempotent_replay"] is False

    replay = client.post("/api/v1/jobs/mock", json=body, headers=_mut_headers(csrf, idempotency_key="vf045-idem-1"))
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["job"]["id"] == first.json()["job"]["id"]

    # 2. Same key + different payload -> 409 job_idempotency_conflict
    conflict_body = {
        "channel_id": str(ch.id),
        "job_type": "mock_pipeline_simulation",
        "idempotency_key": "vf045-idem-1",
        "input_payload": {"scenario": "permanent_fail", "step_delay_ms": 100},
    }
    conflict = client.post(
        "/api/v1/jobs/mock",
        json=conflict_body,
        headers=_mut_headers(csrf, idempotency_key="vf045-idem-1"),
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "job_idempotency_conflict"

    # 3. Dual-worker claim contention: strictly 1 worker wins
    policy = settings.to_queue_policy_config()
    repo = JobQueueRepository(policy=policy, now_fn=clock)
    svc = JobLifecycleService(policy=policy, now_fn=clock, jitter_fn=lambda _lo, _hi: 1.0)

    with factory() as db:
        win = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="w1",
                worker_name="vf-1",
                supported_job_types=("mock_pipeline_simulation",),
                lease_seconds=30,
            ),
        )
        assert win is not None
        db.commit()
    with factory() as db:
        lose = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="w2",
                worker_name="vf-2",
                supported_job_types=("mock_pipeline_simulation",),
                lease_seconds=30,
            ),
        )
        assert lose is None
        db.rollback()

    # 4. Simulate worker crash -> lease expires -> recovery sweep -> w2 completes; stale w1 fenced
    clock.advance(seconds=35)
    with factory() as db:
        rec = svc.recover_stale_leases(db, limit=20)
        assert rec.recovered_count == 1
        assert rec.items[0].attempt_outcome == JobAttemptStatus.LEASE_EXPIRED.value
        assert rec.items[0].new_status == JobStatus.RETRY_SCHEDULED.value
        db.commit()

    # Stale worker w1 late completion MUST be rejected with JobLeaseLostError
    with factory() as db:
        with pytest.raises(JobLeaseLostError):
            svc.complete_job(
                db,
                CompleteJobCommand(
                    lease=WorkerLeaseProof(win.job_id, win.attempt_id, win.lease_token),
                    result_payload={"simulated": True},
                ),
            )
        db.rollback()

    clock.advance(seconds=120)
    with factory() as db:
        c2 = repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="w2",
                worker_name="vf-2",
                supported_job_types=("mock_pipeline_simulation",),
            ),
        )
        assert c2 is not None and c2.attempt_number == 2
        db.commit()
    with factory() as db:
        svc.complete_job(
            db,
            CompleteJobCommand(
                lease=WorkerLeaseProof(c2.job_id, c2.attempt_id, c2.lease_token),
                result_payload={"simulated": True, "recovered": True},
            ),
        )
        db.commit()

    detail = client.get(f"/api/v1/jobs/{win.job_id}").json()
    assert detail["status"] == "completed"
    assert [a["status"] for a in detail["attempts"]] == ["lease_expired", "succeeded"]
    _engine.dispose()


def test_e2e_production_mock_lockout_cross_channel_isolation_validation_capacity_and_quota() -> None:
    # 1. Production config lockout
    with pytest.raises(ValidationError):
        _make_settings(app_env=AppEnvironment.PRODUCTION, enable_mock_jobs=True)

    factory, _engine = _create_sqlite_factory()
    clock = _MutableClock()
    with factory() as db:
        u1, ch1 = _seed_admin_and_channel(
            db, email=_ADMIN_1_EMAIL, slug="ch-one", display_name="Channel One"
        )
        _, ch2 = _seed_admin_and_channel(
            db, email=_ADMIN_2_EMAIL, slug="ch-two", display_name="Channel Two"
        )

    # Seed a previously queued + failed mock job while in dev/test mode first.
    dev_repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="development", enable_mock_jobs=True),
        now_fn=clock,
    )
    dev_svc = JobLifecycleService(
        policy=QueuePolicyConfig(app_env="development", enable_mock_jobs=True),
        now_fn=clock,
    )
    with factory() as db:
        queued_mock = dev_repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=u1.id, created_by_user_id=u1.id),
                channel_id=ch1.id,
                job_type="mock_noop",
                idempotency_key="pre-existing-queued-mock",
                input_payload={},
            ),
        ).job
        failed_mock = dev_repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=u1.id, created_by_user_id=u1.id),
                channel_id=ch1.id,
                job_type="mock_pipeline_simulation",
                idempotency_key="pre-existing-failed-mock",
                input_payload={"scenario": "permanent_fail", "step_delay_ms": 0},
            ),
        ).job
        db.commit()
    with factory() as db:
        c = dev_repo.claim_next_job(
            db,
            ClaimJobCommand(
                worker_id="dev-w",
                worker_name="dev-w",
                supported_job_types=("mock_pipeline_simulation",),
            ),
        )
        assert c is not None and c.job_id == failed_mock.id
        dev_svc.fail_job(
            db,
            FailJobCommand(
                lease=WorkerLeaseProof(c.job_id, c.attempt_id, c.lease_token),
                error_code="mock_permanent_failure",
                error_message="Permanent fail",
                failure_kind=FailureKind.PERMANENT.value,
            ),
        )
        dev_repo.upsert_worker_heartbeat(
            db,
            UpsertWorkerHeartbeatCommand(
                worker_id="w-busy",
                worker_name="vf-busy",
                status=WorkerStatus.BUSY.value,
                current_job_id=queued_mock.id,
                concurrency_limit=1,
                supported_job_types=("mock_noop",),
                runtime_metadata={},
                started_at=_BASE_NOW,
            ),
        )
        db.commit()

    # 2. Switch to PRODUCTION backend settings -> ALL mock paths fail closed!
    prod_settings = _make_settings(app_env=AppEnvironment.PRODUCTION, enable_mock_jobs=False)
    prod_client = _create_app(factory=factory, clock=clock, settings=prod_settings)
    prod_csrf = _authenticate(prod_client, clock, email=_ADMIN_1_EMAIL)

    summary_prod = prod_client.get("/api/v1/jobs/summary").json()
    assert summary_prod["mock_jobs_enabled"] is False

    blocked_mock = prod_client.post(
        "/api/v1/jobs/mock",
        json={
            "channel_id": str(ch1.id),
            "job_type": "mock_noop",
            "idempotency_key": "prod-should-fail",
            "input_payload": {},
        },
        headers=_mut_headers(prod_csrf, idempotency_key="prod-should-fail"),
    )
    assert blocked_mock.status_code == 403
    assert blocked_mock.json()["detail"]["code"] == "mock_jobs_disabled"

    # Retrying previously failed mock job in production MUST also return 403 mock_jobs_disabled!
    failed_detail = prod_client.get(f"/api/v1/jobs/{failed_mock.id}").json()
    blocked_retry = prod_client.post(
        f"/api/v1/jobs/{failed_mock.id}/retry",
        json={"version": failed_detail["version"]},
        headers=_mut_headers(prod_csrf),
    )
    assert blocked_retry.status_code == 403
    assert blocked_retry.json()["detail"]["code"] == "mock_jobs_disabled"

    # 3. Cross-channel ownership isolation: Admin 2 cannot see/enqueue/cancel/retry Admin 1's resources
    dev_settings = _make_settings(
        app_env=AppEnvironment.TESTING,
        enable_mock_jobs=True,
        max_queued_per_channel=2,
        max_queued_global=10,
        rate_limit_max=4,
    )
    admin2_client = _create_app(factory=factory, clock=clock, settings=dev_settings)
    admin2_csrf = _authenticate(admin2_client, clock, email=_ADMIN_2_EMAIL)

    # Admin 2 summary MUST mask Admin 1's current_job_id on worker heartbeats!
    s2 = admin2_client.get("/api/v1/jobs/summary").json()
    assert s2["workers"]["items"][0]["current_job_id"] is None

    assert (
        admin2_client.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch1.id),
                "job_type": "mock_noop",
                "idempotency_key": "cross-owner-1",
                "input_payload": {},
            },
            headers=_mut_headers(admin2_csrf, idempotency_key="cross-owner-1"),
        ).status_code
        == 404
    )
    assert admin2_client.get(f"/api/v1/jobs/{queued_mock.id}").status_code == 404

    # 4. Invalid scenario / malformed payload rejected 422 before queueing
    bad_payload_resp = admin2_client.post(
        "/api/v1/jobs/mock",
        json={
            "channel_id": str(ch2.id),
            "job_type": "mock_pipeline_simulation",
            "idempotency_key": "bad-scenario-1",
            "input_payload": {"scenario": "not_real", "step_delay_ms": 100},
        },
        headers=_mut_headers(admin2_csrf, idempotency_key="bad-scenario-1"),
    )
    assert bad_payload_resp.status_code == 422

    # 5. Capacity enforcement (max_queued_per_channel=2) and rate-limit enforcement (max=4)
    assert (
        admin2_client.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch2.id),
                "job_type": "mock_noop",
                "idempotency_key": "cap-1",
                "input_payload": {},
            },
            headers=_mut_headers(admin2_csrf, idempotency_key="cap-1"),
        ).status_code
        == 201
    )
    assert (
        admin2_client.post(
            "/api/v1/jobs/mock",
            json={
                "channel_id": str(ch2.id),
                "job_type": "mock_noop",
                "idempotency_key": "cap-2",
                "input_payload": {},
            },
            headers=_mut_headers(admin2_csrf, idempotency_key="cap-2"),
        ).status_code
        == 201
    )
    cap_err = admin2_client.post(
        "/api/v1/jobs/mock",
        json={
            "channel_id": str(ch2.id),
            "job_type": "mock_noop",
            "idempotency_key": "cap-3",
            "input_payload": {},
        },
        headers=_mut_headers(admin2_csrf, idempotency_key="cap-3"),
    )
    assert cap_err.status_code == 429 or cap_err.json()["detail"]["code"] == "channel_queue_limit_reached"

    # Next mutation triggers rate limit (rate_limit_max=4 already consumed: bad + cap1 + cap2 + cap3)
    rl_resp = admin2_client.post(
        "/api/v1/jobs/mock",
        json={
            "channel_id": str(ch2.id),
            "job_type": "mock_noop",
            "idempotency_key": "cap-4",
            "input_payload": {},
        },
        headers=_mut_headers(admin2_csrf, idempotency_key="cap-4"),
    )
    assert rl_resp.status_code == 429
    assert rl_resp.json()["detail"]["code"] == "rate_limited"
    assert int(rl_resp.headers["Retry-After"]) >= 1

    # 6. Zero real generation quota consumption verified directly against registry + quota hook
    class _SpyQuotaPolicy(ChannelGenerationQuotaPolicy):
        def __init__(self) -> None:
            self.real_quota_checks = 0

        def check_enqueue_allowed(
            self,
            db: Session,
            *,
            channel: Channel,
            settings: ChannelSettings | None,
            job_spec: JobTypeSpec,
            now_utc: datetime,
        ) -> None:
            if job_spec.counts_toward_daily_generation_quota:
                self.real_quota_checks += 1

    spy_quota = _SpyQuotaPolicy()
    for mock_type in ("mock_noop", "mock_pipeline_simulation"):
        spec = DEFAULT_JOB_TYPE_REGISTRY.get(mock_type)
        assert spec is not None
        assert spec.is_simulated is True
        assert spec.counts_toward_daily_generation_quota is False
    quota_repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="development", enable_mock_jobs=True),
        quota_policy=spy_quota,
        now_fn=clock,
    )
    with factory() as db:
        quota_repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=u1.id, created_by_user_id=u1.id),
                channel_id=ch1.id,
                job_type="mock_noop",
                idempotency_key="zero-quota-check",
                input_payload={},
            ),
        )
        db.commit()
    assert spy_quota.real_quota_checks == 0
    _engine.dispose()
