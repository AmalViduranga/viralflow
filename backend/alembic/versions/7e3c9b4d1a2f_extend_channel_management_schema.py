"""extend channel management schema

Revision ID: 7e3c9b4d1a2f
Revises: 41b22b63caf2
Create Date: 2026-12-21 15:05:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "7e3c9b4d1a2f"
down_revision: Union[str, Sequence[str], None] = "41b22b63caf2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Extend channels, channel_settings, and social_accounts; add channel_schedule_slots.

    Migration classification: non-destructive additive and altering schema migration
    (adds columns/table/indexes/constraints and alters defaults, nullability, and
    constraints on ``channel_settings`` and ``social_accounts`` without dropping or
    overwriting legacy data).

    Migration safety & compatibility guarantees:
    - Preflight checks fail closed before modifying schema if legacy rows violate
      case-insensitive slug uniqueness, slug/display_name format, daily_target or
      categories bounds, or active social_accounts credential invariants.
      Existing rows are never silently discarded or deleted.
    - Existing non-draft channels (``active``, ``paused``, ``archived``) have
      ``activated_at`` backfilled from ``created_at`` (and ``paused_at`` /
      ``archived_at`` backfilled from ``updated_at``) so active or previously
      activated channels can never bypass post-activation slug immutability,
      enforced at the database level via ``ck_channels_active_requires_activated_at``.
    - Existing ``channel_settings.auto_publish`` values are preserved untouched,
      while the column server default becomes ``false`` for all new rows.
      Existing rows receive ``automation_mode = 'manual'``, ``auto_generate = false``,
      and ``require_manual_review = true`` so legacy ``auto_publish = true`` rows
      cannot independently authorize unintended future publishing.
    - Existing ``channel_settings.time_windows`` JSONB data is preserved read-only
      for backward compatibility while ``channel_schedule_slots`` becomes the sole
      authoritative scheduling source.
    - Existing ``channel_settings`` rows with ``daily_target > 3`` have
      ``daily_generation_limit`` initialized monotonically upward to
      ``daily_target`` before enforcing ``daily_generation_limit >= daily_target``.
    """
    # 1. Non-destructive preflight validation on any populated legacy rows.
    op.execute(
        """
DO $$
DECLARE
    bad_count integer;
BEGIN
    SELECT COUNT(*) INTO bad_count
    FROM (
        SELECT lower(slug)
        FROM channels
        GROUP BY lower(slug)
        HAVING COUNT(*) > 1
    ) dup_slugs;
    IF bad_count > 0 THEN
        RAISE EXCEPTION
            'Cannot enforce ux_channels_slug_lower: % case-insensitive duplicate channel slug(s) exist; existing data was not modified.',
            bad_count
            USING ERRCODE = '23505';
    END IF;

    SELECT COUNT(*) INTO bad_count
    FROM channels
    WHERE slug !~ '^[a-z0-9]+(?:-[a-z0-9]+)*$'
       OR char_length(slug) < 3
       OR char_length(slug) > 64;
    IF bad_count > 0 THEN
        RAISE EXCEPTION
            'Cannot enforce ck_channels_slug_format: % channel row(s) have non-normalized slugs; existing data was not modified.',
            bad_count
            USING ERRCODE = '23514';
    END IF;

    SELECT COUNT(*) INTO bad_count
    FROM channels
    WHERE char_length(btrim(display_name)) < 1
       OR char_length(display_name) > 100;
    IF bad_count > 0 THEN
        RAISE EXCEPTION
            'Cannot enforce ck_channels_display_name_length: % channel row(s) have invalid display_name; existing data was not modified.',
            bad_count
            USING ERRCODE = '23514';
    END IF;

    SELECT COUNT(*) INTO bad_count
    FROM channel_settings
    WHERE daily_target > 50 OR cardinality(categories) > 10;
    IF bad_count > 0 THEN
        RAISE EXCEPTION
            'Cannot enforce channel_settings bounds: % row(s) exceed daily_target (50) or categories (10); existing data was not modified.',
            bad_count
            USING ERRCODE = '23514';
    END IF;

    SELECT COUNT(*) INTO bad_count
    FROM social_accounts
    WHERE status = 'active'
      AND (
          credential_ref IS NULL
          OR char_length(btrim(credential_ref)) = 0
          OR external_account_id IS NULL
          OR char_length(btrim(external_account_id)) = 0
      );
    IF bad_count > 0 THEN
        RAISE EXCEPTION
            'Cannot enforce ck_social_accounts_active_requires_credentials: % active social_accounts row(s) lack non-empty credentials; existing data was not modified.',
            bad_count
            USING ERRCODE = '23514';
    END IF;
END $$
        """.strip()
    )

    # 2. Additive extensions to channels.
    op.add_column("channels", sa.Column("description", sa.Text(), nullable=True))
    op.add_column(
        "channels",
        sa.Column(
            "branding_config",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "channels",
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "channels",
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "channels",
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "channels",
        sa.Column(
            "version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
    )
    # Backfill lifecycle timestamps on existing non-draft channels so active/previously
    # activated channels cannot bypass post-activation slug immutability.
    op.execute(
        "UPDATE channels "
        "SET activated_at = created_at "
        "WHERE status IN ('active', 'paused', 'archived') AND activated_at IS NULL"
    )
    op.execute(
        "UPDATE channels "
        "SET paused_at = updated_at "
        "WHERE status = 'paused' AND paused_at IS NULL"
    )
    op.execute(
        "UPDATE channels "
        "SET archived_at = updated_at "
        "WHERE status = 'archived' AND archived_at IS NULL"
    )

    op.create_check_constraint(
        op.f("ck_channels_slug_format"),
        "channels",
        "slug ~ '^[a-z0-9]+(?:-[a-z0-9]+)*$' AND char_length(slug) >= 3 AND char_length(slug) <= 64",
    )
    op.create_check_constraint(
        op.f("ck_channels_display_name_length"),
        "channels",
        "char_length(btrim(display_name)) >= 1 AND char_length(display_name) <= 100",
    )
    op.create_check_constraint(
        op.f("ck_channels_description_length"),
        "channels",
        "description IS NULL OR char_length(description) <= 500",
    )
    op.create_check_constraint(
        op.f("ck_channels_branding_config_is_object"),
        "channels",
        "jsonb_typeof(branding_config) = 'object'",
    )
    op.create_check_constraint(
        op.f("ck_channels_active_requires_activated_at"),
        "channels",
        "status <> 'active' OR activated_at IS NOT NULL",
    )
    op.create_check_constraint(
        op.f("ck_channels_version_positive"),
        "channels",
        "version >= 1",
    )
    op.create_index(
        op.f("ux_channels_slug_lower"),
        "channels",
        [sa.text("lower(slug)")],
        unique=True,
    )

    # 3. Additive & default-hardening updates to channel_settings.
    op.alter_column(
        "channel_settings",
        "time_windows",
        existing_type=postgresql.JSONB(astext_type=sa.Text()),
        server_default=sa.text("'[]'::jsonb"),
        existing_nullable=False,
    )
    op.alter_column(
        "channel_settings",
        "auto_publish",
        existing_type=sa.Boolean(),
        server_default=sa.text("false"),
        existing_nullable=False,
    )
    op.add_column(
        "channel_settings",
        sa.Column(
            "target_regions",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{US}'::text[]"),
            nullable=False,
        ),
    )
    op.add_column(
        "channel_settings",
        sa.Column(
            "custom_niches",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "channel_settings",
        sa.Column(
            "automation_mode",
            sa.Text(),
            server_default=sa.text("'manual'"),
            nullable=False,
        ),
    )
    op.add_column(
        "channel_settings",
        sa.Column(
            "auto_generate",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "channel_settings",
        sa.Column(
            "require_manual_review",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )
    op.add_column(
        "channel_settings",
        sa.Column(
            "daily_generation_limit",
            sa.Integer(),
            server_default=sa.text("3"),
            nullable=False,
        ),
    )
    op.add_column(
        "channel_settings",
        sa.Column(
            "min_duration_seconds",
            sa.Integer(),
            server_default=sa.text("20"),
            nullable=False,
        ),
    )
    op.add_column(
        "channel_settings",
        sa.Column(
            "target_duration_seconds",
            sa.Integer(),
            server_default=sa.text("35"),
            nullable=False,
        ),
    )
    op.add_column(
        "channel_settings",
        sa.Column(
            "max_duration_seconds",
            sa.Integer(),
            server_default=sa.text("55"),
            nullable=False,
        ),
    )
    op.add_column(
        "channel_settings",
        sa.Column(
            "schedule_optimization_enabled",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "channel_settings",
        sa.Column(
            "content_preferences",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "channel_settings",
        sa.Column(
            "media_preferences",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "channel_settings",
        sa.Column(
            "version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
    )

    # Preserve legacy rows where daily_target exceeded the default generation limit (3).
    op.execute(
        "UPDATE channel_settings "
        "SET daily_generation_limit = daily_target "
        "WHERE daily_generation_limit < daily_target"
    )

    op.create_check_constraint(
        op.f("ck_channel_settings_categories_max"),
        "channel_settings",
        "cardinality(categories) <= 10",
    )
    op.create_check_constraint(
        op.f("ck_channel_settings_target_regions_bounds"),
        "channel_settings",
        "cardinality(target_regions) > 0 AND cardinality(target_regions) <= 20",
    )
    op.create_check_constraint(
        op.f("ck_channel_settings_automation_mode"),
        "channel_settings",
        "automation_mode IN ('manual', 'semi_auto', 'full_auto')",
    )
    op.create_check_constraint(
        op.f("ck_channel_settings_daily_generation_limit_bounds"),
        "channel_settings",
        "daily_generation_limit >= daily_target AND daily_generation_limit <= 50",
    )
    op.create_check_constraint(
        op.f("ck_channel_settings_duration_bounds"),
        "channel_settings",
        "min_duration_seconds >= 5 "
        "AND min_duration_seconds <= target_duration_seconds "
        "AND target_duration_seconds <= max_duration_seconds "
        "AND max_duration_seconds <= 600",
    )
    op.create_check_constraint(
        op.f("ck_channel_settings_custom_niches_is_array"),
        "channel_settings",
        "jsonb_typeof(custom_niches) = 'array'",
    )
    op.create_check_constraint(
        op.f("ck_channel_settings_content_preferences_is_object"),
        "channel_settings",
        "jsonb_typeof(content_preferences) = 'object'",
    )
    op.create_check_constraint(
        op.f("ck_channel_settings_media_preferences_is_object"),
        "channel_settings",
        "jsonb_typeof(media_preferences) = 'object'",
    )
    op.create_check_constraint(
        op.f("ck_channel_settings_version_positive"),
        "channel_settings",
        "version >= 1",
    )

    # 4. Normalized weekly publishing schedule slots table.
    op.create_table(
        "channel_schedule_slots",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("channel_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("day_of_week", sa.SmallInteger(), nullable=False),
        sa.Column("slot_time_local", sa.Time(timezone=False), nullable=False),
        sa.Column(
            "enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "source",
            sa.Text(),
            server_default=sa.text("'manual'"),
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
        sa.CheckConstraint(
            "day_of_week >= 0 AND day_of_week <= 6",
            name=op.f("ck_channel_schedule_slots_day_of_week"),
        ),
        sa.CheckConstraint(
            "source IN ('manual', 'analytics_suggested')",
            name=op.f("ck_channel_schedule_slots_source"),
        ),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_channel_schedule_slots_channel_id_channels"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_channel_schedule_slots")),
        sa.UniqueConstraint(
            "channel_id",
            "day_of_week",
            "slot_time_local",
            name=op.f("uq_channel_schedule_slots_channel_day_time"),
        ),
    )
    op.create_index(
        op.f("ix_channel_schedule_slots_channel_enabled"),
        "channel_schedule_slots",
        ["channel_id", "enabled", "day_of_week", "slot_time_local"],
        unique=False,
    )

    # 5. Extend social_accounts for pre-OAuth destinations & future platform extensibility.
    op.drop_constraint(
        op.f("uq_social_accounts_platform_external_account_id"),
        "social_accounts",
        type_="unique",
    )
    op.drop_constraint(
        op.f("ck_social_accounts_platform"),
        "social_accounts",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_social_accounts_status"),
        "social_accounts",
        type_="check",
    )
    op.alter_column(
        "social_accounts",
        "external_account_id",
        existing_type=sa.Text(),
        nullable=True,
    )
    op.alter_column(
        "social_accounts",
        "credential_ref",
        existing_type=sa.Text(),
        nullable=True,
    )
    op.alter_column(
        "social_accounts",
        "status",
        existing_type=sa.Text(),
        server_default=sa.text("'pending'"),
        existing_nullable=False,
    )
    op.add_column(
        "social_accounts",
        sa.Column("external_handle", sa.Text(), nullable=True),
    )
    op.add_column(
        "social_accounts",
        sa.Column(
            "platform_config",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "social_accounts",
        sa.Column(
            "daily_publish_limit",
            sa.Integer(),
            server_default=sa.text("2"),
            nullable=False,
        ),
    )
    op.add_column(
        "social_accounts",
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "social_accounts",
        sa.Column("last_error_code", sa.Text(), nullable=True),
    )
    op.add_column(
        "social_accounts",
        sa.Column(
            "version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f("ck_social_accounts_platform"),
        "social_accounts",
        "platform ~ '^[a-z][a-z0-9_]{1,31}$'",
    )
    op.create_check_constraint(
        op.f("ck_social_accounts_status"),
        "social_accounts",
        "status IN ('pending', 'active', 'disconnected', 'revoked', 'disabled', 'error')",
    )
    op.create_check_constraint(
        op.f("ck_social_accounts_active_requires_credentials"),
        "social_accounts",
        "status <> 'active' OR ("
        "credential_ref IS NOT NULL AND char_length(btrim(credential_ref)) > 0 "
        "AND external_account_id IS NOT NULL AND char_length(btrim(external_account_id)) > 0"
        ")",
    )
    op.create_check_constraint(
        op.f("ck_social_accounts_daily_publish_limit_bounds"),
        "social_accounts",
        "daily_publish_limit >= 1 AND daily_publish_limit <= 25",
    )
    op.create_check_constraint(
        op.f("ck_social_accounts_platform_config_is_object"),
        "social_accounts",
        "jsonb_typeof(platform_config) = 'object'",
    )
    op.create_check_constraint(
        op.f("ck_social_accounts_version_positive"),
        "social_accounts",
        "version >= 1",
    )
    op.create_index(
        op.f("ux_social_accounts_platform_external_account_id"),
        "social_accounts",
        ["platform", "external_account_id"],
        unique=True,
        postgresql_where=sa.text("external_account_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Safely revert Milestone 04 channel extensions back to 41b22b63caf2.

    Fails closed before dropping columns or tables if irreversible Milestone 04
    data exists (schedule slots, pending/error/extensible social accounts,
    custom niches, or channel descriptions/branding), preventing silent data loss.
    """
    op.execute(
        """
DO $$
DECLARE
    blocking_count integer;
BEGIN
    SELECT COUNT(*) INTO blocking_count FROM channel_schedule_slots;
    IF blocking_count > 0 THEN
        RAISE EXCEPTION
            'Refusing downgrade to 41b22b63caf2: % channel_schedule_slots row(s) would be permanently lost.',
            blocking_count
            USING ERRCODE = '22023';
    END IF;

    SELECT COUNT(*) INTO blocking_count
    FROM social_accounts
    WHERE status IN ('pending', 'error')
       OR platform NOT IN ('youtube', 'facebook')
       OR external_account_id IS NULL
       OR credential_ref IS NULL
       OR external_handle IS NOT NULL
       OR platform_config <> '{}'::jsonb
       OR daily_publish_limit <> 2
       OR last_verified_at IS NOT NULL
       OR last_error_code IS NOT NULL
       OR version > 1;
    IF blocking_count > 0 THEN
        RAISE EXCEPTION
            'Refusing downgrade to 41b22b63caf2: % social_accounts row(s) contain Milestone 04 statuses, platforms, credentials, or destination configuration that would be lost.',
            blocking_count
            USING ERRCODE = '22023';
    END IF;

    SELECT COUNT(*) INTO blocking_count
    FROM channel_settings
    WHERE jsonb_array_length(custom_niches) > 0
       OR target_regions <> '{US}'::text[]
       OR automation_mode <> 'manual'
       OR auto_generate IS TRUE
       OR require_manual_review IS FALSE
       OR daily_generation_limit <> GREATEST(3, daily_target)
       OR min_duration_seconds <> 20
       OR target_duration_seconds <> 35
       OR max_duration_seconds <> 55
       OR schedule_optimization_enabled IS TRUE
       OR content_preferences <> '{}'::jsonb
       OR media_preferences <> '{}'::jsonb
       OR version > 1;
    IF blocking_count > 0 THEN
        RAISE EXCEPTION
            'Refusing downgrade to 41b22b63caf2: % channel_settings row(s) contain Milestone 04 audience, niche, automation, duration, or preference data that would be lost.',
            blocking_count
            USING ERRCODE = '22023';
    END IF;

    SELECT COUNT(*) INTO blocking_count
    FROM channels
    WHERE description IS NOT NULL
       OR branding_config <> '{}'::jsonb
       OR activated_at IS NOT NULL
       OR paused_at IS NOT NULL
       OR archived_at IS NOT NULL
       OR version > 1;
    IF blocking_count > 0 THEN
        RAISE EXCEPTION
            'Refusing downgrade to 41b22b63caf2: % channel row(s) contain description, branding_config, lifecycle timestamps, or version history that would be lost.',
            blocking_count
            USING ERRCODE = '22023';
    END IF;
END $$
        """.strip()
    )

    # 1. Revert social_accounts.
    op.drop_index(
        op.f("ux_social_accounts_platform_external_account_id"),
        table_name="social_accounts",
        postgresql_where=sa.text("external_account_id IS NOT NULL"),
    )
    op.drop_constraint(
        op.f("ck_social_accounts_version_positive"),
        "social_accounts",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_social_accounts_platform_config_is_object"),
        "social_accounts",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_social_accounts_daily_publish_limit_bounds"),
        "social_accounts",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_social_accounts_active_requires_credentials"),
        "social_accounts",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_social_accounts_status"),
        "social_accounts",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_social_accounts_platform"),
        "social_accounts",
        type_="check",
    )
    op.drop_column("social_accounts", "version")
    op.drop_column("social_accounts", "last_error_code")
    op.drop_column("social_accounts", "last_verified_at")
    op.drop_column("social_accounts", "daily_publish_limit")
    op.drop_column("social_accounts", "platform_config")
    op.drop_column("social_accounts", "external_handle")
    op.alter_column(
        "social_accounts",
        "status",
        existing_type=sa.Text(),
        server_default=sa.text("'active'"),
        existing_nullable=False,
    )
    op.alter_column(
        "social_accounts",
        "credential_ref",
        existing_type=sa.Text(),
        nullable=False,
    )
    op.alter_column(
        "social_accounts",
        "external_account_id",
        existing_type=sa.Text(),
        nullable=False,
    )
    op.create_check_constraint(
        op.f("ck_social_accounts_status"),
        "social_accounts",
        "status IN ('active', 'disconnected', 'revoked', 'disabled')",
    )
    op.create_check_constraint(
        op.f("ck_social_accounts_platform"),
        "social_accounts",
        "platform IN ('youtube', 'facebook')",
    )
    op.create_unique_constraint(
        op.f("uq_social_accounts_platform_external_account_id"),
        "social_accounts",
        ["platform", "external_account_id"],
    )

    # 2. Drop channel_schedule_slots.
    op.drop_index(
        op.f("ix_channel_schedule_slots_channel_enabled"),
        table_name="channel_schedule_slots",
    )
    op.drop_table("channel_schedule_slots")

    # 3. Revert channel_settings.
    op.drop_constraint(
        op.f("ck_channel_settings_version_positive"),
        "channel_settings",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_channel_settings_media_preferences_is_object"),
        "channel_settings",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_channel_settings_content_preferences_is_object"),
        "channel_settings",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_channel_settings_custom_niches_is_array"),
        "channel_settings",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_channel_settings_duration_bounds"),
        "channel_settings",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_channel_settings_daily_generation_limit_bounds"),
        "channel_settings",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_channel_settings_automation_mode"),
        "channel_settings",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_channel_settings_target_regions_bounds"),
        "channel_settings",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_channel_settings_categories_max"),
        "channel_settings",
        type_="check",
    )
    op.drop_column("channel_settings", "version")
    op.drop_column("channel_settings", "media_preferences")
    op.drop_column("channel_settings", "content_preferences")
    op.drop_column("channel_settings", "schedule_optimization_enabled")
    op.drop_column("channel_settings", "max_duration_seconds")
    op.drop_column("channel_settings", "target_duration_seconds")
    op.drop_column("channel_settings", "min_duration_seconds")
    op.drop_column("channel_settings", "daily_generation_limit")
    op.drop_column("channel_settings", "require_manual_review")
    op.drop_column("channel_settings", "auto_generate")
    op.drop_column("channel_settings", "automation_mode")
    op.drop_column("channel_settings", "custom_niches")
    op.drop_column("channel_settings", "target_regions")
    op.alter_column(
        "channel_settings",
        "auto_publish",
        existing_type=sa.Boolean(),
        server_default=sa.text("true"),
        existing_nullable=False,
    )
    op.alter_column(
        "channel_settings",
        "time_windows",
        existing_type=postgresql.JSONB(astext_type=sa.Text()),
        server_default=None,
        existing_nullable=False,
    )

    # 4. Revert channels.
    op.drop_index(op.f("ux_channels_slug_lower"), table_name="channels")
    op.drop_constraint(
        op.f("ck_channels_version_positive"),
        "channels",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_channels_active_requires_activated_at"),
        "channels",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_channels_branding_config_is_object"),
        "channels",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_channels_description_length"),
        "channels",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_channels_display_name_length"),
        "channels",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_channels_slug_format"),
        "channels",
        type_="check",
    )
    op.drop_column("channels", "version")
    op.drop_column("channels", "archived_at")
    op.drop_column("channels", "paused_at")
    op.drop_column("channels", "activated_at")
    op.drop_column("channels", "branding_config")
    op.drop_column("channels", "description")
