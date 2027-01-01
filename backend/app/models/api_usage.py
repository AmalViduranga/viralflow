"""SQLAlchemy ORM model for shared free-tier API quota ledger (VF-048)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
import uuid

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ApiUsageMetric(StrEnum):
    """Quota dimensions supported across free-tier discovery and AI providers."""

    RPM = "rpm"
    RPD = "rpd"
    TPM = "tpm"
    ITPM = "itpm"
    OTPM = "otpm"
    TPD = "tpd"
    QUOTA_UNITS = "quota_units"
    SEARCH_CALLS_DAY = "search_calls_day"
    VIDEOS_INSERT_CALLS_DAY = "videos_insert_calls_day"


class ApiUsageWindowKind(StrEnum):
    """Window accounting strategy for a quota reservation row."""

    ROLLING_SECONDS = "rolling_seconds"
    CALENDAR_DAY_TZ = "calendar_day_tz"


class ApiUsageState(StrEnum):
    """Six-state reservation, dispatch, and reconciliation lifecycle."""

    RESERVED = "reserved"
    DISPATCHING = "dispatching"
    CONFIRMED = "confirmed"
    RELEASED = "released"
    UNKNOWN = "unknown"
    EXPIRED = "expired"


class ApiUsage(Base):
    """Concurrency-safe free-tier API quota reservation and consumption ledger.

    Integrity & retention guarantees:
    - Uses ``model_id NOT NULL DEFAULT ''`` so provider-global (``''``) and
      model-specific rows coexist cleanly under PostgreSQL unique constraint
      ``uq_api_usage_scope_metric_request_key (provider, model_id, quota_scope,
      metric, request_key)`` without ``NULL`` uniqueness collisions.
    - Allows one ``physical_attempt_id`` to reserve multiple independent quota
      dimensions (e.g., ``rpm``, ``rpd``, ``tpm``) across global and model scopes.
    - Enforces strict dispatch-marker invariants: ``dispatching``, ``confirmed``,
      and ``unknown`` require ``dispatched_at IS NOT NULL``; ``reserved``,
      ``released``, and ``expired`` forbid ``dispatched_at``.
    - Links optionally to ``jobs.id`` and ``job_attempts.id`` with
      ``ON DELETE SET NULL`` so 30-day job cleanup never destroys quota history.
    """

    __tablename__ = "api_usage"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model_id: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        server_default=text("''"),
    )
    quota_scope: Mapped[str] = mapped_column(Text, nullable=False)
    metric: Mapped[str] = mapped_column(Text, nullable=False)
    logical_operation_id: Mapped[str] = mapped_column(Text, nullable=False)
    physical_attempt_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
    )
    request_key: Mapped[str] = mapped_column(Text, nullable=False)
    channel_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("channels.id", ondelete="RESTRICT"),
        nullable=True,
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("jobs.id", ondelete="SET NULL"),
        nullable=True,
    )
    job_attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("job_attempts.id", ondelete="SET NULL"),
        nullable=True,
    )
    window_kind: Mapped[str] = mapped_column(Text, nullable=False)
    bucket_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    bucket_end: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    units_reserved: Mapped[int] = mapped_column(BigInteger, nullable=False)
    units_confirmed: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dispatched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    state: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=ApiUsageState.RESERVED.value,
        server_default=text("'reserved'"),
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    reconciled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    provider_status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failure_code: Mapped[str | None] = mapped_column(Text, nullable=True)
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

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "model_id",
            "quota_scope",
            "metric",
            "request_key",
            name="uq_api_usage_scope_metric_request_key",
        ),
        CheckConstraint(
            "provider ~ '^[a-z][a-z0-9_-]{1,63}$'",
            name="provider_format",
        ),
        CheckConstraint(
            "char_length(model_id) <= 128 AND model_id !~ '[[:cntrl:][:space:]]'",
            name="model_id_length",
        ),
        CheckConstraint(
            "char_length(btrim(quota_scope)) >= 1 "
            "AND char_length(quota_scope) <= 128 "
            "AND quota_scope !~ '[[:cntrl:][:space:]]'",
            name="quota_scope_format",
        ),
        CheckConstraint(
            "metric IN ("
            "'rpm', 'rpd', 'tpm', 'itpm', 'otpm', 'tpd', "
            "'quota_units', 'search_calls_day', 'videos_insert_calls_day'"
            ")",
            name="metric",
        ),
        CheckConstraint(
            "char_length(btrim(logical_operation_id)) >= 1 "
            "AND char_length(logical_operation_id) <= 128",
            name="logical_operation_id_length",
        ),
        CheckConstraint(
            "char_length(request_key) >= 1 "
            "AND char_length(request_key) <= 200 "
            "AND request_key !~ '[[:cntrl:][:space:]]'",
            name="request_key_format",
        ),
        CheckConstraint(
            "window_kind IN ('rolling_seconds', 'calendar_day_tz')",
            name="window_kind",
        ),
        CheckConstraint(
            "bucket_end > bucket_start",
            name="bucket_bounds",
        ),
        CheckConstraint(
            "units_reserved >= 0",
            name="units_reserved_non_negative",
        ),
        CheckConstraint(
            "units_confirmed IS NULL OR units_confirmed >= 0",
            name="units_confirmed_non_negative",
        ),
        CheckConstraint(
            "state IN ('reserved', 'dispatching', 'confirmed', 'released', 'unknown', 'expired')",
            name="state",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="expires_at_gt_created_at",
        ),
        CheckConstraint(
            "state NOT IN ('dispatching', 'confirmed', 'unknown') OR dispatched_at IS NOT NULL",
            name="dispatched_requires_marker",
        ),
        CheckConstraint(
            "state NOT IN ('reserved', 'released', 'expired') OR dispatched_at IS NULL",
            name="non_dispatched_forbids_marker",
        ),
        CheckConstraint(
            "state <> 'confirmed' OR (units_confirmed IS NOT NULL AND reconciled_at IS NOT NULL)",
            name="confirmed_requires_units",
        ),
        CheckConstraint(
            "provider_status_code IS NULL OR ("
            "provider_status_code >= 100 AND provider_status_code <= 599"
            ")",
            name="provider_status_code_bounds",
        ),
        CheckConstraint(
            "failure_code IS NULL OR ("
            "char_length(btrim(failure_code)) >= 1 AND char_length(failure_code) <= 128"
            ")",
            name="failure_code_length",
        ),
        Index(
            "ix_api_usage_calendar_lookup",
            "provider",
            "model_id",
            "quota_scope",
            "metric",
            "bucket_start",
            "state",
        ),
        Index(
            "ix_api_usage_rolling_dispatched",
            "provider",
            "model_id",
            "quota_scope",
            "metric",
            "dispatched_at",
            postgresql_where=text("dispatched_at IS NOT NULL"),
        ),
        Index(
            "ix_api_usage_rolling_reserved",
            "provider",
            "model_id",
            "quota_scope",
            "metric",
            "created_at",
            postgresql_where=text("state = 'reserved'"),
        ),
        Index(
            "ix_api_usage_channel_created",
            "channel_id",
            "created_at",
            postgresql_where=text("channel_id IS NOT NULL"),
        ),
        Index(
            "ix_api_usage_job_id",
            "job_id",
            postgresql_where=text("job_id IS NOT NULL"),
        ),
        Index(
            "ix_api_usage_job_attempt_id",
            "job_attempt_id",
            postgresql_where=text("job_attempt_id IS NOT NULL"),
        ),
    )

    def __repr__(self) -> str:
        """Return a concise non-sensitive representation of the quota ledger row."""
        return (
            f"<ApiUsage id={self.id!r} provider={self.provider!r} "
            f"model_id={self.model_id!r} metric={self.metric!r} "
            f"state={self.state!r}>"
        )
