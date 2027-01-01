"""Offline schema, DDL, JSONB-boundary, and structural integrity tests for VF-038 models.

IMPORTANT VERIFICATION BOUNDARY:
These tests perform offline SQLAlchemy metadata inspection, ORM mapper checks,
PostgreSQL dialect DDL compilation, JSON serialization/expansion analysis, and
SQLite in-memory structural integrity checks without connecting to any live
PostgreSQL server. They DO NOT substitute for real PostgreSQL 17 runtime
constraint, regex, JSONB ``octet_length``, or concurrency enforcement, which
are verified separately on disposable PostgreSQL 17 in
``backend/scripts/verify_ci_migrations.py`` (GitHub Actions CI).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import re
import uuid
import warnings

import pytest
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Integer,
    PrimaryKeyConstraint,
    SmallInteger,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    inspect,
    text,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateIndex, CreateTable

from app.db import models as db_models
from app.db.base import Base
from app.models import (
    ACTIVE_JOB_STATUSES,
    JOB_ATTEMPT_RESULT_SUMMARY_APP_MAX_BYTES,
    JOB_ATTEMPT_RESULT_SUMMARY_DB_TEXT_MAX_BYTES,
    JOB_INPUT_PAYLOAD_APP_MAX_BYTES,
    JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES,
    JOB_RESULT_PAYLOAD_APP_MAX_BYTES,
    JOB_RESULT_PAYLOAD_DB_TEXT_MAX_BYTES,
    JOB_TYPE_REGEX,
    TERMINAL_JOB_STATUSES,
    WORKER_RUNTIME_METADATA_APP_MAX_BYTES,
    WORKER_RUNTIME_METADATA_DB_TEXT_MAX_BYTES,
    Channel,
    Job,
    JobAttempt,
    JobAttemptStatus,
    JobStatus,
    WorkerHeartbeat,
    WorkerStatus,
)

EXPECTED_JOB_QUEUE_TABLES: tuple[str, ...] = (
    "jobs",
    "job_attempts",
    "worker_heartbeats",
)


def _compile_table_ddl(table_name: str) -> str:
    """Compile CREATE TABLE and CREATE INDEX DDL using the PostgreSQL dialect."""
    dialect = postgresql.dialect()
    table = Base.metadata.tables[table_name]
    statements = [str(CreateTable(table).compile(dialect=dialect))]
    for index in sorted(table.indexes, key=lambda idx: idx.name or ""):
        statements.append(str(CreateIndex(index).compile(dialect=dialect)))
    return "\n".join(statements)


def _compact_utf8_json_bytes(payload: dict[str, object]) -> int:
    """Return exact compact canonical UTF-8 byte length (future VF-039/VF-043 app check)."""
    return len(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    )


def _pg_like_jsonb_text_bytes(payload: dict[str, object]) -> int:
    """Approximate PostgreSQL JSONB::text UTF-8 byte length (single space after ':' and ',')."""
    return len(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(", ", ": "),
            ensure_ascii=False,
        ).encode("utf-8")
    )


# ---------------------------------------------------------------------------
# A. Offline ORM Model, Mapper, Metadata, Constraint & PostgreSQL DDL Tests
# ---------------------------------------------------------------------------


def test_job_queue_models_registered_on_shared_metadata_and_fk_order() -> None:
    """Job, JobAttempt, and WorkerHeartbeat register cleanly on shared Base.metadata."""
    assert db_models.Base is Base
    for model_cls in (Job, JobAttempt, WorkerHeartbeat):
        assert issubclass(model_cls, Base)
        assert model_cls.metadata is Base.metadata
        assert hasattr(db_models, model_cls.__name__)

    assert len(Base.metadata.tables) == 19
    for table_name in EXPECTED_JOB_QUEUE_TABLES:
        assert table_name in Base.metadata.tables

    sorted_names = [table.name for table in Base.metadata.sorted_tables]
    assert sorted_names.index("channels") < sorted_names.index("jobs")
    assert sorted_names.index("users") < sorted_names.index("jobs")
    assert sorted_names.index("jobs") < sorted_names.index("job_attempts")
    assert sorted_names.index("jobs") < sorted_names.index("worker_heartbeats")


def test_job_queue_mappers_configure_with_zero_sqlalchemy_warnings() -> None:
    """SQLAlchemy mappers and composite FKs configure with zero SAWarnings."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        configure_mappers()

    for model_cls in (Channel, Job, JobAttempt, WorkerHeartbeat):
        mapper = inspect(model_cls)
        assert mapper.local_table is Base.metadata.tables[model_cls.__tablename__]


def test_job_attempts_relationship_never_uses_orm_delete_cascade() -> None:
    """Job.attempts uses passive_deletes='all' without delete/delete-orphan ORM cascade."""
    mapper = inspect(Job)
    attempts_rel = mapper.relationships["attempts"]
    assert attempts_rel.passive_deletes == "all"
    assert attempts_rel.cascade.delete is False
    assert attempts_rel.cascade.delete_orphan is False

    channel_mapper = inspect(Channel)
    jobs_rel = channel_mapper.relationships["jobs"]
    assert jobs_rel.passive_deletes == "all"
    assert jobs_rel.cascade.delete is False
    assert jobs_rel.cascade.delete_orphan is False


