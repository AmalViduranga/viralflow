"""SQLAlchemy ORM model for channel-scoped asynchronous background jobs."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
import re
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.channel import Channel
    from app.models.job_attempt import JobAttempt

JOB_TYPE_REGEX = re.compile(r"^[a-z][a-z0-9_]{1,63}$")

# Application submission limits (compact canonical UTF-8 JSON validated in VF-039/VF-043).
JOB_INPUT_PAYLOAD_APP_MAX_BYTES = 16_384
JOB_RESULT_PAYLOAD_APP_MAX_BYTES = 32_768

# Database JSONB text representation ceilings (octet_length(col::text)).
# PostgreSQL JSONB::text inserts single spaces after ':' and ',' (up to 1.5x
# expansion on maximally dense compact JSON arrays/objects), so the database
# CHECK provides deterministic 1.5x whitespace headroom over the application
# compact canonical UTF-8 limits while still bounding uncompressed storage.
JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES = 24_576
JOB_RESULT_PAYLOAD_DB_TEXT_MAX_BYTES = 49_152


class JobStatus(StrEnum):
    """Allowed seven-state lifecycle values for a logical background job."""

    QUEUED = "queued"
    RUNNING = "running"
    RETRY_SCHEDULED = "retry_scheduled"
    CANCEL_REQUESTED = "cancel_requested"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


ACTIVE_JOB_STATUSES: frozenset[str] = frozenset(
    {JobStatus.RUNNING.value, JobStatus.CANCEL_REQUESTED.value}
)
TERMINAL_JOB_STATUSES: frozenset[str] = frozenset(
    {
        JobStatus.COMPLETED.value,
        JobStatus.FAILED.value,
        JobStatus.CANCELLED.value,
    }
)


class Job(Base):
    """Channel-scoped logical unit of asynchronous background work.

    Integrity & retention notes:
    - Strictly scoped to a single ``channels.id`` (``ON DELETE RESTRICT``) and
      exposes composite unique key ``uq_jobs_channel_id_id (channel_id, id)``
      so child tables (``job_attempts`` and future Milestones 06–14 domain
      tables) can enforce same-channel referential integrity additively.
    - Manual retries link to the prior terminal job via the composite
      same-channel FK ``fk_jobs_channel_retried_from (channel_id,
      retried_from_job_id) -> jobs(channel_id, id) ON DELETE RESTRICT``,
      preventing both cross-channel retries and self-referencing retries.
    - ``attempts`` uses ``passive_deletes="all"`` with no ORM delete cascade so
      SQLAlchemy never bypasses ``ON DELETE RESTRICT`` on ``job_attempts``;
      future opt-in retention cleanup must explicitly remove eligible attempts
      before deleting leaf parent jobs.
    - Cross-table invariants (such as synchronizing ``jobs.lease_token`` with
      the single active ``job_attempts`` row and evaluating post-lock
      ``clock_timestamp()`` deadlines) are enforced by transactional queue
      services in VF-039/VF-040.
    - ``updated_at`` uses ``server_default=func.now()`` and
      ``onupdate=func.now()``; future bulk SQL updates must set
      ``updated_at = clock_timestamp()`` or ``now()`` explicitly.

    Security note: ``__repr__`` excludes ``input_payload``, ``result_payload``,
    ``lease_token``, ``progress_message``, ``last_error_message``, and
    ``cancel_reason`` to avoid accidental secret or operational detail leakage.
    """

    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("channels.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    retried_from_job_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=True,
    )
    job_type: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=JobStatus.QUEUED.value,
        server_default=text("'queued'"),
    )
    priority: Mapped[int] = mapped_column(
        SmallInteger,
        nullable=False,
        default=50,
        server_default=text("50"),
    )
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    input_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    result_payload: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
    )
    progress_percent: Mapped[int] = mapped_column(
        SmallInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    progress_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    scheduled_for: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=3,
        server_default=text("3"),
    )
    timeout_seconds: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=300,
        server_default=text("300"),
    )
    locked_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=True,
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    execution_deadline_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    cancel_requested_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    cancel_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )

    channel: Mapped[Channel] = relationship(
        "Channel",
        back_populates="jobs",
        foreign_keys=[channel_id],
    )
    attempts: Mapped[list[JobAttempt]] = relationship(
        "JobAttempt",
        back_populates="job",
        primaryjoin="and_(Job.channel_id == JobAttempt.channel_id, Job.id == JobAttempt.job_id)",
        foreign_keys="[JobAttempt.channel_id, JobAttempt.job_id]",
        passive_deletes="all",
    )

    __table_args__ = (
        UniqueConstraint("channel_id", "id", name="uq_jobs_channel_id_id"),
        UniqueConstraint(
            "channel_id",
            "idempotency_key",
            name="uq_jobs_channel_id_idempotency_key",
        ),
        ForeignKeyConstraint(
            ["channel_id", "retried_from_job_id"],
            ["jobs.channel_id", "jobs.id"],
            name="fk_jobs_channel_retried_from",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "retried_from_job_id IS NULL OR retried_from_job_id <> id",
            name="no_self_retry",
        ),
        CheckConstraint(
            "job_type ~ '^[a-z][a-z0-9_]{1,63}$'",
            name="job_type_format",
        ),
        CheckConstraint(
            "status IN ("
            "'queued', 'running', 'retry_scheduled', 'cancel_requested', "
            "'completed', 'failed', 'cancelled'"
            ")",
            name="status",
        ),
        CheckConstraint(
            "priority >= 1 AND priority <= 100",
            name="priority_bounds",
        ),
        CheckConstraint(
            "char_length(idempotency_key) >= 1 "
            "AND char_length(idempotency_key) <= 128 "
            "AND idempotency_key !~ '[[:cntrl:][:space:]]'",
            name="idempotency_key_format",
        ),
        CheckConstraint(
            "request_fingerprint ~ '^[0-9a-f]{64}$'",
            name="request_fingerprint_format",
        ),
        CheckConstraint(
            f"jsonb_typeof(input_payload) = 'object' "
            f"AND octet_length(input_payload::text) <= {JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES}",
            name="input_payload_valid",
        ),
        CheckConstraint(
            f"result_payload IS NULL OR ("
            f"jsonb_typeof(result_payload) = 'object' "
            f"AND octet_length(result_payload::text) <= {JOB_RESULT_PAYLOAD_DB_TEXT_MAX_BYTES}"
            f")",
            name="result_payload_valid",
        ),
        CheckConstraint(
            "progress_percent >= 0 AND progress_percent <= 100",
            name="progress_percent_bounds",
        ),
        CheckConstraint(
            "progress_message IS NULL OR char_length(progress_message) <= 200",
            name="progress_message_length",
        ),
        CheckConstraint(
            "expires_at IS NULL OR expires_at > created_at",
            name="expires_at_gt_created_at",
        ),
        CheckConstraint(
            "attempt_count >= 0 AND attempt_count <= max_attempts",
            name="attempt_count_bounds",
        ),
        CheckConstraint(
            "max_attempts >= 1 AND max_attempts <= 10",
            name="max_attempts_bounds",
        ),
        CheckConstraint(
            "timeout_seconds >= 5 AND timeout_seconds <= 3600",
            name="timeout_seconds_bounds",
        ),
        CheckConstraint(
            "locked_by IS NULL OR ("
            "char_length(btrim(locked_by)) >= 1 AND char_length(locked_by) <= 128"
            ")",
            name="locked_by_length",
        ),
        CheckConstraint(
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
            name="lease_status_consistency",
        ),
        CheckConstraint(
            "status NOT IN ('running', 'cancel_requested') "
            "OR (started_at IS NOT NULL AND attempt_count >= 1)",
            name="active_requires_started_and_attempt",
        ),
        CheckConstraint(
            "execution_deadline_at IS NULL "
            "OR (started_at IS NOT NULL AND execution_deadline_at >= started_at)",
            name="execution_deadline_gte_started_at",
        ),
        CheckConstraint(
            "last_heartbeat_at IS NULL OR last_heartbeat_at >= created_at",
            name="last_heartbeat_at_gte_created_at",
        ),
        CheckConstraint(
            "last_error_code IS NULL OR ("
            "char_length(btrim(last_error_code)) >= 1 AND char_length(last_error_code) <= 64"
            ")",
            name="last_error_code_length",
        ),
        CheckConstraint(
            "last_error_message IS NULL OR char_length(last_error_message) <= 500",
            name="last_error_message_length",
        ),
        CheckConstraint(
            "cancel_reason IS NULL OR char_length(cancel_reason) <= 200",
            name="cancel_reason_length",
        ),
        CheckConstraint(
            "(cancel_requested_at IS NOT NULL OR (cancel_requested_by IS NULL AND cancel_reason IS NULL)) "
            "AND (status <> 'cancel_requested' OR cancel_requested_at IS NOT NULL) "
            "AND (cancel_requested_at IS NULL OR cancel_requested_at >= created_at)",
            name="cancel_metadata_consistency",
        ),
        CheckConstraint(
            "started_at IS NULL OR started_at >= created_at",
            name="started_at_gte_created_at",
        ),
        CheckConstraint(
            "("
            "status IN ('completed', 'failed', 'cancelled') "
            "AND completed_at IS NOT NULL "
            "AND completed_at >= COALESCE(started_at, created_at)"
            ") OR ("
            "status NOT IN ('completed', 'failed', 'cancelled') "
            "AND completed_at IS NULL"
            ")",
            name="terminal_completed_at",
        ),
        CheckConstraint(
            "version >= 1",
            name="version_positive",
        ),
        Index(
            "ix_jobs_claimable",
            priority.desc(),
            "scheduled_for",
            "created_at",
            "id",
            postgresql_where=text("status IN ('queued', 'retry_scheduled')"),
        ),
        Index(
            "ix_jobs_running_lease_expires",
            "lease_expires_at",
            postgresql_where=text("status IN ('running', 'cancel_requested')"),
        ),
        Index(
            "ix_jobs_channel_active",
            "channel_id",
            postgresql_where=text("status IN ('running', 'cancel_requested')"),
        ),
        Index(
            "ix_jobs_channel_status_created",
            "channel_id",
            "status",
            created_at.desc(),
        ),
        Index(
            "ix_jobs_status_type_created",
            "status",
            "job_type",
            created_at.desc(),
        ),
        Index(
            "ix_jobs_retried_from_job_id",
            "retried_from_job_id",
            postgresql_where=text("retried_from_job_id IS NOT NULL"),
        ),
        Index(
            "ix_jobs_terminal_completed_at",
            "completed_at",
            postgresql_where=text("status IN ('completed', 'failed', 'cancelled')"),
        ),
    )

    def __repr__(self) -> str:
        """Return a safe representation omitting payloads, lease tokens, and errors."""
        return (
            f"<Job id={self.id!r} channel_id={self.channel_id!r} "
            f"job_type={self.job_type!r} status={self.status!r} "
            f"attempt_count={self.attempt_count!r} version={self.version!r}>"
        )
