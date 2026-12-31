"""Comprehensive offline unit and structural tests for VF-039 background job queue.

IMPORTANT VERIFICATION BOUNDARY:
These offline tests validate FastAPI independence, request/payload validation,
deterministic SHA-256 request fingerprinting, idempotency, capacity & fairness
policies, claiming state transitions, owner-scoped read sanitization, and
transaction rollback behavior using an in-memory SQLite database. They DO NOT
prove real PostgreSQL 17 row-level locking, advisory locking, ``SKIP LOCKED``,
or ``clock_timestamp()`` concurrency guarantees, which are verified separately
against a real disposable PostgreSQL 17 container in
``backend/scripts/verify_ci_job_queue_concurrency.py`` (GitHub Actions CI).
"""

from __future__ import annotations

import ast
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from unittest.mock import patch
import uuid

from pydantic import BaseModel, ConfigDict
import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import BACKEND_DIR
from app.jobs import (
    ChannelDailyQuotaExceededError,
    ChannelQueueLimitReachedError,
    ClaimJobCommand,
    ClaimedJob,
    DEFAULT_JOB_TYPE_REGISTRY,
    EnqueueJobCommand,
    GlobalQueueCapacityExceededError,
    InvalidClaimRequestError,
    InvalidQueueConfigurationError,
    JobAttemptSummary,
    JobChannelArchivedError,
    JobChannelNotFoundError,
    JobDetail,
    JobIdempotencyConflictError,
    JobListFilters,
    JobNotFoundError,
    JobPayloadTooLargeError,
    JobQueueRepository,
    JobQueueStorageUnavailableError,
    JobSummary,
    JobTypeRegistry,
    JobTypeSpec,
    JobValidationError,
    MockJobsDisabledError,
    QueueActorContext,
    QueuePolicyConfig,
    UnsupportedJobTypeError,
    UpsertWorkerHeartbeatCommand,
    WorkerFleetSummary,
    WorkerHeartbeatSummary,
    channel_claim_lock_key,
    compute_request_fingerprint,
    evaluate_worker_liveness,
    validate_and_canonicalize_json_object,
)
from app.models.audit_log import AuditLog
from app.models.channel import Channel, ChannelStatus
from app.models.channel_settings import ChannelSettings
from app.models.job import Job, JobStatus
from app.models.job_attempt import JobAttempt, JobAttemptStatus
from app.models.user import User
from app.models.worker_heartbeat import WorkerHeartbeat, WorkerStatus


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


class _DummyGenerationPayload(BaseModel):
    """Test-only non-mock payload schema for testing production and quota paths."""

    model_config = ConfigDict(extra="forbid")

    topic: str
    count: int = 1
    meta: dict[str, object] | None = None


def _build_test_registry() -> JobTypeRegistry:
    return JobTypeRegistry(
        {
            "mock_noop": DEFAULT_JOB_TYPE_REGISTRY.get("mock_noop"),  # type: ignore[dict-item]
            "mock_pipeline_simulation": DEFAULT_JOB_TYPE_REGISTRY.get(
                "mock_pipeline_simulation"
            ),  # type: ignore[dict-item]
            "test_script_generate": JobTypeSpec(
                job_type="test_script_generate",
                payload_model=_DummyGenerationPayload,
                is_simulated=False,
                counts_toward_daily_generation_quota=True,
                max_attempts_cap=5,
                max_timeout_seconds_cap=600,
            ),
        }
    )