def test_jobs_table_columns_types_nullability_defaults_and_constraints() -> None:
    """jobs table matches VF-037/VF-038 contract across all 33 columns, 33 constraints, and 7 indexes."""
    table = Base.metadata.tables["jobs"]
    expected_columns = [
        "id",
        "channel_id",
        "created_by_user_id",
        "retried_from_job_id",
        "job_type",
        "status",
        "priority",
        "idempotency_key",
        "request_fingerprint",
        "input_payload",
        "result_payload",
        "progress_percent",
        "progress_message",
        "scheduled_for",
        "expires_at",
        "attempt_count",
        "max_attempts",
        "timeout_seconds",
        "locked_by",
        "lease_token",
        "lease_expires_at",
        "execution_deadline_at",
        "last_heartbeat_at",
        "last_error_code",
        "last_error_message",
        "cancel_requested_at",
        "cancel_requested_by",
        "cancel_reason",
        "started_at",
        "completed_at",
        "created_at",
        "updated_at",
        "version",
    ]
    assert list(table.columns.keys()) == expected_columns
    assert len(table.columns) == 33

    # Primary key and UUID columns.
    assert isinstance(table.c.id.type, postgresql.UUID)
    assert table.c.id.primary_key is True
    assert "gen_random_uuid()" in str(table.c.id.server_default.arg)
    for uuid_col in (
        "channel_id",
        "created_by_user_id",
        "retried_from_job_id",
        "lease_token",
        "cancel_requested_by",
    ):
        assert isinstance(table.c[uuid_col].type, postgresql.UUID)

    # Nullable vs non-nullable expectations.
    assert table.c.channel_id.nullable is False
    assert table.c.created_by_user_id.nullable is True
    assert table.c.retried_from_job_id.nullable is True
    assert table.c.job_type.nullable is False
    assert table.c.status.nullable is False
    assert table.c.idempotency_key.nullable is False
    assert table.c.request_fingerprint.nullable is False
    assert table.c.input_payload.nullable is False
    assert table.c.result_payload.nullable is True
    assert table.c.progress_message.nullable is True
    assert table.c.expires_at.nullable is True
    assert table.c.locked_by.nullable is True
    assert table.c.lease_token.nullable is True
    assert table.c.lease_expires_at.nullable is True
    assert table.c.execution_deadline_at.nullable is True
    assert table.c.last_heartbeat_at.nullable is True
    assert table.c.last_error_code.nullable is True
    assert table.c.last_error_message.nullable is True
    assert table.c.cancel_requested_at.nullable is True
    assert table.c.cancel_requested_by.nullable is True
    assert table.c.cancel_reason.nullable is True
    assert table.c.started_at.nullable is True
    assert table.c.completed_at.nullable is True

    # Types and defaults.
    assert isinstance(table.c.priority.type, SmallInteger)
    assert str(table.c.priority.server_default.arg) == "50"
    assert isinstance(table.c.progress_percent.type, SmallInteger)
    assert str(table.c.progress_percent.server_default.arg) == "0"
    assert isinstance(table.c.attempt_count.type, Integer)
    assert str(table.c.attempt_count.server_default.arg) == "0"
    assert isinstance(table.c.max_attempts.type, Integer)
    assert str(table.c.max_attempts.server_default.arg) == "3"
    assert isinstance(table.c.timeout_seconds.type, Integer)
    assert str(table.c.timeout_seconds.server_default.arg) == "300"
    assert isinstance(table.c.version.type, Integer)
    assert str(table.c.version.server_default.arg) == "1"
    assert str(table.c.status.server_default.arg) == "'queued'"
    assert isinstance(table.c.input_payload.type, postgresql.JSONB)
    assert str(table.c.input_payload.server_default.arg) == "'{}'::jsonb"
    assert isinstance(table.c.result_payload.type, postgresql.JSONB)

    # All timestamp columns must be timezone-aware.
    for ts_col in (
        "scheduled_for",
        "expires_at",
        "lease_expires_at",
        "execution_deadline_at",
        "last_heartbeat_at",
        "cancel_requested_at",
        "started_at",
        "completed_at",
        "created_at",
        "updated_at",
    ):
        assert isinstance(table.c[ts_col].type, DateTime)
        assert table.c[ts_col].type.timezone is True
    assert table.c.updated_at.onupdate is not None

    # Seven-state enum verification.
    assert {s.value for s in JobStatus} == {
        "queued",
        "running",
        "retry_scheduled",
        "cancel_requested",
        "completed",
        "failed",
        "cancelled",
    }
    assert ACTIVE_JOB_STATUSES == frozenset({"running", "cancel_requested"})
    assert TERMINAL_JOB_STATUSES == frozenset({"completed", "failed", "cancelled"})

    # Foreign keys (including composite same-channel retry FK).
    fks = {
        c.name: (
            [col.name for col in c.columns],
            [(el.column.table.name, el.column.name) for el in c.elements],
            c.ondelete,
        )
        for c in table.constraints
        if isinstance(c, ForeignKeyConstraint)
    }
    assert fks == {
        "fk_jobs_channel_id_channels": (["channel_id"], [("channels", "id")], "RESTRICT"),
        "fk_jobs_created_by_user_id_users": (["created_by_user_id"], [("users", "id")], "RESTRICT"),
        "fk_jobs_cancel_requested_by_users": (["cancel_requested_by"], [("users", "id")], "RESTRICT"),
        "fk_jobs_channel_retried_from": (
            ["channel_id", "retried_from_job_id"],
            [("jobs", "channel_id"), ("jobs", "id")],
            "RESTRICT",
        ),
    }

    # Unique constraints.
    uqs = {
        c.name: [col.name for col in c.columns]
        for c in table.constraints
        if isinstance(c, UniqueConstraint)
    }
    assert uqs == {
        "uq_jobs_channel_id_id": ["channel_id", "id"],
        "uq_jobs_channel_id_idempotency_key": ["channel_id", "idempotency_key"],
    }

    # Check constraints.
    checks = {
        c.name: str(c.sqltext)
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    assert len(checks) == 26
    assert "ck_jobs_no_self_retry" in checks
    assert "ck_jobs_lease_status_consistency" in checks
    assert "ck_jobs_active_requires_started_and_attempt" in checks
    assert "ck_jobs_execution_deadline_gte_started_at" in checks
    assert "ck_jobs_terminal_completed_at" in checks
    assert "ck_jobs_cancel_metadata_consistency" in checks
    assert "octet_length(input_payload::text) <= 24576" in checks["ck_jobs_input_payload_valid"]
    assert "octet_length(result_payload::text) <= 49152" in checks["ck_jobs_result_payload_valid"]

    # Explicit indexes and partial predicates.
    indexes = {idx.name: idx for idx in table.indexes}
    assert set(indexes.keys()) == {
        "ix_jobs_claimable",
        "ix_jobs_running_lease_expires",
        "ix_jobs_channel_active",
        "ix_jobs_channel_status_created",
        "ix_jobs_status_type_created",
        "ix_jobs_retried_from_job_id",
        "ix_jobs_terminal_completed_at",
    }
    ddl = _compile_table_ddl("jobs")
    assert (
        "CREATE INDEX ix_jobs_claimable ON jobs (priority DESC, scheduled_for, created_at, id) "
        "WHERE status IN ('queued', 'retry_scheduled')"
    ) in ddl
    assert (
        "CREATE INDEX ix_jobs_running_lease_expires ON jobs (lease_expires_at) "
        "WHERE status IN ('running', 'cancel_requested')"
    ) in ddl
    assert (
        "CREATE INDEX ix_jobs_channel_active ON jobs (channel_id) "
        "WHERE status IN ('running', 'cancel_requested')"
    ) in ddl
    assert "CREATE INDEX ix_jobs_channel_status_created ON jobs (channel_id, status, created_at DESC)" in ddl
    assert "CREATE INDEX ix_jobs_status_type_created ON jobs (status, job_type, created_at DESC)" in ddl
    assert "CREATE INDEX ix_jobs_retried_from_job_id ON jobs (retried_from_job_id) WHERE retried_from_job_id IS NOT NULL" in ddl
    assert (
        "CREATE INDEX ix_jobs_terminal_completed_at ON jobs (completed_at) "
        "WHERE status IN ('completed', 'failed', 'cancelled')"
    ) in ddl
    # Never embed volatile time functions in index predicates.
    for line in ddl.splitlines():
        if line.startswith("CREATE ") and "INDEX" in line:
            assert "now()" not in line.lower()
            assert "clock_timestamp()" not in line.lower()


def test_job_attempts_table_columns_composite_fk_restrict_and_partial_unique() -> None:
    """job_attempts enforces composite RESTRICT FK, attempt/lease uniques, and single-running index."""
    table = Base.metadata.tables["job_attempts"]
    assert list(table.columns.keys()) == [
        "id",
        "job_id",
        "channel_id",
        "attempt_number",
        "worker_id",
        "worker_name",
        "lease_token",
        "status",
        "started_at",
        "finished_at",
        "duration_ms",
        "error_code",
        "error_message",
        "retryable",
        "result_summary",
        "created_at",
    ]
    assert len(table.columns) == 16
    assert isinstance(table.c.id.type, postgresql.UUID)
    assert table.c.id.primary_key is True
    assert isinstance(table.c.retryable.type, Boolean)
    assert isinstance(table.c.result_summary.type, postgresql.JSONB)
    for ts_col in ("started_at", "finished_at", "created_at"):
        assert isinstance(table.c[ts_col].type, DateTime)
        assert table.c[ts_col].type.timezone is True

    assert {s.value for s in JobAttemptStatus} == {
        "running",
        "succeeded",
        "retryable_failed",
        "permanent_failed",
        "timed_out",
        "cancelled",
        "lease_expired",
    }

    fks = {
        c.name: (
            [col.name for col in c.columns],
            [(el.column.table.name, el.column.name) for el in c.elements],
            c.ondelete,
        )
        for c in table.constraints
        if isinstance(c, ForeignKeyConstraint)
    }
    assert fks == {
        "fk_job_attempts_channel_job": (
            ["channel_id", "job_id"],
            [("jobs", "channel_id"), ("jobs", "id")],
            "RESTRICT",
        ),
    }

    uqs = {
        c.name: [col.name for col in c.columns]
        for c in table.constraints
        if isinstance(c, UniqueConstraint)
    }
    assert uqs == {
        "uq_job_attempts_job_id_attempt_number": ["job_id", "attempt_number"],
        "uq_job_attempts_job_id_lease_token": ["job_id", "lease_token"],
    }

    checks = {
        c.name: str(c.sqltext)
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    assert len(checks) == 9
    assert "octet_length(result_summary::text) <= 12288" in checks["ck_job_attempts_result_summary_valid"]

    ddl = _compile_table_ddl("job_attempts")
    assert (
        "CREATE UNIQUE INDEX ux_job_attempts_one_running_per_job "
        "ON job_attempts (job_id) WHERE status = 'running'"
    ) in ddl
    assert "CREATE INDEX ix_job_attempts_job_id_started_at ON job_attempts (job_id, started_at)" in ddl
    assert "ON DELETE RESTRICT" in ddl
    assert "ON DELETE CASCADE" not in ddl


def test_worker_heartbeats_table_columns_set_null_compatibility_and_index() -> None:
    """worker_heartbeats enforces TEXT PK, SET NULL compatibility, bounds, and DESC heartbeat index."""
    table = Base.metadata.tables["worker_heartbeats"]
    assert list(table.columns.keys()) == [
        "worker_id",
        "worker_name",
        "status",
        "current_job_id",
        "concurrency_limit",
        "supported_job_types",
        "runtime_metadata",
        "started_at",
        "last_heartbeat_at",
        "updated_at",
    ]
    assert len(table.columns) == 10
    assert isinstance(table.c.worker_id.type, Text)
    assert table.c.worker_id.primary_key is True
    assert isinstance(table.c.concurrency_limit.type, SmallInteger)
    assert str(table.c.concurrency_limit.server_default.arg) == "1"
    assert isinstance(table.c.supported_job_types.type, postgresql.ARRAY)
    assert isinstance(table.c.runtime_metadata.type, postgresql.JSONB)
    for ts_col in ("started_at", "last_heartbeat_at", "updated_at"):
        assert isinstance(table.c[ts_col].type, DateTime)
        assert table.c[ts_col].type.timezone is True
    assert table.c.updated_at.onupdate is not None

    assert {s.value for s in WorkerStatus} == {"idle", "busy", "draining", "offline"}

    fks = {
        c.name: ([col.name for col in c.columns], c.elements[0].target_fullname, c.ondelete)
        for c in table.constraints
        if isinstance(c, ForeignKeyConstraint)
    }
    assert fks == {
        "fk_worker_heartbeats_current_job_id_jobs": (
            ["current_job_id"],
            "jobs.id",
            "SET NULL",
        )
    }

    checks = {
        c.name: str(c.sqltext)
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    assert len(checks) == 8
    # Explicitly verify busy/draining with NULL current_job_id is NOT blocked (SET NULL safety).
    assert "status NOT IN ('idle', 'offline') OR current_job_id IS NULL" in checks[
        "ck_worker_heartbeats_status_current_job"
    ]
    assert "octet_length(runtime_metadata::text) <= 6144" in checks[
        "ck_worker_heartbeats_runtime_metadata_valid"
    ]

    ddl = _compile_table_ddl("worker_heartbeats")
    assert "CREATE INDEX ix_worker_heartbeats_last_heartbeat ON worker_heartbeats (last_heartbeat_at DESC)" in ddl


def test_job_queue_models_have_no_duplicated_naming_prefixes_in_compiled_ddl() -> None:
    """Explicit constraint/index names never double-prefix under Base.metadata naming convention."""
    for table_name in EXPECTED_JOB_QUEUE_TABLES:
        ddl = _compile_table_ddl(table_name)
        for prefix in ("pk", "fk", "uq", "ck", "ix", "ux"):
            assert re.search(rf"\b{prefix}_[a-z_]+_{prefix}_", ddl) is None


def test_safe_repr_redacts_payloads_tokens_errors_and_raw_worker_ids() -> None:
    """__repr__ outputs never expose payloads, lease tokens, error text, or raw worker IDs."""
    secret_token = uuid.uuid4()
    job = Job(
        id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        job_type="mock_noop",
        status=JobStatus.RUNNING.value,
        attempt_count=1,
        version=2,
        idempotency_key="idem-secret-key",
        request_fingerprint="a" * 64,
        input_payload={"prompt": "SENSITIVE_INPUT_PAYLOAD"},
        result_payload={"output": "SENSITIVE_RESULT_PAYLOAD"},
        lease_token=secret_token,
        progress_message="SENSITIVE_PROGRESS",
        last_error_message="SENSITIVE_JOB_ERROR",
        cancel_reason="SENSITIVE_CANCEL_REASON",
    )
    job_repr = repr(job)
    assert "mock_noop" in job_repr
    for forbidden in (
        str(secret_token),
        "SENSITIVE_INPUT_PAYLOAD",
        "SENSITIVE_RESULT_PAYLOAD",
        "SENSITIVE_PROGRESS",
        "SENSITIVE_JOB_ERROR",
        "SENSITIVE_CANCEL_REASON",
        "idem-secret-key",
    ):
        assert forbidden not in job_repr

    attempt = JobAttempt(
        id=uuid.uuid4(),
        job_id=job.id,
        channel_id=job.channel_id,
        attempt_number=1,
        worker_id="raw-host-pid-12345",
        worker_name="viralflow-worker-local",
        lease_token=secret_token,
        status=JobAttemptStatus.RUNNING.value,
        error_message="SENSITIVE_ATTEMPT_ERROR",
        result_summary={"detail": "SENSITIVE_SUMMARY"},
    )
    attempt_repr = repr(attempt)
    assert "viralflow-worker-local" in attempt_repr
    for forbidden in (
        str(secret_token),
        "raw-host-pid-12345",
        "SENSITIVE_ATTEMPT_ERROR",
        "SENSITIVE_SUMMARY",
    ):
        assert forbidden not in attempt_repr

    heartbeat = WorkerHeartbeat(
        worker_id="raw-ec2-host-worker-99",
        worker_name="viralflow-worker-arm64",
        status=WorkerStatus.IDLE.value,
        concurrency_limit=1,
        runtime_metadata={"arch": "SENSITIVE_META"},
    )
    hb_repr = repr(heartbeat)
    assert "viralflow-worker-arm64" in hb_repr
    for forbidden in ("raw-ec2-host-worker-99", "SENSITIVE_META"):
        assert forbidden not in hb_repr


def test_job_type_regex_and_payload_limit_constants() -> None:
    """Validate JOB_TYPE_REGEX and 1.5x DB-vs-app JSONB headroom constants."""
    assert JOB_TYPE_REGEX.fullmatch("mock_noop")
    assert JOB_TYPE_REGEX.fullmatch("video_render_v2")
    assert not JOB_TYPE_REGEX.fullmatch("a")
    assert not JOB_TYPE_REGEX.fullmatch("MockNoop")
    assert not JOB_TYPE_REGEX.fullmatch("1_invalid")
    assert not JOB_TYPE_REGEX.fullmatch("bad-hyphen")
    assert not JOB_TYPE_REGEX.fullmatch("a" * 65)

    assert JOB_INPUT_PAYLOAD_APP_MAX_BYTES == 16_384
    assert JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES == 24_576
    assert JOB_RESULT_PAYLOAD_APP_MAX_BYTES == 32_768
    assert JOB_RESULT_PAYLOAD_DB_TEXT_MAX_BYTES == 49_152
    assert JOB_ATTEMPT_RESULT_SUMMARY_APP_MAX_BYTES == 8_192
    assert JOB_ATTEMPT_RESULT_SUMMARY_DB_TEXT_MAX_BYTES == 12_288
    assert WORKER_RUNTIME_METADATA_APP_MAX_BYTES == 4_096
    assert WORKER_RUNTIME_METADATA_DB_TEXT_MAX_BYTES == 6_144


# ---------------------------------------------------------------------------
# B. JSON Payload Serialization & PostgreSQL JSONB Text Expansion Analysis
# ---------------------------------------------------------------------------


def test_jsonb_whitespace_expansion_fits_within_db_ceiling_for_dense_app_boundary_payloads() -> None:
    """Dense compact JSON at the 16 KiB app limit expands under PG JSONB spacing yet fits <= 24 KiB DB cap."""
    # Maximally dense array of 1-digit integers: [0,0,0,...] expands by < 1.5x when spaces are inserted.
    dense_array_payload: dict[str, object] = {"a": [0] * 8_180}
    compact_bytes = _compact_utf8_json_bytes(dense_array_payload)
    pg_text_bytes = _pg_like_jsonb_text_bytes(dense_array_payload)

    assert compact_bytes <= JOB_INPUT_PAYLOAD_APP_MAX_BYTES
    # Proves PostgreSQL JSONB::text is strictly larger than compact canonical JSON!
    assert pg_text_bytes > JOB_INPUT_PAYLOAD_APP_MAX_BYTES
    assert pg_text_bytes <= JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES

    # Dense object with many short keys: {"k0000":1,"k0001":1,...}
    dense_obj_payload: dict[str, object] = {f"k{i:04d}": 1 for i in range(1_630)}
    compact_obj = _compact_utf8_json_bytes(dense_obj_payload)
    pg_text_obj = _pg_like_jsonb_text_bytes(dense_obj_payload)
    assert compact_obj <= JOB_INPUT_PAYLOAD_APP_MAX_BYTES
    assert pg_text_obj > JOB_INPUT_PAYLOAD_APP_MAX_BYTES
    assert pg_text_obj <= JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES


def test_multibyte_unicode_utf8_byte_length_exceeds_character_count() -> None:
    """Multibyte Unicode (Sinhala/emoji) counts UTF-8 octets, not character count."""
    # Sinhala char 'අ' is 3 UTF-8 bytes; emoji '🎬' is 4 UTF-8 bytes.
    payload: dict[str, object] = {"title": "අ" * 3_000 + "🎬" * 1_500}
    char_len = len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False))
    utf8_bytes = _compact_utf8_json_bytes(payload)

    assert char_len < 5_000
    assert utf8_bytes > 15_000
    assert utf8_bytes <= JOB_INPUT_PAYLOAD_APP_MAX_BYTES
    assert _pg_like_jsonb_text_bytes(payload) <= JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES

    # Pushing UTF-8 bytes over the 24 KiB DB text limit even though char count is < 8,200.
    oversized_unicode: dict[str, object] = {"title": "🎬" * 6_200}
    assert len(json.dumps(oversized_unicode, separators=(",", ":"), ensure_ascii=False)) < 6_300
    assert _compact_utf8_json_bytes(oversized_unicode) > JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES


def test_scientific_notation_numeric_expansion_demonstrates_non_equivalence() -> None:
    """Demonstrates why compact JSON text and PostgreSQL JSONB::text are not byte-equivalent for numbers."""
    # In JSON text, '1e100' is 5 bytes, whereas PostgreSQL numeric renders 101 digits (101 bytes).
    compact_repr = '{"n":1e100}'
    expanded_numeric_repr = '{"n": ' + ("1" + "0" * 100) + "}"
    assert len(compact_repr.encode("utf-8")) == 11
    assert len(expanded_numeric_repr.encode("utf-8")) == 108


# ---------------------------------------------------------------------------
# C. Offline SQLite Structural Mirror Integrity Tests (NOT a PG 17 Substitute)
# ---------------------------------------------------------------------------


def _create_sqlite_mirror_engine() -> Engine:
    """Create an in-memory SQLite mirror encoding VF-038 FK/UNIQUE/CHECK semantics offline.

    Note: SQLite lacks PostgreSQL regex '~', JSONB, and ``octet_length(jsonb::text)``;
    those PostgreSQL-native checks are tested against real PostgreSQL 17 in
    ``scripts/verify_ci_migrations.py``.
    """
    engine = create_engine("sqlite:///:memory:")
    event.listen(
        engine,
        "connect",
        lambda dbapi_conn, _record: dbapi_conn.execute("PRAGMA foreign_keys = ON"),
    )
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id TEXT PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE channels (id TEXT PRIMARY KEY)"))
        conn.execute(
            text(
                """
                CREATE TABLE jobs (
                    id TEXT PRIMARY KEY,
                    channel_id TEXT NOT NULL REFERENCES channels(id) ON DELETE RESTRICT,
                    created_by_user_id TEXT REFERENCES users(id) ON DELETE RESTRICT,
                    retried_from_job_id TEXT,
                    job_type TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    priority INTEGER NOT NULL DEFAULT 50,
                    idempotency_key TEXT NOT NULL,
                    request_fingerprint TEXT NOT NULL,
                    input_payload TEXT NOT NULL DEFAULT '{}',
                    result_payload TEXT,
                    progress_percent INTEGER NOT NULL DEFAULT 0,
                    progress_message TEXT,
                    scheduled_for TEXT NOT NULL,
                    expires_at TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    timeout_seconds INTEGER NOT NULL DEFAULT 300,
                    locked_by TEXT,
                    lease_token TEXT,
                    lease_expires_at TEXT,
                    execution_deadline_at TEXT,
                    last_heartbeat_at TEXT,
                    last_error_code TEXT,
                    last_error_message TEXT,
                    cancel_requested_at TEXT,
                    cancel_requested_by TEXT REFERENCES users(id) ON DELETE RESTRICT,
                    cancel_reason TEXT,
                    started_at TEXT,
                    completed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    UNIQUE (channel_id, id),
                    UNIQUE (channel_id, idempotency_key),
                    FOREIGN KEY (channel_id, retried_from_job_id)
                        REFERENCES jobs(channel_id, id) ON DELETE RESTRICT,
                    CHECK (retried_from_job_id IS NULL OR retried_from_job_id <> id),
                    CHECK (status IN ('queued','running','retry_scheduled','cancel_requested','completed','failed','cancelled')),
                    CHECK (priority >= 1 AND priority <= 100),
                    CHECK (length(idempotency_key) >= 1 AND length(idempotency_key) <= 128),
                    CHECK (length(request_fingerprint) = 64),
                    CHECK (length(CAST(input_payload AS BLOB)) <= 24576),
                    CHECK (result_payload IS NULL OR length(CAST(result_payload AS BLOB)) <= 49152),
                    CHECK (progress_percent >= 0 AND progress_percent <= 100),
                    CHECK (progress_message IS NULL OR length(progress_message) <= 200),
                    CHECK (expires_at IS NULL OR expires_at > created_at),
                    CHECK (attempt_count >= 0 AND attempt_count <= max_attempts),
                    CHECK (max_attempts >= 1 AND max_attempts <= 10),
                    CHECK (timeout_seconds >= 5 AND timeout_seconds <= 3600),
                    CHECK (
                        (status IN ('running','cancel_requested')
                         AND locked_by IS NOT NULL
                         AND lease_token IS NOT NULL
                         AND lease_expires_at IS NOT NULL
                         AND execution_deadline_at IS NOT NULL
                         AND lease_expires_at <= execution_deadline_at)
                        OR
                        (status NOT IN ('running','cancel_requested')
                         AND locked_by IS NULL
                         AND lease_token IS NULL
                         AND lease_expires_at IS NULL
                         AND execution_deadline_at IS NULL)
                    ),
                    CHECK (
                        status NOT IN ('running','cancel_requested')
                        OR (started_at IS NOT NULL AND attempt_count >= 1)
                    ),
                    CHECK (
                        execution_deadline_at IS NULL
                        OR (started_at IS NOT NULL AND execution_deadline_at >= started_at)
                    ),
                    CHECK (
                        (cancel_requested_at IS NOT NULL OR (cancel_requested_by IS NULL AND cancel_reason IS NULL))
                        AND (status <> 'cancel_requested' OR cancel_requested_at IS NOT NULL)
                        AND (cancel_requested_at IS NULL OR cancel_requested_at >= created_at)
                    ),
                    CHECK (started_at IS NULL OR started_at >= created_at),
                    CHECK (
                        (status IN ('completed','failed','cancelled')
                         AND completed_at IS NOT NULL
                         AND completed_at >= COALESCE(started_at, created_at))
                        OR
                        (status NOT IN ('completed','failed','cancelled') AND completed_at IS NULL)
                    ),
                    CHECK (version >= 1)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE job_attempts (
                    id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    channel_id TEXT NOT NULL,
                    attempt_number INTEGER NOT NULL,
                    worker_id TEXT NOT NULL,
                    worker_name TEXT NOT NULL,
                    lease_token TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'running',
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    duration_ms INTEGER,
                    error_code TEXT,
                    error_message TEXT,
                    retryable INTEGER,
                    result_summary TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE (job_id, attempt_number),
                    UNIQUE (job_id, lease_token),
                    FOREIGN KEY (channel_id, job_id)
                        REFERENCES jobs(channel_id, id) ON DELETE RESTRICT,
                    CHECK (attempt_number >= 1),
                    CHECK (length(trim(worker_id)) >= 1 AND length(worker_id) <= 128),
                    CHECK (length(trim(worker_name)) >= 1 AND length(worker_name) <= 80),
                    CHECK (status IN ('running','succeeded','retryable_failed','permanent_failed','timed_out','cancelled','lease_expired')),
                    CHECK (
                        (status = 'running' AND finished_at IS NULL AND duration_ms IS NULL)
                        OR
                        (status <> 'running' AND finished_at IS NOT NULL AND finished_at >= started_at)
                    ),
                    CHECK (duration_ms IS NULL OR duration_ms >= 0),
                    CHECK (result_summary IS NULL OR length(CAST(result_summary AS BLOB)) <= 12288)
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
                    current_job_id TEXT REFERENCES jobs(id) ON DELETE SET NULL,
                    concurrency_limit INTEGER NOT NULL DEFAULT 1,
                    supported_job_types TEXT NOT NULL DEFAULT '[]',
                    runtime_metadata TEXT NOT NULL DEFAULT '{}',
                    started_at TEXT NOT NULL,
                    last_heartbeat_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    CHECK (length(trim(worker_id)) >= 1 AND length(worker_id) <= 128),
                    CHECK (length(trim(worker_name)) >= 1 AND length(worker_name) <= 80),
                    CHECK (status IN ('idle','busy','draining','offline')),
                    CHECK (status NOT IN ('idle','offline') OR current_job_id IS NULL),
                    CHECK (concurrency_limit >= 1 AND concurrency_limit <= 8),
                    CHECK (length(CAST(runtime_metadata AS BLOB)) <= 6144),
                    CHECK (last_heartbeat_at >= started_at)
                )
                """
            )
        )
    return engine


def _base_job_params(channel_id: str, *, key: str = "k1") -> dict[str, object]:
    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    return {
        "id": str(uuid.uuid4()),
        "channel_id": channel_id,
        "retried_from_job_id": None,
        "job_type": "mock_noop",
        "status": "queued",
        "priority": 50,
        "idempotency_key": key,
        "request_fingerprint": "a" * 64,
        "input_payload": "{}",
        "result_payload": None,
        "progress_percent": 0,
        "scheduled_for": now.isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "attempt_count": 0,
        "max_attempts": 3,
        "timeout_seconds": 300,
        "locked_by": None,
        "lease_token": None,
        "lease_expires_at": None,
        "execution_deadline_at": None,
        "cancel_requested_at": None,
        "cancel_requested_by": None,
        "cancel_reason": None,
        "started_at": None,
        "completed_at": None,
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
        "version": 1,
    }


_INSERT_JOB_SQL = text(
    """
    INSERT INTO jobs (
        id, channel_id, retried_from_job_id, job_type, status, priority,
        idempotency_key, request_fingerprint, input_payload, result_payload,
        progress_percent, scheduled_for, expires_at, attempt_count, max_attempts,
        timeout_seconds, locked_by, lease_token, lease_expires_at,
        execution_deadline_at, cancel_requested_at, cancel_requested_by,
        cancel_reason, started_at, completed_at, created_at, updated_at, version
    ) VALUES (
        :id, :channel_id, :retried_from_job_id, :job_type, :status, :priority,
        :idempotency_key, :request_fingerprint, :input_payload, :result_payload,
        :progress_percent, :scheduled_for, :expires_at, :attempt_count, :max_attempts,
        :timeout_seconds, :locked_by, :lease_token, :lease_expires_at,
        :execution_deadline_at, :cancel_requested_at, :cancel_requested_by,
        :cancel_reason, :started_at, :completed_at, :created_at, :updated_at, :version
    )
    """
)


@pytest.mark.parametrize(
    ("label", "overrides"),
    [
        ("invalid_status", {"status": "paused"}),
        ("priority_too_low", {"priority": 0}),
        ("priority_too_high", {"priority": 101}),
        ("negative_attempt_count", {"attempt_count": -1}),
        ("attempts_above_max", {"attempt_count": 4, "max_attempts": 3}),
        ("timeout_too_short", {"timeout_seconds": 4}),
        ("timeout_too_long", {"timeout_seconds": 3601}),
        ("progress_negative", {"progress_percent": -1}),
        ("progress_above_100", {"progress_percent": 101}),
        ("expires_before_created", {"expires_at": "2026-12-30T11:59:00+00:00"}),
        ("running_missing_lease", {"status": "running", "started_at": "2026-12-30T12:00:01+00:00", "attempt_count": 1}),
        (
            "queued_with_lease_fields",
            {
                "status": "queued",
                "locked_by": "worker-1",
                "lease_token": str(uuid.uuid4()),
                "lease_expires_at": "2026-12-30T12:02:00+00:00",
                "execution_deadline_at": "2026-12-30T12:05:00+00:00",
            },
        ),
        (
            "lease_exceeds_execution_deadline",
            {
                "status": "running",
                "started_at": "2026-12-30T12:00:01+00:00",
                "attempt_count": 1,
                "locked_by": "worker-1",
                "lease_token": str(uuid.uuid4()),
                "lease_expires_at": "2026-12-30T12:06:00+00:00",
                "execution_deadline_at": "2026-12-30T12:05:00+00:00",
            },
        ),
        (
            "deadline_before_started_at",
            {
                "status": "running",
                "started_at": "2026-12-30T12:03:00+00:00",
                "attempt_count": 1,
                "locked_by": "worker-1",
                "lease_token": str(uuid.uuid4()),
                "lease_expires_at": "2026-12-30T12:01:00+00:00",
                "execution_deadline_at": "2026-12-30T12:02:00+00:00",
            },
        ),
        ("terminal_missing_completed_at", {"status": "completed", "completed_at": None}),
        ("queued_with_completed_at", {"status": "queued", "completed_at": "2026-12-30T12:01:00+00:00"}),
        (
            "cancel_requested_without_timestamp",
            {
                "status": "cancel_requested",
                "started_at": "2026-12-30T12:00:01+00:00",
                "attempt_count": 1,
                "locked_by": "worker-1",
                "lease_token": str(uuid.uuid4()),
                "lease_expires_at": "2026-12-30T12:02:00+00:00",
                "execution_deadline_at": "2026-12-30T12:05:00+00:00",
                "cancel_requested_at": None,
            },
        ),
        ("cancel_reason_without_timestamp", {"cancel_reason": "manual"}),
        ("short_fingerprint", {"request_fingerprint": "abcd"}),
        ("oversized_input_payload", {"input_payload": '{"x":"' + ("a" * 24_600) + '"}'}),
        ("oversized_result_payload", {"result_payload": '{"x":"' + ("a" * 49_200) + '"}'}),
        ("zero_version", {"version": 0}),
    ],
)
def test_sqlite_mirror_rejects_invalid_job_invariants(
    label: str,
    overrides: dict[str, object],
) -> None:
    """Structural mirror rejects invalid job statuses, bounds, leases, deadlines, and payloads."""
    engine = _create_sqlite_mirror_engine()
    try:
        ch_id = str(uuid.uuid4())
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO channels (id) VALUES (:c)"), {"c": ch_id})
        params = _base_job_params(ch_id)
        params.update(overrides)
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(_INSERT_JOB_SQL, params)
    finally:
        engine.dispose()


def test_sqlite_mirror_enforces_retry_idempotency_attempt_and_heartbeat_rules() -> None:
    """Structural mirror validates retries, idempotency scope, attempts RESTRICT, and SET NULL."""
    engine = _create_sqlite_mirror_engine()
    try:
        ch1 = str(uuid.uuid4())
        ch2 = str(uuid.uuid4())
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO channels (id) VALUES (:c1), (:c2)"), {"c1": ch1, "c2": ch2})

            # Valid job on ch1 + same idempotency_key on ch2 allowed; duplicate on ch1 rejected.
            j1 = _base_job_params(ch1, key="shared-key")
            j1["status"] = "failed"
            j1["started_at"] = (now + timedelta(seconds=1)).isoformat()
            j1["completed_at"] = (now + timedelta(seconds=5)).isoformat()
            j1["attempt_count"] = 1
            conn.execute(_INSERT_JOB_SQL, j1)

            j_other_ch = _base_job_params(ch2, key="shared-key")
            conn.execute(_INSERT_JOB_SQL, j_other_ch)

            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(_INSERT_JOB_SQL, _base_job_params(ch1, key="shared-key"))

            # Self-referencing retry rejected.
            j_self = _base_job_params(ch1, key="self-retry")
            j_self["retried_from_job_id"] = j_self["id"]
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(_INSERT_JOB_SQL, j_self)

            # Cross-channel retry rejected by composite FK.
            j_cross = _base_job_params(ch2, key="cross-retry")
            j_cross["retried_from_job_id"] = j1["id"]
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(_INSERT_JOB_SQL, j_cross)

            # Same-channel retry succeeds.
            j_retry = _base_job_params(ch1, key="valid-retry")
            j_retry["retried_from_job_id"] = j1["id"]
            conn.execute(_INSERT_JOB_SQL, j_retry)

            # job_attempts: cross-channel attempt rejected; valid running attempt succeeds.
            tok1 = str(uuid.uuid4())
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(
                        text(
                            "INSERT INTO job_attempts (id, job_id, channel_id, attempt_number, worker_id, worker_name, lease_token, status, started_at, created_at) "
                            "VALUES (:id, :jid, :cid, 1, 'w-1', 'worker-1', :tok, 'running', :ts, :ts)"
                        ),
                        {"id": str(uuid.uuid4()), "jid": j1["id"], "cid": ch2, "tok": tok1, "ts": now.isoformat()},
                    )

            conn.execute(
                text(
                    "INSERT INTO job_attempts (id, job_id, channel_id, attempt_number, worker_id, worker_name, lease_token, status, started_at, created_at) "
                    "VALUES (:id, :jid, :cid, 1, 'w-1', 'worker-1', :tok, 'running', :ts, :ts)"
                ),
                {"id": str(uuid.uuid4()), "jid": j1["id"], "cid": ch1, "tok": tok1, "ts": now.isoformat()},
            )

            # Second running attempt for same job rejected by ux_job_attempts_one_running_per_job.
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(
                        text(
                            "INSERT INTO job_attempts (id, job_id, channel_id, attempt_number, worker_id, worker_name, lease_token, status, started_at, created_at) "
                            "VALUES (:id, :jid, :cid, 2, 'w-2', 'worker-2', :tok, 'running', :ts, :ts)"
                        ),
                        {"id": str(uuid.uuid4()), "jid": j1["id"], "cid": ch1, "tok": str(uuid.uuid4()), "ts": now.isoformat()},
                    )

            # Parent job deletion blocked by ON DELETE RESTRICT while attempts exist.
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(text("DELETE FROM jobs WHERE id = :jid"), {"jid": j1["id"]})

            # worker_heartbeats: idle with current_job_id rejected; busy + ON DELETE SET NULL succeeds!
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(
                        text(
                            "INSERT INTO worker_heartbeats (worker_id, worker_name, status, current_job_id, started_at, last_heartbeat_at, updated_at) "
                            "VALUES ('w-bad', 'worker-bad', 'idle', :jid, :ts, :ts, :ts)"
                        ),
                        {"jid": j_other_ch["id"], "ts": now.isoformat()},
                    )

            conn.execute(
                text(
                    "INSERT INTO worker_heartbeats (worker_id, worker_name, status, current_job_id, started_at, last_heartbeat_at, updated_at) "
                    "VALUES ('w-busy', 'worker-busy', 'busy', :jid, :ts, :ts, :ts)"
                ),
                {"jid": j_other_ch["id"], "ts": now.isoformat()},
            )
            # Deleting j_other_ch (no attempts) triggers ON DELETE SET NULL cleanly even while status='busy'!
            conn.execute(text("DELETE FROM jobs WHERE id = :jid"), {"jid": j_other_ch["id"]})
            hb_row = conn.execute(
                text("SELECT status, current_job_id FROM worker_heartbeats WHERE worker_id = 'w-busy'")
            ).one()
            assert hb_row == ("busy", None)
    finally:
        engine.dispose()
