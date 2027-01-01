"""SQLAlchemy ORM model for normalized public trends and private manual topics (VF-048)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any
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
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TREND_POLICY_METADATA_APP_MAX_BYTES = 8_192
TREND_POLICY_METADATA_DB_TEXT_MAX_BYTES = 12_288
TREND_MANUAL_EVIDENCE_MAX_ITEMS = 5
TREND_MANUAL_EVIDENCE_MAX_URL_LENGTH = 2_048
TREND_MANUAL_EVIDENCE_APP_MAX_BYTES = 12_288
TREND_MANUAL_EVIDENCE_DB_TEXT_MAX_BYTES = 18_432


class TrendVisibilityScope(StrEnum):
    """Visibility boundary separating shared public trends from private manual topics."""

    PUBLIC_SHARED = "public_shared"
    PRIVATE_CHANNEL = "private_channel"


class TrendStatus(StrEnum):
    """Lifecycle status values for a normalized trend record."""

    ACTIVE = "active"
    EXPIRED = "expired"
    SUPPRESSED = "suppressed"
    DELETED = "deleted"


class Trend(Base):
    """Canonical normalized trend entry or private channel-scoped manual topic.

    Integrity & compliance guarantees:
    - Composite ``fk_trends_source_id_source_type (source_id, source_type) ->
      trend_sources(id, source_type) ON DELETE RESTRICT`` prevents source-type
      mismatch against the parent source registry.
    - Composite ``fk_trends_owner_channel (owner_id, channel_id) ->
      channels(owner_id, id) ON DELETE RESTRICT`` proves that private manual
      topics reference a channel owned by that exact administrator, while
      remaining nullable for ``public_shared`` records (PostgreSQL MATCH SIMPLE).
    - Hard-locks ``youtube_most_popular`` records to ``derived_scoring_permitted
      = false``, ``ai_processing_permitted = false``, and a provider-refresh-based
      30-day expiration ceiling (``expires_at <= provider_refreshed_at + 30 days``).
    - Exposes composite ``uq_trends_id_derived_eligible (id,
      derived_scoring_permitted)`` so ``trend_observations`` structurally rejects
      ineligible (YouTube) trends at the database layer.
    - Stores manual operator reference links in ``manual_evidence_refs`` JSONB
      (bounded to 5 items and 18 KiB DB text, forced empty for non-manual rows).
    """

    __tablename__ = "trends"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    source_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
    )
    source_type: Mapped[str] = mapped_column(Text, nullable=False)
    visibility_scope: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=TrendVisibilityScope.PUBLIC_SHARED.value,
        server_default=text("'public_shared'"),
    )
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=True,
    )
    channel_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=True,
    )
    external_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    canonical_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    publisher_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    summary_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    topic_fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    country_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    language: Mapped[str | None] = mapped_column(Text, nullable=True)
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
    policy_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    manual_evidence_refs: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=TrendStatus.ACTIVE.value,
        server_default=text("'active'"),
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    provider_refreshed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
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
        ForeignKeyConstraint(
            ["source_id", "source_type"],
            ["trend_sources.id", "trend_sources.source_type"],
            name="fk_trends_source_id_source_type",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["owner_id", "channel_id"],
            ["channels.owner_id", "channels.id"],
            name="fk_trends_owner_channel",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "id",
            "derived_scoring_permitted",
            name="uq_trends_id_derived_eligible",
        ),
        CheckConstraint(
            "source_type IN ("
            "'google_trends_rss', 'youtube_most_popular', 'curated_rss', "
            "'wikimedia_pageviews', 'wikimedia_featured', 'manual_topic'"
            ")",
            name="source_type",
        ),
        CheckConstraint(
            "visibility_scope IN ('public_shared', 'private_channel')",
            name="visibility_scope",
        ),
        CheckConstraint(
            "("
            "visibility_scope = 'public_shared' "
            "AND owner_id IS NULL "
            "AND channel_id IS NULL "
            "AND source_type <> 'manual_topic'"
            ") OR ("
            "visibility_scope = 'private_channel' "
            "AND owner_id IS NOT NULL "
            "AND channel_id IS NOT NULL "
            "AND source_type = 'manual_topic'"
            ")",
            name="visibility_ownership",
        ),
        CheckConstraint(
            "external_id IS NULL OR ("
            "char_length(btrim(external_id)) >= 1 AND char_length(external_id) <= 256"
            ")",
            name="external_id_length",
        ),
        CheckConstraint(
            "canonical_url IS NULL OR ("
            "canonical_url ~ '^https://' AND char_length(canonical_url) <= 2048"
            ")",
            name="canonical_url_valid",
        ),
        CheckConstraint(
            "publisher_name IS NULL OR ("
            "char_length(btrim(publisher_name)) >= 1 AND char_length(publisher_name) <= 160"
            ")",
            name="publisher_name_length",
        ),
        CheckConstraint(
            "char_length(btrim(title)) >= 1 AND char_length(title) <= 300",
            name="title_length",
        ),
        CheckConstraint(
            "summary_excerpt IS NULL OR char_length(summary_excerpt) <= 600",
            name="summary_excerpt_length",
        ),
        CheckConstraint(
            "topic_fingerprint ~ '^[0-9a-f]{64}$'",
            name="topic_fingerprint_format",
        ),
        CheckConstraint(
            "country_code IS NULL OR country_code ~ '^[A-Z]{2}$'",
            name="country_code_format",
        ),
        CheckConstraint(
            "language IS NULL OR language ~ '^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$'",
            name="language_format",
        ),
        CheckConstraint(
            "jsonb_typeof(policy_metadata) = 'object' "
            f"AND octet_length(policy_metadata::text) <= {TREND_POLICY_METADATA_DB_TEXT_MAX_BYTES}",
            name="policy_metadata_valid",
        ),
        CheckConstraint(
            "jsonb_typeof(manual_evidence_refs) = 'array' "
            f"AND jsonb_array_length(manual_evidence_refs) <= {TREND_MANUAL_EVIDENCE_MAX_ITEMS} "
            f"AND octet_length(manual_evidence_refs::text) <= {TREND_MANUAL_EVIDENCE_DB_TEXT_MAX_BYTES} "
            "AND (source_type = 'manual_topic' OR manual_evidence_refs = '[]'::jsonb)",
            name="manual_evidence_scope",
        ),
        CheckConstraint(
            "status IN ('active', 'expired', 'suppressed', 'deleted')",
            name="status",
        ),
        CheckConstraint(
            "last_seen_at >= first_seen_at AND expires_at > first_seen_at",
            name="timestamps_order",
        ),
        CheckConstraint(
            "source_type <> 'youtube_most_popular' OR ("
            "derived_scoring_permitted = false "
            "AND ai_processing_permitted = false "
            "AND expires_at <= provider_refreshed_at + interval '30 days'"
            ")",
            name="youtube_policy",
        ),
        CheckConstraint(
            "version >= 1",
            name="version_positive",
        ),
        Index(
            "ux_trends_source_external_id",
            "source_id",
            "external_id",
            unique=True,
            postgresql_where=text("external_id IS NOT NULL"),
        ),
        Index(
            "ux_trends_public_fingerprint_no_ext",
            "source_id",
            "topic_fingerprint",
            unique=True,
            postgresql_where=text(
                "external_id IS NULL AND visibility_scope = 'public_shared'"
            ),
        ),
        Index(
            "ux_trends_private_channel_fingerprint",
            "channel_id",
            "topic_fingerprint",
            unique=True,
            postgresql_where=text(
                "visibility_scope = 'private_channel' AND status = 'active'"
            ),
        ),
        Index(
            "ix_trends_type_country_expires",
            "source_type",
            "country_code",
            "expires_at",
        ),
        Index(
            "ix_trends_topic_fingerprint",
            "topic_fingerprint",
        ),
        Index(
            "ix_trends_private_owner_channel",
            "owner_id",
            "channel_id",
            "status",
            postgresql_where=text("visibility_scope = 'private_channel'"),
        ),
        Index(
            "ix_trends_active_expires_at",
            "expires_at",
            postgresql_where=text("status = 'active'"),
        ),
    )

    def __repr__(self) -> str:
        """Return a concise representation omitting excerpts and manual links."""
        return (
            f"<Trend id={self.id!r} source_type={self.source_type!r} "
            f"visibility_scope={self.visibility_scope!r} status={self.status!r} "
            f"version={self.version!r}>"
        )