def _create_sqlite_queue_session_factory() -> tuple[object, sessionmaker[Session]]:
    """Create an in-memory SQLite schema matching ORM models for offline VF-039 tests."""
    engine = create_engine("sqlite:///:memory:")
    event.listen(
        engine,
        "connect",
        lambda dbapi_conn, _record: dbapi_conn.execute("PRAGMA foreign_keys = ON"),
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE users (
                    id CHAR(32) PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    is_active BOOLEAN NOT NULL DEFAULT 1,
                    last_login_at DATETIME,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE channels (
                    id CHAR(32) PRIMARY KEY,
                    owner_id CHAR(32) NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                    slug TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'draft',
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    description TEXT,
                    branding_config JSON NOT NULL DEFAULT '{}',
                    activated_at DATETIME,
                    paused_at DATETIME,
                    archived_at DATETIME,
                    version INTEGER NOT NULL DEFAULT 1
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE channel_settings (
                    channel_id CHAR(32) PRIMARY KEY REFERENCES channels(id) ON DELETE RESTRICT,
                    language TEXT NOT NULL DEFAULT 'en',
                    timezone TEXT NOT NULL DEFAULT 'Asia/Colombo',
                    categories JSON NOT NULL,
                    daily_target INTEGER NOT NULL DEFAULT 2,
                    time_windows JSON NOT NULL DEFAULT '[]',
                    retention_hours INTEGER NOT NULL DEFAULT 24,
                    auto_publish BOOLEAN NOT NULL DEFAULT 0,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    target_regions JSON NOT NULL DEFAULT '["US"]',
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
        )
        conn.execute(
            text(
                """
                CREATE TABLE audit_logs (
                    id CHAR(32) PRIMARY KEY,
                    actor_id CHAR(32) REFERENCES users(id) ON DELETE RESTRICT,
                    channel_id CHAR(32) REFERENCES channels(id) ON DELETE RESTRICT,
                    action TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_id CHAR(32),
                    details JSON NOT NULL DEFAULT '{}',
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE jobs (
                    id CHAR(32) PRIMARY KEY,
                    channel_id CHAR(32) NOT NULL REFERENCES channels(id) ON DELETE RESTRICT,
                    created_by_user_id CHAR(32) REFERENCES users(id) ON DELETE RESTRICT,
                    retried_from_job_id CHAR(32),
                    job_type TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    priority INTEGER NOT NULL DEFAULT 50,
                    idempotency_key TEXT NOT NULL,
                    request_fingerprint TEXT NOT NULL,
                    input_payload JSON NOT NULL DEFAULT '{}',
                    result_payload JSON,
                    progress_percent INTEGER NOT NULL DEFAULT 0,
                    progress_message TEXT,
                    scheduled_for DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    expires_at DATETIME,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    timeout_seconds INTEGER NOT NULL DEFAULT 300,
                    locked_by TEXT,
                    lease_token CHAR(32),
                    lease_expires_at DATETIME,
                    execution_deadline_at DATETIME,
                    last_heartbeat_at DATETIME,
                    last_error_code TEXT,
                    last_error_message TEXT,
                    cancel_requested_at DATETIME,
                    cancel_requested_by CHAR(32) REFERENCES users(id) ON DELETE RESTRICT,
                    cancel_reason TEXT,
                    started_at DATETIME,
                    completed_at DATETIME,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    version INTEGER NOT NULL DEFAULT 1,
                    UNIQUE (channel_id, id),
                    UNIQUE (channel_id, idempotency_key)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE job_attempts (
                    id CHAR(32) PRIMARY KEY,
                    job_id CHAR(32) NOT NULL,
                    channel_id CHAR(32) NOT NULL,
                    attempt_number INTEGER NOT NULL,
                    worker_id TEXT NOT NULL,
                    worker_name TEXT NOT NULL,
                    lease_token CHAR(32) NOT NULL,
                    status TEXT NOT NULL DEFAULT 'running',
                    started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    finished_at DATETIME,
                    duration_ms INTEGER,
                    error_code TEXT,
                    error_message TEXT,
                    retryable BOOLEAN,
                    result_summary JSON,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (job_id, attempt_number),
                    UNIQUE (job_id, lease_token),
                    FOREIGN KEY (channel_id, job_id)
                        REFERENCES jobs(channel_id, id) ON DELETE RESTRICT
                )
                """
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX ux_job_attempts_one_running_per_job "
                "ON job_attempts (job_id) WHERE status = 'running'"
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE worker_heartbeats (
                    worker_id TEXT PRIMARY KEY,
                    worker_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'idle',
                    current_job_id CHAR(32) REFERENCES jobs(id) ON DELETE SET NULL,
                    concurrency_limit INTEGER NOT NULL DEFAULT 1,
                    supported_job_types JSON NOT NULL DEFAULT '[]',
                    runtime_metadata JSON NOT NULL DEFAULT '{}',
                    started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    last_heartbeat_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )

    return engine, sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _seed_owner_and_channel(
    db: Session,
    *,
    email: str = "admin@example.invalid",
    slug: str = "twistloop",
    display_name: str = "TwistLoop",
    status: str = ChannelStatus.ACTIVE.value,
    now: datetime | None = None,
) -> tuple[User, Channel]:
    ts = now or datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    existing_user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if existing_user is None:
        user = User(
            id=uuid.uuid4(),
            email=email,
            password_hash="synthetic-argon2id-hash",
            is_active=True,
            created_at=ts,
            updated_at=ts,
        )
        db.add(user)
        db.flush()
    else:
        user = existing_user

    channel = Channel(
        id=uuid.uuid4(),
        owner_id=user.id,
        slug=slug,
        display_name=display_name,
        status=status,
        activated_at=ts if status == ChannelStatus.ACTIVE.value else None,
        paused_at=ts if status == ChannelStatus.PAUSED.value else None,
        archived_at=ts if status == ChannelStatus.ARCHIVED.value else None,
        created_at=ts,
        updated_at=ts,
        version=1,
    )
    db.add(channel)
    db.flush()
    return user, channel


# ---------------------------------------------------------------------------
# Architecture & FastAPI-Independence Checks
# ---------------------------------------------------------------------------


def test_app_jobs_package_is_strictly_fastapi_and_auth_independent() -> None:
    """Every module under backend/app/jobs/ avoids FastAPI, Starlette, API, auth, and sys.path hacks."""
    jobs_dir = BACKEND_DIR / "app" / "jobs"
    py_files = sorted(jobs_dir.glob("*.py"))
    assert len(py_files) >= 5
    forbidden_prefixes = ("fastapi", "starlette", "uvicorn", "app.api", "app.auth", "app.main")

    for py_file in py_files:
        source = py_file.read_text(encoding="utf-8")
        assert "sys.path" not in source
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(forbidden_prefixes), (
                        f"{py_file.name} imports forbidden module {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                assert not node.module.startswith(forbidden_prefixes), (
                    f"{py_file.name} imports from forbidden module {node.module}"
                )


def test_policy_config_validation_and_deterministic_advisory_key() -> None:
    """QueuePolicyConfig enforces production mock prohibition and valid bounds."""
    with pytest.raises(InvalidQueueConfigurationError, match="enable_mock_jobs"):
        QueuePolicyConfig(app_env="production", enable_mock_jobs=True)
    with pytest.raises(InvalidQueueConfigurationError, match="app_env"):
        QueuePolicyConfig(app_env="staging")
    with pytest.raises(InvalidQueueConfigurationError, match="max_queued_global"):
        QueuePolicyConfig(max_queued_per_channel=30, max_queued_global=20)
    with pytest.raises(InvalidQueueConfigurationError, match="default_lease_seconds"):
        QueuePolicyConfig(default_lease_seconds=2)

    cid = uuid.UUID("11111111-2222-3333-4444-555555555555")
    k1 = channel_claim_lock_key(cid)
    k2 = channel_claim_lock_key(cid)
    assert k1 == k2
    assert -(2**63) <= k1 < 2**63


# ---------------------------------------------------------------------------
# A. Enqueue Validation & Payload Safety
# ---------------------------------------------------------------------------


def test_enqueue_valid_job_creates_logical_job_and_sanitized_audit_without_attempt() -> None:
    """Valid enqueue persists queued job + sanitized audit event and zero attempts."""
    engine, factory = _create_sqlite_queue_session_factory()
    fixed_now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="development", enable_mock_jobs=True),
        now_fn=lambda: fixed_now,
    )
    try:
        with factory() as db:
            user, channel = _seed_owner_and_channel(db, now=fixed_now)
            res = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=user.id),
                    channel_id=channel.id,
                    job_type="mock_pipeline_simulation",
                    idempotency_key="mock-001",
                    input_payload={"scenario": "succeed", "step_delay_ms": 150, "label": "සිංහල 🎬"},
                    priority=70,
                    max_attempts=3,
                    timeout_seconds=60,
                ),
            )
            db.commit()

            assert res.idempotent_replay is False
            assert res.channel_status_warning is None
            assert res.job.status == JobStatus.QUEUED.value
            assert res.job.attempt_count == 0
            assert res.job.version == 1
            assert res.job.is_simulated is True

            # Zero attempts created at enqueue time.
            assert db.execute(select(JobAttempt)).scalars().all() == []

            # Exactly one sanitized job.enqueued audit record without raw payload.
            audits = db.execute(select(AuditLog)).scalars().all()
            assert len(audits) == 1
            assert audits[0].action == "job.enqueued"
            assert audits[0].entity_type == "job"
            assert audits[0].entity_id == res.job.id
            assert audits[0].actor_id == user.id
            assert "input_payload" not in audits[0].details
            assert "සිංහල" not in str(audits[0].details)
    finally:
        engine.dispose()


