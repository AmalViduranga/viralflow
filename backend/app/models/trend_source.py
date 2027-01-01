"""SQLAlchemy ORM model for configurable ViralFlow trend discovery sources (VF-048)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TREND_SOURCE_PROVIDER_CONFIG_APP_MAX_BYTES = 8_192
TREND_SOURCE_PROVIDER_CONFIG_DB_TEXT_MAX_BYTES = 12_288
TREND_SOURCE_ATTRIBUTION_APP_MAX_BYTES = 8_192
TREND_SOURCE_ATTRIBUTION_DB_TEXT_MAX_BYTES = 12_288


class TrendSourceType(StrEnum):
    """Allowed trend discovery source types governed by ADR-0005."""

    GOOGLE_TRENDS_RSS = "google_trends_rss"
    YOUTUBE_MOST_POPULAR = "youtube_most_popular"
    CURATED_RSS = "curated_rss"
    WIKIMEDIA_PAGEVIEWS = "wikimedia_pageviews"
    WIKIMEDIA_FEATURED = "wikimedia_featured"
    MANUAL_TOPIC = "manual_topic"


class TrendSourceApprovalStatus(StrEnum):
    """Allowed governance approval states for trend sources."""

    SUGGESTED_DISABLED = "suggested_disabled"
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    REVOKED = "revoked"


class TrendSource(Base):
    """Registry of approved trend discovery sources and independent policy flags.

    Security & policy invariants:
    - All five capability flags (``collection_permitted``, ``storage_permitted``,
      ``derived_scoring_permitted``, ``ai_processing_permitted``,
      ``commercial_reuse_permitted``) and ``is_enabled`` default to ``False``
      (fail-closed).
    - Exposes composite unique key ``uq_trend_sources_id_source_type (id,
      source_type)`` so ``trends`` enforces exact ``source_type`` consistency at
      the database layer.
    - Hard-locks ``youtube_most_popular`` to ``derived_scoring_permitted = false``,
      ``ai_processing_permitted = false``, and ``retention_max_days <= 30``.
    - Never stores API keys or credentials (``provider_config`` holds non-secret
      parameters only).
    """

    __tablename__ = "trend_sources"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    source_type: Mapped[str] = mapped_column(Text, nullable=False)
    source_key: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    endpoint_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_config: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    is_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    approval_status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=TrendSourceApprovalStatus.PENDING_REVIEW.value,
        server_default=text("'pending_review'"),
    )
    collection_permitted: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    storage_permitted: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    derived_scoring_permitted: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    ai_processing_permitted: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    commercial_reuse_permitted: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    attribution_requirements: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    fetch_interval_seconds: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=7200,
        server_default=text("7200"),
    )
    retention_max_days: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=14,
        server_default=text("14"),
    )
    etag: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_modified_header: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_failed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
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

    __table_args__ = (
        UniqueConstraint(
            "source_type",
            "source_key",
            name="uq_trend_sources_source_type_source_key",
        ),
        UniqueConstraint(
            "id",
            "source_type",
            name="uq_trend_sources_id_source_type",
        ),
        CheckConstraint(
            "source_type IN ("
            "'google_trends_rss', 'youtube_most_popular', 'curated_rss', "
            "'wikimedia_pageviews', 'wikimedia_featured', 'manual_topic'"
            ")",
            name="source_type",
        ),
        CheckConstraint(
            "source_key ~ '^[a-z0-9][a-z0-9_.:-]{1,127}$'",
            name="source_key_format",
        ),
        CheckConstraint(
            "char_length(btrim(display_name)) >= 1 AND char_length(display_name) <= 120",
            name="display_name_length",
        ),
        CheckConstraint(
            "endpoint_url IS NULL OR ("
            "endpoint_url ~ '^https://' AND char_length(endpoint_url) <= 2048"
            ")",
            name="endpoint_url_valid",
        ),
        CheckConstraint(
            "source_type <> 'curated_rss' OR endpoint_url IS NOT NULL",
            name="curated_rss_requires_endpoint",
        ),
        CheckConstraint(
            "source_type <> 'manual_topic' OR endpoint_url IS NULL",
            name="manual_topic_forbids_endpoint",
        ),
        CheckConstraint(
            "jsonb_typeof(provider_config) = 'object' "
            f"AND octet_length(provider_config::text) <= {TREND_SOURCE_PROVIDER_CONFIG_DB_TEXT_MAX_BYTES}",
            name="provider_config_valid",
        ),
        CheckConstraint(
            "jsonb_typeof(attribution_requirements) = 'object' "
            f"AND octet_length(attribution_requirements::text) <= {TREND_SOURCE_ATTRIBUTION_DB_TEXT_MAX_BYTES}",
            name="attribution_requirements_valid",
        ),
        CheckConstraint(
            "approval_status IN ('suggested_disabled', 'pending_review', 'approved', 'revoked')",
            name="approval_status",
        ),
        CheckConstraint(
            "fetch_interval_seconds >= 900 AND fetch_interval_seconds <= 86400",
            name="fetch_interval_bounds",
        ),
        CheckConstraint(
            "retention_max_days >= 1 AND retention_max_days <= 90",
            name="retention_max_days_bounds",
        ),
        CheckConstraint(
            "etag IS NULL OR char_length(etag) <= 256",
            name="etag_length",
        ),
        CheckConstraint(
            "last_modified_header IS NULL OR char_length(last_modified_header) <= 128",
            name="last_modified_header_length",
        ),
        CheckConstraint(
            "last_error_code IS NULL OR ("
            "char_length(btrim(last_error_code)) >= 1 AND char_length(last_error_code) <= 128"
            ")",
            name="last_error_code_length",
        ),
        CheckConstraint(
            "consecutive_failures >= 0",
            name="consecutive_failures_non_negative",
        ),
        CheckConstraint(
            "version >= 1",
            name="version_positive",
        ),
        CheckConstraint(
            "source_type <> 'youtube_most_popular' OR ("
            "derived_scoring_permitted = false "
            "AND ai_processing_permitted = false "
            "AND retention_max_days <= 30"
            ")",
            name="youtube_policy",
        ),
        CheckConstraint(
            "is_enabled = false OR ("
            "approval_status = 'approved' "
            "AND collection_permitted = true "
            "AND storage_permitted = true"
            ")",
            name="enabled_requires_approved",
        ),
        Index(
            "ix_trend_sources_enabled_type_fetched",
            "is_enabled",
            "source_type",
            "last_fetched_at",
        ),
    )

    def __repr__(self) -> str:
        """Return a concise non-sensitive representation of the trend source."""
        return (
            f"<TrendSource id={self.id!r} source_type={self.source_type!r} "
            f"source_key={self.source_key!r} is_enabled={self.is_enabled!r} "
            f"approval_status={self.approval_status!r} version={self.version!r}>"
        )
