"""SQLAlchemy ORM model for channel-scoped original content ideas (VF-048)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID as PG_UUID
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

IDEA_TARGET_AUDIENCE_APP_MAX_BYTES = 8_192
IDEA_TARGET_AUDIENCE_DB_TEXT_MAX_BYTES = 12_288
IDEA_EVIDENCE_REFS_APP_MAX_BYTES = 16_384
IDEA_EVIDENCE_REFS_DB_TEXT_MAX_BYTES = 24_576
IDEA_FACTUAL_CLAIMS_APP_MAX_BYTES = 16_384
IDEA_FACTUAL_CLAIMS_DB_TEXT_MAX_BYTES = 24_576
IDEA_ORIGINALITY_REPORT_APP_MAX_BYTES = 8_192
IDEA_ORIGINALITY_REPORT_DB_TEXT_MAX_BYTES = 12_288
IDEA_QUALITY_ASSESSMENT_APP_MAX_BYTES = 8_192
IDEA_QUALITY_ASSESSMENT_DB_TEXT_MAX_BYTES = 12_288
IDEA_MAX_SIMILARITY_TOKENS = 128
IDEA_MAX_RISK_FLAGS = 32


class ContentClassification(StrEnum):
    """Explicit editorial classification separating factual claims from fiction/satire."""

    FACTUAL = "factual"
    SATIRE = "satire"
    FICTION = "fiction"
    OPINION = "opinion"


class ContentIdeaSafetyStatus(StrEnum):
    """Mandatory safety screening outcome for a content idea."""

    PASSED = "passed"
    REVIEW_REQUIRED = "review_required"
    REJECTED = "rejected"


class ContentIdeaEditorialStatus(StrEnum):
    """Editorial workflow lifecycle states for a content idea."""

    PROPOSED = "proposed"
    REVIEW_REQUIRED = "review_required"
    READY = "ready"
    REJECTED = "rejected"
    ARCHIVED = "archived"


class SuggestedVideoFormat(StrEnum):
    """Structured short-form format tags for candidate ideas (no full scripts)."""

    EXPLAINER = "explainer"
    STORY_TWIST = "story_twist"
    LISTICLE = "listicle"
    MYTH_BUST = "myth_bust"
    SATIRE_SKIT = "satire_skit"
    MYSTERY_BREAKDOWN = "mystery_breakdown"


class ContentIdea(Base):
    """Channel-scoped original short-form video concept with evidence and safety state.

    Integrity & retention guarantees:
    - Exposes parent composite unique key ``uq_content_ideas_channel_id_id
      (channel_id, id)`` for future Milestone 07 ``scripts(channel_id, idea_id)``.
    - Enforces same-channel job lineage via composite
      ``fk_content_ideas_channel_source_job (channel_id, source_job_id) ->
      jobs(channel_id, id) ON DELETE RESTRICT``; opt-in terminal job cleanup in
      ``JobQueueService.purge_expired_terminal_jobs`` atomically detaches
      ``source_job_id = NULL`` before deleting eligible terminal jobs.
    - Enforces same-channel regeneration lineage via composite
      ``fk_content_ideas_channel_retried_from (channel_id, retried_from_idea_id)
      -> content_ideas(channel_id, id) ON DELETE RESTRICT`` with self-reference
      rejection.
    - Hard-locks ``editorial_status = 'ready'`` to ``safety_status = 'passed'``.
    """

    __tablename__ = "content_ideas"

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
    primary_trend_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("trends.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_job_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=True,
    )
    retried_from_idea_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=True,
    )
    niche_slug: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    hook: Mapped[str] = mapped_column(Text, nullable=False)
    creative_angle: Mapped[str] = mapped_column(Text, nullable=False)
    concept_summary: Mapped[str] = mapped_column(Text, nullable=False)
    suggested_format: Mapped[str] = mapped_column(Text, nullable=False)
    target_language: Mapped[str] = mapped_column(Text, nullable=False)
    target_audience: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    content_classification: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    similarity_tokens: Mapped[list[str]] = mapped_column(
        MutableList.as_mutable(ARRAY(Text)),
        nullable=False,
        default=list,
        server_default=text("'{}'::text[]"),
    )
    evidence_refs: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    factual_claims: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    originality_report: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    quality_assessment: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    risk_flags: Mapped[list[str]] = mapped_column(
        MutableList.as_mutable(ARRAY(Text)),
        nullable=False,
        default=list,
        server_default=text("'{}'::text[]"),
    )
    safety_status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=ContentIdeaSafetyStatus.REVIEW_REQUIRED.value,
        server_default=text("'review_required'"),
    )
    editorial_status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=ContentIdeaEditorialStatus.PROPOSED.value,
        server_default=text("'proposed'"),
    )
    provider_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    model_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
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
            "channel_id",
            "id",
            name="uq_content_ideas_channel_id_id",
        ),
        UniqueConstraint(
            "channel_id",
            "fingerprint",
            name="uq_content_ideas_channel_id_fingerprint",
        ),
        ForeignKeyConstraint(
            ["channel_id", "source_job_id"],
            ["jobs.channel_id", "jobs.id"],
            name="fk_content_ideas_channel_source_job",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["channel_id", "retried_from_idea_id"],
            ["content_ideas.channel_id", "content_ideas.id"],
            name="fk_content_ideas_channel_retried_from",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "retried_from_idea_id IS NULL OR retried_from_idea_id <> id",
            name="no_self_retry",
        ),
        CheckConstraint(
            # Avoid a colon before the underscore, which SQLAlchemy treats as a bind parameter.
            "niche_slug ~ '^[a-z0-9]+(_[a-z0-9]+)*$' "
            "AND char_length(niche_slug) >= 2 AND char_length(niche_slug) <= 48",
            name="niche_slug_format",
        ),
        CheckConstraint(
            "char_length(btrim(title)) >= 5 AND char_length(title) <= 160",
            name="title_length",
        ),
        CheckConstraint(
            "char_length(btrim(hook)) >= 5 AND char_length(hook) <= 240",
            name="hook_length",
        ),
        CheckConstraint(
            "char_length(btrim(creative_angle)) >= 10 AND char_length(creative_angle) <= 400",
            name="creative_angle_length",
        ),
        CheckConstraint(
            "char_length(btrim(concept_summary)) >= 20 AND char_length(concept_summary) <= 1200",
            name="concept_summary_length",
        ),
        CheckConstraint(
            "suggested_format IN ("
            "'explainer', 'story_twist', 'listicle', 'myth_bust', "
            "'satire_skit', 'mystery_breakdown'"
            ")",
            name="suggested_format",
        ),
        CheckConstraint(
            "target_language ~ '^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$'",
            name="target_language_format",
        ),
        CheckConstraint(
            "jsonb_typeof(target_audience) = 'object' "
            f"AND octet_length(target_audience::text) <= {IDEA_TARGET_AUDIENCE_DB_TEXT_MAX_BYTES}",
            name="target_audience_valid",
        ),
        CheckConstraint(
            "content_classification IN ('factual', 'satire', 'fiction', 'opinion')",
            name="content_classification",
        ),
        CheckConstraint(
            "fingerprint ~ '^[0-9a-f]{64}$'",
            name="fingerprint_format",
        ),
        CheckConstraint(
            f"cardinality(similarity_tokens) <= {IDEA_MAX_SIMILARITY_TOKENS}",
            name="similarity_tokens_bounds",
        ),
        CheckConstraint(
            "jsonb_typeof(evidence_refs) = 'array' "
            f"AND octet_length(evidence_refs::text) <= {IDEA_EVIDENCE_REFS_DB_TEXT_MAX_BYTES}",
            name="evidence_refs_valid",
        ),
        CheckConstraint(
            "jsonb_typeof(factual_claims) = 'array' "
            f"AND octet_length(factual_claims::text) <= {IDEA_FACTUAL_CLAIMS_DB_TEXT_MAX_BYTES}",
            name="factual_claims_valid",
        ),
        CheckConstraint(
            "jsonb_typeof(originality_report) = 'object' "
            f"AND octet_length(originality_report::text) <= {IDEA_ORIGINALITY_REPORT_DB_TEXT_MAX_BYTES}",
            name="originality_report_valid",
        ),
        CheckConstraint(
            "jsonb_typeof(quality_assessment) = 'object' "
            f"AND octet_length(quality_assessment::text) <= {IDEA_QUALITY_ASSESSMENT_DB_TEXT_MAX_BYTES}",
            name="quality_assessment_valid",
        ),
        CheckConstraint(
            f"cardinality(risk_flags) <= {IDEA_MAX_RISK_FLAGS}",
            name="risk_flags_bounds",
        ),
        CheckConstraint(
            "safety_status IN ('passed', 'review_required', 'rejected')",
            name="safety_status",
        ),
        CheckConstraint(
            "editorial_status IN ('proposed', 'review_required', 'ready', 'rejected', 'archived')",
            name="editorial_status",
        ),
        CheckConstraint(
            "editorial_status <> 'ready' OR safety_status = 'passed'",
            name="ready_requires_safety",
        ),
        CheckConstraint(
            "(provider_name IS NULL OR (char_length(btrim(provider_name)) >= 1 AND char_length(provider_name) <= 64)) "
            "AND (model_id IS NULL OR (char_length(btrim(model_id)) >= 1 AND char_length(model_id) <= 128)) "
            "AND (prompt_version IS NULL OR (char_length(btrim(prompt_version)) >= 1 AND char_length(prompt_version) <= 64))",
            name="provider_metadata_lengths",
        ),
        CheckConstraint(
            "review_note IS NULL OR char_length(review_note) <= 500",
            name="review_note_length",
        ),
        CheckConstraint(
            "reviewed_at IS NULL OR reviewed_at >= created_at",
            name="review_timestamp_consistency",
        ),
        CheckConstraint(
            "version >= 1",
            name="version_positive",
        ),
        Index(
            "ix_content_ideas_channel_editorial_created",
            "channel_id",
            "editorial_status",
            created_at.desc(),
        ),
        Index(
            "ix_content_ideas_primary_trend_id",
            "primary_trend_id",
            postgresql_where=text("primary_trend_id IS NOT NULL"),
        ),
        Index(
            "ix_content_ideas_channel_source_job",
            "channel_id",
            "source_job_id",
            postgresql_where=text("source_job_id IS NOT NULL"),
        ),
        Index(
            "ix_content_ideas_retried_from",
            "retried_from_idea_id",
            postgresql_where=text("retried_from_idea_id IS NOT NULL"),
        ),
    )

    def __repr__(self) -> str:
        """Return a concise representation omitting prose and review notes."""
        return (
            f"<ContentIdea id={self.id!r} channel_id={self.channel_id!r} "
            f"niche_slug={self.niche_slug!r} safety_status={self.safety_status!r} "
            f"editorial_status={self.editorial_status!r} version={self.version!r}>"
        )