def test_enqueue_channel_ownership_and_lifecycle_policies() -> None:
    """Rejects missing, foreign, and archived channels; warns on draft and paused channels."""
    engine, factory = _create_sqlite_queue_session_factory()
    fixed_now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="development", enable_mock_jobs=True),
        now_fn=lambda: fixed_now,
    )
    try:
        with factory() as db:
            owner1, ch_archived = _seed_owner_and_channel(
                db, email="o1@example.invalid", slug="ch-arch", status=ChannelStatus.ARCHIVED.value, now=fixed_now
            )
            _, ch_paused = _seed_owner_and_channel(
                db, email="o1@example.invalid", slug="ch-paused", status=ChannelStatus.PAUSED.value, now=fixed_now
            )
            _, ch_draft = _seed_owner_and_channel(
                db, email="o1@example.invalid", slug="ch-draft", status=ChannelStatus.DRAFT.value, now=fixed_now
            )
            owner2, ch_foreign = _seed_owner_and_channel(
                db, email="o2@example.invalid", slug="ch-other", status=ChannelStatus.ACTIVE.value, now=fixed_now
            )
            db.commit()

            # Missing channel -> 404
            with pytest.raises(JobChannelNotFoundError):
                repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=QueueActorContext(owner_id=owner1.id),
                        channel_id=uuid.uuid4(),
                        job_type="mock_noop",
                        idempotency_key="missing-ch",
                    ),
                )

            # Foreign channel -> 404 (no existence leakage)
            with pytest.raises(JobChannelNotFoundError):
                repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=QueueActorContext(owner_id=owner1.id),
                        channel_id=ch_foreign.id,
                        job_type="mock_noop",
                        idempotency_key="foreign-ch",
                    ),
                )
            assert owner2.id != owner1.id

            # Archived channel -> 409
            with pytest.raises(JobChannelArchivedError):
                repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=QueueActorContext(owner_id=owner1.id),
                        channel_id=ch_archived.id,
                        job_type="mock_noop",
                        idempotency_key="arch-ch",
                    ),
                )

            # Paused & draft channels enqueue with explicit warning (stay unclaimed until active).
            r_paused = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner1.id),
                    channel_id=ch_paused.id,
                    job_type="mock_noop",
                    idempotency_key="paused-ch",
                ),
            )
            assert r_paused.channel_status_warning is not None
            assert "paused" in r_paused.channel_status_warning.lower()

            r_draft = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner1.id),
                    channel_id=ch_draft.id,
                    job_type="mock_noop",
                    idempotency_key="draft-ch",
                ),
            )
            assert r_draft.channel_status_warning is not None
            assert "draft" in r_draft.channel_status_warning.lower()
            db.commit()
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("bad_payload", "expected_exc"),
    [
        (["not", "an", "object"], JobValidationError),
        ({"x": float("nan")}, JobValidationError),
        ({"x": float("inf")}, JobValidationError),
        ({"x": float("-inf")}, JobValidationError),
        ({"x": 10**20}, JobValidationError),
        ({"x": 1e100}, JobValidationError),
        ({"x": 1e-20}, JobValidationError),
        ({"x": "bad\x00nul"}, JobValidationError),
        ({"password": "never-allow"}, JobValidationError),
        ({"nested": {"api_key": "never-allow"}}, JobValidationError),
        ({"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": {"i": 1}}}}}}}}}, JobValidationError),
        ({"arr": [0] * 501}, JobValidationError),
        ({"big": "a" * 16_400}, JobPayloadTooLargeError),
        ({"unicode_big": "🎬" * 4_200}, JobPayloadTooLargeError),
    ],
)
def test_payload_validator_rejects_unsafe_oversized_and_extreme_numeric_inputs(
    bad_payload: object,
    expected_exc: type[Exception],
) -> None:
    """Universal JSON safety validator rejects non-finite, extreme numeric, secret, deep, and oversized inputs."""
    with pytest.raises(expected_exc):
        validate_and_canonicalize_json_object(bad_payload)


def test_payload_validator_accepts_sinhala_emoji_and_nested_boundary_objects() -> None:
    """Valid Sinhala/emoji UTF-8 objects within 16 KiB compact & 24 KiB PG text pass cleanly."""
    payload = {"title": "සිංහල කතාව 🎬🔥", "nested": {"tags": ["comedy", "ලංකාව"], "score": 99.5}}
    canonical = validate_and_canonicalize_json_object(payload)
    assert canonical == payload


def test_enqueue_validation_errors_and_production_mock_blocks() -> None:
    """Validates job_type allowlist, extra fields, bounds, schedules, and mock gates."""
    engine, factory = _create_sqlite_queue_session_factory()
    fixed_now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    dev_repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="development", enable_mock_jobs=True),
        registry=_build_test_registry(),
        now_fn=lambda: fixed_now,
    )
    prod_repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="production", enable_mock_jobs=False),
        registry=_build_test_registry(),
        now_fn=lambda: fixed_now,
    )
    try:
        with factory() as db:
            user, channel = _seed_owner_and_channel(db, now=fixed_now)
            db.commit()
            actor = QueueActorContext(owner_id=user.id)

            # Production rejects mock_* submissions with 403 MockJobsDisabledError.
            with pytest.raises(MockJobsDisabledError):
                prod_repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=actor,
                        channel_id=channel.id,
                        job_type="mock_noop",
                        idempotency_key="prod-mock",
                    ),
                )

            # Unknown job type -> UnsupportedJobTypeError
            with pytest.raises(UnsupportedJobTypeError):
                dev_repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=actor,
                        channel_id=channel.id,
                        job_type="arbitrary_shell_exec",
                        idempotency_key="bad-type",
                    ),
                )

            # Unknown payload field (extra="forbid") -> JobValidationError
            with pytest.raises(JobValidationError):
                dev_repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=actor,
                        channel_id=channel.id,
                        job_type="mock_noop",
                        idempotency_key="bad-extra",
                        input_payload={"unexpected_cmd": "rm -rf /"},
                    ),
                )

            # Priority / timeout / max_attempts / expires_at / idempotency_key bounds.
            with pytest.raises(JobValidationError):
                dev_repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=actor,
                        channel_id=channel.id,
                        job_type="mock_noop",
                        idempotency_key="bad-prio",
                        priority=101,
                    ),
                )
            with pytest.raises(JobValidationError):
                dev_repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=actor,
                        channel_id=channel.id,
                        job_type="mock_noop",
                        idempotency_key="bad-to",
                        timeout_seconds=4,
                    ),
                )
            with pytest.raises(JobValidationError):
                dev_repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=actor,
                        channel_id=channel.id,
                        job_type="mock_noop",
                        idempotency_key="bad-exp",
                        expires_at=fixed_now - timedelta(seconds=1),
                    ),
                )
            with pytest.raises(JobValidationError):
                dev_repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=actor,
                        channel_id=channel.id,
                        job_type="mock_noop",
                        idempotency_key="bad key with space",
                    ),
                )
            with pytest.raises(JobValidationError):
                dev_repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=actor,
                        channel_id=channel.id,
                        job_type="mock_noop",
                        idempotency_key="bad-sched-exp",
                        scheduled_for=fixed_now + timedelta(minutes=10),
                        expires_at=fixed_now + timedelta(minutes=5),
                    ),
                )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# B. Idempotency & Deterministic Request Fingerprinting
# ---------------------------------------------------------------------------


