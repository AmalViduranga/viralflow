"""add background job queue tables

Revision ID: 9f4a2c8e6b1d
Revises: 7e3c9b4d1a2f
Create Date: 2026-12-30 21:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "9f4a2c8e6b1d"
down_revision: Union[str, Sequence[str], None] = "7e3c9b4d1a2f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create jobs, job_attempts, and worker_heartbeats additively (VF-038).

    Migration classification: strictly additive schema migration.
    - Adds three new tables (``jobs``, ``job_attempts``, ``worker_heartbeats``),
      bringing total application tables from 11 to 14 plus ``alembic_version``.
    - Leaves all 11 existing application tables and any existing user, channel,
      authentication, and audit records completely untouched.
    - Enforces same-channel ownership via ``channels.id`` (``ON DELETE RESTRICT``),
      composite same-channel retry FK ``fk_jobs_channel_retried_from``,
      composite same-channel attempt FK ``fk_job_attempts_channel_job``
      (``ON DELETE RESTRICT`` for explicit leaf-first retention cleanup),
      partial unique index ``ux_job_attempts_one_running_per_job``,
      7-state job / attempt / worker invariants, and bounded uncompressed
      PostgreSQL JSONB text size limits.
    """
    # 1. jobs
    op.create_table(
        "jobs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("channel_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("retried_from_job_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("job_type", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.Text(),
            server_default=sa.text("'queued'"),
            nullable=False,
        ),
        sa.Column(
            "priority",
            sa.SmallInteger(),
            server_default=sa.text("50"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("request_fingerprint", sa.Text(), nullable=False),
        sa.Column(
            "input_payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "result_payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "progress_percent",
            sa.SmallInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("progress_message", sa.Text(), nullable=True),
        sa.Column(
            "scheduled_for",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "max_attempts",
            sa.Integer(),
            server_default=sa.text("3"),
            nullable=False,
        ),
        sa.Column(
            "timeout_seconds",
            sa.Integer(),
            server_default=sa.text("300"),
            nullable=False,
        ),
        sa.Column("locked_by", sa.Text(), nullable=True),
        sa.Column("lease_token", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("execution_deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.Text(), nullable=True),
        sa.Column("last_error_message", sa.Text(), nullable=True),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_requested_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("cancel_reason", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_jobs")),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_jobs_channel_id_channels"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"],
            ["users.id"],
            name=op.f("fk_jobs_created_by_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["cancel_requested_by"],
            ["users.id"],
            name=op.f("fk_jobs_cancel_requested_by_users"),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("channel_id", "id", name=op.f("uq_jobs_channel_id_id")),
        sa.UniqueConstraint(
            "channel_id",
            "idempotency_key",
            name=op.f("uq_jobs_channel_id_idempotency_key"),
        ),
        sa.ForeignKeyConstraint(
            ["channel_id", "retried_from_job_id"],
            ["jobs.channel_id", "jobs.id"],
            name=op.f("fk_jobs_channel_retried_from"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "retried_from_job_id IS NULL OR retried_from_job_id <> id",
            name=op.f("ck_jobs_no_self_retry"),
        ),
        sa.CheckConstraint(
            "job_type ~ '^[a-z][a-z0-9_]{1,63}$'",
            name=op.f("ck_jobs_job_type_format"),
        ),
        sa.CheckConstraint(
            "status IN ("
            "'queued', 'running', 'retry_scheduled', 'cancel_requested', "
            "'completed', 'failed', 'cancelled'"
            ")",
            name=op.f("ck_jobs_status"),
        ),
        sa.CheckConstraint(
            "priority >= 1 AND priority <= 100",
            name=op.f("ck_jobs_priority_bounds"),
        ),
        sa.CheckConstraint(
            "char_length(idempotency_key) >= 1 "
            "AND char_length(idempotency_key) <= 128 "
            "AND idempotency_key !~ '[[:cntrl:][:space:]]'",
            name=op.f("ck_jobs_idempotency_key_format"),
        ),
        sa.CheckConstraint(
            "request_fingerprint ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_jobs_request_fingerprint_format"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(input_payload) = 'object' "
            "AND octet_length(input_payload::text) <= 24576",
            name=op.f("ck_jobs_input_payload_valid"),
        ),
        sa.CheckConstraint(
            "result_payload IS NULL OR ("
            "jsonb_typeof(result_payload) = 'object' "
            "AND octet_length(result_payload::text) <= 49152"
            ")",
            name=op.f("ck_jobs_result_payload_valid"),
        ),
        sa.CheckConstraint(
            "progress_percent >= 0 AND progress_percent <= 100",
            name=op.f("ck_jobs_progress_percent_bounds"),
        ),
        sa.CheckConstraint(
            "progress_message IS NULL OR char_length(progress_message) <= 200",
            name=op.f("ck_jobs_progress_message_length"),
        ),
        sa.CheckConstraint(
            "expires_at IS NULL OR expires_at > created_at",
            name=op.f("ck_jobs_expires_at_gt_created_at"),
        ),
        sa.CheckConstraint(
            "attempt_count >= 0 AND attempt_count <= max_attempts",
            name=op.f("ck_jobs_attempt_count_bounds"),
        ),
        sa.CheckConstraint(
            "max_attempts >= 1 AND max_attempts <= 10",
            name=op.f("ck_jobs_max_attempts_bounds"),
        ),
        sa.CheckConstraint(
            "timeout_seconds >= 5 AND timeout_seconds <= 3600",
            name=op.f("ck_jobs_timeout_seconds_bounds"),
        ),
        sa.CheckConstraint(
            "locked_by IS NULL OR ("
            "char_length(btrim(locked_by)) >= 1 AND char_length(locked_by) <= 128"
            ")",
            name=op.f("ck_jobs_locked_by_length"),
        ),
        sa.CheckConstraint(
            "("
            "status IN ('running', 'cancel_requested') "
            "AND locked_by IS NOT NULL "
            "AND lease_token IS NOT NULL "
            "AND lease_expires_at IS NOT NULL "
            "AND execution_deadline_at IS NOT NULL "
            "AND lease_expires_at <= execution_deadline_at"
            ") OR ("
            "status NOT IN ('running', 'cancel_requested') "
            "AND locked_by IS NULL "
            "AND lease_token IS NULL "
            "AND lease_expires_at IS NULL "
            "AND execution_deadline_at IS NULL"
            ")",
            name=op.f("ck_jobs_lease_status_consistency"),
        ),
        sa.CheckConstraint(
            "status NOT IN ('running', 'cancel_requested') "
            "OR (started_at IS NOT NULL AND attempt_count >= 1)",
            name=op.f("ck_jobs_active_requires_started_and_attempt"),
        ),
        sa.CheckConstraint(
            "execution_deadline_at IS NULL "
            "OR (started_at IS NOT NULL AND execution_deadline_at >= started_at)",
            name=op.f("ck_jobs_execution_deadline_gte_started_at"),
        ),
        sa.CheckConstraint(
            "last_heartbeat_at IS NULL OR last_heartbeat_at >= created_at",
            name=op.f("ck_jobs_last_heartbeat_at_gte_created_at"),
        ),
        sa.CheckConstraint(
            "last_error_code IS NULL OR ("
            "char_length(btrim(last_error_code)) >= 1 AND char_length(last_error_code) <= 64"
            ")",
            name=op.f("ck_jobs_last_error_code_length"),
        ),
        sa.CheckConstraint(
            "last_error_message IS NULL OR char_length(last_error_message) <= 500",
            name=op.f("ck_jobs_last_error_message_length"),
        ),
        sa.CheckConstraint(
            "cancel_reason IS NULL OR char_length(cancel_reason) <= 200",
            name=op.f("ck_jobs_cancel_reason_length"),
        ),
        sa.CheckConstraint(
            "(cancel_requested_at IS NOT NULL OR (cancel_requested_by IS NULL AND cancel_reason IS NULL)) "
            "AND (status <> 'cancel_requested' OR cancel_requested_at IS NOT NULL) "
            "AND (cancel_requested_at IS NULL OR cancel_requested_at >= created_at)",
            name=op.f("ck_jobs_cancel_metadata_consistency"),
        ),
        sa.CheckConstraint(
            "started_at IS NULL OR started_at >= created_at",
            name=op.f("ck_jobs_started_at_gte_created_at"),
        ),
        sa.CheckConstraint(
            "("
            "status IN ('completed', 'failed', 'cancelled') "
            "AND completed_at IS NOT NULL "
            "AND completed_at >= COALESCE(started_at, created_at)"
            ") OR ("
            "status NOT IN ('completed', 'failed', 'cancelled') "
            "AND completed_at IS NULL"
            ")",
            name=op.f("ck_jobs_terminal_completed_at"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_jobs_version_positive"),
        ),
    )
    op.create_index(
        op.f("ix_jobs_claimable"),
        "jobs",
        [sa.desc(sa.column("priority")), "scheduled_for", "created_at", "id"],
        unique=False,
        postgresql_where=sa.text("status IN ('queued', 'retry_scheduled')"),
    )
    op.create_index(
        op.f("ix_jobs_running_lease_expires"),
        "jobs",
        ["lease_expires_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('running', 'cancel_requested')"),
    )
    op.create_index(
        op.f("ix_jobs_channel_active"),
        "jobs",
        ["channel_id"],
        unique=False,
        postgresql_where=sa.text("status IN ('running', 'cancel_requested')"),
    )
    op.create_index(
        op.f("ix_jobs_channel_status_created"),
        "jobs",
        ["channel_id", "status", sa.desc(sa.column("created_at"))],
        unique=False,
    )
    op.create_index(
        op.f("ix_jobs_status_type_created"),
        "jobs",
        ["status", "job_type", sa.desc(sa.column("created_at"))],
        unique=False,
    )
    op.create_index(
        op.f("ix_jobs_retried_from_job_id"),
        "jobs",
        ["retried_from_job_id"],
        unique=False,
        postgresql_where=sa.text("retried_from_job_id IS NOT NULL"),
    )
    op.create_index(
        op.f("ix_jobs_terminal_completed_at"),
        "jobs",
        ["completed_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('completed', 'failed', 'cancelled')"),
    )

    # 2. job_attempts
    op.create_table(
        "job_attempts",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("channel_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("worker_id", sa.Text(), nullable=False),
        sa.Column("worker_name", sa.Text(), nullable=False),
        sa.Column("lease_token", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "status",
            sa.Text(),
            server_default=sa.text("'running'"),
            nullable=False,
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("retryable", sa.Boolean(), nullable=True),
        sa.Column(
            "result_summary",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_attempts")),
        sa.ForeignKeyConstraint(
            ["channel_id", "job_id"],
            ["jobs.channel_id", "jobs.id"],
            name=op.f("fk_job_attempts_channel_job"),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "job_id",
            "attempt_number",
            name=op.f("uq_job_attempts_job_id_attempt_number"),
        ),
        sa.UniqueConstraint(
            "job_id",
            "lease_token",
            name=op.f("uq_job_attempts_job_id_lease_token"),
        ),
        sa.CheckConstraint(
            "attempt_number >= 1",
            name=op.f("ck_job_attempts_attempt_number_positive"),
        ),
        sa.CheckConstraint(
            "char_length(btrim(worker_id)) >= 1 AND char_length(worker_id) <= 128",
            name=op.f("ck_job_attempts_worker_id_length"),
        ),
        sa.CheckConstraint(
            "char_length(btrim(worker_name)) >= 1 AND char_length(worker_name) <= 80",
            name=op.f("ck_job_attempts_worker_name_length"),
        ),
        sa.CheckConstraint(
            "status IN ("
            "'running', 'succeeded', 'retryable_failed', 'permanent_failed', "
            "'timed_out', 'cancelled', 'lease_expired'"
            ")",
            name=op.f("ck_job_attempts_status"),
        ),
        sa.CheckConstraint(
            "("
            "status = 'running' AND finished_at IS NULL AND duration_ms IS NULL"
            ") OR ("
            "status <> 'running' AND finished_at IS NOT NULL AND finished_at >= started_at"
            ")",
            name=op.f("ck_job_attempts_finished_status_consistency"),
        ),
        sa.CheckConstraint(
            "duration_ms IS NULL OR duration_ms >= 0",
            name=op.f("ck_job_attempts_duration_ms_non_negative"),
        ),
        sa.CheckConstraint(
            "error_code IS NULL OR ("
            "char_length(btrim(error_code)) >= 1 AND char_length(error_code) <= 64"
            ")",
            name=op.f("ck_job_attempts_error_code_length"),
        ),
        sa.CheckConstraint(
            "error_message IS NULL OR char_length(error_message) <= 500",
            name=op.f("ck_job_attempts_error_message_length"),
        ),
        sa.CheckConstraint(
            "result_summary IS NULL OR ("
            "jsonb_typeof(result_summary) = 'object' "
            "AND octet_length(result_summary::text) <= 12288"
            ")",
            name=op.f("ck_job_attempts_result_summary_valid"),
        ),
    )
    op.create_index(
        op.f("ux_job_attempts_one_running_per_job"),
        "job_attempts",
        ["job_id"],
        unique=True,
        postgresql_where=sa.text("status = 'running'"),
    )
    op.create_index(
        op.f("ix_job_attempts_job_id_started_at"),
        "job_attempts",
        ["job_id", "started_at"],
        unique=False,
    )

    # 3. worker_heartbeats
    op.create_table(
        "worker_heartbeats",
        sa.Column("worker_id", sa.Text(), nullable=False),
        sa.Column("worker_name", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.Text(),
            server_default=sa.text("'idle'"),
            nullable=False,
        ),
        sa.Column("current_job_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "concurrency_limit",
            sa.SmallInteger(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column(
            "supported_job_types",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column(
            "runtime_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_heartbeat_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("worker_id", name=op.f("pk_worker_heartbeats")),
        sa.ForeignKeyConstraint(
            ["current_job_id"],
            ["jobs.id"],
            name=op.f("fk_worker_heartbeats_current_job_id_jobs"),
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "char_length(btrim(worker_id)) >= 1 "
            "AND char_length(worker_id) <= 128 "
            "AND worker_id !~ '[[:cntrl:][:space:]]'",
            name=op.f("ck_worker_heartbeats_worker_id_format"),
        ),
        sa.CheckConstraint(
            "char_length(btrim(worker_name)) >= 1 AND char_length(worker_name) <= 80",
            name=op.f("ck_worker_heartbeats_worker_name_length"),
        ),
        sa.CheckConstraint(
            "status IN ('idle', 'busy', 'draining', 'offline')",
            name=op.f("ck_worker_heartbeats_status"),
        ),
        sa.CheckConstraint(
            "status NOT IN ('idle', 'offline') OR current_job_id IS NULL",
            name=op.f("ck_worker_heartbeats_status_current_job"),
        ),
        sa.CheckConstraint(
            "concurrency_limit >= 1 AND concurrency_limit <= 8",
            name=op.f("ck_worker_heartbeats_concurrency_limit_bounds"),
        ),
        sa.CheckConstraint(
            "cardinality(supported_job_types) <= 100",
            name=op.f("ck_worker_heartbeats_supported_job_types_max"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(runtime_metadata) = 'object' "
            "AND octet_length(runtime_metadata::text) <= 6144",
            name=op.f("ck_worker_heartbeats_runtime_metadata_valid"),
        ),
        sa.CheckConstraint(
            "last_heartbeat_at >= started_at",
            name=op.f("ck_worker_heartbeats_heartbeat_gte_started_at"),
        ),
    )
    op.create_index(
        op.f("ix_worker_heartbeats_last_heartbeat"),
        "worker_heartbeats",
        [sa.desc(sa.column("last_heartbeat_at"))],
        unique=False,
    )


def downgrade() -> None:
    """Safely revert Milestone 05 job queue tables back to 7e3c9b4d1a2f.

    Concurrency & data-loss safety guarantees:
    - Verifies ``READ COMMITTED`` isolation so post-lock emptiness checks
      observe a fresh snapshot of every row committed before lock acquisition
      (fails closed with SQLSTATE ``25001`` otherwise).
    - Enforces a bounded 5-second transaction-local ``lock_timeout`` ceiling
      without loosening a stricter caller-configured timeout, failing safely
      with SQLSTATE ``55P03`` if conflicting locks cannot be acquired.
    - Acquires ``ACCESS EXCLUSIVE`` locks in deterministic parent-to-child
      order (``jobs, job_attempts, worker_heartbeats``) inside the same
      Alembic transaction as the subsequent ``DROP`` statements, closing the
      TOCTOU race window where concurrent writes could otherwise commit
      between the emptiness checks and ``DROP TABLE``.
    - Fails closed with SQLSTATE ``22023`` before dropping any table if
      ``job_attempts``, ``jobs``, or ``worker_heartbeats`` contain rows.
    - Preserves all 11 prior application tables untouched.
    """
    op.execute(
        """
DO $$
DECLARE
    blocking_count integer;
    current_lock_timeout_ms bigint;
    current_isolation text;
BEGIN
    current_isolation := pg_catalog.current_setting('transaction_isolation');
    IF current_isolation <> 'read committed' THEN
        RAISE EXCEPTION
            'Refusing downgrade to 7e3c9b4d1a2f: downgrade safety guard requires READ COMMITTED isolation (current: %).',
            current_isolation
            USING ERRCODE = '25001';
    END IF;

    SELECT setting::bigint INTO current_lock_timeout_ms
    FROM pg_catalog.pg_settings
    WHERE name = 'lock_timeout';

    IF current_lock_timeout_ms = 0 OR current_lock_timeout_ms > 5000 THEN
        PERFORM pg_catalog.set_config('lock_timeout', '5000ms', true);
    END IF;

    LOCK TABLE jobs, job_attempts, worker_heartbeats IN ACCESS EXCLUSIVE MODE;

    SELECT COUNT(*) INTO blocking_count FROM job_attempts;
    IF blocking_count > 0 THEN
        RAISE EXCEPTION
            'Refusing downgrade to 7e3c9b4d1a2f: % job_attempts row(s) would be permanently lost.',
            blocking_count
            USING ERRCODE = '22023';
    END IF;

    SELECT COUNT(*) INTO blocking_count FROM jobs;
    IF blocking_count > 0 THEN
        RAISE EXCEPTION
            'Refusing downgrade to 7e3c9b4d1a2f: % jobs row(s) would be permanently lost.',
            blocking_count
            USING ERRCODE = '22023';
    END IF;

    SELECT COUNT(*) INTO blocking_count FROM worker_heartbeats;
    IF blocking_count > 0 THEN
        RAISE EXCEPTION
            'Refusing downgrade to 7e3c9b4d1a2f: % worker_heartbeats row(s) would be permanently lost.',
            blocking_count
            USING ERRCODE = '22023';
    END IF;
END $$
        """.strip()
    )

    # 1. Drop worker_heartbeats
    op.drop_index(
        op.f("ix_worker_heartbeats_last_heartbeat"),
        table_name="worker_heartbeats",
    )
    op.drop_table("worker_heartbeats")

    # 2. Drop job_attempts
    op.drop_index(
        op.f("ix_job_attempts_job_id_started_at"),
        table_name="job_attempts",
    )
    op.drop_index(
        op.f("ux_job_attempts_one_running_per_job"),
        table_name="job_attempts",
        postgresql_where=sa.text("status = 'running'"),
    )
    op.drop_table("job_attempts")

    # 3. Drop jobs
    op.drop_index(
        op.f("ix_jobs_terminal_completed_at"),
        table_name="jobs",
        postgresql_where=sa.text("status IN ('completed', 'failed', 'cancelled')"),
    )
    op.drop_index(
        op.f("ix_jobs_retried_from_job_id"),
        table_name="jobs",
        postgresql_where=sa.text("retried_from_job_id IS NOT NULL"),
    )
    op.drop_index(
        op.f("ix_jobs_status_type_created"),
        table_name="jobs",
    )
    op.drop_index(
        op.f("ix_jobs_channel_status_created"),
        table_name="jobs",
    )
    op.drop_index(
        op.f("ix_jobs_channel_active"),
        table_name="jobs",
        postgresql_where=sa.text("status IN ('running', 'cancel_requested')"),
    )
    op.drop_index(
        op.f("ix_jobs_running_lease_expires"),
        table_name="jobs",
        postgresql_where=sa.text("status IN ('running', 'cancel_requested')"),
    )
    op.drop_index(
        op.f("ix_jobs_claimable"),
        table_name="jobs",
        postgresql_where=sa.text("status IN ('queued', 'retry_scheduled')"),
    )
    op.drop_table("jobs")
