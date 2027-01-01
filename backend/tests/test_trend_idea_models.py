"""Offline ORM, PostgreSQL DDL, policy-lock, and retention detachment tests (VF-048)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import subprocess
import sys
import uuid
import warnings

import pytest
import sqlalchemy as sa
from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    PrimaryKeyConstraint,
    UniqueConstraint,
    create_engine,
    event,
    inspect,
    select,
    text,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, configure_mappers
from sqlalchemy.schema import CreateIndex, CreateTable

from app.core.config import BACKEND_DIR
from app.db import models as db_models
from app.db.base import Base
from app.jobs.service import JobLifecycleService
from app.models import (
    ApiUsage,
    ApiUsageMetric,
    ApiUsageState,
    ApiUsageWindowKind,
    Channel,
    ContentClassification,
    ContentIdea,
    ContentIdeaEditorialStatus,
    ContentIdeaSafetyStatus,
    Job,
    JobAttempt,
    JobAttemptStatus,
    JobStatus,
    SuggestedVideoFormat,
    Trend,
    TrendObservation,
    TrendSource,
    TrendSourceApprovalStatus,
    TrendSourceType,
    TrendStatus,
    TrendVisibilityScope,
    User,
)

EXPECTED_IDEATION_TABLES: tuple[str, ...] = (
    "trend_sources",
    "trends",
    "trend_observations",
    "content_ideas",
    "api_usage",
)

FORBIDDEN_SECRET_COLUMNS: frozenset[str] = frozenset(
    {
        "api_key",
        "secret",
        "secret_key",
        "access_token",
        "refresh_token",
        "oauth_token",
        "bearer_token",
        "password",
        "credential",
        "credentials",
    }
)

FORBIDDEN_M07_COLUMNS: frozenset[str] = frozenset(
    {
        "script_body",
        "full_script",
        "voiceover_text",
        "tts_audio_path",
        "video_path",
        "render_plan",
    }
)


def _compile_table_ddl(table_name: str) -> str:
    """Compile CREATE TABLE and CREATE INDEX DDL using the PostgreSQL dialect."""
    dialect = postgresql.dialect()
    table = Base.metadata.tables[table_name]
    statements = [str(CreateTable(table).compile(dialect=dialect))]
    for index in sorted(table.indexes, key=lambda idx: idx.name or ""):
        statements.append(str(CreateIndex(index).compile(dialect=dialect)))
    return "\n".join(statements)


def _constraint_names(table: sa.Table) -> dict[str, type[sa.Constraint]]:
    return {
        c.name: type(c)
        for c in table.constraints
        if c.name is not None
        and isinstance(
            c,
            (
                PrimaryKeyConstraint,
                ForeignKeyConstraint,
                UniqueConstraint,
                CheckConstraint,
            ),
        )
    }


def _create_sqlite_retention_schema(engine: sa.Engine) -> None:
    """Create a minimal FK-enforced SQLite schema for offline retention detachment tests."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE users ("
                "id TEXT PRIMARY KEY, "
                "email TEXT NOT NULL UNIQUE, "
                "password_hash TEXT NOT NULL)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE channels ("
                "id TEXT PRIMARY KEY, "
                "owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT, "
                "slug TEXT NOT NULL UNIQUE, "
                "display_name TEXT NOT NULL, "
                "status TEXT NOT NULL DEFAULT 'active', "
                "UNIQUE (owner_id, id))"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE jobs ("
                "id TEXT PRIMARY KEY, "
                "channel_id TEXT NOT NULL REFERENCES channels(id) ON DELETE RESTRICT, "
                "created_by_user_id TEXT REFERENCES users(id) ON DELETE RESTRICT, "
                "retried_from_job_id TEXT, "
                "job_type TEXT NOT NULL, "
                "status TEXT NOT NULL, "
                "priority INTEGER NOT NULL DEFAULT 50, "
                "idempotency_key TEXT NOT NULL, "
                "request_fingerprint TEXT NOT NULL, "
                "input_payload TEXT NOT NULL DEFAULT '{}', "
                "result_payload TEXT, "
                "progress_percent INTEGER NOT NULL DEFAULT 0, "
                "progress_message TEXT, "
                "scheduled_for DATETIME NOT NULL, "
                "expires_at DATETIME, "
                "attempt_count INTEGER NOT NULL DEFAULT 0, "
                "max_attempts INTEGER NOT NULL DEFAULT 3, "
                "timeout_seconds INTEGER NOT NULL DEFAULT 300, "
                "locked_by TEXT, "
                "lease_token TEXT, "
                "lease_expires_at DATETIME, "
                "execution_deadline_at DATETIME, "
                "last_heartbeat_at DATETIME, "
                "last_error_code TEXT, "
                "last_error_message TEXT, "
                "cancel_requested_at DATETIME, "
                "cancel_requested_by TEXT, "
                "cancel_reason TEXT, "
                "started_at DATETIME, "
                "completed_at DATETIME, "
                "created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL, "
                "version INTEGER NOT NULL DEFAULT 1, "
                "UNIQUE (channel_id, id), "
                "FOREIGN KEY (channel_id, retried_from_job_id) REFERENCES jobs(channel_id, id) ON DELETE RESTRICT)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE job_attempts ("
                "id TEXT PRIMARY KEY, "
                "job_id TEXT NOT NULL, "
                "channel_id TEXT NOT NULL, "
                "attempt_number INTEGER NOT NULL, "
                "worker_id TEXT NOT NULL, "
                "worker_name TEXT NOT NULL, "
                "lease_token TEXT NOT NULL, "
                "status TEXT NOT NULL, "
                "started_at DATETIME NOT NULL, "
                "finished_at DATETIME, "
                "duration_ms INTEGER, "
                "error_code TEXT, "
                "error_message TEXT, "
                "retryable BOOLEAN, "
                "result_summary TEXT, "
                "created_at DATETIME NOT NULL, "
                "FOREIGN KEY (channel_id, job_id) REFERENCES jobs(channel_id, id) ON DELETE RESTRICT)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE content_ideas ("
                "id TEXT PRIMARY KEY, "
                "channel_id TEXT NOT NULL REFERENCES channels(id) ON DELETE RESTRICT, "
                "primary_trend_id TEXT, "
                "source_job_id TEXT, "
                "retried_from_idea_id TEXT, "
                "niche_slug TEXT NOT NULL, "
                "title TEXT NOT NULL, "
                "hook TEXT NOT NULL, "
                "creative_angle TEXT NOT NULL, "
                "concept_summary TEXT NOT NULL, "
                "suggested_format TEXT NOT NULL, "
                "target_language TEXT NOT NULL, "
                "target_audience TEXT NOT NULL DEFAULT '{}', "
                "content_classification TEXT NOT NULL, "
                "fingerprint TEXT NOT NULL, "
                "similarity_tokens TEXT NOT NULL DEFAULT '[]', "
                "evidence_refs TEXT NOT NULL DEFAULT '[]', "
                "factual_claims TEXT NOT NULL DEFAULT '[]', "
                "originality_report TEXT NOT NULL DEFAULT '{}', "
                "quality_assessment TEXT NOT NULL DEFAULT '{}', "
                "risk_flags TEXT NOT NULL DEFAULT '[]', "
                "safety_status TEXT NOT NULL DEFAULT 'passed', "
                "editorial_status TEXT NOT NULL DEFAULT 'ready', "
                "provider_name TEXT, "
                "model_id TEXT, "
                "prompt_version TEXT, "
                "reviewed_by TEXT, "
                "reviewed_at DATETIME, "
                "review_note TEXT, "
                "version INTEGER NOT NULL DEFAULT 1, "
                "created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL, "
                "FOREIGN KEY (channel_id, source_job_id) REFERENCES jobs(channel_id, id) ON DELETE RESTRICT)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE api_usage ("
                "id TEXT PRIMARY KEY, "
                "provider TEXT NOT NULL, "
                "model_id TEXT NOT NULL DEFAULT '', "
                "quota_scope TEXT NOT NULL, "
                "metric TEXT NOT NULL, "
                "logical_operation_id TEXT NOT NULL, "
                "physical_attempt_id TEXT NOT NULL, "
                "request_key TEXT NOT NULL, "
                "channel_id TEXT REFERENCES channels(id) ON DELETE RESTRICT, "
                "job_id TEXT REFERENCES jobs(id) ON DELETE SET NULL, "
                "job_attempt_id TEXT REFERENCES job_attempts(id) ON DELETE SET NULL, "
                "window_kind TEXT NOT NULL, "
                "bucket_start DATETIME NOT NULL, "
                "bucket_end DATETIME NOT NULL, "
                "units_reserved INTEGER NOT NULL, "
                "units_confirmed INTEGER, "
                "dispatched_at DATETIME, "
                "state TEXT NOT NULL, "
                "expires_at DATETIME NOT NULL, "
                "reconciled_at DATETIME, "
                "provider_status_code INTEGER, "
                "failure_code TEXT, "
                "created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL)"
            )
        )