def test_request_fingerprint_is_stable_across_key_order_tz_offsets_and_server_clock() -> None:
    """Equivalent JSON key order, UTC offsets, and immediate retries hash identically."""
    cid = uuid.uuid4()
    utc_dt = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    colombo_dt = datetime(2026, 12, 30, 17, 30, 0, tzinfo=UTC) - timedelta(hours=5, minutes=30)
    from datetime import timezone
    colombo_offset_dt = datetime(2026, 12, 30, 17, 30, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert colombo_dt == utc_dt

    fp1 = compute_request_fingerprint(
        channel_id=cid,
        job_type="mock_pipeline_simulation",
        canonical_input_payload={"scenario": "succeed", "step_delay_ms": 200},
        retried_from_job_id=None,
        priority=50,
        max_attempts=3,
        timeout_seconds=60,
        scheduled_for=utc_dt,
        expires_at=None,
    )
    fp2 = compute_request_fingerprint(
        channel_id=cid,
        job_type="mock_pipeline_simulation",
        canonical_input_payload={"step_delay_ms": 200, "scenario": "succeed"},
        retried_from_job_id=None,
        priority=50,
        max_attempts=3,
        timeout_seconds=60,
        scheduled_for=colombo_offset_dt,
        expires_at=None,
    )
    assert fp1 == fp2
    assert len(fp1) == 64


def test_idempotency_replay_conflict_channel_isolation_and_full_capacity_replay() -> None:
    """Equivalent replay returns same job without extra audit/quota even at full capacity."""
    engine, factory = _create_sqlite_queue_session_factory()
    clock = [datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)]
    quota_calls: list[uuid.UUID] = []

    class _CountingQuota:
        def check_enqueue_allowed(self, db, *, channel, settings, job_spec, now_utc) -> None:
            quota_calls.append(channel.id)

    repo = JobQueueRepository(
        policy=QueuePolicyConfig(
            app_env="development",
            enable_mock_jobs=True,
            max_queued_per_channel=1,
            max_queued_global=10,
        ),
        registry=_build_test_registry(),
        quota_policy=_CountingQuota(),
        now_fn=lambda: clock[0],
    )
    try:
        with factory() as db:
            user, ch1 = _seed_owner_and_channel(db, slug="ch-one", now=clock[0])
            _, ch2 = _seed_owner_and_channel(db, slug="ch-two", now=clock[0])
            db.commit()
            actor = QueueActorContext(owner_id=user.id)

            # First submission fills ch1 (capacity = 1).
            first = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor,
                    channel_id=ch1.id,
                    job_type="test_script_generate",
                    idempotency_key="shared-key",
                    input_payload={"topic": "AI", "count": 1},
                ),
            )
            db.commit()
            assert first.idempotent_replay is False
            assert len(quota_calls) == 1

            # Advance clock 10 seconds: identical immediate replay MUST succeed even though ch1 is full!
            clock[0] = clock[0] + timedelta(seconds=10)
            replay = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor,
                    channel_id=ch1.id,
                    job_type="test_script_generate",
                    idempotency_key="shared-key",
                    input_payload={"topic": "AI"},  # implicit default count=1 normalizes identically!
                ),
            )
            db.commit()
            assert replay.idempotent_replay is True
            assert replay.job.id == first.job.id
            assert len(quota_calls) == 1  # No double quota consumption!
            assert len(db.execute(select(AuditLog)).scalars().all()) == 1  # No duplicate audit!

            # Reusing same key with different payload -> 409 JobIdempotencyConflictError!
            with pytest.raises(JobIdempotencyConflictError):
                repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=actor,
                        channel_id=ch1.id,
                        job_type="test_script_generate",
                        idempotency_key="shared-key",
                        input_payload={"topic": "Different Topic"},
                    ),
                )

            # New key on full ch1 -> 429 ChannelQueueLimitReachedError!
            with pytest.raises(ChannelQueueLimitReachedError):
                repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=actor,
                        channel_id=ch1.id,
                        job_type="test_script_generate",
                        idempotency_key="new-key-over-cap",
                        input_payload={"topic": "Overflow"},
                    ),
                )

            # Same idempotency_key on ch2 is independent and succeeds!
            other_ch = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor,
                    channel_id=ch2.id,
                    job_type="test_script_generate",
                    idempotency_key="shared-key",
                    input_payload={"topic": "Other Channel"},
                ),
            )
            db.commit()
            assert other_ch.idempotent_replay is False
            assert other_ch.job.id != first.job.id
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# C, D, E. Claim Eligibility, Transitions, Lease Clamping, Fairness & Capacity
# ---------------------------------------------------------------------------


def test_claim_eligibility_exclusions_and_worker_validation() -> None:
    """claim_next_job skips ineligible jobs/channels and validates worker identity."""
    engine, factory = _create_sqlite_queue_session_factory()
    base_now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    clock = [base_now]
    dev_repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="development", enable_mock_jobs=True),
        registry=_build_test_registry(),
        now_fn=lambda: clock[0],
    )
    prod_repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="production", enable_mock_jobs=False),
        registry=_build_test_registry(),
        now_fn=lambda: clock[0],
    )
    try:
        with factory() as db:
            user, ch_active = _seed_owner_and_channel(db, slug="ch-act", status=ChannelStatus.ACTIVE.value, now=base_now)
            _, ch_paused = _seed_owner_and_channel(db, slug="ch-pau", status=ChannelStatus.PAUSED.value, now=base_now)
            _, ch_draft = _seed_owner_and_channel(db, slug="ch-dra", status=ChannelStatus.DRAFT.value, now=base_now)
            db.commit()
            actor = QueueActorContext(owner_id=user.id)

            # Empty queue returns None.
            assert (
                dev_repo.claim_next_job(
                    db,
                    ClaimJobCommand(
                        worker_id="w-1",
                        worker_name="worker-1",
                        supported_job_types=("mock_noop",),
                    ),
                )
                is None
            )

            # Invalid claim requests fail cleanly.
            with pytest.raises(InvalidClaimRequestError):
                dev_repo.claim_next_job(
                    db,
                    ClaimJobCommand(worker_id="bad id", worker_name="w", supported_job_types=("mock_noop",)),
                )
            with pytest.raises(InvalidClaimRequestError):
                dev_repo.claim_next_job(
                    db,
                    ClaimJobCommand(worker_id="w-1", worker_name="w", supported_job_types=()),
                )
            with pytest.raises(InvalidClaimRequestError):
                dev_repo.claim_next_job(
                    db,
                    ClaimJobCommand(
                        worker_id="w-1", worker_name="w", supported_job_types=("mock_noop",), lease_seconds=2
                    ),
                )

            # Enqueue: paused channel, draft channel, future scheduled, soon-expiring mock job.
            dev_repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor, channel_id=ch_paused.id, job_type="mock_noop", idempotency_key="p1"
                ),
            )
            dev_repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor, channel_id=ch_draft.id, job_type="mock_noop", idempotency_key="d1"
                ),
            )
            dev_repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor,
                    channel_id=ch_active.id,
                    job_type="mock_noop",
                    idempotency_key="future-1",
                    scheduled_for=base_now + timedelta(minutes=10),
                ),
            )
            expiring = dev_repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor,
                    channel_id=ch_active.id,
                    job_type="mock_noop",
                    idempotency_key="exp-1",
                    expires_at=base_now + timedelta(seconds=30),
                ),
            )
            # Also enqueue a due mock job on active channel (to test production exclusion).
            due_mock = dev_repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor,
                    channel_id=ch_active.id,
                    job_type="mock_noop",
                    idempotency_key="due-mock",
                    timeout_seconds=15,
                ),
            )
            db.commit()

            # Advance clock past expiring job's expires_at -> expired job skipped!
            clock[0] = base_now + timedelta(seconds=45)

            # Production repository MUST NEVER claim previously queued mock_* jobs!
            assert (
                prod_repo.claim_next_job(
                    db,
                    ClaimJobCommand(
                        worker_id="w-prod",
                        worker_name="worker-prod",
                        supported_job_types=("mock_noop", "test_script_generate"),
                    ),
                )
                is None
            )

            # Unsupported job type returns None.
            assert (
                dev_repo.claim_next_job(
                    db,
                    ClaimJobCommand(
                        worker_id="w-1",
                        worker_name="worker-1",
                        supported_job_types=("test_script_generate",),
                    ),
                )
                is None
            )

            # Dev worker claims ONLY due_mock; lease_expires_at is clamped to 15s timeout!
            claimed = dev_repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="w-local-1",
                    worker_name="viralflow-worker-local",
                    supported_job_types=("mock_noop",),
                    lease_seconds=90,
                ),
            )
            db.commit()

            assert isinstance(claimed, ClaimedJob)
            assert claimed.job_id == due_mock.job.id
            assert claimed.job_id != expiring.job.id
            assert claimed.attempt_number == 1
            assert claimed.version == 2
            assert claimed.execution_deadline_at == clock[0] + timedelta(seconds=15)
            # Short timeout clamps lease_expires_at <= execution_deadline_at!
            assert claimed.lease_expires_at == claimed.execution_deadline_at
            # Safe ClaimedJob.__repr__ omits lease_token.
            assert str(claimed.lease_token) not in repr(claimed)

            # Persisted attempt matches job lease_token exactly.
            persisted_attempt = db.execute(
                select(JobAttempt).where(JobAttempt.id == claimed.attempt_id)
            ).scalar_one()
            persisted_job = db.execute(select(Job).where(Job.id == claimed.job_id)).scalar_one()
            assert persisted_job.status == JobStatus.RUNNING.value
            assert persisted_job.lease_token == claimed.lease_token
            assert persisted_attempt.lease_token == claimed.lease_token
            assert persisted_attempt.status == JobAttemptStatus.RUNNING.value
            assert persisted_attempt.worker_name == "viralflow-worker-local"
    finally:
        engine.dispose()


