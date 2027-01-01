"""Offline schema, constraint, relationship, and PostgreSQL DDL tests for core ORM models.

Note: These tests perform offline SQLAlchemy metadata inspection, ORM state
tracking, and PostgreSQL dialect DDL compilation without connecting to any live
PostgreSQL server. Live database constraint enforcement and migration execution
are verified separately during database integration testing (VF-008.1+).
"""

from datetime import time
import os
import subprocess
import sys
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Integer,
    PrimaryKeyConstraint,
    SmallInteger,
    Text,
    Time,
    UniqueConstraint,
    inspect,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import configure_mappers
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.schema import CreateIndex, CreateTable

from app.core.config import BACKEND_DIR, Settings
from app.db import models as db_models
from app.db.base import Base
from app.main import create_app
from app.models import (
    PREDEFINED_NICHES,
    AutomationMode,
    Channel,
    ChannelScheduleSlot,
    ChannelSettings,
    ChannelStatus,
    ScheduleSlotSource,
    SocialAccount,
    SocialAccountStatus,
    SocialPlatform,
    User,
    normalize_and_validate_channel_niches,
    normalize_and_validate_custom_niches,
    normalize_channel_slug,
    normalize_niche_slug,
)

EXPECTED_TABLES = [
    "users",
    "channels",
    "channel_settings",
    "channel_schedule_slots",
    "social_accounts",
]
EXPECTED_ALL_TABLES = {
    "users",
    "channels",
    "channel_settings",
    "channel_schedule_slots",
    "social_accounts",
    "auth_sessions",
    "auth_challenges",
    "auth_totp_credentials",
    "auth_recovery_codes",
    "auth_rate_limits",
    "audit_logs",
    "jobs",
    "job_attempts",
    "worker_heartbeats",
    "trend_sources",
    "trends",
    "trend_observations",
    "content_ideas",
    "api_usage",
}


def _compile_table_ddl(table_name: str) -> str:
    """Compile CREATE TABLE and CREATE INDEX DDL using the PostgreSQL dialect."""
    dialect = postgresql.dialect()
    table = Base.metadata.tables[table_name]
    statements = [str(CreateTable(table).compile(dialect=dialect))]
    for index in sorted(table.indexes, key=lambda idx: idx.name or ""):
        statements.append(str(CreateIndex(index).compile(dialect=dialect)))
    return "\n".join(statements)


def test_core_and_auth_models_registered_on_shared_base() -> None:
    """Central model hub registers core, channel, and auth/audit models on Base.metadata."""
    assert db_models.Base is Base
    for model_cls in (User, Channel, ChannelSettings, ChannelScheduleSlot, SocialAccount):
        assert issubclass(model_cls, Base)
        assert model_cls.metadata is Base.metadata

    assert set(Base.metadata.tables.keys()) == EXPECTED_ALL_TABLES
    sorted_names = [table.name for table in Base.metadata.sorted_tables]
    assert sorted_names.index("users") < sorted_names.index("channels")
    for child in ("channel_settings", "channel_schedule_slots", "social_accounts"):
        assert sorted_names.index("channels") < sorted_names.index(child)


def test_mappers_configure_cleanly() -> None:
    """SQLAlchemy ORM mappers and relationships resolve without circular errors."""
    configure_mappers()
    for model_cls in (User, Channel, ChannelSettings, ChannelScheduleSlot, SocialAccount):
        mapper = inspect(model_cls)
        assert mapper.local_table is Base.metadata.tables[model_cls.__tablename__]


def test_users_table_columns_types_nullability_and_defaults() -> None:
    """users table matches VF-007 specification for columns, types, and defaults."""
    table = Base.metadata.tables["users"]
    assert list(table.columns.keys()) == [
        "id",
        "email",
        "password_hash",
        "is_active",
        "last_login_at",
        "created_at",
        "updated_at",
    ]

    assert isinstance(table.c.id.type, postgresql.UUID)
    assert table.c.id.primary_key is True
    assert table.c.id.nullable is False
    assert table.c.id.server_default is not None
    assert "gen_random_uuid()" in str(table.c.id.server_default.arg)

    assert isinstance(table.c.email.type, Text)
    assert table.c.email.nullable is False

    assert isinstance(table.c.password_hash.type, Text)
    assert table.c.password_hash.nullable is False

    assert isinstance(table.c.is_active.type, Boolean)
    assert table.c.is_active.nullable is False
    assert table.c.is_active.server_default is not None
    assert str(table.c.is_active.server_default.arg) == "true"

    assert isinstance(table.c.last_login_at.type, DateTime)
    assert table.c.last_login_at.type.timezone is True
    assert table.c.last_login_at.nullable is True

    for ts_col_name in ("created_at", "updated_at"):
        col = table.c[ts_col_name]
        assert isinstance(col.type, DateTime)
        assert col.type.timezone is True
        assert col.nullable is False
        assert col.server_default is not None
    assert table.c.updated_at.onupdate is not None