# ---------------------------------------------------------------------------
# 1. Registration, Mappers, Topological Order & Security Hygiene
# ---------------------------------------------------------------------------


def test_milestone06_models_registered_and_topologically_ordered() -> None:
    """All 5 Milestone 06 models register cleanly on Base.metadata with 19 total tables."""
    assert db_models.Base is Base
    models = (TrendSource, Trend, TrendObservation, ContentIdea, ApiUsage)
    for model_cls in models:
        assert issubclass(model_cls, Base)
        assert model_cls.metadata is Base.metadata
        assert hasattr(db_models, model_cls.__name__)

    assert len(Base.metadata.tables) == 19
    for table_name in EXPECTED_IDEATION_TABLES:
        assert table_name in Base.metadata.tables

    sorted_names = [t.name for t in Base.metadata.sorted_tables]
    assert sorted_names.index("trend_sources") < sorted_names.index("trends")
    assert sorted_names.index("channels") < sorted_names.index("trends")
    assert sorted_names.index("trends") < sorted_names.index("trend_observations")
    assert sorted_names.index("channels") < sorted_names.index("content_ideas")
    assert sorted_names.index("trends") < sorted_names.index("content_ideas")
    assert sorted_names.index("jobs") < sorted_names.index("content_ideas")
    assert sorted_names.index("users") < sorted_names.index("content_ideas")
    assert sorted_names.index("channels") < sorted_names.index("api_usage")
    assert sorted_names.index("jobs") < sorted_names.index("api_usage")
    assert sorted_names.index("job_attempts") < sorted_names.index("api_usage")


