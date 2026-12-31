"""SQLAlchemy ORM model for per-execution background job attempt history."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.job import Job

# Application compact canonical UTF-8 limit (VF-040/VF-042) vs PostgreSQL
# JSONB::text representation ceiling (1.5x whitespace headroom).
JOB_ATTEMPT_RESULT_SUMMARY_APP_MAX_BYTES = 8_192
JOB_ATTEMPT_RESULT_SUMMARY_DB_TEXT_MAX_BYTES = 12_288


class JobAttemptStatus(StrEnum):
    """Allowed execution states for a single background job attempt."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    RETRYABLE_FAILED = "retryable_failed"
    PERMANENT_FAILED = "permanent_failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    LEASE_EXPIRED = "lease_expired"


class JobAttempt(Base):
    """Immutable per-execution attempt record for a logical ``Job``.

    Integrity & concurrency notes:
    - Enforces same-channel parent ownership at the database layer via composite
      foreign key ``fk_job_attempts_channel_job (channel_id, job_id) ->
      jobs(channel_id, id) ON DELETE RESTRICT``.
    - Enforces at most one active ``running`` attempt per logical job via
      PostgreSQL partial unique index ``ux_job_attempts_one_running_per_job``,
      protecting against concurrent double-claiming even under race conditions.
    - Enforces ``ON DELETE RESTRICT`` so parent ``jobs`` rows cannot be deleted
      while execution history exists; future opt-in retention cleanup must
      explicitly delete eligible ``job_attempts`` rows before removing leaf
      parent ``jobs`` rows.
    - Cross-table consistency (matching ``lease_token`` with ``jobs.lease_token``
      and enforcing post-lock ``clock_timestamp()`` deadlines) is owned by
      transactional queue services in VF-039/VF-040.

    Security note: ``__repr__`` excludes ``lease_token``, raw ``worker_id``,
    ``error_message``, and ``result_summary`` to avoid leaking fencing tokens
    or operational details into logs.
    """

    __tablename__ = "job_attempts"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    job_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    worker_id: Mapped[str] = mapped_column(Text, nullable=False)
    worker_name: Mapped[str] = mapped_column(Text, nullable=False)
    lease_token: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=JobAttemptStatus.RUNNING.value,
        server_default=text("'running'"),
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    retryable: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    result_summary: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    job: Mapped[Job] = relationship(
        "Job",
        back_populates="attempts",
        primaryjoin="and_(JobAttempt.channel_id == Job.channel_id, JobAttempt.job_id == Job.id)",
        foreign_keys=[channel_id, job_id],
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["channel_id", "job_id"],
            ["jobs.channel_id", "jobs.id"],
            name="fk_job_attempts_channel_job",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "job_id",
            "attempt_number",
            name="uq_job_attempts_job_id_attempt_number",
        ),
        UniqueConstraint(
            "job_id",
            "lease_token",
            name="uq_job_attempts_job_id_lease_token",
        ),
        CheckConstraint(
            "attempt_number >= 1",
            name="attempt_number_positive",
        ),
        CheckConstraint(
            "char_length(btrim(worker_id)) >= 1 AND char_length(worker_id) <= 128",
            name="worker_id_length",
        ),
        CheckConstraint(
            "char_length(btrim(worker_name)) >= 1 AND char_length(worker_name) <= 80",
            name="worker_name_length",
        ),
        CheckConstraint(
            "status IN ("
            "'running', 'succeeded', 'retryable_failed', 'permanent_failed', "
            "'timed_out', 'cancelled', 'lease_expired'"
            ")",
            name="status",
        ),
        CheckConstraint(
            "("
            "status = 'running' AND finished_at IS NULL AND duration_ms IS NULL"
            ") OR ("
            "status <> 'running' AND finished_at IS NOT NULL AND finished_at >= started_at"
            ")",
            name="finished_status_consistency",
        ),
        CheckConstraint(
            "duration_ms IS NULL OR duration_ms >= 0",
            name="duration_ms_non_negative",
        ),
        CheckConstraint(
            "error_code IS NULL OR ("
            "char_length(btrim(error_code)) >= 1 AND char_length(error_code) <= 64"
            ")",
            name="error_code_length",
        ),
        CheckConstraint(
            "error_message IS NULL OR char_length(error_message) <= 500",
            name="error_message_length",
        ),
        CheckConstraint(
            f"result_summary IS NULL OR ("
            f"jsonb_typeof(result_summary) = 'object' "
            f"AND octet_length(result_summary::text) <= {JOB_ATTEMPT_RESULT_SUMMARY_DB_TEXT_MAX_BYTES}"
            f")",
            name="result_summary_valid",
        ),
        Index(
            "ux_job_attempts_one_running_per_job",
            "job_id",
            unique=True,
            postgresql_where=text("status = 'running'"),
        ),
        Index(
            "ix_job_attempts_job_id_started_at",
            "job_id",
            "started_at",
        ),
    )

    def __repr__(self) -> str:
        """Return a safe representation omitting lease_token, worker_id, and errors."""
        return (
            f"<JobAttempt id={self.id!r} job_id={self.job_id!r} "
            f"attempt_number={self.attempt_number!r} status={self.status!r} "
            f"worker_name={self.worker_name!r}>"
        )