def test_priority_aging_per_channel_active_cap_and_global_capacity() -> None:
    """Priority aging prevents starvation, busy channels are excluded, and global cap holds."""
    engine, factory = _create_sqlite_queue_session_factory()
    t0 = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    clock = [t0]
    repo = JobQueueRepository(
        policy=QueuePolicyConfig(
            app_env="development",
            enable_mock_jobs=True,
            max_queued_per_channel=3,
            max_queued_global=4,
            max_active_per_channel=1,
            priority_aging_step_seconds=300,
        ),
        now_fn=lambda: clock[0],
    )
    try:
        with factory() as db:
            user, ch1 = _seed_owner_and_channel(db, slug="ch-fast", now=t0)
            _, ch2 = _seed_owner_and_channel(db, slug="ch-low", now=t0)
            db.commit()
            actor = QueueActorContext(owner_id=user.id)

            # Enqueue low-priority job (priority 40) on ch2 at t0.
            j_low = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor, channel_id=ch2.id, job_type="mock_noop", idempotency_key="low-1", priority=40
                ),
            )
            # Advance 60 minutes (+12 effective priority -> effective 52) and enqueue priority 50 jobs on ch1.
            clock[0] = t0 + timedelta(minutes=60)
            j_high_1 = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor, channel_id=ch1.id, job_type="mock_noop", idempotency_key="h-1", priority=50
                ),
            )
            clock[0] = t0 + timedelta(minutes=60, seconds=1)
            j_high_2 = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor, channel_id=ch1.id, job_type="mock_noop", idempotency_key="h-2", priority=50
                ),
            )
            # 4th job hits global cap = 4.
            repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor, channel_id=ch2.id, job_type="mock_noop", idempotency_key="low-2", priority=10
                ),
            )
            db.commit()

            # 5th job across any channel hits GlobalQueueCapacityExceededError (429)!
            with pytest.raises(GlobalQueueCapacityExceededError):
                repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=actor, channel_id=ch1.id, job_type="mock_noop", idempotency_key="global-over", priority=90
                    ),
                )

            # Claim #1: aged j_low (effective 52) beats fresh j_high_1 (effective 50)!
            c1 = repo.claim_next_job(
                db, ClaimJobCommand(worker_id="w-1", worker_name="w1", supported_job_types=("mock_noop",))
            )
            db.commit()
            assert c1 is not None and c1.job_id == j_low.job.id

            # Claim #2: ch2 is now busy (active cap = 1), so ch1's j_high_1 is claimed!
            c2 = repo.claim_next_job(
                db, ClaimJobCommand(worker_id="w-2", worker_name="w2", supported_job_types=("mock_noop",))
            )
            db.commit()
            assert c2 is not None and c2.job_id == j_high_1.job.id

            # Claim #3: BOTH ch1 and ch2 have 1 active job -> returns None despite j_high_2 & low-2 queued!
            assert (
                repo.claim_next_job(
                    db, ClaimJobCommand(worker_id="w-3", worker_name="w3", supported_job_types=("mock_noop",))
                )
                is None
            )
            assert j_high_2.job.status == JobStatus.QUEUED.value
    finally:
        engine.dispose()


def test_quota_hook_enforces_daily_generation_limit_for_non_mock_jobs() -> None:
    """Extensible ChannelGenerationQuotaPolicy raises 429 for non-mock generation jobs."""
    engine, factory = _create_sqlite_queue_session_factory()
    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)

    class _StrictQuota:
        def check_enqueue_allowed(self, db, *, channel, settings, job_spec, now_utc) -> None:
            if job_spec.counts_toward_daily_generation_quota:
                raise ChannelDailyQuotaExceededError()

    repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="development", enable_mock_jobs=True),
        registry=_build_test_registry(),
        quota_policy=_StrictQuota(),
        now_fn=lambda: now,
    )
    try:
        with factory() as db:
            user, ch = _seed_owner_and_channel(db, now=now)
            db.commit()
            actor = QueueActorContext(owner_id=user.id)

            # Simulated mock job still succeeds (does not count toward daily generation quota).
            r_mock = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor, channel_id=ch.id, job_type="mock_noop", idempotency_key="m-quota"
                ),
            )
            db.commit()
            assert r_mock.job.is_simulated is True

            # Non-mock generation job rejected by quota boundary.
            with pytest.raises(ChannelDailyQuotaExceededError):
                repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        actor=actor,
                        channel_id=ch.id,
                        job_type="test_script_generate",
                        idempotency_key="g-quota",
                        input_payload={"topic": "Mystery"},
                    ),
                )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# F. Owner-Scoped Reads & DTO Sanitization
# ---------------------------------------------------------------------------


