"""add trend discovery, content ideation, and api usage tables

Revision ID: c3d8e1f4a7b2
Revises: 9f4a2c8e6b1d
Create Date: 2027-01-01 21:55:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "c3d8e1f4a7b2"
down_revision: Union[str, Sequence[str], None] = "9f4a2c8e6b1d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create Milestone 06 trend, ideation, and API usage schema additively (VF-048).

    Migration classification: strictly additive schema migration.
    - Adds one composite unique constraint ``uq_channels_owner_id_id (owner_id, id)``
      on existing table ``channels`` (strictly non-destructive because ``id`` is
      already the primary key of ``channels``) to back composite owner+channel
      integrity on private manual topics.
    - Adds five new tables (``trend_sources``, ``trends``, ``trend_observations``,
      ``content_ideas``, ``api_usage``), bringing total application tables from
      14 to 19 plus ``alembic_version``.
    - Leaves all 14 existing application tables and all existing user, channel,
      authentication, audit, job, attempt, and heartbeat records untouched.
    - Enforces fail-closed source governance, YouTube API Policy hard-locks
      (including cross-table composite FK exclusion from ``trend_observations``),
      same-channel job & regeneration lineage with ``ON DELETE RESTRICT``,
      mandatory safety-before-ready checks, and race-safe free-tier API quota
      accounting.
    """
    # 0. Additive composite unique key on channels(owner_id, id)
    op.create_unique_constraint(
        op.f("uq_channels_owner_id_id"),
        "channels",
        ["owner_id", "id"],
    )

    # 1. trend_sources
    op.create_table(
        "trend_sources",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("source_type", sa.Text(), nullable=False),
        sa.Column("source_key", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("endpoint_url", sa.Text(), nullable=True),
        sa.Column(
            "provider_config",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "is_enabled",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "approval_status",
            sa.Text(),
            server_default=sa.text("'pending_review'"),
            nullable=False,
        ),
        sa.Column(
            "collection_permitted",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "storage_permitted",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "derived_scoring_permitted",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "ai_processing_permitted",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "commercial_reuse_permitted",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "attribution_requirements",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "fetch_interval_seconds",
            sa.Integer(),
            server_default=sa.text("7200"),
            nullable=False,
        ),
        sa.Column(
            "retention_max_days",
            sa.Integer(),
            server_default=sa.text("14"),
            nullable=False,
        ),
        sa.Column("etag", sa.Text(), nullable=True),
        sa.Column("last_modified_header", sa.Text(), nullable=True),
        sa.Column("last_fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.Text(), nullable=True),
        sa.Column(
            "consecutive_failures",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trend_sources")),
        sa.UniqueConstraint(
            "source_type",
            "source_key",
            name=op.f("uq_trend_sources_source_type_source_key"),
        ),
        sa.UniqueConstraint(
            "id",
            "source_type",
            name=op.f("uq_trend_sources_id_source_type"),
        ),
        sa.CheckConstraint(
            "source_type IN ("
            "'google_trends_rss', 'youtube_most_popular', 'curated_rss', "
            "'wikimedia_pageviews', 'wikimedia_featured', 'manual_topic'"
            ")",
            name=op.f("ck_trend_sources_source_type"),
        ),
        sa.CheckConstraint(
            "source_key ~ '^[a-z0-9][a-z0-9_.:-]{1,127}$'",
            name=op.f("ck_trend_sources_source_key_format"),
        ),
        sa.CheckConstraint(
            "char_length(btrim(display_name)) >= 1 AND char_length(display_name) <= 120",
            name=op.f("ck_trend_sources_display_name_length"),
        ),
        sa.CheckConstraint(
            "endpoint_url IS NULL OR ("
            "endpoint_url ~ '^https://' AND char_length(endpoint_url) <= 2048"
            ")",
            name=op.f("ck_trend_sources_endpoint_url_valid"),
        ),
        sa.CheckConstraint(
            "source_type <> 'curated_rss' OR endpoint_url IS NOT NULL",
            name=op.f("ck_trend_sources_curated_rss_requires_endpoint"),
        ),
        sa.CheckConstraint(
            "source_type <> 'manual_topic' OR endpoint_url IS NULL",
            name=op.f("ck_trend_sources_manual_topic_forbids_endpoint"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(provider_config) = 'object' "
            "AND octet_length(provider_config::text) <= 12288",
            name=op.f("ck_trend_sources_provider_config_valid"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(attribution_requirements) = 'object' "
            "AND octet_length(attribution_requirements::text) <= 12288",
            name=op.f("ck_trend_sources_attribution_requirements_valid"),
        ),
        sa.CheckConstraint(
            "approval_status IN ('suggested_disabled', 'pending_review', 'approved', 'revoked')",
            name=op.f("ck_trend_sources_approval_status"),
        ),
        sa.CheckConstraint(
            "fetch_interval_seconds >= 900 AND fetch_interval_seconds <= 86400",
            name=op.f("ck_trend_sources_fetch_interval_bounds"),
        ),
        sa.CheckConstraint(
            "retention_max_days >= 1 AND retention_max_days <= 90",
            name=op.f("ck_trend_sources_retention_max_days_bounds"),
        ),
        sa.CheckConstraint(
            "etag IS NULL OR char_length(etag) <= 256",
            name=op.f("ck_trend_sources_etag_length"),
        ),
        sa.CheckConstraint(
            "last_modified_header IS NULL OR char_length(last_modified_header) <= 128",
            name=op.f("ck_trend_sources_last_modified_header_length"),
        ),
        sa.CheckConstraint(
            "last_error_code IS NULL OR ("
            "char_length(btrim(last_error_code)) >= 1 AND char_length(last_error_code) <= 128"
            ")",
            name=op.f("ck_trend_sources_last_error_code_length"),
        ),
        sa.CheckConstraint(
            "consecutive_failures >= 0",
            name=op.f("ck_trend_sources_consecutive_failures_non_negative"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_trend_sources_version_positive"),
        ),
        sa.CheckConstraint(
            "source_type <> 'youtube_most_popular' OR ("
            "derived_scoring_permitted = false "
            "AND ai_processing_permitted = false "
            "AND retention_max_days <= 30"
            ")",
            name=op.f("ck_trend_sources_youtube_policy"),
        ),
        sa.CheckConstraint(
            "is_enabled = false OR ("
            "approval_status = 'approved' "
            "AND collection_permitted = true "
            "AND storage_permitted = true"
            ")",
            name=op.f("ck_trend_sources_enabled_requires_approved"),
        ),
    )
    op.create_index(
        op.f("ix_trend_sources_enabled_type_fetched"),
        "trend_sources",
        ["is_enabled", "source_type", "last_fetched_at"],
        unique=False,
    )

    # 2. trends
    op.create_table(
        "trends",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("source_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_type", sa.Text(), nullable=False),
        sa.Column(
            "visibility_scope",
            sa.Text(),
            server_default=sa.text("'public_shared'"),
            nullable=False,
        ),
        sa.Column("owner_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("channel_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("external_id", sa.Text(), nullable=True),
        sa.Column("canonical_url", sa.Text(), nullable=True),
        sa.Column("publisher_name", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("summary_excerpt", sa.Text(), nullable=True),
        sa.Column("topic_fingerprint", sa.Text(), nullable=False),
        sa.Column("country_code", sa.Text(), nullable=True),
        sa.Column("language", sa.Text(), nullable=True),
        sa.Column(
            "derived_scoring_permitted",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "ai_processing_permitted",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "policy_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "manual_evidence_refs",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Text(),
            server_default=sa.text("'active'"),
            nullable=False,
        ),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "provider_refreshed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trends")),
        sa.ForeignKeyConstraint(
            ["source_id", "source_type"],
            ["trend_sources.id", "trend_sources.source_type"],
            name=op.f("fk_trends_source_id_source_type"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "channel_id"],
            ["channels.owner_id", "channels.id"],
            name=op.f("fk_trends_owner_channel"),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "id",
            "derived_scoring_permitted",
            name=op.f("uq_trends_id_derived_eligible"),
        ),
        sa.CheckConstraint(
            "source_type IN ("
            "'google_trends_rss', 'youtube_most_popular', 'curated_rss', "
            "'wikimedia_pageviews', 'wikimedia_featured', 'manual_topic'"
            ")",
            name=op.f("ck_trends_source_type"),
        ),
        sa.CheckConstraint(
            "visibility_scope IN ('public_shared', 'private_channel')",
            name=op.f("ck_trends_visibility_scope"),
        ),
        sa.CheckConstraint(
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
            name=op.f("ck_trends_visibility_ownership"),
        ),
        sa.CheckConstraint(
            "external_id IS NULL OR ("
            "char_length(btrim(external_id)) >= 1 AND char_length(external_id) <= 256"
            ")",
            name=op.f("ck_trends_external_id_length"),
        ),
        sa.CheckConstraint(
            "canonical_url IS NULL OR ("
            "canonical_url ~ '^https://' AND char_length(canonical_url) <= 2048"
            ")",
            name=op.f("ck_trends_canonical_url_valid"),
        ),
        sa.CheckConstraint(
            "publisher_name IS NULL OR ("
            "char_length(btrim(publisher_name)) >= 1 AND char_length(publisher_name) <= 160"
            ")",
            name=op.f("ck_trends_publisher_name_length"),
        ),
        sa.CheckConstraint(
            "char_length(btrim(title)) >= 1 AND char_length(title) <= 300",
            name=op.f("ck_trends_title_length"),
        ),
        sa.CheckConstraint(
            "summary_excerpt IS NULL OR char_length(summary_excerpt) <= 600",
            name=op.f("ck_trends_summary_excerpt_length"),
        ),
        sa.CheckConstraint(
            "topic_fingerprint ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_trends_topic_fingerprint_format"),
        ),
        sa.CheckConstraint(
            "country_code IS NULL OR country_code ~ '^[A-Z]{2}$'",
            name=op.f("ck_trends_country_code_format"),
        ),
        sa.CheckConstraint(
            "language IS NULL OR language ~ '^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$'",
            name=op.f("ck_trends_language_format"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(policy_metadata) = 'object' "
            "AND octet_length(policy_metadata::text) <= 12288",
            name=op.f("ck_trends_policy_metadata_valid"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(manual_evidence_refs) = 'array' "
            "AND jsonb_array_length(manual_evidence_refs) <= 5 "
            "AND octet_length(manual_evidence_refs::text) <= 18432 "
            "AND (source_type = 'manual_topic' OR manual_evidence_refs = '[]'::jsonb)",
            name=op.f("ck_trends_manual_evidence_scope"),
        ),
        sa.CheckConstraint(
            "status IN ('active', 'expired', 'suppressed', 'deleted')",
            name=op.f("ck_trends_status"),
        ),
        sa.CheckConstraint(
            "last_seen_at >= first_seen_at AND expires_at > first_seen_at",
            name=op.f("ck_trends_timestamps_order"),
        ),
        sa.CheckConstraint(
            "source_type <> 'youtube_most_popular' OR ("
            "derived_scoring_permitted = false "
            "AND ai_processing_permitted = false "
            "AND expires_at <= provider_refreshed_at + interval '30 days'"
            ")",
            name=op.f("ck_trends_youtube_policy"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_trends_version_positive"),
        ),
    )
    op.create_index(
        op.f("ux_trends_source_external_id"),
        "trends",
        ["source_id", "external_id"],
        unique=True,
        postgresql_where=sa.text("external_id IS NOT NULL"),
    )
    op.create_index(
        op.f("ux_trends_public_fingerprint_no_ext"),
        "trends",
        ["source_id", "topic_fingerprint"],
        unique=True,
        postgresql_where=sa.text(
            "external_id IS NULL AND visibility_scope = 'public_shared'"
        ),
    )
    op.create_index(
        op.f("ux_trends_private_channel_fingerprint"),
        "trends",
        ["channel_id", "topic_fingerprint"],
        unique=True,
        postgresql_where=sa.text(
            "visibility_scope = 'private_channel' AND status = 'active'"
        ),
    )
    op.create_index(
        op.f("ix_trends_type_country_expires"),
        "trends",
        ["source_type", "country_code", "expires_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_trends_topic_fingerprint"),
        "trends",
        ["topic_fingerprint"],
        unique=False,
    )
    op.create_index(
        op.f("ix_trends_private_owner_channel"),
        "trends",
        ["owner_id", "channel_id", "status"],
        unique=False,
        postgresql_where=sa.text("visibility_scope = 'private_channel'"),
    )
    op.create_index(
        op.f("ix_trends_active_expires_at"),
        "trends",
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("status = 'active'"),
    )

    # 3. trend_observations
    op.create_table(
        "trend_observations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("trend_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "derived_scoring_permitted",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "observed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("observation_bucket", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rank_position", sa.Integer(), nullable=True),
        sa.Column("popularity_value", sa.Numeric(18, 4), nullable=True),
        sa.Column("popularity_unit", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trend_observations")),
        sa.ForeignKeyConstraint(
            ["trend_id", "derived_scoring_permitted"],
            ["trends.id", "trends.derived_scoring_permitted"],
            name=op.f("fk_trend_observations_trend_derived_eligible"),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "trend_id",
            "observation_bucket",
            name=op.f("uq_trend_observations_trend_bucket"),
        ),
        sa.CheckConstraint(
            "derived_scoring_permitted = true",
            name=op.f("ck_trend_observations_derived_scoring_permitted_true"),
        ),
        sa.CheckConstraint(
            "observed_at >= observation_bucket",
            name=op.f("ck_trend_observations_observed_ge_bucket"),
        ),
        sa.CheckConstraint(
            "rank_position IS NULL OR rank_position >= 1",
            name=op.f("ck_trend_observations_rank_position_positive"),
        ),
        sa.CheckConstraint(
            "popularity_value IS NULL OR popularity_value >= 0",
            name=op.f("ck_trend_observations_popularity_value_non_negative"),
        ),
        sa.CheckConstraint(
            "(popularity_value IS NULL AND popularity_unit IS NULL) OR ("
            "popularity_value IS NOT NULL "
            "AND popularity_unit IS NOT NULL "
            "AND char_length(btrim(popularity_unit)) >= 1 "
            "AND char_length(popularity_unit) <= 64"
            ")",
            name=op.f("ck_trend_observations_popularity_unit_consistency"),
        ),
    )
    op.create_index(
        op.f("ix_trend_observations_trend_observed"),
        "trend_observations",
        ["trend_id", sa.desc(sa.column("observed_at"))],
        unique=False,
    )

    # 4. content_ideas
    op.create_table(
        "content_ideas",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("channel_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("primary_trend_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("source_job_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("retried_from_idea_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("niche_slug", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("hook", sa.Text(), nullable=False),
        sa.Column("creative_angle", sa.Text(), nullable=False),
        sa.Column("concept_summary", sa.Text(), nullable=False),
        sa.Column("suggested_format", sa.Text(), nullable=False),
        sa.Column("target_language", sa.Text(), nullable=False),
        sa.Column(
            "target_audience",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("content_classification", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column(
            "similarity_tokens",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column(
            "evidence_refs",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "factual_claims",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "originality_report",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "quality_assessment",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "risk_flags",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column(
            "safety_status",
            sa.Text(),
            server_default=sa.text("'review_required'"),
            nullable=False,
        ),
        sa.Column(
            "editorial_status",
            sa.Text(),
            server_default=sa.text("'proposed'"),
            nullable=False,
        ),
        sa.Column("provider_name", sa.Text(), nullable=True),
        sa.Column("model_id", sa.Text(), nullable=True),
        sa.Column("prompt_version", sa.Text(), nullable=True),
        sa.Column("reviewed_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_note", sa.Text(), nullable=True),
        sa.Column(
            "version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_content_ideas")),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_content_ideas_channel_id_channels"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["primary_trend_id"],
            ["trends.id"],
            name=op.f("fk_content_ideas_primary_trend_id_trends"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["reviewed_by"],
            ["users.id"],
            name=op.f("fk_content_ideas_reviewed_by_users"),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "channel_id",
            "id",
            name=op.f("uq_content_ideas_channel_id_id"),
        ),
        sa.UniqueConstraint(
            "channel_id",
            "fingerprint",
            name=op.f("uq_content_ideas_channel_id_fingerprint"),
        ),
        sa.ForeignKeyConstraint(
            ["channel_id", "source_job_id"],
            ["jobs.channel_id", "jobs.id"],
            name=op.f("fk_content_ideas_channel_source_job"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["channel_id", "retried_from_idea_id"],
            ["content_ideas.channel_id", "content_ideas.id"],
            name=op.f("fk_content_ideas_channel_retried_from"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "retried_from_idea_id IS NULL OR retried_from_idea_id <> id",
            name=op.f("ck_content_ideas_no_self_retry"),
        ),
        sa.CheckConstraint(
            # Avoid a colon before the underscore, which SQLAlchemy treats as a bind parameter.
            "niche_slug ~ '^[a-z0-9]+(_[a-z0-9]+)*$' "
            "AND char_length(niche_slug) >= 2 AND char_length(niche_slug) <= 48",
            name=op.f("ck_content_ideas_niche_slug_format"),
        ),
        sa.CheckConstraint(
            "char_length(btrim(title)) >= 5 AND char_length(title) <= 160",
            name=op.f("ck_content_ideas_title_length"),
        ),
        sa.CheckConstraint(
            "char_length(btrim(hook)) >= 5 AND char_length(hook) <= 240",
            name=op.f("ck_content_ideas_hook_length"),
        ),
        sa.CheckConstraint(
            "char_length(btrim(creative_angle)) >= 10 AND char_length(creative_angle) <= 400",
            name=op.f("ck_content_ideas_creative_angle_length"),
        ),
        sa.CheckConstraint(
            "char_length(btrim(concept_summary)) >= 20 AND char_length(concept_summary) <= 1200",
            name=op.f("ck_content_ideas_concept_summary_length"),
        ),
        sa.CheckConstraint(
            "suggested_format IN ("
            "'explainer', 'story_twist', 'listicle', 'myth_bust', "
            "'satire_skit', 'mystery_breakdown'"
            ")",
            name=op.f("ck_content_ideas_suggested_format"),
        ),
        sa.CheckConstraint(
            "target_language ~ '^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$'",
            name=op.f("ck_content_ideas_target_language_format"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(target_audience) = 'object' "
            "AND octet_length(target_audience::text) <= 12288",
            name=op.f("ck_content_ideas_target_audience_valid"),
        ),
        sa.CheckConstraint(
            "content_classification IN ('factual', 'satire', 'fiction', 'opinion')",
            name=op.f("ck_content_ideas_content_classification"),
        ),
        sa.CheckConstraint(
            "fingerprint ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_content_ideas_fingerprint_format"),
        ),
        sa.CheckConstraint(
            "cardinality(similarity_tokens) <= 128",
            name=op.f("ck_content_ideas_similarity_tokens_bounds"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(evidence_refs) = 'array' "
            "AND octet_length(evidence_refs::text) <= 24576",
            name=op.f("ck_content_ideas_evidence_refs_valid"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(factual_claims) = 'array' "
            "AND octet_length(factual_claims::text) <= 24576",
            name=op.f("ck_content_ideas_factual_claims_valid"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(originality_report) = 'object' "
            "AND octet_length(originality_report::text) <= 12288",
            name=op.f("ck_content_ideas_originality_report_valid"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(quality_assessment) = 'object' "
            "AND octet_length(quality_assessment::text) <= 12288",
            name=op.f("ck_content_ideas_quality_assessment_valid"),
        ),
        sa.CheckConstraint(
            "cardinality(risk_flags) <= 32",
            name=op.f("ck_content_ideas_risk_flags_bounds"),
        ),
        sa.CheckConstraint(
            "safety_status IN ('passed', 'review_required', 'rejected')",
            name=op.f("ck_content_ideas_safety_status"),
        ),
        sa.CheckConstraint(
            "editorial_status IN ('proposed', 'review_required', 'ready', 'rejected', 'archived')",
            name=op.f("ck_content_ideas_editorial_status"),
        ),
        sa.CheckConstraint(
            "editorial_status <> 'ready' OR safety_status = 'passed'",
            name=op.f("ck_content_ideas_ready_requires_safety"),
        ),
        sa.CheckConstraint(
            "(provider_name IS NULL OR (char_length(btrim(provider_name)) >= 1 AND char_length(provider_name) <= 64)) "
            "AND (model_id IS NULL OR (char_length(btrim(model_id)) >= 1 AND char_length(model_id) <= 128)) "
            "AND (prompt_version IS NULL OR (char_length(btrim(prompt_version)) >= 1 AND char_length(prompt_version) <= 64))",
            name=op.f("ck_content_ideas_provider_metadata_lengths"),
        ),
        sa.CheckConstraint(
            "review_note IS NULL OR char_length(review_note) <= 500",
            name=op.f("ck_content_ideas_review_note_length"),
        ),
        sa.CheckConstraint(
            "reviewed_at IS NULL OR reviewed_at >= created_at",
            name=op.f("ck_content_ideas_review_timestamp_consistency"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_content_ideas_version_positive"),
        ),
    )
    op.create_index(
        op.f("ix_content_ideas_channel_editorial_created"),
        "content_ideas",
        ["channel_id", "editorial_status", sa.desc(sa.column("created_at"))],
        unique=False,
    )
    op.create_index(
        op.f("ix_content_ideas_primary_trend_id"),
        "content_ideas",
        ["primary_trend_id"],
        unique=False,
        postgresql_where=sa.text("primary_trend_id IS NOT NULL"),
    )
    op.create_index(
        op.f("ix_content_ideas_channel_source_job"),
        "content_ideas",
        ["channel_id", "source_job_id"],
        unique=False,
        postgresql_where=sa.text("source_job_id IS NOT NULL"),
    )
    op.create_index(
        op.f("ix_content_ideas_retried_from"),
        "content_ideas",
        ["retried_from_idea_id"],
        unique=False,
        postgresql_where=sa.text("retried_from_idea_id IS NOT NULL"),
    )

    # 5. api_usage
    op.create_table(
        "api_usage",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column(
            "model_id",
            sa.Text(),
            server_default=sa.text("''"),
            nullable=False,
        ),
        sa.Column("quota_scope", sa.Text(), nullable=False),
        sa.Column("metric", sa.Text(), nullable=False),
        sa.Column("logical_operation_id", sa.Text(), nullable=False),
        sa.Column("physical_attempt_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("request_key", sa.Text(), nullable=False),
        sa.Column("channel_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("job_attempt_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("window_kind", sa.Text(), nullable=False),
        sa.Column("bucket_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("bucket_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("units_reserved", sa.BigInteger(), nullable=False),
        sa.Column("units_confirmed", sa.BigInteger(), nullable=True),
        sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "state",
            sa.Text(),
            server_default=sa.text("'reserved'"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reconciled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_status_code", sa.Integer(), nullable=True),
        sa.Column("failure_code", sa.Text(), nullable=True),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_api_usage")),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_api_usage_channel_id_channels"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["jobs.id"],
            name=op.f("fk_api_usage_job_id_jobs"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["job_attempt_id"],
            ["job_attempts.id"],
            name=op.f("fk_api_usage_job_attempt_id_job_attempts"),
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint(
            "provider",
            "model_id",
            "quota_scope",
            "metric",
            "request_key",
            name=op.f("uq_api_usage_scope_metric_request_key"),
        ),
        sa.CheckConstraint(
            "provider ~ '^[a-z][a-z0-9_-]{1,63}$'",
            name=op.f("ck_api_usage_provider_format"),
        ),
        sa.CheckConstraint(
            "char_length(model_id) <= 128 AND model_id !~ '[[:cntrl:][:space:]]'",
            name=op.f("ck_api_usage_model_id_length"),
        ),
        sa.CheckConstraint(
            "char_length(btrim(quota_scope)) >= 1 "
            "AND char_length(quota_scope) <= 128 "
            "AND quota_scope !~ '[[:cntrl:][:space:]]'",
            name=op.f("ck_api_usage_quota_scope_format"),
        ),
        sa.CheckConstraint(
            "metric IN ("
            "'rpm', 'rpd', 'tpm', 'itpm', 'otpm', 'tpd', "
            "'quota_units', 'search_calls_day', 'videos_insert_calls_day'"
            ")",
            name=op.f("ck_api_usage_metric"),
        ),
        sa.CheckConstraint(
            "char_length(btrim(logical_operation_id)) >= 1 "
            "AND char_length(logical_operation_id) <= 128",
            name=op.f("ck_api_usage_logical_operation_id_length"),
        ),
        sa.CheckConstraint(
            "char_length(request_key) >= 1 "
            "AND char_length(request_key) <= 200 "
            "AND request_key !~ '[[:cntrl:][:space:]]'",
            name=op.f("ck_api_usage_request_key_format"),
        ),
        sa.CheckConstraint(
            "window_kind IN ('rolling_seconds', 'calendar_day_tz')",
            name=op.f("ck_api_usage_window_kind"),
        ),
        sa.CheckConstraint(
            "bucket_end > bucket_start",
            name=op.f("ck_api_usage_bucket_bounds"),
        ),
        sa.CheckConstraint(
            "units_reserved >= 0",
            name=op.f("ck_api_usage_units_reserved_non_negative"),
        ),
        sa.CheckConstraint(
            "units_confirmed IS NULL OR units_confirmed >= 0",
            name=op.f("ck_api_usage_units_confirmed_non_negative"),
        ),
        sa.CheckConstraint(
            "state IN ('reserved', 'dispatching', 'confirmed', 'released', 'unknown', 'expired')",
            name=op.f("ck_api_usage_state"),
        ),
        sa.CheckConstraint(
            "expires_at > created_at",
            name=op.f("ck_api_usage_expires_at_gt_created_at"),
        ),
        sa.CheckConstraint(
            "state NOT IN ('dispatching', 'confirmed', 'unknown') OR dispatched_at IS NOT NULL",
            name=op.f("ck_api_usage_dispatched_requires_marker"),
        ),
        sa.CheckConstraint(
            "state NOT IN ('reserved', 'released', 'expired') OR dispatched_at IS NULL",
            name=op.f("ck_api_usage_non_dispatched_forbids_marker"),
        ),
        sa.CheckConstraint(
            "state <> 'confirmed' OR (units_confirmed IS NOT NULL AND reconciled_at IS NOT NULL)",
            name=op.f("ck_api_usage_confirmed_requires_units"),
        ),
        sa.CheckConstraint(
            "provider_status_code IS NULL OR ("
            "provider_status_code >= 100 AND provider_status_code <= 599"
            ")",
            name=op.f("ck_api_usage_provider_status_code_bounds"),
        ),
        sa.CheckConstraint(
            "failure_code IS NULL OR ("
            "char_length(btrim(failure_code)) >= 1 AND char_length(failure_code) <= 128"
            ")",
            name=op.f("ck_api_usage_failure_code_length"),
        ),
    )
    op.create_index(
        op.f("ix_api_usage_calendar_lookup"),
        "api_usage",
        ["provider", "model_id", "quota_scope", "metric", "bucket_start", "state"],
        unique=False,
    )
    op.create_index(
        op.f("ix_api_usage_rolling_dispatched"),
        "api_usage",
        ["provider", "model_id", "quota_scope", "metric", "dispatched_at"],
        unique=False,
        postgresql_where=sa.text("dispatched_at IS NOT NULL"),
    )
    op.create_index(
        op.f("ix_api_usage_rolling_reserved"),
        "api_usage",
        ["provider", "model_id", "quota_scope", "metric", "created_at"],
        unique=False,
        postgresql_where=sa.text("state = 'reserved'"),
    )
    op.create_index(
        op.f("ix_api_usage_channel_created"),
        "api_usage",
        ["channel_id", "created_at"],
        unique=False,
        postgresql_where=sa.text("channel_id IS NOT NULL"),
    )
    op.create_index(
        op.f("ix_api_usage_job_id"),
        "api_usage",
        ["job_id"],
        unique=False,
        postgresql_where=sa.text("job_id IS NOT NULL"),
    )
    op.create_index(
        op.f("ix_api_usage_job_attempt_id"),
        "api_usage",
        ["job_attempt_id"],
        unique=False,
        postgresql_where=sa.text("job_attempt_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Safely revert Milestone 06 trend, ideation, and API usage schema back to 9f4a2c8e6b1d.

    Concurrency & data-loss safety guarantees:
    - Verifies ``READ COMMITTED`` isolation so post-lock emptiness checks
      observe a fresh snapshot of every row committed before lock acquisition
      (fails closed with SQLSTATE ``25001`` otherwise).
    - Enforces a bounded 5-second transaction-local ``lock_timeout`` ceiling
      without loosening a stricter caller-configured timeout, failing safely
      with SQLSTATE ``55P03`` if conflicting locks cannot be acquired.
    - Acquires ``ACCESS EXCLUSIVE`` locks in deterministic parent-to-child
      order (``trend_sources, trends, trend_observations, content_ideas,
      api_usage``) inside the same Alembic transaction as the subsequent
      ``DROP`` statements, closing the TOCTOU race window where concurrent
      writes could otherwise commit between emptiness checks and ``DROP TABLE``.
    - Fails closed with SQLSTATE ``22023`` before dropping any table or
      constraint if ANY of the five Milestone 06 tables contains rows.
    - Drops tables and indexes in reverse foreign-key order and removes
      ``uq_channels_owner_id_id`` while preserving all 14 prior application
      tables and records completely untouched.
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
            'Refusing downgrade to 9f4a2c8e6b1d: downgrade safety guard requires READ COMMITTED isolation (current: %).',
            current_isolation
            USING ERRCODE = '25001';
    END IF;

    SELECT setting::bigint INTO current_lock_timeout_ms
    FROM pg_catalog.pg_settings
    WHERE name = 'lock_timeout';

    IF current_lock_timeout_ms = 0 OR current_lock_timeout_ms > 5000 THEN
        PERFORM pg_catalog.set_config('lock_timeout', '5000ms', true);
    END IF;

    LOCK TABLE trend_sources, trends, trend_observations, content_ideas, api_usage
        IN ACCESS EXCLUSIVE MODE;

    SELECT COUNT(*) INTO blocking_count FROM api_usage;
    IF blocking_count > 0 THEN
        RAISE EXCEPTION
            'Refusing downgrade to 9f4a2c8e6b1d: % api_usage row(s) would be permanently lost.',
            blocking_count
            USING ERRCODE = '22023';
    END IF;

    SELECT COUNT(*) INTO blocking_count FROM content_ideas;
    IF blocking_count > 0 THEN
        RAISE EXCEPTION
            'Refusing downgrade to 9f4a2c8e6b1d: % content_ideas row(s) would be permanently lost.',
            blocking_count
            USING ERRCODE = '22023';
    END IF;

    SELECT COUNT(*) INTO blocking_count FROM trend_observations;
    IF blocking_count > 0 THEN
        RAISE EXCEPTION
            'Refusing downgrade to 9f4a2c8e6b1d: % trend_observations row(s) would be permanently lost.',
            blocking_count
            USING ERRCODE = '22023';
    END IF;

    SELECT COUNT(*) INTO blocking_count FROM trends;
    IF blocking_count > 0 THEN
        RAISE EXCEPTION
            'Refusing downgrade to 9f4a2c8e6b1d: % trends row(s) would be permanently lost.',
            blocking_count
            USING ERRCODE = '22023';
    END IF;

    SELECT COUNT(*) INTO blocking_count FROM trend_sources;
    IF blocking_count > 0 THEN
        RAISE EXCEPTION
            'Refusing downgrade to 9f4a2c8e6b1d: % trend_sources row(s) would be permanently lost.',
            blocking_count
            USING ERRCODE = '22023';
    END IF;
END $$
        """.strip()
    )

    # 1. Drop api_usage
    op.drop_index(
        op.f("ix_api_usage_job_attempt_id"),
        table_name="api_usage",
        postgresql_where=sa.text("job_attempt_id IS NOT NULL"),
    )
    op.drop_index(
        op.f("ix_api_usage_job_id"),
        table_name="api_usage",
        postgresql_where=sa.text("job_id IS NOT NULL"),
    )
    op.drop_index(
        op.f("ix_api_usage_channel_created"),
        table_name="api_usage",
        postgresql_where=sa.text("channel_id IS NOT NULL"),
    )
    op.drop_index(
        op.f("ix_api_usage_rolling_reserved"),
        table_name="api_usage",
        postgresql_where=sa.text("state = 'reserved'"),
    )
    op.drop_index(
        op.f("ix_api_usage_rolling_dispatched"),
        table_name="api_usage",
        postgresql_where=sa.text("dispatched_at IS NOT NULL"),
    )
    op.drop_index(
        op.f("ix_api_usage_calendar_lookup"),
        table_name="api_usage",
    )
    op.drop_table("api_usage")

    # 2. Drop content_ideas
    op.drop_index(
        op.f("ix_content_ideas_retried_from"),
        table_name="content_ideas",
        postgresql_where=sa.text("retried_from_idea_id IS NOT NULL"),
    )
    op.drop_index(
        op.f("ix_content_ideas_channel_source_job"),
        table_name="content_ideas",
        postgresql_where=sa.text("source_job_id IS NOT NULL"),
    )
    op.drop_index(
        op.f("ix_content_ideas_primary_trend_id"),
        table_name="content_ideas",
        postgresql_where=sa.text("primary_trend_id IS NOT NULL"),
    )
    op.drop_index(
        op.f("ix_content_ideas_channel_editorial_created"),
        table_name="content_ideas",
    )
    op.drop_table("content_ideas")

    # 3. Drop trend_observations
    op.drop_index(
        op.f("ix_trend_observations_trend_observed"),
        table_name="trend_observations",
    )
    op.drop_table("trend_observations")

    # 4. Drop trends
    op.drop_index(
        op.f("ix_trends_active_expires_at"),
        table_name="trends",
        postgresql_where=sa.text("status = 'active'"),
    )
    op.drop_index(
        op.f("ix_trends_private_owner_channel"),
        table_name="trends",
        postgresql_where=sa.text("visibility_scope = 'private_channel'"),
    )
    op.drop_index(
        op.f("ix_trends_topic_fingerprint"),
        table_name="trends",
    )
    op.drop_index(
        op.f("ix_trends_type_country_expires"),
        table_name="trends",
    )
    op.drop_index(
        op.f("ux_trends_private_channel_fingerprint"),
        table_name="trends",
        postgresql_where=sa.text(
            "visibility_scope = 'private_channel' AND status = 'active'"
        ),
    )
    op.drop_index(
        op.f("ux_trends_public_fingerprint_no_ext"),
        table_name="trends",
        postgresql_where=sa.text(
            "external_id IS NULL AND visibility_scope = 'public_shared'"
        ),
    )
    op.drop_index(
        op.f("ux_trends_source_external_id"),
        table_name="trends",
        postgresql_where=sa.text("external_id IS NOT NULL"),
    )
    op.drop_table("trends")

    # 5. Drop trend_sources
    op.drop_index(
        op.f("ix_trend_sources_enabled_type_fetched"),
        table_name="trend_sources",
    )
    op.drop_table("trend_sources")

    # 6. Drop additive composite unique key on channels
    op.drop_constraint(
        op.f("uq_channels_owner_id_id"),
        "channels",
        type_="unique",
    )