def test_users_case_insensitive_unique_email_index() -> None:
    """users defines the named case-insensitive expression index ux_users_email_lower."""
    table = Base.metadata.tables["users"]
    indexes = {idx.name: idx for idx in table.indexes}
    assert "ux_users_email_lower" in indexes
    email_idx = indexes["ux_users_email_lower"]
    assert email_idx.unique is True

    ddl = _compile_table_ddl("users")
    assert "CREATE UNIQUE INDEX ux_users_email_lower ON users (lower(email))" in ddl


def test_channels_table_columns_constraints_and_indexes() -> None:
    """channels table enforces FK, case-insensitive slug uniqueness, branding, lifecycle, and version."""
    table = Base.metadata.tables["channels"]
    assert list(table.columns.keys()) == [
        "id",
        "owner_id",
        "slug",
        "display_name",
        "status",
        "created_at",
        "updated_at",
        "description",
        "branding_config",
        "activated_at",
        "paused_at",
        "archived_at",
        "version",
    ]

    assert isinstance(table.c.id.type, postgresql.UUID)
    assert table.c.id.primary_key is True
    assert "gen_random_uuid()" in str(table.c.id.server_default.arg)

    assert isinstance(table.c.owner_id.type, postgresql.UUID)
    assert table.c.owner_id.nullable is False
    fks = list(table.c.owner_id.foreign_keys)
    assert len(fks) == 1
    assert fks[0].target_fullname == "users.id"
    assert fks[0].ondelete == "RESTRICT"

    assert isinstance(table.c.slug.type, Text)
    assert table.c.slug.nullable is False
    assert isinstance(table.c.display_name.type, Text)
    assert table.c.display_name.nullable is False
    assert isinstance(table.c.description.type, Text)
    assert table.c.description.nullable is True
    assert isinstance(table.c.branding_config.type, postgresql.JSONB)
    assert table.c.branding_config.nullable is False
    assert str(table.c.branding_config.server_default.arg) == "'{}'::jsonb"
    assert isinstance(table.c.version.type, Integer)
    assert str(table.c.version.server_default.arg) == "1"

    for ts_col in ("activated_at", "paused_at", "archived_at"):
        assert isinstance(table.c[ts_col].type, DateTime)
        assert table.c[ts_col].type.timezone is True
        assert table.c[ts_col].nullable is True

    assert isinstance(table.c.status.type, Text)
    assert table.c.status.nullable is False
    assert str(table.c.status.server_default.arg) == "'draft'"
    assert {s.value for s in ChannelStatus} == {
        "draft",
        "active",
        "paused",
        "archived",
    }

    assert isinstance(table.c.created_at.type, DateTime)
    assert table.c.created_at.type.timezone is True
    assert isinstance(table.c.updated_at.type, DateTime)
    assert table.c.updated_at.type.timezone is True
    assert table.c.updated_at.onupdate is not None

    unique_names = {
        c.name for c in table.constraints if isinstance(c, UniqueConstraint)
    }
    assert "uq_channels_slug" in unique_names

    check_constraints = {
        c.name: str(c.sqltext)
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    assert "ck_channels_status" in check_constraints
    assert "ck_channels_slug_format" in check_constraints
    assert "ck_channels_display_name_length" in check_constraints
    assert "ck_channels_description_length" in check_constraints
    assert "ck_channels_branding_config_is_object" in check_constraints
    assert "ck_channels_active_requires_activated_at" in check_constraints
    assert "ck_channels_version_positive" in check_constraints
    for status in ("draft", "active", "paused", "archived"):
        assert f"'{status}'" in check_constraints["ck_channels_status"]

    indexes = {idx.name: idx for idx in table.indexes}
    assert "ix_channels_owner_id_status" in indexes
    assert [col.name for col in indexes["ix_channels_owner_id_status"].columns] == [
        "owner_id",
        "status",
    ]
    assert "ux_channels_slug_lower" in indexes
    assert indexes["ux_channels_slug_lower"].unique is True


def test_channel_settings_table_columns_types_defaults_and_checks() -> None:
    """channel_settings enforces 1:1 PK/FK, safe automation defaults, durations, quotas, and niches."""
    table = Base.metadata.tables["channel_settings"]
    assert list(table.columns.keys()) == [
        "channel_id",
        "language",
        "timezone",
        "categories",
        "daily_target",
        "time_windows",
        "retention_hours",
        "auto_publish",
        "created_at",
        "updated_at",
        "target_regions",
        "custom_niches",
        "automation_mode",
        "auto_generate",
        "require_manual_review",
        "daily_generation_limit",
        "min_duration_seconds",
        "target_duration_seconds",
        "max_duration_seconds",
        "schedule_optimization_enabled",
        "content_preferences",
        "media_preferences",
        "version",
    ]

    assert isinstance(table.c.channel_id.type, postgresql.UUID)
    assert table.c.channel_id.primary_key is True
    assert table.c.channel_id.nullable is False
    assert table.c.channel_id.server_default is None
    fks = list(table.c.channel_id.foreign_keys)
    assert len(fks) == 1
    assert fks[0].target_fullname == "channels.id"
    assert fks[0].ondelete == "RESTRICT"

    assert isinstance(table.c.language.type, Text)
    assert str(table.c.language.server_default.arg) == "'en'"
    assert isinstance(table.c.timezone.type, Text)
    assert str(table.c.timezone.server_default.arg) == "'Asia/Colombo'"

    assert isinstance(table.c.categories.type, postgresql.ARRAY)
    assert isinstance(table.c.categories.type.item_type, Text)
    assert table.c.categories.nullable is False

    assert isinstance(table.c.target_regions.type, postgresql.ARRAY)
    assert str(table.c.target_regions.server_default.arg) == "'{US}'::text[]"

    assert isinstance(table.c.daily_target.type, Integer)
    assert str(table.c.daily_target.server_default.arg) == "2"
    assert str(table.c.daily_generation_limit.server_default.arg) == "3"

    assert isinstance(table.c.time_windows.type, postgresql.JSONB)
    assert table.c.time_windows.nullable is False
    assert str(table.c.time_windows.server_default.arg) == "'[]'::jsonb"

    assert isinstance(table.c.retention_hours.type, Integer)
    assert str(table.c.retention_hours.server_default.arg) == "24"

    # Safe defaults prevent accidental live publishing or unintended generation.
    assert str(table.c.automation_mode.server_default.arg) == "'manual'"
    assert str(table.c.auto_generate.server_default.arg) == "false"
    assert str(table.c.auto_publish.server_default.arg) == "false"
    assert str(table.c.require_manual_review.server_default.arg) == "true"
    assert str(table.c.schedule_optimization_enabled.server_default.arg) == "false"
    assert str(table.c.min_duration_seconds.server_default.arg) == "20"
    assert str(table.c.target_duration_seconds.server_default.arg) == "35"
    assert str(table.c.max_duration_seconds.server_default.arg) == "55"
    assert str(table.c.version.server_default.arg) == "1"
    assert {m.value for m in AutomationMode} == {"manual", "semi_auto", "full_auto"}

    checks = {
        c.name: str(c.sqltext)
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    assert checks["ck_channel_settings_daily_target_positive"] == "daily_target > 0"
    assert (
        checks["ck_channel_settings_retention_hours_non_negative"]
        == "retention_hours >= 0"
    )
    assert (
        checks["ck_channel_settings_categories_non_empty"]
        == "cardinality(categories) > 0"
    )
    assert "ck_channel_settings_categories_max" in checks
    assert "ck_channel_settings_target_regions_bounds" in checks
    assert "ck_channel_settings_automation_mode" in checks
    assert "ck_channel_settings_daily_generation_limit_bounds" in checks
    assert "ck_channel_settings_duration_bounds" in checks
    assert "ck_channel_settings_custom_niches_is_array" in checks
    assert "ck_channel_settings_content_preferences_is_object" in checks
    assert "ck_channel_settings_media_preferences_is_object" in checks
    assert "ck_channel_settings_version_positive" in checks


def test_channel_settings_mutable_array_and_jsonb_update_strategies() -> None:
    """MutableList tracks categories in-place; JSONB tracks replacement and flag_modified."""
    settings = ChannelSettings(
        channel_id=uuid.uuid4(),
        categories=["Interesting facts and mysteries"],
        time_windows=[{"start": "09:00", "end": "11:00"}],
    )

    # Clear initial assignment history to simulate a loaded persistent attribute.
    state = inspect(settings)
    state._commit_all(state.dict)

    # 1. categories supports in-place list mutation via MutableList.
    settings.categories.append("Technology and AI trends")
    assert inspect(settings).attrs.categories.history.has_changes() is True

    # 2. time_windows supports replacement with a new value copy.
    settings.time_windows = [
        {"start": "09:00", "end": "11:00"},
        {"start": "18:00", "end": "20:00"},
    ]
    assert inspect(settings).attrs.time_windows.history.has_changes() is True

    # 3. In-place nested JSONB mutation is tracked explicitly via flag_modified.
    state._commit_all(state.dict)
    assert inspect(settings).attrs.time_windows.history.has_changes() is False
    assert isinstance(settings.time_windows, list)
    settings.time_windows.append({"start": "21:00", "end": "22:00"})
    flag_modified(settings, "time_windows")
    assert inspect(settings).attrs.time_windows.history.has_changes() is True


def test_channel_schedule_slots_table_columns_constraints_and_indexes() -> None:
    """channel_schedule_slots enforces FK RESTRICT, day/source checks, uniqueness, and index."""
    table = Base.metadata.tables["channel_schedule_slots"]
    assert list(table.columns.keys()) == [
        "id",
        "channel_id",
        "day_of_week",
        "slot_time_local",
        "enabled",
        "source",
        "created_at",
        "updated_at",
    ]
    assert isinstance(table.c.id.type, postgresql.UUID)
    assert isinstance(table.c.day_of_week.type, SmallInteger)
    assert isinstance(table.c.slot_time_local.type, Time)
    assert table.c.slot_time_local.type.timezone is False
    assert str(table.c.enabled.server_default.arg) == "true"
    assert str(table.c.source.server_default.arg) == "'manual'"
    assert {s.value for s in ScheduleSlotSource} == {"manual", "analytics_suggested"}

    fks = list(table.c.channel_id.foreign_keys)
    assert len(fks) == 1
    assert fks[0].target_fullname == "channels.id"
    assert fks[0].ondelete == "RESTRICT"

    uniques = {
        c.name: [col.name for col in c.columns]
        for c in table.constraints
        if isinstance(c, UniqueConstraint)
    }
    assert uniques["uq_channel_schedule_slots_channel_day_time"] == [
        "channel_id",
        "day_of_week",
        "slot_time_local",
    ]
    checks = {
        c.name: str(c.sqltext)
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    assert "ck_channel_schedule_slots_day_of_week" in checks
    assert "ck_channel_schedule_slots_source" in checks
    indexes = {idx.name: idx for idx in table.indexes}
    assert "ix_channel_schedule_slots_channel_enabled" in indexes


def test_social_accounts_table_columns_constraints_and_indexes() -> None:
    """social_accounts supports pending pre-OAuth rows, active credential guards, and extensibility."""
    table = Base.metadata.tables["social_accounts"]
    assert list(table.columns.keys()) == [
        "id",
        "channel_id",
        "platform",
        "external_account_id",
        "display_name",
        "credential_ref",
        "token_expires_at",
        "status",
        "created_at",
        "updated_at",
        "external_handle",
        "platform_config",
        "daily_publish_limit",
        "last_verified_at",
        "last_error_code",
        "version",
    ]

    assert isinstance(table.c.id.type, postgresql.UUID)
    assert table.c.id.primary_key is True
    assert "gen_random_uuid()" in str(table.c.id.server_default.arg)

    assert isinstance(table.c.channel_id.type, postgresql.UUID)
    assert table.c.channel_id.nullable is False
    fks = list(table.c.channel_id.foreign_keys)
    assert len(fks) == 1
    assert fks[0].target_fullname == "channels.id"
    assert fks[0].ondelete == "RESTRICT"

    assert table.c.platform.nullable is False
    assert table.c.display_name.nullable is False
    assert table.c.external_account_id.nullable is True
    assert table.c.credential_ref.nullable is True
    assert table.c.external_handle.nullable is True
    assert isinstance(table.c.platform_config.type, postgresql.JSONB)
    assert str(table.c.platform_config.server_default.arg) == "'{}'::jsonb"
    assert str(table.c.daily_publish_limit.server_default.arg) == "2"
    assert str(table.c.version.server_default.arg) == "1"

    assert isinstance(table.c.status.type, Text)
    assert table.c.status.nullable is False
    assert str(table.c.status.server_default.arg) == "'pending'"

    assert {p.value for p in SocialPlatform} == {"youtube", "facebook"}
    assert {s.value for s in SocialAccountStatus} == {
        "pending",
        "active",
        "disconnected",
        "revoked",
        "disabled",
        "error",
    }

    uniques = {
        c.name: [col.name for col in c.columns]
        for c in table.constraints
        if isinstance(c, UniqueConstraint)
    }
    assert uniques["uq_social_accounts_channel_id_id"] == ["channel_id", "id"]

    checks = {
        c.name: str(c.sqltext)
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    assert "ck_social_accounts_platform" in checks
    assert "ck_social_accounts_status" in checks
    assert "ck_social_accounts_active_requires_credentials" in checks
    assert "ck_social_accounts_daily_publish_limit_bounds" in checks
    assert "ck_social_accounts_platform_config_is_object" in checks
    assert "ck_social_accounts_version_positive" in checks

    indexes = {idx.name: idx for idx in table.indexes}
    assert "ux_social_accounts_channel_id_platform_active" in indexes
    assert "ux_social_accounts_platform_external_account_id" in indexes
    assert (
        str(indexes["ux_social_accounts_platform_external_account_id"].dialect_options["postgresql"]["where"])
        == "external_account_id IS NOT NULL"
    )
    assert "ix_social_accounts_channel_id_status" in indexes


def test_slug_and_predefined_custom_niche_normalization_and_validation() -> None:
    """Slug and predefined/custom niche helpers enforce normalization, deduplication, and safety."""
    assert normalize_channel_slug("  TwistLoop-01 ") == "twistloop-01"
    for bad_slug in ("ab", "a" * 65, "twist--loop", "-leading", "trailing-", "twist_loop"):
        with pytest.raises(ValueError):
            normalize_channel_slug(bad_slug)

    assert PREDEFINED_NICHES == {"comedy_memes", "mystery_horror", "trending_topics"}
    assert normalize_niche_slug("  Deep-Sea  Mysteries ") == "deep_sea_mysteries"

    cats, custom = normalize_and_validate_channel_niches(
        ["Comedy-Memes", "comedy_memes", "Deep Sea Mysteries"],
        [
            {
                "slug": "Deep-Sea Mysteries",
                "label": "  Deep Sea   Mysteries ",
                "description": "Verified marine science facts.",
            }
        ],
    )
    assert cats == ["comedy_memes", "deep_sea_mysteries"]
    assert custom == [
        {
            "slug": "deep_sea_mysteries",
            "label": "Deep Sea Mysteries",
            "description": "Verified marine science facts.",
        }
    ]

    # Rejects collision with predefined niche, duplicates, control chars, unknown slugs, and >5 custom.
    with pytest.raises(ValueError, match="collides"):
        normalize_and_validate_custom_niches([{"slug": "comedy_memes", "label": "Comedy"}])
    with pytest.raises(ValueError, match="Duplicate"):
        normalize_and_validate_custom_niches(
            [
                {"slug": "space_facts", "label": "Space"},
                {"slug": "Space-Facts", "label": "Space 2"},
            ]
        )
    with pytest.raises(ValueError, match="control characters"):
        normalize_and_validate_custom_niches(
            [{"slug": "safe_slug", "label": "Bad\nPrompt Injection"}]
        )
    with pytest.raises(ValueError, match="Unknown niche slug"):
        normalize_and_validate_channel_niches(["unregistered_custom"])
    with pytest.raises(ValueError, match="At most 5"):
        normalize_and_validate_custom_niches(
            [{"slug": f"custom_{i}", "label": f"Custom {i}"} for i in range(6)]
        )


def test_relationships_and_non_destructive_cascades() -> None:
    """ORM relationships wire back_populates, 1:1 settings, and forbid delete cascades."""
    user_rel = inspect(User).relationships["channels"]
    channel_owner_rel = inspect(Channel).relationships["owner"]
    channel_settings_rel = inspect(Channel).relationships["settings"]
    settings_channel_rel = inspect(ChannelSettings).relationships["channel"]
    channel_accounts_rel = inspect(Channel).relationships["social_accounts"]
    account_channel_rel = inspect(SocialAccount).relationships["channel"]

    assert user_rel.back_populates == "owner"
    assert user_rel.uselist is True
    assert channel_owner_rel.back_populates == "channels"
    assert channel_owner_rel.uselist is False

    assert channel_settings_rel.back_populates == "channel"
    assert channel_settings_rel.uselist is False
    assert settings_channel_rel.back_populates == "settings"
    assert settings_channel_rel.uselist is False

    assert channel_accounts_rel.back_populates == "channel"
    assert channel_accounts_rel.uselist is True
    assert account_channel_rel.back_populates == "social_accounts"
    assert account_channel_rel.uselist is False

    for rel in (
        user_rel,
        channel_owner_rel,
        channel_settings_rel,
        settings_channel_rel,
        channel_accounts_rel,
        account_channel_rel,
    ):
        assert rel.cascade.delete is False
        assert rel.cascade.delete_orphan is False

    for parent_rel in (user_rel, channel_settings_rel, channel_accounts_rel):
        assert parent_rel.passive_deletes == "all"

    # Verify in-memory bidirectional relationship wiring (no DB required).
    user = User(email="owner@example.invalid", password_hash="FAKE_HASH_VALUE")
    channel = Channel(slug="twistloop", display_name="TwistLoop", owner=user)
    settings = ChannelSettings(
        channel=channel,
        categories=["Interesting facts and mysteries"],
        time_windows=[{"start": "09:00", "end": "11:00"}],
    )
    account = SocialAccount(
        channel=channel,
        platform=SocialPlatform.YOUTUBE,
        external_account_id="UC_FAKE_CHANNEL_ID",
        display_name="TwistLoop Shorts",
        credential_ref="vault://viralflow/dev/youtube/fake-ref",
    )

    slot = ChannelScheduleSlot(
        channel=channel,
        day_of_week=0,
        slot_time_local=time(12, 0),
    )

    assert channel in user.channels
    assert channel.owner is user
    assert channel.settings is settings
    assert settings.channel is channel
    assert slot in channel.schedule_slots
    assert slot.channel is channel
    assert account in channel.social_accounts
    assert account.channel is channel


def test_all_constraint_and_index_names_are_deterministic_and_unique() -> None:
    """Every PK, FK, UQ, CK, and index has a unique, non-empty, non-double-prefixed name."""
    seen_names: list[str] = []
    for table_name in EXPECTED_TABLES:
        table = Base.metadata.tables[table_name]
        for constraint in table.constraints:
            if isinstance(
                constraint,
                (
                    PrimaryKeyConstraint,
                    ForeignKeyConstraint,
                    UniqueConstraint,
                    CheckConstraint,
                ),
            ):
                assert constraint.name is not None and constraint.name != ""
                assert f"ck_{table_name}_ck_" not in constraint.name
                seen_names.append(constraint.name)
        for index in table.indexes:
            assert index.name is not None and index.name != ""
            seen_names.append(index.name)

    assert len(seen_names) == len(set(seen_names))


def test_sensitive_fields_are_excluded_from_repr() -> None:
    """User and SocialAccount __repr__ never expose password_hash or credential_ref."""
    fake_hash = "$argon2id$v=19$m=65536,t=3,p=4$FAKE_SALT$FAKE_PASSWORD_HASH_SECRET"
    fake_cred_ref = "secret-store://viralflow/FAKE_CREDENTIAL_REFERENCE_999"

    user = User(
        id=uuid.uuid4(),
        email="admin@example.invalid",
        password_hash=fake_hash,
        is_active=True,
    )
    account = SocialAccount(
        id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        platform=SocialPlatform.FACEBOOK,
        external_account_id="FB_FAKE_PAGE_123",
        display_name="TwistLoop Reels",
        credential_ref=fake_cred_ref,
        status=SocialAccountStatus.ACTIVE,
    )

    user_repr = repr(user)
    account_repr = repr(account)

    assert fake_hash not in user_repr
    assert "password_hash" not in user_repr
    assert "admin@example.invalid" in user_repr

    assert fake_cred_ref not in account_repr
    assert "credential_ref" not in account_repr
    assert "facebook" in account_repr


def test_postgresql_ddl_compilation_includes_expected_clauses() -> None:
    """PostgreSQL dialect DDL compilation renders UUID, JSONB, TEXT[], RESTRICT, and indexes."""
    users_ddl = _compile_table_ddl("users")
    assert "id UUID DEFAULT gen_random_uuid() NOT NULL" in users_ddl
    assert "is_active BOOLEAN DEFAULT true NOT NULL" in users_ddl
    assert "TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in users_ddl
    assert "CONSTRAINT pk_users PRIMARY KEY (id)" in users_ddl
    assert "CREATE UNIQUE INDEX ux_users_email_lower ON users (lower(email))" in users_ddl
    assert "CREATE UNIQUE INDEX ux_users_single_admin ON users ((true))" in users_ddl

    channels_ddl = _compile_table_ddl("channels")
    assert "status TEXT DEFAULT 'draft' NOT NULL" in channels_ddl
    assert "CONSTRAINT uq_channels_slug UNIQUE (slug)" in channels_ddl
    assert "CONSTRAINT ck_channels_status CHECK" in channels_ddl
    assert (
        "CONSTRAINT fk_channels_owner_id_users FOREIGN KEY(owner_id) "
        "REFERENCES users (id) ON DELETE RESTRICT"
    ) in channels_ddl
    assert "CREATE INDEX ix_channels_owner_id_status ON channels (owner_id, status)" in channels_ddl

    settings_ddl = _compile_table_ddl("channel_settings")
    assert "categories TEXT[] NOT NULL" in settings_ddl
    assert "time_windows JSONB DEFAULT '[]'::jsonb NOT NULL" in settings_ddl
    assert "language TEXT DEFAULT 'en' NOT NULL" in settings_ddl
    assert "timezone TEXT DEFAULT 'Asia/Colombo' NOT NULL" in settings_ddl
    assert "daily_target INTEGER DEFAULT 2 NOT NULL" in settings_ddl
    assert "daily_generation_limit INTEGER DEFAULT 3 NOT NULL" in settings_ddl
    assert "retention_hours INTEGER DEFAULT 24 NOT NULL" in settings_ddl
    assert "auto_publish BOOLEAN DEFAULT false NOT NULL" in settings_ddl
    assert "auto_generate BOOLEAN DEFAULT false NOT NULL" in settings_ddl
    assert "require_manual_review BOOLEAN DEFAULT true NOT NULL" in settings_ddl
    assert "CONSTRAINT pk_channel_settings PRIMARY KEY (channel_id)" in settings_ddl
    assert (
        "CONSTRAINT fk_channel_settings_channel_id_channels FOREIGN KEY(channel_id) "
        "REFERENCES channels (id) ON DELETE RESTRICT"
    ) in settings_ddl
    assert "CONSTRAINT ck_channel_settings_daily_target_positive CHECK (daily_target > 0)" in settings_ddl
    assert (
        "CONSTRAINT ck_channel_settings_retention_hours_non_negative CHECK (retention_hours >= 0)"
        in settings_ddl
    )
    assert (
        "CONSTRAINT ck_channel_settings_categories_non_empty CHECK (cardinality(categories) > 0)"
        in settings_ddl
    )

    slots_ddl = _compile_table_ddl("channel_schedule_slots")
    assert "CONSTRAINT pk_channel_schedule_slots PRIMARY KEY (id)" in slots_ddl
    assert "CONSTRAINT uq_channel_schedule_slots_channel_day_time UNIQUE (channel_id, day_of_week, slot_time_local)" in slots_ddl
    assert (
        "CONSTRAINT fk_channel_schedule_slots_channel_id_channels FOREIGN KEY(channel_id) "
        "REFERENCES channels (id) ON DELETE RESTRICT"
    ) in slots_ddl

    accounts_ddl = _compile_table_ddl("social_accounts")
    assert "status TEXT DEFAULT 'pending' NOT NULL" in accounts_ddl
    assert (
        "CREATE UNIQUE INDEX ux_social_accounts_platform_external_account_id "
        "ON social_accounts (platform, external_account_id) WHERE external_account_id IS NOT NULL"
    ) in accounts_ddl
    assert (
        "CONSTRAINT uq_social_accounts_channel_id_id UNIQUE (channel_id, id)"
    ) in accounts_ddl
    assert "CONSTRAINT ck_social_accounts_platform CHECK" in accounts_ddl
    assert "CONSTRAINT ck_social_accounts_status CHECK" in accounts_ddl
    assert "CONSTRAINT ck_social_accounts_active_requires_credentials CHECK" in accounts_ddl
    assert (
        "CONSTRAINT fk_social_accounts_channel_id_channels FOREIGN KEY(channel_id) "
        "REFERENCES channels (id) ON DELETE RESTRICT"
    ) in accounts_ddl
    assert (
        "CREATE UNIQUE INDEX ux_social_accounts_channel_id_platform_active "
        "ON social_accounts (channel_id, platform) WHERE status = 'active'"
    ) in accounts_ddl
    assert (
        "CREATE INDEX ix_social_accounts_channel_id_status "
        "ON social_accounts (channel_id, status)"
    ) in accounts_ddl


def test_importing_models_creates_no_database_engine_or_connection() -> None:
    """Importing app.models and app.db.models performs zero DB engine or network calls."""
    env = os.environ.copy()
    env.update(
        {
            "APP_ENV": "development",
            "DEBUG": "false",
            "LOG_LEVEL": "INFO",
            "DATABASE_URL": "",
        }
    )
    probe = "\n".join(
        [
            "from unittest.mock import patch",
            "import sqlalchemy",
            "with patch.object(sqlalchemy, 'create_engine', side_effect=AssertionError('unexpected engine')):",
            "    import app.models",
            "    from app.db import models",
            "    names = [t.name for t in models.Base.metadata.sorted_tables]",
            "    assert set(names) == {'users', 'channels', 'channel_settings', 'channel_schedule_slots', 'social_accounts', 'auth_sessions', 'auth_challenges', 'auth_totp_credentials', 'auth_recovery_codes', 'auth_rate_limits', 'audit_logs', 'jobs', 'job_attempts', 'worker_heartbeats', 'trend_sources', 'trends', 'trend_observations', 'content_ideas', 'api_usage'}",
            "    assert names.index('users') < names.index('channels') < names.index('channel_schedule_slots')",
            "    assert names.index('channels') < names.index('jobs') < names.index('job_attempts')",
            "    assert names.index('jobs') < names.index('worker_heartbeats')",
            "    assert names.index('trend_sources') < names.index('trends') < names.index('trend_observations')",
            "    assert names.index('jobs') < names.index('content_ideas')",
            "    assert names.index('job_attempts') < names.index('api_usage')",
            "print('OK')",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip().splitlines()[-1] == "OK"


def test_fastapi_startup_has_no_unintended_database_side_effects() -> None:
    """Registering ORM models causes no engine creation or DDL on FastAPI startup."""
    app = create_app(settings=Settings(_env_file=None))
    assert app.state.db_manager.has_engine is False

    with TestClient(app) as client:
        assert app.state.db_manager.has_engine is False
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "healthy"
        ready = client.get("/ready")
        assert ready.status_code == 503
        assert ready.json() == {"status": "not_ready", "database": "not_configured"}
        assert app.state.db_manager.has_engine is False


def test_alembic_env_discovers_all_registered_models_offline() -> None:
    """Alembic target_metadata exposes all 19 registered tables in FK dependency order."""
    env = os.environ.copy()
    env.update(
        {
            "APP_ENV": "development",
            "DEBUG": "false",
            "LOG_LEVEL": "INFO",
            "DATABASE_URL": "",
        }
    )
    probe = "\n".join(
        [
            "import sys",
            "from alembic import command",
            "from alembic.config import Config",
            "from app.db.base import Base",
            "cfg = Config('alembic.ini')",
            "command.upgrade(cfg, 'head', sql=True)",
            "names = [t.name for t in Base.metadata.sorted_tables]",
            "assert set(names) == {'users', 'channels', 'channel_settings', 'channel_schedule_slots', 'social_accounts', 'auth_sessions', 'auth_challenges', 'auth_totp_credentials', 'auth_recovery_codes', 'auth_rate_limits', 'audit_logs', 'jobs', 'job_attempts', 'worker_heartbeats', 'trend_sources', 'trends', 'trend_observations', 'content_ideas', 'api_usage'}",
            "assert names.index('users') < names.index('channels') < names.index('channel_schedule_slots')",
            "assert names.index('channels') < names.index('jobs') < names.index('job_attempts')",
            "assert names.index('jobs') < names.index('worker_heartbeats')",
            "assert names.index('trend_sources') < names.index('trends') < names.index('trend_observations')",
            "assert names.index('jobs') < names.index('content_ideas')",
            "assert names.index('job_attempts') < names.index('api_usage')",
            "assert 'app.main' not in sys.modules",
            "print('ALEMBIC_OK')",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip().splitlines()[-1] == "ALEMBIC_OK"