def test_owner_scoped_reads_filtering_pagination_and_no_lease_leakage() -> None:
    """Reads enforce owner isolation, max page size 50, filters, and zero secret exposure."""
    engine, factory = _create_sqlite_queue_session_factory()
    t0 = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    clock = [t0]
    repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="development", enable_mock_jobs=True),
        now_fn=lambda: clock[0],
    )
    try:
        with factory() as db:
            owner1, ch1 = _seed_owner_and_channel(db, email="o1@example.invalid", slug="o1-ch", now=t0)
            owner2, ch2 = _seed_owner_and_channel(db, email="o2@example.invalid", slug="o2-ch", now=t0)
            db.commit()

            j1 = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner1.id),
                    channel_id=ch1.id,
                    job_type="mock_noop",
                    idempotency_key="o1-j1",
                ),
            )
            clock[0] = t0 + timedelta(seconds=10)
            j2 = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner1.id),
                    channel_id=ch1.id,
                    job_type="mock_pipeline_simulation",
                    idempotency_key="o1-j2",
                    input_payload={"scenario": "succeed"},
                ),
            )
            j_other = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=owner2.id),
                    channel_id=ch2.id,
                    job_type="mock_noop",
                    idempotency_key="o2-j1",
                ),
            )
            db.commit()

            # Claim j1 so it has a running attempt with lease_token & raw worker_id.
            claimed = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="raw-ec2-pid-999",
                    worker_name="viralflow-worker-local",
                    supported_job_types=("mock_noop",),
                ),
            )
            db.commit()
            assert claimed is not None and claimed.job_id == j1.job.id

            # Pagination cap > 50 rejected.
            with pytest.raises(ValueError, match="limit"):
                JobListFilters(limit=51)

            # Owner1 list sees ONLY owner1 jobs in created_at DESC order.
            listed = repo.list_jobs(db, owner_id=owner1.id, filters=JobListFilters(limit=10))
            assert listed.total == 2
            assert [item.id for item in listed.items] == [j2.job.id, j1.job.id]

            # Filter by status and job_type.
            only_running = repo.list_jobs(
                db,
                owner_id=owner1.id,
                filters=JobListFilters(statuses=(JobStatus.RUNNING.value,)),
            )
            assert only_running.total == 1
            assert only_running.items[0].id == j1.job.id

            only_sim = repo.list_jobs(
                db,
                owner_id=owner1.id,
                filters=JobListFilters(job_type="mock_pipeline_simulation"),
            )
            assert only_sim.total == 1
            assert only_sim.items[0].id == j2.job.id

            # Owner2 cannot read owner1's job or channel summary.
            with pytest.raises(JobNotFoundError):
                repo.get_job_detail(db, owner_id=owner2.id, job_id=j1.job.id)
            with pytest.raises(JobChannelNotFoundError):
                repo.get_queue_summary(db, owner_id=owner2.id, channel_id=ch1.id)

            # Owner1 detail includes sanitized attempt history; ZERO lease_token or raw worker_id!
            detail = repo.get_job_detail(db, owner_id=owner1.id, job_id=j1.job.id)
            assert isinstance(detail, JobDetail)
            assert isinstance(detail.summary, JobSummary)
            assert len(detail.attempts) == 1
            attempt_dto = detail.attempts[0]
            assert isinstance(attempt_dto, JobAttemptSummary)
            assert attempt_dto.worker_name == "viralflow-worker-local"
            assert not hasattr(detail.summary, "lease_token")
            assert not hasattr(detail.summary, "locked_by")
            assert not hasattr(attempt_dto, "lease_token")
            assert not hasattr(attempt_dto, "worker_id")
            assert str(claimed.lease_token) not in repr(detail)
            assert "raw-ec2-pid-999" not in repr(detail)

            # Summary counts match exact owner-scoped state.
            summary = repo.get_queue_summary(db, owner_id=owner1.id, channel_id=ch1.id)
            assert summary.running == 1
            assert summary.queued == 1
            assert summary.active_jobs_count == 2
            assert summary.in_flight_count == 1
            assert j_other.job.channel_id == ch2.id
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# G. Transaction Rollback & Storage Fault Atomicity
# ---------------------------------------------------------------------------


def test_enqueue_and_claim_rollback_atomically_on_storage_failure() -> None:
    """Flush failures during audit or attempt persistence roll back completely with zero partial state."""
    engine, factory = _create_sqlite_queue_session_factory()
    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="development", enable_mock_jobs=True),
        now_fn=lambda: now,
    )
    try:
        with factory() as db:
            user, ch = _seed_owner_and_channel(db, now=now)
            db.commit()

            # 1. Simulate storage failure during enqueue flush -> JobQueueStorageUnavailableError + 0 jobs/audits.
            with patch.object(
                db, "flush", side_effect=OperationalError("INSERT", {}, Exception("db down"))
            ):
                with pytest.raises(JobQueueStorageUnavailableError):
                    repo.enqueue_job(
                        db,
                        EnqueueJobCommand(
                            actor=QueueActorContext(owner_id=user.id),
                            channel_id=ch.id,
                            job_type="mock_noop",
                            idempotency_key="fail-enqueue",
                        ),
                    )
            db.rollback()
            assert db.execute(select(Job)).scalars().all() == []
            assert db.execute(select(AuditLog)).scalars().all() == []

            # 2. Enqueue a real job cleanly, then inject failure during claim attempt flush -> rollback leaves job queued!
            enqueued = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=user.id),
                    channel_id=ch.id,
                    job_type="mock_noop",
                    idempotency_key="rollback-claim",
                ),
            )
            db.commit()

            with patch.object(
                db, "flush", side_effect=IntegrityError("INSERT", {}, Exception("attempt failed"))
            ):
                with pytest.raises(JobQueueStorageUnavailableError):
                    repo.claim_next_job(
                        db,
                        ClaimJobCommand(
                            worker_id="w-fail",
                            worker_name="worker-fail",
                            supported_job_types=("mock_noop",),
                        ),
                    )
            db.rollback()

            reloaded = db.execute(select(Job).where(Job.id == enqueued.job.id)).scalar_one()
            assert reloaded.status == JobStatus.QUEUED.value
            assert reloaded.attempt_count == 0
            assert reloaded.lease_token is None
            assert reloaded.version == 1
            assert db.execute(select(JobAttempt)).scalars().all() == []
    finally:
        engine.dispose()


def test_claim_retry_scheduled_preserves_started_at_and_increments_attempt_number() -> None:
    """Claiming a retry_scheduled job preserves original started_at and opens attempt #2."""
    engine, factory = _create_sqlite_queue_session_factory()
    t0 = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=5)
    clock = [t0]
    repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="development", enable_mock_jobs=True),
        now_fn=lambda: clock[0],
    )
    try:
        with factory() as db:
            user, ch = _seed_owner_and_channel(db, now=t0)
            db.commit()

            enqueued = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=user.id),
                    channel_id=ch.id,
                    job_type="mock_noop",
                    idempotency_key="retry-claim-key",
                ),
            )
            db.commit()

            first_claim = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="w-retry-1",
                    worker_name="worker-retry-1",
                    supported_job_types=("mock_noop",),
                ),
            )
            assert first_claim is not None and first_claim.attempt_number == 1
            db.commit()

            # Simulate failed attempt #1 transitioning job to retry_scheduled (VF-040 state).
            job_row = db.execute(select(Job).where(Job.id == enqueued.job.id)).scalar_one()
            attempt1 = db.execute(
                select(JobAttempt).where(JobAttempt.id == first_claim.attempt_id)
            ).scalar_one()
            attempt1.status = JobAttemptStatus.RETRYABLE_FAILED.value
            attempt1.finished_at = t0 + timedelta(seconds=10)
            attempt1.duration_ms = 10000
            attempt1.retryable = True
            attempt1.error_code = "TRANSIENT_FAILURE"
            attempt1.error_message = "Simulated transient error"

            job_row.status = JobStatus.RETRY_SCHEDULED.value
            job_row.locked_by = None
            job_row.lease_token = None
            job_row.lease_expires_at = None
            job_row.execution_deadline_at = None
            job_row.scheduled_for = t1
            job_row.progress_percent = 45
            job_row.progress_message = "Previous step"
            db.commit()

            # Before retry scheduled_for, cannot claim.
            clock[0] = t1 - timedelta(seconds=1)
            assert (
                repo.claim_next_job(
                    db,
                    ClaimJobCommand(
                        worker_id="w-retry-2",
                        worker_name="worker-retry-2",
                        supported_job_types=("mock_noop",),
                    ),
                )
                is None
            )

            # At retry scheduled_for, claims attempt #2 while preserving original started_at.
            clock[0] = t1
            second_claim = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="w-retry-2",
                    worker_name="worker-retry-2",
                    supported_job_types=("mock_noop",),
                ),
            )
            db.commit()
            assert second_claim is not None
            assert second_claim.attempt_number == 2
            assert second_claim.lease_token != first_claim.lease_token

            attempts = repo.list_job_attempts(db, owner_id=user.id, job_id=enqueued.job.id)
            assert [a.attempt_number for a in attempts] == [1, 2]
            assert attempts[0].status == JobAttemptStatus.RETRYABLE_FAILED.value
            assert attempts[1].status == JobAttemptStatus.RUNNING.value

            detail = repo.get_job_detail(db, owner_id=user.id, job_id=enqueued.job.id)
            assert detail.summary.started_at == t0
            assert detail.summary.progress_percent == 0
            assert detail.summary.progress_message is None
    finally:
        engine.dispose()