def test_milestone06_mappers_configure_with_zero_warnings_and_no_secret_or_m07_columns() -> None:
    """Mappers configure cleanly; zero secret columns and zero Milestone 07 script columns exist."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        configure_mappers()

    for model_cls in (Channel, TrendSource, Trend, TrendObservation, ContentIdea, ApiUsage):
        mapper = inspect(model_cls)
        assert mapper.local_table is Base.metadata.tables[model_cls.__tablename__]

    for table_name in EXPECTED_IDEATION_TABLES:
        col_names = set(Base.metadata.tables[table_name].columns.keys())
        assert col_names.isdisjoint(FORBIDDEN_SECRET_COLUMNS), (
            f"Secret-like column found in {table_name}: {col_names & FORBIDDEN_SECRET_COLUMNS}"
        )
        assert col_names.isdisjoint(FORBIDDEN_M07_COLUMNS), (
            f"Milestone 07 column found in {table_name}: {col_names & FORBIDDEN_M07_COLUMNS}"
        )


def test_channels_exposes_additive_composite_owner_id_unique_constraint() -> None:
    """channels exposes uq_channels_owner_id_id (owner_id, id) for composite manual-topic FK."""
    table = Base.metadata.tables["channels"]
    cons = _constraint_names(table)
    assert cons.get("uq_channels_owner_id_id") is UniqueConstraint
    uq = next(
        c for c in table.constraints if isinstance(c, UniqueConstraint) and c.name == "uq_channels_owner_id_id"
    )
    assert [col.name for col in uq.columns] == ["owner_id", "id"]
    ddl = _compile_table_ddl("channels")
    assert "CONSTRAINT uq_channels_owner_id_id UNIQUE (owner_id, id)" in ddl


# ---------------------------------------------------------------------------
# 2. Per-Table Schema, Policy-Lock, Constraint & DDL Verification
# ---------------------------------------------------------------------------


def test_trend_sources_schema_defaults_policy_locks_and_ddl() -> None:
    """trend_sources enforces fail-closed governance defaults and YouTube API Policy locks."""
    table = Base.metadata.tables["trend_sources"]
    assert len(table.columns) == 25
    assert len(_constraint_names(table)) == 21
    assert {idx.name for idx in table.indexes} == {"ix_trend_sources_enabled_type_fetched"}

    for flag in (
        "is_enabled",
        "collection_permitted",
        "storage_permitted",
        "derived_scoring_permitted",
        "ai_processing_permitted",
        "commercial_reuse_permitted",
    ):
        col = table.c[flag]
        assert col.nullable is False
        assert col.server_default is not None
        assert str(col.server_default.arg) == "false"

    assert str(table.c["approval_status"].server_default.arg) == "'pending_review'"  # type: ignore[union-attr]
    assert str(table.c["fetch_interval_seconds"].server_default.arg) == "7200"  # type: ignore[union-attr]
    assert str(table.c["retention_max_days"].server_default.arg) == "14"  # type: ignore[union-attr]

    ddl = _compile_table_ddl("trend_sources")
    assert "ON DELETE CASCADE" not in ddl
    for fragment in (
        "CONSTRAINT uq_trend_sources_source_type_source_key UNIQUE (source_type, source_key)",
        "CONSTRAINT uq_trend_sources_id_source_type UNIQUE (id, source_type)",
        "CONSTRAINT ck_trend_sources_curated_rss_requires_endpoint",
        "CONSTRAINT ck_trend_sources_manual_topic_forbids_endpoint",
        "CONSTRAINT ck_trend_sources_youtube_policy",
        "CONSTRAINT ck_trend_sources_enabled_requires_approved",
        "octet_length(provider_config::text) <= 12288",
        "octet_length(attribution_requirements::text) <= 12288",
    ):
        assert fragment in ddl

    assert {t.value for t in TrendSourceType} == {
        "google_trends_rss",
        "youtube_most_popular",
        "curated_rss",
        "wikimedia_pageviews",
        "wikimedia_featured",
        "manual_topic",
    }
    assert {s.value for s in TrendSourceApprovalStatus} == {
        "suggested_disabled",
        "pending_review",
        "approved",
        "revoked",
    }


def test_trends_schema_composite_fks_manual_evidence_and_partial_indexes() -> None:
    """trends enforces composite source_type & owner+channel FKs, YouTube locks, and partial uniques."""
    table = Base.metadata.tables["trends"]
    assert len(table.columns) == 26
    assert len(_constraint_names(table)) == 21
    assert {idx.name for idx in table.indexes} == {
        "ux_trends_source_external_id",
        "ux_trends_public_fingerprint_no_ext",
        "ux_trends_private_channel_fingerprint",
        "ix_trends_type_country_expires",
        "ix_trends_topic_fingerprint",
        "ix_trends_private_owner_channel",
        "ix_trends_active_expires_at",
    }

    ddl = _compile_table_ddl("trends")
    assert "ON DELETE CASCADE" not in ddl
    for fragment in (
        "CONSTRAINT fk_trends_source_id_source_type FOREIGN KEY(source_id, source_type) REFERENCES trend_sources (id, source_type) ON DELETE RESTRICT",
        "CONSTRAINT fk_trends_owner_channel FOREIGN KEY(owner_id, channel_id) REFERENCES channels (owner_id, id) ON DELETE RESTRICT",
        "CONSTRAINT uq_trends_id_derived_eligible UNIQUE (id, derived_scoring_permitted)",
        "CONSTRAINT ck_trends_visibility_ownership",
        "CONSTRAINT ck_trends_manual_evidence_scope",
        "jsonb_array_length(manual_evidence_refs) <= 5",
        "octet_length(manual_evidence_refs::text) <= 18432",
        "expires_at <= provider_refreshed_at + interval '30 days'",
        "CREATE UNIQUE INDEX ux_trends_source_external_id ON trends (source_id, external_id) WHERE external_id IS NOT NULL",
        "CREATE UNIQUE INDEX ux_trends_public_fingerprint_no_ext ON trends (source_id, topic_fingerprint) WHERE external_id IS NULL AND visibility_scope = 'public_shared'",
        "CREATE UNIQUE INDEX ux_trends_private_channel_fingerprint ON trends (channel_id, topic_fingerprint) WHERE visibility_scope = 'private_channel' AND status = 'active'",
    ):
        assert fragment in ddl

    assert {v.value for v in TrendVisibilityScope} == {"public_shared", "private_channel"}
    assert {s.value for s in TrendStatus} == {"active", "expired", "suppressed", "deleted"}


def test_trend_observations_schema_structurally_excludes_youtube_trends() -> None:
    """trend_observations enforces derived_scoring_permitted=true + composite FK to trends."""
    table = Base.metadata.tables["trend_observations"]
    assert len(table.columns) == 9
    assert len(_constraint_names(table)) == 8
    assert {idx.name for idx in table.indexes} == {"ix_trend_observations_trend_observed"}

    ddl = _compile_table_ddl("trend_observations")
    assert "ON DELETE CASCADE" not in ddl
    for fragment in (
        "popularity_value NUMERIC(18, 4)",
        "CONSTRAINT fk_trend_observations_trend_derived_eligible FOREIGN KEY(trend_id, derived_scoring_permitted) REFERENCES trends (id, derived_scoring_permitted) ON DELETE RESTRICT",
        "CONSTRAINT uq_trend_observations_trend_bucket UNIQUE (trend_id, observation_bucket)",
        "CONSTRAINT ck_trend_observations_derived_scoring_permitted_true CHECK (derived_scoring_permitted = true)",
        "CONSTRAINT ck_trend_observations_observed_ge_bucket CHECK (observed_at >= observation_bucket)",
        "CONSTRAINT ck_trend_observations_popularity_unit_consistency",
        "CREATE INDEX ix_trend_observations_trend_observed ON trend_observations (trend_id, observed_at DESC)",
    ):
        assert fragment in ddl


def test_content_ideas_schema_same_channel_fks_safety_lock_and_ddl() -> None:
    """content_ideas enforces same-channel job/retry FKs, safety-before-ready, and parent M07 UQ."""
    table = Base.metadata.tables["content_ideas"]
    assert len(table.columns) == 32
    assert len(_constraint_names(table)) == 32
    assert {idx.name for idx in table.indexes} == {
        "ix_content_ideas_channel_editorial_created",
        "ix_content_ideas_primary_trend_id",
        "ix_content_ideas_channel_source_job",
        "ix_content_ideas_retried_from",
    }

    ddl = _compile_table_ddl("content_ideas")
    assert "ON DELETE CASCADE" not in ddl
    for fragment in (
        "CONSTRAINT uq_content_ideas_channel_id_id UNIQUE (channel_id, id)",
        "CONSTRAINT uq_content_ideas_channel_id_fingerprint UNIQUE (channel_id, fingerprint)",
        "CONSTRAINT fk_content_ideas_channel_id_channels FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE RESTRICT",
        "CONSTRAINT fk_content_ideas_primary_trend_id_trends FOREIGN KEY(primary_trend_id) REFERENCES trends (id) ON DELETE SET NULL",
        "CONSTRAINT fk_content_ideas_reviewed_by_users FOREIGN KEY(reviewed_by) REFERENCES users (id) ON DELETE RESTRICT",
        "CONSTRAINT fk_content_ideas_channel_source_job FOREIGN KEY(channel_id, source_job_id) REFERENCES jobs (channel_id, id) ON DELETE RESTRICT",
        "CONSTRAINT fk_content_ideas_channel_retried_from FOREIGN KEY(channel_id, retried_from_idea_id) REFERENCES content_ideas (channel_id, id) ON DELETE RESTRICT",
        "CONSTRAINT ck_content_ideas_no_self_retry CHECK (retried_from_idea_id IS NULL OR retried_from_idea_id <> id)",
        "niche_slug ~ '^[a-z0-9]+(_[a-z0-9]+)*$'",
        "CONSTRAINT ck_content_ideas_ready_requires_safety CHECK (editorial_status <> 'ready' OR safety_status = 'passed')",
        "CREATE INDEX ix_content_ideas_channel_editorial_created ON content_ideas (channel_id, editorial_status, created_at DESC)",
    ):
        assert fragment in ddl

    assert {c.value for c in ContentClassification} == {"factual", "satire", "fiction", "opinion"}
    assert {s.value for s in ContentIdeaSafetyStatus} == {"passed", "review_required", "rejected"}
    assert {e.value for e in ContentIdeaEditorialStatus} == {
        "proposed",
        "review_required",
        "ready",
        "rejected",
        "archived",
    }
    assert {f.value for f in SuggestedVideoFormat} == {
        "explainer",
        "story_twist",
        "listicle",
        "myth_bust",
        "satire_skit",
        "mystery_breakdown",
    }


def test_api_usage_schema_quota_uniqueness_dispatch_markers_and_ddl() -> None:
    """api_usage enforces empty-string model_id, 5-tuple uniqueness, dispatch markers, and SET NULL job refs."""
    table = Base.metadata.tables["api_usage"]
    assert len(table.columns) == 24
    assert len(_constraint_names(table)) == 22
    assert {idx.name for idx in table.indexes} == {
        "ix_api_usage_calendar_lookup",
        "ix_api_usage_rolling_dispatched",
        "ix_api_usage_rolling_reserved",
        "ix_api_usage_channel_created",
        "ix_api_usage_job_id",
        "ix_api_usage_job_attempt_id",
    }

    assert table.c["model_id"].nullable is False
    assert str(table.c["model_id"].server_default.arg) == "''"  # type: ignore[union-attr]

    ddl = _compile_table_ddl("api_usage")
    assert "ON DELETE CASCADE" not in ddl
    for fragment in (
        "model_id TEXT DEFAULT '' NOT NULL",
        "CONSTRAINT fk_api_usage_channel_id_channels FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE RESTRICT",
        "CONSTRAINT fk_api_usage_job_id_jobs FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE SET NULL",
        "CONSTRAINT fk_api_usage_job_attempt_id_job_attempts FOREIGN KEY(job_attempt_id) REFERENCES job_attempts (id) ON DELETE SET NULL",
        "CONSTRAINT uq_api_usage_scope_metric_request_key UNIQUE (provider, model_id, quota_scope, metric, request_key)",
        "CONSTRAINT ck_api_usage_dispatched_requires_marker",
        "CONSTRAINT ck_api_usage_non_dispatched_forbids_marker",
        "CONSTRAINT ck_api_usage_confirmed_requires_units",
        "CREATE INDEX ix_api_usage_rolling_dispatched ON api_usage (provider, model_id, quota_scope, metric, dispatched_at) WHERE dispatched_at IS NOT NULL",
        "CREATE INDEX ix_api_usage_rolling_reserved ON api_usage (provider, model_id, quota_scope, metric, created_at) WHERE state = 'reserved'",
    ):
        assert fragment in ddl

    assert {m.value for m in ApiUsageMetric} == {
        "rpm",
        "rpd",
        "tpm",
        "itpm",
        "otpm",
        "tpd",
        "quota_units",
        "search_calls_day",
        "videos_insert_calls_day",
    }
    assert {w.value for w in ApiUsageWindowKind} == {"rolling_seconds", "calendar_day_tz"}
    assert {s.value for s in ApiUsageState} == {
        "reserved",
        "dispatching",
        "confirmed",
        "released",
        "unknown",
        "expired",
    }


# ---------------------------------------------------------------------------
# 3. Transactional Job-Lineage Detachment & Rollback Safety (Offline SQLite)
# ---------------------------------------------------------------------------


def test_purge_expired_terminal_jobs_detaches_content_ideas_atomically_and_rolls_back_cleanly() -> None:
    """purge_expired_terminal_jobs detaches content_ideas.source_job_id=NULL before deleting jobs."""
    engine = create_engine("sqlite:///:memory:")
    event.listen(
        engine,
        "connect",
        lambda dbapi_conn, _record: dbapi_conn.execute("PRAGMA foreign_keys = ON"),
    )
    try:
        _create_sqlite_retention_schema(engine)
        now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=UTC)
        old_ts = now - timedelta(days=45)
        recent_ts = now - timedelta(days=5)

        owner_id = uuid.uuid4()
        channel_id = uuid.uuid4()
        old_job_id = uuid.uuid4()
        old_attempt_id = uuid.uuid4()
        recent_job_id = uuid.uuid4()
        idea_old_id = uuid.uuid4()
        idea_recent_id = uuid.uuid4()
        usage_id = uuid.uuid4()

        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO users (id, email, password_hash) VALUES (:id, 'admin@test.invalid', 'hash')"),
                {"id": owner_id.hex},
            )
            conn.execute(
                text(
                    "INSERT INTO channels (id, owner_id, slug, display_name, status) "
                    "VALUES (:id, :owner, 'twistloop', 'TwistLoop', 'active')"
                ),
                {"id": channel_id.hex, "owner": owner_id.hex},
            )
            for jid, ikey, ts in (
                (old_job_id, "old-key", old_ts.isoformat()),
                (recent_job_id, "recent-key", recent_ts.isoformat()),
            ):
                conn.execute(
                    text(
                        "INSERT INTO jobs (id, channel_id, created_by_user_id, job_type, status, "
                        "idempotency_key, request_fingerprint, scheduled_for, attempt_count, "
                        "started_at, completed_at, created_at, updated_at) "
                        "VALUES (:id, :c, :u, 'mock_noop', :st, :ik, :fp, :ts, 1, :ts, :ts, :ts, :ts)"
                    ),
                    {
                        "id": jid.hex,
                        "c": channel_id.hex,
                        "u": owner_id.hex,
                        "st": JobStatus.COMPLETED.value,
                        "ik": ikey,
                        "fp": "a" * 64,
                        "ts": ts,
                    },
                )
            conn.execute(
                text(
                    "INSERT INTO job_attempts (id, job_id, channel_id, attempt_number, worker_id, "
                    "worker_name, lease_token, status, started_at, finished_at, duration_ms, created_at) "
                    "VALUES (:id, :j, :c, 1, 'w1', 'worker-1', :lt, :st, :ts, :ts, 10, :ts)"
                ),
                {
                    "id": old_attempt_id.hex,
                    "j": old_job_id.hex,
                    "c": channel_id.hex,
                    "lt": uuid.uuid4().hex,
                    "st": JobAttemptStatus.SUCCEEDED.value,
                    "ts": old_ts.isoformat(),
                },
            )
            for iid, jid, fp, ts in (
                (idea_old_id, old_job_id, "1" * 64, old_ts.isoformat()),
                (idea_recent_id, recent_job_id, "2" * 64, recent_ts.isoformat()),
            ):
                conn.execute(
                    text(
                        "INSERT INTO content_ideas (id, channel_id, source_job_id, niche_slug, title, "
                        "hook, creative_angle, concept_summary, suggested_format, target_language, "
                        "content_classification, fingerprint, created_at, updated_at) "
                        "VALUES (:id, :c, :j, 'comedy_memes', 'Idea Title Here', 'Hook line here!', "
                        "'Creative angle text long enough', 'Concept summary text long enough to pass checks.', "
                        "'explainer', 'en', 'satire', :fp, :ts, :ts)"
                    ),
                    {"id": iid.hex, "c": channel_id.hex, "j": jid.hex, "fp": fp, "ts": ts},
                )
            conn.execute(
                text(
                    "INSERT INTO api_usage (id, provider, model_id, quota_scope, metric, "
                    "logical_operation_id, physical_attempt_id, request_key, channel_id, job_id, "
                    "job_attempt_id, window_kind, bucket_start, bucket_end, units_reserved, "
                    "units_confirmed, dispatched_at, state, expires_at, reconciled_at, created_at, updated_at) "
                    "VALUES (:id, 'gemini', 'gemini-2.5-flash', 'project_default', 'rpd', 'op-1', :pa, "
                    "'rk-1', :c, :j, :a, 'calendar_day_tz', :ts, :be, 1, 1, :ts, 'confirmed', :exp, :ts, :ts, :ts)"
                ),
                {
                    "id": usage_id.hex,
                    "pa": uuid.uuid4().hex,
                    "c": channel_id.hex,
                    "j": old_job_id.hex,
                    "a": old_attempt_id.hex,
                    "ts": old_ts.isoformat(),
                    "be": (old_ts + timedelta(days=1)).isoformat(),
                    "exp": (now + timedelta(days=30)).isoformat(),
                },
            )

        svc = JobLifecycleService(now_fn=lambda: now)

        # 1. Rollback safety: detaching + deleting then rolling back leaves all rows intact.
        with Session(engine) as rb_db:
            rb_result = svc.purge_expired_terminal_jobs(rb_db, retention_days=30, batch_size=50)
            assert rb_result.deleted_attempts_count == 1
            assert rb_result.deleted_jobs_count == 1
            assert rb_result.detached_ideas_count == 1
            rb_db.rollback()

        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT source_job_id FROM content_ideas WHERE id = :id"),
                    {"id": idea_old_id.hex},
                ).scalar_one()
                == old_job_id.hex
            )
            assert (
                conn.execute(
                    text("SELECT COUNT(*) FROM jobs WHERE id = :id"),
                    {"id": old_job_id.hex},
                ).scalar_one()
                == 1
            )

        # 2. Commit path: detaches old idea, preserves both ideas & api_usage, preserves recent job.
        with Session(engine) as db:
            result = svc.purge_expired_terminal_jobs(db, retention_days=30, batch_size=50)
            db.commit()

        assert result.deleted_attempts_count == 1
        assert result.deleted_jobs_count == 1
        assert result.detached_ideas_count == 1

        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT source_job_id FROM content_ideas WHERE id = :id"),
                    {"id": idea_old_id.hex},
                ).scalar_one()
                is None
            )
            assert (
                conn.execute(
                    text("SELECT source_job_id FROM content_ideas WHERE id = :id"),
                    {"id": idea_recent_id.hex},
                ).scalar_one()
                == recent_job_id.hex
            )
            assert (
                conn.execute(
                    text("SELECT job_id, job_attempt_id, state FROM api_usage WHERE id = :id"),
                    {"id": usage_id.hex},
                ).one()
                == (None, None, "confirmed")
            )
            assert (
                conn.execute(
                    text("SELECT COUNT(*) FROM jobs WHERE id = :id"),
                    {"id": old_job_id.hex},
                ).scalar_one()
                == 0
            )
            assert (
                conn.execute(
                    text("SELECT COUNT(*) FROM jobs WHERE id = :id"),
                    {"id": recent_job_id.hex},
                ).scalar_one()
                == 1
            )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 4. FastAPI-Independent Standalone Import Boundary Test
# ---------------------------------------------------------------------------


def test_milestone06_models_import_without_fastapi_auth_or_backend_settings() -> None:
    """Importing the 5 new ORM models never imports FastAPI, auth, API routes, or settings."""
    code = (
        "import sys\n"
        "from app.models.trend_source import TrendSource\n"
        "from app.models.trend import Trend\n"
        "from app.models.trend_observation import TrendObservation\n"
        "from app.models.content_idea import ContentIdea\n"
        "from app.models.api_usage import ApiUsage\n"
        "forbidden = ('fastapi', 'starlette', 'uvicorn', 'app.auth', 'app.api', 'app.core.config', 'app.main')\n"
        "loaded = [m for m in sys.modules if any(m == f or m.startswith(f + '.') for f in forbidden)]\n"
        "assert not loaded, f'Forbidden modules imported: {loaded}'\n"
        "print('M06_MODELS_CLEAN_OK')\n"
    )
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k in {"PATH", "SYSTEMROOT", "PATHEXT", "TMP", "TEMP", "PYTHONUTF8", "VIRTUAL_ENV"}
    }
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=BACKEND_DIR,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "M06_MODELS_CLEAN_OK" in proc.stdout


def test_all_check_constraints_compile_without_accidental_bind_parameters() -> None:
    """No ORM CheckConstraint may emit accidental SQLAlchemy bind parameters (e.g. ':_')."""
    import re

    dialect = postgresql.dialect()
    for table_name, table in Base.metadata.tables.items():
        for constraint in table.constraints:
            if not isinstance(constraint, CheckConstraint):
                continue
            bind_params = getattr(constraint.sqltext, "_bindparams", {})
            assert not bind_params, (
                f"{table_name}.{constraint.name} parsed unexpected bind params: {list(bind_params)}"
            )
            compiled = str(constraint.sqltext.compile(dialect=dialect))
            assert "%(" not in compiled, (
                f"{table_name}.{constraint.name} contains unrendered bind placeholder: {compiled}"
            )
            cleaned = re.sub(r"\b(IS NULL|IS NOT NULL)\b", "", compiled)
            assert "NULL" not in cleaned, (
                f"{table_name}.{constraint.name} compiled to unexpected NULL literal: {compiled}"
            )


def test_purge_expired_terminal_jobs_preserves_non_leaf_parent_idea_lineage() -> None:
    """Expired parent jobs with a retry child are not purged and keep content_ideas.source_job_id."""
    engine = create_engine("sqlite:///:memory:")
    event.listen(
        engine,
        "connect",
        lambda dbapi_conn, _record: dbapi_conn.execute("PRAGMA foreign_keys = ON"),
    )
    try:
        _create_sqlite_retention_schema(engine)
        now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=UTC)
        old_ts = now - timedelta(days=45)
        recent_ts = now - timedelta(days=5)

        owner_id = uuid.uuid4()
        channel_id = uuid.uuid4()
        parent_job_id = uuid.uuid4()
        retry_child_job_id = uuid.uuid4()
        leaf_job_id = uuid.uuid4()
        parent_idea_id = uuid.uuid4()
        leaf_idea_id = uuid.uuid4()

        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO users (id, email, password_hash) VALUES (:id, 'admin@test.invalid', 'hash')"),
                {"id": owner_id.hex},
            )
            conn.execute(
                text(
                    "INSERT INTO channels (id, owner_id, slug, display_name, status) "
                    "VALUES (:id, :owner, 'twistloop', 'TwistLoop', 'active')"
                ),
                {"id": channel_id.hex, "owner": owner_id.hex},
            )
            for jid, retried_from, ikey, ts in (
                (parent_job_id, None, "parent-old", old_ts.isoformat()),
                (retry_child_job_id, parent_job_id.hex, "child-recent", recent_ts.isoformat()),
                (leaf_job_id, None, "leaf-old", old_ts.isoformat()),
            ):
                conn.execute(
                    text(
                        "INSERT INTO jobs (id, channel_id, created_by_user_id, retried_from_job_id, "
                        "job_type, status, idempotency_key, request_fingerprint, scheduled_for, "
                        "attempt_count, started_at, completed_at, created_at, updated_at) "
                        "VALUES (:id, :c, :u, :rf, 'mock_noop', :st, :ik, :fp, :ts, 1, :ts, :ts, :ts, :ts)"
                    ),
                    {
                        "id": jid.hex,
                        "c": channel_id.hex,
                        "u": owner_id.hex,
                        "rf": retried_from,
                        "st": JobStatus.COMPLETED.value,
                        "ik": ikey,
                        "fp": "b" * 64,
                        "ts": ts,
                    },
                )
            for iid, jid, fp in (
                (parent_idea_id, parent_job_id, "3" * 64),
                (leaf_idea_id, leaf_job_id, "4" * 64),
            ):
                conn.execute(
                    text(
                        "INSERT INTO content_ideas (id, channel_id, source_job_id, niche_slug, title, "
                        "hook, creative_angle, concept_summary, suggested_format, target_language, "
                        "content_classification, fingerprint, created_at, updated_at) "
                        "VALUES (:id, :c, :j, 'mystery_horror', 'Lineage Idea Title', 'Hook text here!', "
                        "'Original creative angle long enough.', 'Original concept summary long enough for check.', "
                        "'explainer', 'en', 'factual', :fp, :ts, :ts)"
                    ),
                    {"id": iid.hex, "c": channel_id.hex, "j": jid.hex, "fp": fp, "ts": old_ts.isoformat()},
                )

        svc = JobLifecycleService(now_fn=lambda: now)
        with Session(engine) as db:
            res = svc.purge_expired_terminal_jobs(db, retention_days=30, batch_size=50)
            db.commit()

        assert res.deleted_jobs_count == 1
        assert res.detached_ideas_count == 1

        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT source_job_id FROM content_ideas WHERE id = :id"),
                    {"id": parent_idea_id.hex},
                ).scalar_one()
                == parent_job_id.hex
            )
            assert (
                conn.execute(
                    text("SELECT source_job_id FROM content_ideas WHERE id = :id"),
                    {"id": leaf_idea_id.hex},
                ).scalar_one()
                is None
            )
            assert (
                conn.execute(
                    text("SELECT COUNT(*) FROM jobs WHERE id = :id"),
                    {"id": parent_job_id.hex},
                ).scalar_one()
                == 1
            )
            assert (
                conn.execute(
                    text("SELECT COUNT(*) FROM jobs WHERE id = :id"),
                    {"id": leaf_job_id.hex},
                ).scalar_one()
                == 0
            )
    finally:
        engine.dispose()
