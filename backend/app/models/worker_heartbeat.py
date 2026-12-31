"""SQLAlchemy ORM model for dedicated AI worker liveness heartbeats."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID as PG_UUID
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.job import Job

# Application compact canonical UTF-8 limit (VF-041/VF-042) vs PostgreSQL
# JSONB::text representation ceiling (1.5x whitespace headroom).
WORKER_RUNTIME_METADATA_APP_MAX_BYTES = 4_096
WORKER_RUNTIME_METADATA_DB_TEXT_MAX_BYTES = 6_144


class WorkerStatus(StrEnum):
    """Allowed liveness states persisted by a background worker process."""

    IDLE = "idle"
    BUSY = "busy"
    DRAINING = "draining"
    OFFLINE = "offline"


class WorkerHeartbeat(Base):
    """Lightweight persisted liveness row for a dedicated ``ai-worker`` process.

    Retention & FK compatibility note:
    - ``current_job_id`` references ``jobs.id`` with ``ON DELETE SET NULL``.
    - ``ck_worker_heartbeats_status_current_job`` forbids a non-null
      ``current_job_id`` for ``idle`` and ``offline`` workers while
      deliberately permitting ``current_job_id IS NULL`` for ``busy`` and
      ``draining`` rows. If a worker crashes while ``busy`` and its expired job
      is later removed by 30-day retention cleanup, PostgreSQL's
      ``ON DELETE SET NULL`` clears ``current_job_id`` cleanly without tripping
      a contradictory CHECK constraint.
    - ``updated_at`` uses ``server_default=func.now()`` and
      ``onupdate=func.now()``; future bulk SQL upserts must set
      ``updated_at = clock_timestamp()`` or ``now()`` explicitly.

    Security note: ``__repr__`` excludes raw ``worker_id`` and
    ``runtime_metadata``; only sanitized operator-facing ``worker_name``,
    ``status``, ``current_job_id``, and ``concurrency_limit`` are shown.
    """

    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(Text, primary_key=True)
    worker_name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=WorkerStatus.IDLE.value,
        server_default=text("'idle'"),
    )
    current_job_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("jobs.id", ondelete="SET NULL"),
        nullable=True,
    )
    concurrency_limit: Mapped[int] = mapped_column(
        SmallInteger,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    supported_job_types: Mapped[list[str]] = mapped_column(
        MutableList.as_mutable(ARRAY(Text)),
        nullable=False,
        default=list,
        server_default=text("'{}'::text[]"),
    )
    runtime_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    last_heartbeat_at: Mapped[datetime] = mapped_column(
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

    current_job: Mapped[Job | None] = relationship(
        "Job",
        foreign_keys=[current_job_id],
    )

    __table_args__ = (
        CheckConstraint(
            "char_length(btrim(worker_id)) >= 1 "
            "AND char_length(worker_id) <= 128 "
            "AND worker_id !~ '[[:cntrl:][:space:]]'",
            name="worker_id_format",
        ),
        CheckConstraint(
            "char_length(btrim(worker_name)) >= 1 AND char_length(worker_name) <= 80",
            name="worker_name_length",
        ),
        CheckConstraint(
            "status IN ('idle', 'busy', 'draining', 'offline')",
            name="status",
        ),
        CheckConstraint(
            "status NOT IN ('idle', 'offline') OR current_job_id IS NULL",
            name="status_current_job",
        ),
        CheckConstraint(
            "concurrency_limit >= 1 AND concurrency_limit <= 8",
            name="concurrency_limit_bounds",
        ),
        CheckConstraint(
            "cardinality(supported_job_types) <= 100",
            name="supported_job_types_max",
        ),
        CheckConstraint(
            f"jsonb_typeof(runtime_metadata) = 'object' "
            f"AND octet_length(runtime_metadata::text) <= {WORKER_RUNTIME_METADATA_DB_TEXT_MAX_BYTES}",
            name="runtime_metadata_valid",
        ),
        CheckConstraint(
            "last_heartbeat_at >= started_at",
            name="heartbeat_gte_started_at",
        ),
        Index(
            "ix_worker_heartbeats_last_heartbeat",
            last_heartbeat_at.desc(),
        ),
    )

    def __repr__(self) -> str:
        """Return a safe representation omitting raw worker_id and runtime_metadata."""
        return (
            f"<WorkerHeartbeat worker_name={self.worker_name!r} "
            f"status={self.status!r} current_job_id={self.current_job_id!r} "
            f"concurrency_limit={self.concurrency_limit!r}>"
        )