def test_list_jobs_created_date_range_and_tie_breaker_determinism() -> None:
    """list_jobs honors created_after/created_before filters and claim breaks exact ties by id ASC."""
    engine, factory = _create_sqlite_queue_session_factory()
    t0 = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    clock = [t0]
    repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="development", enable_mock_jobs=True),
        now_fn=lambda: clock[0],
    )
    try:
        with factory() as db:
            user, ch = _seed_owner_and_channel(db, now=t0)
            db.commit()
            actor = QueueActorContext(owner_id=user.id)

            # Enqueue two jobs with identical priority, scheduled_for, and created_at.
            j1 = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor, channel_id=ch.id, job_type="mock_noop", idempotency_key="tie-1", priority=50
                ),
            )
            j2 = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor, channel_id=ch.id, job_type="mock_noop", idempotency_key="tie-2", priority=50
                ),
            )
            clock[0] = t0 + timedelta(hours=2)
            j3 = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=actor, channel_id=ch.id, job_type="mock_noop", idempotency_key="later-3", priority=10
                ),
            )
            db.commit()

            # Date range filter returns only j3 when created_after = t0 + 1h.
            later_only = repo.list_jobs(
                db,
                owner_id=user.id,
                filters=JobListFilters(
                    created_after=t0 + timedelta(hours=1),
                    created_before=t0 + timedelta(hours=3),
                ),
            )
            assert later_only.total == 1
            assert later_only.items[0].id == j3.job.id

            # Exact tie on (effective_priority, scheduled_for, created_at) picks min(str(id)) deterministically.
            clock[0] = t0
            claimed = repo.claim_next_job(
                db,
                ClaimJobCommand(
                    worker_id="w-tie",
                    worker_name="worker-tie",
                    supported_job_types=("mock_noop",),
                ),
            )
            db.commit()
            expected_winner = min(j1.job.id, j2.job.id, key=str)
            assert claimed is not None and claimed.job_id == expected_winner
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# H. Worker Heartbeat Persistence & Stale Worker Threshold Evaluation (VF-039)
# ---------------------------------------------------------------------------


def test_upsert_worker_heartbeat_lifecycle_validation_and_sanitization() -> None:
    """upsert_worker_heartbeat enforces constraints, preserves started_at, and redacts sensitive fields."""
    engine, factory = _create_sqlite_queue_session_factory()
    t0 = datetime(2026, 12, 31, 4, 0, 0, tzinfo=UTC)
    clock = [t0]
    repo = JobQueueRepository(
        policy=QueuePolicyConfig(
            app_env="development",
            enable_mock_jobs=True,
            worker_stale_threshold_seconds=90,
        ),
        now_fn=lambda: clock[0],
    )
    try:
        with factory() as db:
            user, ch = _seed_owner_and_channel(db, now=t0)
            enq = repo.enqueue_job(
                db,
                EnqueueJobCommand(
                    actor=QueueActorContext(owner_id=user.id),
                    channel_id=ch.id,
                    job_type="mock_noop",
                    idempotency_key="hb-lifecycle-job",
                ),
            )
            db.commit()

            # 1. Insert idle worker heartbeat.
            hb1 = repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="viralflow-worker-host01-abc123",
                    worker_name="viralflow-worker-local",
                    status=WorkerStatus.IDLE.value,
                    concurrency_limit=1,
                    supported_job_types=("mock_noop", "mock_noop", "mock_pipeline_simulation"),
                    runtime_metadata={"arch": "arm64", "python": "3.13.6"},
                ),
            )
            db.commit()
            assert isinstance(hb1, WorkerHeartbeatSummary)
            assert hb1.worker_name == "viralflow-worker-local"
            assert hb1.status == WorkerStatus.IDLE.value
            assert hb1.is_online is True
            assert hb1.is_stale is False
            assert hb1.supported_job_types == ("mock_noop", "mock_pipeline_simulation")
            assert hb1.started_at == t0
            assert hb1.last_heartbeat_at == t0
            # Sanitized summary never exposes raw worker_id or runtime_metadata.
            assert not hasattr(hb1, "worker_id")
            assert not hasattr(hb1, "runtime_metadata")

            # 2. Update same worker to busy with real current_job_id; preserves started_at.
            clock[0] = t0 + timedelta(seconds=30)
            hb2 = repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="viralflow-worker-host01-abc123",
                    worker_name="viralflow-worker-local",
                    status=WorkerStatus.BUSY.value,
                    current_job_id=enq.job.id,
                    concurrency_limit=2,
                    supported_job_types=("mock_noop",),
                    runtime_metadata={"arch": "arm64"},
                ),
            )
            db.commit()
            assert hb2.status == WorkerStatus.BUSY.value
            assert hb2.current_job_id == enq.job.id
            assert hb2.concurrency_limit == 2
            assert hb2.started_at == t0
            assert hb2.last_heartbeat_at == t0 + timedelta(seconds=30)

            # 3. Transition to offline clears current_job_id and reports not online / not stale.
            clock[0] = t0 + timedelta(seconds=60)
            hb3 = repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="viralflow-worker-host01-abc123",
                    worker_name="viralflow-worker-local",
                    status=WorkerStatus.OFFLINE.value,
                    current_job_id=None,
                    supported_job_types=("mock_noop",),
                ),
            )
            db.commit()
            assert hb3.status == WorkerStatus.OFFLINE.value
            assert hb3.is_online is False
            assert hb3.is_stale is False
            assert hb3.started_at == t0

            # 4. Validation failures fail closed without writing partial state.
            with pytest.raises(JobValidationError, match="current_job_id must be None"):
                repo.upsert_worker_heartbeat(
                    db,
                    UpsertWorkerHeartbeatCommand(
                        worker_id="w-bad-1",
                        worker_name="bad",
                        status=WorkerStatus.IDLE.value,
                        current_job_id=enq.job.id,
                    ),
                )
            with pytest.raises(JobNotFoundError):
                repo.upsert_worker_heartbeat(
                    db,
                    UpsertWorkerHeartbeatCommand(
                        worker_id="w-bad-2",
                        worker_name="bad",
                        status=WorkerStatus.BUSY.value,
                        current_job_id=uuid.uuid4(),
                    ),
                )
            with pytest.raises(JobValidationError, match="concurrency_limit"):
                repo.upsert_worker_heartbeat(
                    db,
                    UpsertWorkerHeartbeatCommand(
                        worker_id="w-bad-3",
                        worker_name="bad",
                        status=WorkerStatus.IDLE.value,
                        concurrency_limit=9,
                    ),
                )
            with pytest.raises(JobValidationError, match="forbidden for security reasons"):
                repo.upsert_worker_heartbeat(
                    db,
                    UpsertWorkerHeartbeatCommand(
                        worker_id="w-bad-4",
                        worker_name="bad",
                        status=WorkerStatus.IDLE.value,
                        runtime_metadata={"database_url": "postgresql://secret"},
                    ),
                )
            with pytest.raises(JobValidationError, match="started_at"):
                repo.upsert_worker_heartbeat(
                    db,
                    UpsertWorkerHeartbeatCommand(
                        worker_id="w-bad-5",
                        worker_name="bad",
                        status=WorkerStatus.IDLE.value,
                        started_at=clock[0] + timedelta(seconds=5),
                    ),
                )
    finally:
        engine.dispose()


def test_evaluate_worker_liveness_and_fleet_stale_threshold_boundaries() -> None:
    """Stale threshold evaluation follows exact >= cutoff and aggregates fleet counts accurately."""
    observed = datetime(2026, 12, 31, 4, 10, 0, tzinfo=UTC)

    # Exact boundary: observed - 90s is STILL online; 1 microsecond older is stale.
    assert evaluate_worker_liveness(
        status=WorkerStatus.IDLE.value,
        last_heartbeat_at=observed - timedelta(seconds=90),
        observed_at=observed,
        stale_threshold_seconds=90,
    ) == (True, False)
    assert evaluate_worker_liveness(
        status=WorkerStatus.IDLE.value,
        last_heartbeat_at=observed - timedelta(seconds=90, microseconds=1),
        observed_at=observed,
        stale_threshold_seconds=90,
    ) == (False, True)
    # Cleanly offline worker is neither online nor stale, regardless of age.
    assert evaluate_worker_liveness(
        status=WorkerStatus.OFFLINE.value,
        last_heartbeat_at=observed - timedelta(days=2),
        observed_at=observed,
        stale_threshold_seconds=90,
    ) == (False, False)

    engine, factory = _create_sqlite_queue_session_factory()
    clock = [observed]
    repo = JobQueueRepository(
        policy=QueuePolicyConfig(
            app_env="development",
            enable_mock_jobs=True,
            worker_stale_threshold_seconds=90,
        ),
        now_fn=lambda: clock[0],
    )
    try:
        with factory() as db:
            # Seed 5 workers covering every state: online idle, online busy, online draining, stale busy, offline.
            clock[0] = observed - timedelta(seconds=10)
            repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="w-idle",
                    worker_name="worker-idle",
                    status=WorkerStatus.IDLE.value,
                    supported_job_types=("mock_noop",),
                ),
            )
            repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="w-busy",
                    worker_name="worker-busy",
                    status=WorkerStatus.BUSY.value,
                    supported_job_types=("mock_noop",),
                ),
            )
            repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="w-draining",
                    worker_name="worker-draining",
                    status=WorkerStatus.DRAINING.value,
                    supported_job_types=("mock_noop",),
                ),
            )
            clock[0] = observed - timedelta(seconds=95)
            repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="w-stale",
                    worker_name="worker-stale",
                    status=WorkerStatus.BUSY.value,
                    supported_job_types=("mock_noop",),
                ),
            )
            repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="w-offline",
                    worker_name="worker-offline",
                    status=WorkerStatus.OFFLINE.value,
                    supported_job_types=("mock_noop",),
                ),
            )
            db.commit()

            clock[0] = observed
            fleet = repo.list_worker_heartbeats(db)
            assert isinstance(fleet, WorkerFleetSummary)
            assert fleet.observed_at == observed
            assert fleet.stale_threshold_seconds == 90
            assert fleet.online_count == 3
            assert fleet.idle_count == 1
            assert fleet.busy_count == 1
            assert fleet.draining_count == 1
            assert fleet.offline_count == 1
            assert fleet.stale_count == 1
            assert len(fleet.items) == 5

            # Tightening stale_threshold_seconds to 5s marks all 4 non-offline workers stale.
            tight = repo.list_worker_heartbeats(db, stale_threshold_seconds=5)
            assert tight.online_count == 0
            assert tight.stale_count == 4
            assert tight.offline_count == 1
    finally:
        engine.dispose()


def test_nullable_jsonb_columns_enforce_none_as_null_across_all_models() -> None:
    """Regression test for CI Run #32: every nullable JSONB column must set none_as_null=True.

    Without ``none_as_null=True``, SQLAlchemy serializes Python ``None`` as the
    JSONB scalar ``'null'::jsonb`` rather than SQL ``NULL``, violating PostgreSQL
    CHECK constraints like ``result_payload IS NULL OR jsonb_typeof(...) = 'object'``.
    """
    import app.db.models  # noqa: F401
    from app.db.base import Base

    checked_nullable_jsonb: list[str] = []
    for table_name, table in Base.metadata.tables.items():
        for col in table.columns:
            if col.nullable and isinstance(col.type, postgresql.JSONB):
                checked_nullable_jsonb.append(f"{table_name}.{col.name}")
                assert col.type.none_as_null is True, (
                    f"Nullable JSONB column {table_name}.{col.name} must set none_as_null=True."
                )

    assert "jobs.result_payload" in checked_nullable_jsonb
    assert "job_attempts.result_summary" in checked_nullable_jsonb


def test_upsert_worker_heartbeat_out_of_order_timestamp_monotonicity_and_pg_sql() -> None:
    """Regression test: older timestamps cannot regress last_heartbeat_at, updated_at, or started_at."""
    engine, factory = _create_sqlite_queue_session_factory()
    t0 = datetime(2026, 12, 31, 4, 0, 0, tzinfo=UTC)
    t_newer = t0 + timedelta(seconds=45)
    t_older = t0 + timedelta(seconds=15)
    clock = [t0]
    repo = JobQueueRepository(
        policy=QueuePolicyConfig(app_env="development", enable_mock_jobs=True),
        now_fn=lambda: clock[0],
    )
    try:
        with factory() as db:
            # Initial insert at t0.
            hb0 = repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="w-mono-1",
                    worker_name="worker-mono",
                    status=WorkerStatus.IDLE.value,
                    supported_job_types=("mock_noop",),
                ),
            )
            db.commit()
            assert hb0.started_at == t0 and hb0.last_heartbeat_at == t0

            # Newer heartbeat arrives at t_newer.
            clock[0] = t_newer
            hb_new = repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="w-mono-1",
                    worker_name="worker-mono",
                    status=WorkerStatus.DRAINING.value,
                    supported_job_types=("mock_noop",),
                ),
            )
            db.commit()
            assert hb_new.started_at == t0
            assert hb_new.last_heartbeat_at == t_newer
            assert hb_new.updated_at == t_newer
            assert hb_new.status == WorkerStatus.DRAINING.value

            # Delayed stale writer arrives with older timestamp t_older < t_newer.
            clock[0] = t_older
            hb_stale = repo.upsert_worker_heartbeat(
                db,
                UpsertWorkerHeartbeatCommand(
                    worker_id="w-mono-1",
                    worker_name="worker-mono",
                    status=WorkerStatus.IDLE.value,
                    supported_job_types=("mock_noop",),
                ),
            )
            db.commit()
            # Existing fresher row must remain untouched.
            assert hb_stale.started_at == t0
            assert hb_stale.last_heartbeat_at == t_newer
            assert hb_stale.updated_at == t_newer
            assert hb_stale.status == WorkerStatus.DRAINING.value
    finally:
        engine.dispose()
