"""Isolated GitHub Actions PostgreSQL 17 migration and constraint verifier.

This module lives outside default pytest discovery and runs exclusively inside
GitHub Actions against a fresh, disposable PostgreSQL 17 service container.
It refuses to run locally, never accepts an arbitrary DATABASE_URL, never reads
backend/.env, and fails immediately on any unsafe target or schema mismatch.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import uuid

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
import psycopg
from sqlalchemy import Connection, Engine, bindparam, create_engine, select, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.models import (  # noqa: E402
    AuthChallenge,
    AuthChallengePurpose,
    AuthTotpCredential,
    TotpAlgorithm,
    TotpCredentialStatus,
    User,
)

EXPECTED_REVISION = "c6706b1eb6ae"
EXPECTED_AUTH_REVISION = "41b22b63caf2"
EXPECTED_CHANNEL_REVISION = "7e3c9b4d1a2f"
EXPECTED_JOB_QUEUE_REVISION = "9f4a2c8e6b1d"
EXPECTED_HEAD_REVISION = "c3d8e1f4a7b2"
CI_PG_HOST = "127.0.0.1"
CI_PG_USER = "viralflow_ci_test"
CI_PG_DATABASE = "viralflow_ci_test"
CI_PG_SCHEMA = "public"
EXPECTED_PG_MAJOR = 17

EXPECTED_APP_TABLES: tuple[str, ...] = (
    "users",
    "channels",
    "channel_settings",
    "social_accounts",
)
EXPECTED_AUTH_TABLES: tuple[str, ...] = (
    "auth_sessions",
    "auth_challenges",
    "auth_totp_credentials",
    "auth_recovery_codes",
    "auth_rate_limits",
    "audit_logs",
)
EXPECTED_AUTH_APP_TABLES: tuple[str, ...] = (
    *EXPECTED_APP_TABLES,
    *EXPECTED_AUTH_TABLES,
)
EXPECTED_CHANNEL_APP_TABLES: tuple[str, ...] = (
    "users",
    "channels",
    "channel_settings",
    "channel_schedule_slots",
    "social_accounts",
    *EXPECTED_AUTH_TABLES,
)
EXPECTED_JOB_QUEUE_TABLES: tuple[str, ...] = (
    "jobs",
    "job_attempts",
    "worker_heartbeats",
)
EXPECTED_JOB_QUEUE_APP_TABLES: tuple[str, ...] = (
    *EXPECTED_CHANNEL_APP_TABLES,
    *EXPECTED_JOB_QUEUE_TABLES,
)
EXPECTED_IDEATION_TABLES: tuple[str, ...] = (
    "trend_sources",
    "trends",
    "trend_observations",
    "content_ideas",
    "api_usage",
)
EXPECTED_HEAD_APP_TABLES: tuple[str, ...] = (
    *EXPECTED_JOB_QUEUE_APP_TABLES,
    *EXPECTED_IDEATION_TABLES,
)
EXPECTED_UPGRADED_TABLES: frozenset[str] = frozenset(
    (*EXPECTED_APP_TABLES, "alembic_version")
)
EXPECTED_AUTH_UPGRADED_TABLES: frozenset[str] = frozenset(
    (*EXPECTED_AUTH_APP_TABLES, "alembic_version")
)
EXPECTED_CHANNEL_UPGRADED_TABLES: frozenset[str] = frozenset(
    (*EXPECTED_CHANNEL_APP_TABLES, "alembic_version")
)
EXPECTED_JOB_QUEUE_UPGRADED_TABLES: frozenset[str] = frozenset(
    (*EXPECTED_JOB_QUEUE_APP_TABLES, "alembic_version")
)
EXPECTED_HEAD_UPGRADED_TABLES: frozenset[str] = frozenset(
    (*EXPECTED_HEAD_APP_TABLES, "alembic_version")
)

# Expected column definitions: (column_name, pg_type, nullable, normalized_default)
EXPECTED_COLUMNS: dict[str, list[tuple[str, str, bool, str | None]]] = {
    "users": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("email", "text", False, None),
        ("password_hash", "text", False, None),
        ("is_active", "boolean", False, "true"),
        ("last_login_at", "timestamp with time zone", True, None),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
    ],
    "channels": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("owner_id", "uuid", False, None),
        ("slug", "text", False, None),
        ("display_name", "text", False, None),
        ("status", "text", False, "'draft'"),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
    ],
    "channel_settings": [
        ("channel_id", "uuid", False, None),
        ("language", "text", False, "'en'"),
        ("timezone", "text", False, "'Asia/Colombo'"),
        ("categories", "text[]", False, None),
        ("daily_target", "integer", False, "2"),
        ("time_windows", "jsonb", False, None),
        ("retention_hours", "integer", False, "24"),
        ("auto_publish", "boolean", False, "true"),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
    ],
    "social_accounts": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("channel_id", "uuid", False, None),
        ("platform", "text", False, None),
        ("external_account_id", "text", False, None),
        ("display_name", "text", False, None),
        ("credential_ref", "text", False, None),
        ("token_expires_at", "timestamp with time zone", True, None),
        ("status", "text", False, "'active'"),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
    ],
}

EXPECTED_CONSTRAINTS: dict[str, dict[str, dict[str, object]]] = {
    "users": {
        "pk_users": {"type": "p", "columns": ["id"]},
    },
    "channels": {
        "pk_channels": {"type": "p", "columns": ["id"]},
        "fk_channels_owner_id_users": {
            "type": "f",
            "columns": ["owner_id"],
            "ref_table": "users",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "uq_channels_slug": {"type": "u", "columns": ["slug"]},
        "ck_channels_status": {
            "type": "c",
            "tokens": ("status", "'draft'", "'active'", "'paused'", "'archived'"),
        },
    },
    "channel_settings": {
        "pk_channel_settings": {"type": "p", "columns": ["channel_id"]},
        "fk_channel_settings_channel_id_channels": {
            "type": "f",
            "columns": ["channel_id"],
            "ref_table": "channels",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "ck_channel_settings_daily_target_positive": {
            "type": "c",
            "tokens": ("daily_target", "> 0"),
        },
        "ck_channel_settings_retention_hours_non_negative": {
            "type": "c",
            "tokens": ("retention_hours", ">= 0"),
        },
        "ck_channel_settings_categories_non_empty": {
            "type": "c",
            "tokens": ("cardinality(categories)", "> 0"),
        },
    },
    "social_accounts": {
        "pk_social_accounts": {"type": "p", "columns": ["id"]},
        "fk_social_accounts_channel_id_channels": {
            "type": "f",
            "columns": ["channel_id"],
            "ref_table": "channels",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "uq_social_accounts_platform_external_account_id": {
            "type": "u",
            "columns": ["platform", "external_account_id"],
        },
        "uq_social_accounts_channel_id_id": {
            "type": "u",
            "columns": ["channel_id", "id"],
        },
        "ck_social_accounts_platform": {
            "type": "c",
            "tokens": ("platform", "'youtube'", "'facebook'"),
        },
        "ck_social_accounts_status": {
            "type": "c",
            "tokens": (
                "status",
                "'active'",
                "'disconnected'",
                "'revoked'",
                "'disabled'",
            ),
        },
    },
}

EXPECTED_BACKING_INDEXES: frozenset[str] = frozenset(
    {
        "pk_users",
        "pk_channels",
        "uq_channels_slug",
        "pk_channel_settings",
        "pk_social_accounts",
        "uq_social_accounts_platform_external_account_id",
        "uq_social_accounts_channel_id_id",
    }
)

EXPECTED_EXPLICIT_INDEXES: dict[str, dict[str, object]] = {
    "ux_users_email_lower": {
        "table": "users",
        "unique": True,
        "expression_contains": "lower(email)",
        "predicate": None,
    },
    "ix_channels_owner_id_status": {
        "table": "channels",
        "unique": False,
        "columns": ["owner_id", "status"],
        "predicate": None,
    },
    "ix_social_accounts_channel_id_status": {
        "table": "social_accounts",
        "unique": False,
        "columns": ["channel_id", "status"],
        "predicate": None,
    },
    "ux_social_accounts_channel_id_platform_active": {
        "table": "social_accounts",
        "unique": True,
        "columns": ["channel_id", "platform"],
        "predicate": "status = 'active'",
    },
}

EXPECTED_AUTH_COLUMNS: dict[str, list[tuple[str, str, bool, str | None]]] = {
    **EXPECTED_COLUMNS,
    "auth_sessions": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("user_id", "uuid", False, None),
        ("token_digest", "text", False, None),
        ("csrf_token", "text", False, None),
        ("device_label", "text", False, None),
        ("ip_prefix", "text", True, None),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("last_activity_at", "timestamp with time zone", False, "now()"),
        ("idle_expires_at", "timestamp with time zone", False, None),
        ("absolute_expires_at", "timestamp with time zone", False, None),
        ("revoked_at", "timestamp with time zone", True, None),
        ("revoke_reason", "text", True, None),
    ],
    "auth_challenges": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("user_id", "uuid", False, None),
        ("token_digest", "text", False, None),
        ("purpose", "text", False, None),
        ("attempt_count", "integer", False, "0"),
        ("max_attempts", "integer", False, "5"),
        ("device_label", "text", False, None),
        ("ip_prefix", "text", True, None),
        ("expires_at", "timestamp with time zone", False, None),
        ("consumed_at", "timestamp with time zone", True, None),
        ("revoked_at", "timestamp with time zone", True, None),
        ("created_at", "timestamp with time zone", False, "now()"),
    ],
    "auth_totp_credentials": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("user_id", "uuid", False, None),
        ("enrollment_challenge_id", "uuid", True, None),
        ("secret_ciphertext", "text", False, None),
        ("key_version", "text", False, None),
        ("algorithm", "text", False, "'SHA1'"),
        ("digits", "integer", False, "6"),
        ("period_seconds", "integer", False, "30"),
        ("status", "text", False, "'pending'"),
        ("last_used_step", "bigint", True, None),
        ("confirmed_at", "timestamp with time zone", True, None),
        ("disabled_at", "timestamp with time zone", True, None),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
    ],
    "auth_recovery_codes": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("user_id", "uuid", False, None),
        ("batch_id", "uuid", False, None),
        ("code_digest", "text", False, None),
        ("used_at", "timestamp with time zone", True, None),
        ("revoked_at", "timestamp with time zone", True, None),
        ("created_at", "timestamp with time zone", False, "now()"),
    ],
    "auth_rate_limits": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("scope", "text", False, None),
        ("bucket_key", "text", False, None),
        ("failure_count", "integer", False, "0"),
        ("window_started_at", "timestamp with time zone", False, "now()"),
        ("blocked_until", "timestamp with time zone", True, None),
        ("last_attempt_at", "timestamp with time zone", False, "now()"),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
    ],
    "audit_logs": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("actor_id", "uuid", True, None),
        ("channel_id", "uuid", True, None),
        ("action", "text", False, None),
        ("entity_type", "text", False, None),
        ("entity_id", "uuid", True, None),
        ("details", "jsonb", False, "'{}'::jsonb"),
        ("created_at", "timestamp with time zone", False, "now()"),
    ],
}

EXPECTED_AUTH_CONSTRAINTS: dict[str, dict[str, dict[str, object]]] = {
    **EXPECTED_CONSTRAINTS,
    "auth_sessions": {
        "pk_auth_sessions": {"type": "p", "columns": ["id"]},
        "fk_auth_sessions_user_id_users": {
            "type": "f",
            "columns": ["user_id"],
            "ref_table": "users",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "uq_auth_sessions_token_digest": {"type": "u", "columns": ["token_digest"]},
        "ck_auth_sessions_last_activity_at_gte_created_at": {
            "type": "c",
            "tokens": ("last_activity_at", "created_at"),
        },
        "ck_auth_sessions_idle_expires_at_bounds": {
            "type": "c",
            "tokens": ("idle_expires_at", "created_at", "absolute_expires_at"),
        },
        "ck_auth_sessions_absolute_expires_at_gt_created_at": {
            "type": "c",
            "tokens": ("absolute_expires_at", "created_at"),
        },
        "ck_auth_sessions_revoked_at_gte_created_at": {
            "type": "c",
            "tokens": ("revoked_at", "created_at"),
        },
        "ck_auth_sessions_revoke_reason": {
            "type": "c",
            "tokens": ("revoke_reason", "'logout'", "'session_limit_exceeded'", "'mfa_recovery'"),
        },
        "ck_auth_sessions_revoked_requires_reason": {
            "type": "c",
            "tokens": ("revoked_at", "revoke_reason"),
        },
    },
    "auth_challenges": {
        "pk_auth_challenges": {"type": "p", "columns": ["id"]},
        "fk_auth_challenges_user_id_users": {
            "type": "f",
            "columns": ["user_id"],
            "ref_table": "users",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "uq_auth_challenges_token_digest": {"type": "u", "columns": ["token_digest"]},
        "uq_auth_challenges_user_id_id": {"type": "u", "columns": ["user_id", "id"]},
        "ck_auth_challenges_purpose": {
            "type": "c",
            "tokens": ("purpose", "'mfa_verify'", "'mfa_enroll'"),
        },
        "ck_auth_challenges_attempt_count_bounds": {
            "type": "c",
            "tokens": ("attempt_count", "max_attempts"),
        },
        "ck_auth_challenges_max_attempts_positive": {
            "type": "c",
            "tokens": ("max_attempts", "> 0"),
        },
        "ck_auth_challenges_expires_at_gt_created_at": {
            "type": "c",
            "tokens": ("expires_at", "created_at"),
        },
        "ck_auth_challenges_consumed_at_gte_created_at": {
            "type": "c",
            "tokens": ("consumed_at", "created_at"),
        },
        "ck_auth_challenges_revoked_at_gte_created_at": {
            "type": "c",
            "tokens": ("revoked_at", "created_at"),
        },
        "ck_auth_challenges_consumed_and_revoked_mutually_exclusive": {
            "type": "c",
            "tokens": ("consumed_at", "revoked_at"),
        },
    },
    "auth_totp_credentials": {
        "pk_auth_totp_credentials": {"type": "p", "columns": ["id"]},
        "fk_auth_totp_credentials_user_id_users": {
            "type": "f",
            "columns": ["user_id"],
            "ref_table": "users",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "fk_auth_totp_credentials_enrollment_challenge": {
            "type": "f",
            "columns": ["user_id", "enrollment_challenge_id"],
            "ref_table": "auth_challenges",
            "ref_columns": ["user_id", "id"],
            "delete_rule": "r",
        },
        "ck_auth_totp_credentials_algorithm": {
            "type": "c",
            "tokens": ("algorithm", "'SHA1'", "'SHA256'", "'SHA512'"),
        },
        "ck_auth_totp_credentials_digits": {
            "type": "c",
            "tokens": ("digits", "6", "8"),
        },
        "ck_auth_totp_credentials_period_seconds": {
            "type": "c",
            "tokens": ("period_seconds", "30"),
        },
        "ck_auth_totp_credentials_status": {
            "type": "c",
            "tokens": ("status", "'pending'", "'active'", "'disabled'"),
        },
        "ck_auth_totp_credentials_last_used_step_non_negative": {
            "type": "c",
            "tokens": ("last_used_step", ">= 0"),
        },
        "ck_auth_totp_credentials_active_requires_confirmed_at": {
            "type": "c",
            "tokens": ("status", "'active'", "confirmed_at"),
        },
        "ck_auth_totp_credentials_disabled_requires_disabled_at": {
            "type": "c",
            "tokens": ("status", "'disabled'", "disabled_at"),
        },
        "ck_auth_totp_credentials_pending_requires_challenge": {
            "type": "c",
            "tokens": ("status", "'pending'", "enrollment_challenge_id"),
        },
    },
    "auth_recovery_codes": {
        "pk_auth_recovery_codes": {"type": "p", "columns": ["id"]},
        "fk_auth_recovery_codes_user_id_users": {
            "type": "f",
            "columns": ["user_id"],
            "ref_table": "users",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "uq_auth_recovery_codes_user_id_code_digest": {
            "type": "u",
            "columns": ["user_id", "code_digest"],
        },
        "ck_auth_recovery_codes_used_at_gte_created_at": {
            "type": "c",
            "tokens": ("used_at", "created_at"),
        },
        "ck_auth_recovery_codes_revoked_at_gte_created_at": {
            "type": "c",
            "tokens": ("revoked_at", "created_at"),
        },
        "ck_auth_recovery_codes_used_and_revoked_mutually_exclusive": {
            "type": "c",
            "tokens": ("used_at", "revoked_at"),
        },
    },
    "auth_rate_limits": {
        "pk_auth_rate_limits": {"type": "p", "columns": ["id"]},
        "uq_auth_rate_limits_scope_bucket_key": {
            "type": "u",
            "columns": ["scope", "bucket_key"],
        },
        "ck_auth_rate_limits_scope": {
            "type": "c",
            "tokens": (
                "scope",
                "'login_account'",
                "'login_ip'",
                "'mfa_verify'",
                "'recovery_verify'",
            ),
        },
        "ck_auth_rate_limits_failure_count_non_negative": {
            "type": "c",
            "tokens": ("failure_count", ">= 0"),
        },
        "ck_auth_rate_limits_blocked_until_gte_last_attempt": {
            "type": "c",
            "tokens": ("blocked_until", "last_attempt_at"),
        },
        "ck_auth_rate_limits_last_attempt_gte_window_start": {
            "type": "c",
            "tokens": ("last_attempt_at", "window_started_at"),
        },
    },
    "audit_logs": {
        "pk_audit_logs": {"type": "p", "columns": ["id"]},
        "fk_audit_logs_actor_id_users": {
            "type": "f",
            "columns": ["actor_id"],
            "ref_table": "users",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "fk_audit_logs_channel_id_channels": {
            "type": "f",
            "columns": ["channel_id"],
            "ref_table": "channels",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
    },
}

EXPECTED_AUTH_BACKING_INDEXES: frozenset[str] = frozenset(
    {
        *EXPECTED_BACKING_INDEXES,
        "pk_auth_sessions",
        "uq_auth_sessions_token_digest",
        "pk_auth_challenges",
        "uq_auth_challenges_token_digest",
        "uq_auth_challenges_user_id_id",
        "pk_auth_totp_credentials",
        "pk_auth_recovery_codes",
        "uq_auth_recovery_codes_user_id_code_digest",
        "pk_auth_rate_limits",
        "uq_auth_rate_limits_scope_bucket_key",
        "pk_audit_logs",
    }
)

EXPECTED_AUTH_EXPLICIT_INDEXES: dict[str, dict[str, object]] = {
    **EXPECTED_EXPLICIT_INDEXES,
    "ux_users_single_admin": {
        "table": "users",
        "unique": True,
        "expression_contains": "true",
        "predicate": None,
    },
    "ix_auth_sessions_user_id_revoked_at_absolute_expires_at": {
        "table": "auth_sessions",
        "unique": False,
        "columns": ["user_id", "revoked_at", "absolute_expires_at"],
        "predicate": None,
    },
    "ix_auth_sessions_absolute_expires_at": {
        "table": "auth_sessions",
        "unique": False,
        "columns": ["absolute_expires_at"],
        "predicate": None,
    },
    "ix_auth_sessions_idle_expires_at": {
        "table": "auth_sessions",
        "unique": False,
        "columns": ["idle_expires_at"],
        "predicate": None,
    },
    "ix_auth_challenges_user_id_expires_at": {
        "table": "auth_challenges",
        "unique": False,
        "columns": ["user_id", "expires_at"],
        "predicate": None,
    },
    "ix_auth_challenges_expires_at": {
        "table": "auth_challenges",
        "unique": False,
        "columns": ["expires_at"],
        "predicate": None,
    },
    "ux_auth_totp_credentials_user_active": {
        "table": "auth_totp_credentials",
        "unique": True,
        "columns": ["user_id"],
        "predicate": "status = 'active'",
    },
    "ux_auth_totp_credentials_user_pending": {
        "table": "auth_totp_credentials",
        "unique": True,
        "columns": ["user_id"],
        "predicate": "status = 'pending'",
    },
    "ux_auth_totp_credentials_enrollment_challenge": {
        "table": "auth_totp_credentials",
        "unique": True,
        "columns": ["enrollment_challenge_id"],
        "predicate": "enrollment_challenge_id IS NOT NULL",
    },
    "ix_auth_totp_credentials_user_id_status": {
        "table": "auth_totp_credentials",
        "unique": False,
        "columns": ["user_id", "status"],
        "predicate": None,
    },
    "ix_auth_recovery_codes_user_id_batch_id": {
        "table": "auth_recovery_codes",
        "unique": False,
        "columns": ["user_id", "batch_id"],
        "predicate": None,
    },
    "ix_auth_recovery_codes_user_id_unused": {
        "table": "auth_recovery_codes",
        "unique": False,
        "columns": ["user_id"],
        "predicate_tokens": ("used_at IS NULL", "revoked_at IS NULL"),
    },
    "ix_auth_rate_limits_blocked_until": {
        "table": "auth_rate_limits",
        "unique": False,
        "columns": ["blocked_until"],
        "predicate": None,
    },
    "ix_auth_rate_limits_last_attempt_at": {
        "table": "auth_rate_limits",
        "unique": False,
        "columns": ["last_attempt_at"],
        "predicate": None,
    },
    "ix_audit_logs_channel_id_created_at": {
        "table": "audit_logs",
        "unique": False,
        "columns": ["channel_id", "created_at"],
        "predicate": None,
    },
    "ix_audit_logs_actor_id_created_at": {
        "table": "audit_logs",
        "unique": False,
        "columns": ["actor_id", "created_at"],
        "predicate": None,
    },
    "ix_audit_logs_entity_type_entity_id": {
        "table": "audit_logs",
        "unique": False,
        "columns": ["entity_type", "entity_id"],
        "predicate": None,
    },
}

EXPECTED_CHANNEL_COLUMNS: dict[str, list[tuple[str, str, bool, str | None]]] = {
    **EXPECTED_AUTH_COLUMNS,
    "channels": [
        *EXPECTED_COLUMNS["channels"],
        ("description", "text", True, None),
        ("branding_config", "jsonb", False, "'{}'::jsonb"),
        ("activated_at", "timestamp with time zone", True, None),
        ("paused_at", "timestamp with time zone", True, None),
        ("archived_at", "timestamp with time zone", True, None),
        ("version", "integer", False, "1"),
    ],
    "channel_settings": [
        ("channel_id", "uuid", False, None),
        ("language", "text", False, "'en'"),
        ("timezone", "text", False, "'Asia/Colombo'"),
        ("categories", "text[]", False, None),
        ("daily_target", "integer", False, "2"),
        ("time_windows", "jsonb", False, "'[]'::jsonb"),
        ("retention_hours", "integer", False, "24"),
        ("auto_publish", "boolean", False, "false"),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
        ("target_regions", "text[]", False, "'{US}'::text[]"),
        ("custom_niches", "jsonb", False, "'[]'::jsonb"),
        ("automation_mode", "text", False, "'manual'"),
        ("auto_generate", "boolean", False, "false"),
        ("require_manual_review", "boolean", False, "true"),
        ("daily_generation_limit", "integer", False, "3"),
        ("min_duration_seconds", "integer", False, "20"),
        ("target_duration_seconds", "integer", False, "35"),
        ("max_duration_seconds", "integer", False, "55"),
        ("schedule_optimization_enabled", "boolean", False, "false"),
        ("content_preferences", "jsonb", False, "'{}'::jsonb"),
        ("media_preferences", "jsonb", False, "'{}'::jsonb"),
        ("version", "integer", False, "1"),
    ],
    "channel_schedule_slots": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("channel_id", "uuid", False, None),
        ("day_of_week", "smallint", False, None),
        ("slot_time_local", "time without time zone", False, None),
        ("enabled", "boolean", False, "true"),
        ("source", "text", False, "'manual'"),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
    ],
    "social_accounts": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("channel_id", "uuid", False, None),
        ("platform", "text", False, None),
        ("external_account_id", "text", True, None),
        ("display_name", "text", False, None),
        ("credential_ref", "text", True, None),
        ("token_expires_at", "timestamp with time zone", True, None),
        ("status", "text", False, "'pending'"),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
        ("external_handle", "text", True, None),
        ("platform_config", "jsonb", False, "'{}'::jsonb"),
        ("daily_publish_limit", "integer", False, "2"),
        ("last_verified_at", "timestamp with time zone", True, None),
        ("last_error_code", "text", True, None),
        ("version", "integer", False, "1"),
    ],
}

EXPECTED_CHANNEL_CONSTRAINTS: dict[str, dict[str, dict[str, object]]] = {
    **EXPECTED_AUTH_CONSTRAINTS,
    "channels": {
        **EXPECTED_CONSTRAINTS["channels"],
        "ck_channels_slug_format": {
            "type": "c",
            "tokens": ("slug", "char_length(slug)"),
        },
        "ck_channels_display_name_length": {
            "type": "c",
            "tokens": ("display_name", "100"),
        },
        "ck_channels_description_length": {
            "type": "c",
            "tokens": ("description", "500"),
        },
        "ck_channels_branding_config_is_object": {
            "type": "c",
            "tokens": ("jsonb_typeof(branding_config)", "'object'"),
        },
        "ck_channels_active_requires_activated_at": {
            "type": "c",
            "tokens": ("status", "'active'", "activated_at"),
        },
        "ck_channels_version_positive": {
            "type": "c",
            "tokens": ("version", ">= 1"),
        },
    },
    "channel_settings": {
        **EXPECTED_CONSTRAINTS["channel_settings"],
        "ck_channel_settings_categories_max": {
            "type": "c",
            "tokens": ("cardinality(categories)", "<= 10"),
        },
        "ck_channel_settings_target_regions_bounds": {
            "type": "c",
            "tokens": ("cardinality(target_regions)", "<= 20"),
        },
        "ck_channel_settings_automation_mode": {
            "type": "c",
            "tokens": ("automation_mode", "'manual'", "'semi_auto'", "'full_auto'"),
        },
        "ck_channel_settings_daily_generation_limit_bounds": {
            "type": "c",
            "tokens": ("daily_generation_limit", "daily_target", "50"),
        },
        "ck_channel_settings_duration_bounds": {
            "type": "c",
            "tokens": (
                "min_duration_seconds",
                "target_duration_seconds",
                "max_duration_seconds",
                "600",
            ),
        },
        "ck_channel_settings_custom_niches_is_array": {
            "type": "c",
            "tokens": ("jsonb_typeof(custom_niches)", "'array'"),
        },
        "ck_channel_settings_content_preferences_is_object": {
            "type": "c",
            "tokens": ("jsonb_typeof(content_preferences)", "'object'"),
        },
        "ck_channel_settings_media_preferences_is_object": {
            "type": "c",
            "tokens": ("jsonb_typeof(media_preferences)", "'object'"),
        },
        "ck_channel_settings_version_positive": {
            "type": "c",
            "tokens": ("version", ">= 1"),
        },
    },
    "channel_schedule_slots": {
        "pk_channel_schedule_slots": {"type": "p", "columns": ["id"]},
        "fk_channel_schedule_slots_channel_id_channels": {
            "type": "f",
            "columns": ["channel_id"],
            "ref_table": "channels",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "uq_channel_schedule_slots_channel_day_time": {
            "type": "u",
            "columns": ["channel_id", "day_of_week", "slot_time_local"],
        },
        "ck_channel_schedule_slots_day_of_week": {
            "type": "c",
            "tokens": ("day_of_week", "0", "6"),
        },
        "ck_channel_schedule_slots_source": {
            "type": "c",
            "tokens": ("source", "'manual'", "'analytics_suggested'"),
        },
    },
    "social_accounts": {
        "pk_social_accounts": {"type": "p", "columns": ["id"]},
        "fk_social_accounts_channel_id_channels": {
            "type": "f",
            "columns": ["channel_id"],
            "ref_table": "channels",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "uq_social_accounts_channel_id_id": {
            "type": "u",
            "columns": ["channel_id", "id"],
        },
        "ck_social_accounts_platform": {
            "type": "c",
            "tokens": ("platform", "^[a-z][a-z0-9_]{1,31}$"),
        },
        "ck_social_accounts_status": {
            "type": "c",
            "tokens": (
                "status",
                "'pending'",
                "'active'",
                "'disconnected'",
                "'revoked'",
                "'disabled'",
                "'error'",
            ),
        },
        "ck_social_accounts_active_requires_credentials": {
            "type": "c",
            "tokens": ("status", "'active'", "credential_ref", "external_account_id"),
        },
        "ck_social_accounts_daily_publish_limit_bounds": {
            "type": "c",
            "tokens": ("daily_publish_limit", "1", "25"),
        },
        "ck_social_accounts_platform_config_is_object": {
            "type": "c",
            "tokens": ("jsonb_typeof(platform_config)", "'object'"),
        },
        "ck_social_accounts_version_positive": {
            "type": "c",
            "tokens": ("version", ">= 1"),
        },
    },
}

EXPECTED_CHANNEL_BACKING_INDEXES: frozenset[str] = frozenset(
    (
        EXPECTED_AUTH_BACKING_INDEXES
        - {"uq_social_accounts_platform_external_account_id"}
    )
    | {
        "pk_channel_schedule_slots",
        "uq_channel_schedule_slots_channel_day_time",
    }
)

EXPECTED_CHANNEL_EXPLICIT_INDEXES: dict[str, dict[str, object]] = {
    **EXPECTED_AUTH_EXPLICIT_INDEXES,
    "ux_channels_slug_lower": {
        "table": "channels",
        "unique": True,
        "expression_contains": "lower(slug)",
        "predicate": None,
    },
    "ix_channel_schedule_slots_channel_enabled": {
        "table": "channel_schedule_slots",
        "unique": False,
        "columns": ["channel_id", "enabled", "day_of_week", "slot_time_local"],
        "predicate": None,
    },
    "ux_social_accounts_platform_external_account_id": {
        "table": "social_accounts",
        "unique": True,
        "columns": ["platform", "external_account_id"],
        "predicate": "external_account_id IS NOT NULL",
    },
}

EXPECTED_JOB_QUEUE_COLUMNS: dict[str, list[tuple[str, str, bool, str | None]]] = {
    **EXPECTED_CHANNEL_COLUMNS,
    "jobs": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("channel_id", "uuid", False, None),
        ("created_by_user_id", "uuid", True, None),
        ("retried_from_job_id", "uuid", True, None),
        ("job_type", "text", False, None),
        ("status", "text", False, "'queued'"),
        ("priority", "smallint", False, "50"),
        ("idempotency_key", "text", False, None),
        ("request_fingerprint", "text", False, None),
        ("input_payload", "jsonb", False, "'{}'::jsonb"),
        ("result_payload", "jsonb", True, None),
        ("progress_percent", "smallint", False, "0"),
        ("progress_message", "text", True, None),
        ("scheduled_for", "timestamp with time zone", False, "now()"),
        ("expires_at", "timestamp with time zone", True, None),
        ("attempt_count", "integer", False, "0"),
        ("max_attempts", "integer", False, "3"),
        ("timeout_seconds", "integer", False, "300"),
        ("locked_by", "text", True, None),
        ("lease_token", "uuid", True, None),
        ("lease_expires_at", "timestamp with time zone", True, None),
        ("execution_deadline_at", "timestamp with time zone", True, None),
        ("last_heartbeat_at", "timestamp with time zone", True, None),
        ("last_error_code", "text", True, None),
        ("last_error_message", "text", True, None),
        ("cancel_requested_at", "timestamp with time zone", True, None),
        ("cancel_requested_by", "uuid", True, None),
        ("cancel_reason", "text", True, None),
        ("started_at", "timestamp with time zone", True, None),
        ("completed_at", "timestamp with time zone", True, None),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
        ("version", "integer", False, "1"),
    ],
    "job_attempts": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("job_id", "uuid", False, None),
        ("channel_id", "uuid", False, None),
        ("attempt_number", "integer", False, None),
        ("worker_id", "text", False, None),
        ("worker_name", "text", False, None),
        ("lease_token", "uuid", False, None),
        ("status", "text", False, "'running'"),
        ("started_at", "timestamp with time zone", False, "now()"),
        ("finished_at", "timestamp with time zone", True, None),
        ("duration_ms", "integer", True, None),
        ("error_code", "text", True, None),
        ("error_message", "text", True, None),
        ("retryable", "boolean", True, None),
        ("result_summary", "jsonb", True, None),
        ("created_at", "timestamp with time zone", False, "now()"),
    ],
    "worker_heartbeats": [
        ("worker_id", "text", False, None),
        ("worker_name", "text", False, None),
        ("status", "text", False, "'idle'"),
        ("current_job_id", "uuid", True, None),
        ("concurrency_limit", "smallint", False, "1"),
        ("supported_job_types", "text[]", False, "'{}'::text[]"),
        ("runtime_metadata", "jsonb", False, "'{}'::jsonb"),
        ("started_at", "timestamp with time zone", False, "now()"),
        ("last_heartbeat_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
    ],
}

EXPECTED_JOB_QUEUE_CONSTRAINTS: dict[str, dict[str, dict[str, object]]] = {
    **EXPECTED_CHANNEL_CONSTRAINTS,
    "jobs": {
        "pk_jobs": {"type": "p", "columns": ["id"]},
        "fk_jobs_channel_id_channels": {
            "type": "f",
            "columns": ["channel_id"],
            "ref_table": "channels",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "fk_jobs_created_by_user_id_users": {
            "type": "f",
            "columns": ["created_by_user_id"],
            "ref_table": "users",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "fk_jobs_cancel_requested_by_users": {
            "type": "f",
            "columns": ["cancel_requested_by"],
            "ref_table": "users",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "fk_jobs_channel_retried_from": {
            "type": "f",
            "columns": ["channel_id", "retried_from_job_id"],
            "ref_table": "jobs",
            "ref_columns": ["channel_id", "id"],
            "delete_rule": "r",
        },
        "uq_jobs_channel_id_id": {"type": "u", "columns": ["channel_id", "id"]},
        "uq_jobs_channel_id_idempotency_key": {
            "type": "u",
            "columns": ["channel_id", "idempotency_key"],
        },
        "ck_jobs_no_self_retry": {
            "type": "c",
            "tokens": ("retried_from_job_id", "id"),
        },
        "ck_jobs_job_type_format": {
            "type": "c",
            "tokens": ("job_type", "^[a-z][a-z0-9_]{1,63}$"),
        },
        "ck_jobs_status": {
            "type": "c",
            "tokens": (
                "status",
                "'queued'",
                "'running'",
                "'retry_scheduled'",
                "'cancel_requested'",
                "'completed'",
                "'failed'",
                "'cancelled'",
            ),
        },
        "ck_jobs_priority_bounds": {"type": "c", "tokens": ("priority", "1", "100")},
        "ck_jobs_idempotency_key_format": {
            "type": "c",
            "tokens": ("idempotency_key", "128"),
        },
        "ck_jobs_request_fingerprint_format": {
            "type": "c",
            "tokens": ("request_fingerprint", "^[0-9a-f]{64}$"),
        },
        "ck_jobs_input_payload_valid": {
            "type": "c",
            "tokens": ("jsonb_typeof(input_payload)", "24576"),
        },
        "ck_jobs_result_payload_valid": {
            "type": "c",
            "tokens": ("jsonb_typeof(result_payload)", "49152"),
        },
        "ck_jobs_progress_percent_bounds": {
            "type": "c",
            "tokens": ("progress_percent", "0", "100"),
        },
        "ck_jobs_progress_message_length": {
            "type": "c",
            "tokens": ("progress_message", "200"),
        },
        "ck_jobs_expires_at_gt_created_at": {
            "type": "c",
            "tokens": ("expires_at", "created_at"),
        },
        "ck_jobs_attempt_count_bounds": {
            "type": "c",
            "tokens": ("attempt_count", "max_attempts"),
        },
        "ck_jobs_max_attempts_bounds": {
            "type": "c",
            "tokens": ("max_attempts", "1", "10"),
        },
        "ck_jobs_timeout_seconds_bounds": {
            "type": "c",
            "tokens": ("timeout_seconds", "5", "3600"),
        },
        "ck_jobs_locked_by_length": {
            "type": "c",
            "tokens": ("locked_by", "128"),
        },
        "ck_jobs_lease_status_consistency": {
            "type": "c",
            "tokens": (
                "locked_by",
                "lease_token",
                "lease_expires_at",
                "execution_deadline_at",
            ),
        },
        "ck_jobs_active_requires_started_and_attempt": {
            "type": "c",
            "tokens": ("started_at", "attempt_count"),
        },
        "ck_jobs_execution_deadline_gte_started_at": {
            "type": "c",
            "tokens": ("execution_deadline_at", "started_at"),
        },
        "ck_jobs_last_heartbeat_at_gte_created_at": {
            "type": "c",
            "tokens": ("last_heartbeat_at", "created_at"),
        },
        "ck_jobs_last_error_code_length": {
            "type": "c",
            "tokens": ("last_error_code", "64"),
        },
        "ck_jobs_last_error_message_length": {
            "type": "c",
            "tokens": ("last_error_message", "500"),
        },
        "ck_jobs_cancel_reason_length": {
            "type": "c",
            "tokens": ("cancel_reason", "200"),
        },
        "ck_jobs_cancel_metadata_consistency": {
            "type": "c",
            "tokens": ("cancel_requested_at", "cancel_requested_by", "cancel_reason"),
        },
        "ck_jobs_started_at_gte_created_at": {
            "type": "c",
            "tokens": ("started_at", "created_at"),
        },
        "ck_jobs_terminal_completed_at": {
            "type": "c",
            "tokens": ("completed_at", "'completed'", "'failed'", "'cancelled'"),
        },
        "ck_jobs_version_positive": {"type": "c", "tokens": ("version", ">= 1")},
    },
    "job_attempts": {
        "pk_job_attempts": {"type": "p", "columns": ["id"]},
        "fk_job_attempts_channel_job": {
            "type": "f",
            "columns": ["channel_id", "job_id"],
            "ref_table": "jobs",
            "ref_columns": ["channel_id", "id"],
            "delete_rule": "r",
        },
        "uq_job_attempts_job_id_attempt_number": {
            "type": "u",
            "columns": ["job_id", "attempt_number"],
        },
        "uq_job_attempts_job_id_lease_token": {
            "type": "u",
            "columns": ["job_id", "lease_token"],
        },
        "ck_job_attempts_attempt_number_positive": {
            "type": "c",
            "tokens": ("attempt_number", ">= 1"),
        },
        "ck_job_attempts_worker_id_length": {
            "type": "c",
            "tokens": ("worker_id", "128"),
        },
        "ck_job_attempts_worker_name_length": {
            "type": "c",
            "tokens": ("worker_name", "80"),
        },
        "ck_job_attempts_status": {
            "type": "c",
            "tokens": (
                "status",
                "'running'",
                "'succeeded'",
                "'retryable_failed'",
                "'permanent_failed'",
                "'timed_out'",
                "'cancelled'",
                "'lease_expired'",
            ),
        },
        "ck_job_attempts_finished_status_consistency": {
            "type": "c",
            "tokens": ("status", "finished_at", "duration_ms", "started_at"),
        },
        "ck_job_attempts_duration_ms_non_negative": {
            "type": "c",
            "tokens": ("duration_ms", ">= 0"),
        },
        "ck_job_attempts_error_code_length": {
            "type": "c",
            "tokens": ("error_code", "64"),
        },
        "ck_job_attempts_error_message_length": {
            "type": "c",
            "tokens": ("error_message", "500"),
        },
        "ck_job_attempts_result_summary_valid": {
            "type": "c",
            "tokens": ("jsonb_typeof(result_summary)", "12288"),
        },
    },
    "worker_heartbeats": {
        "pk_worker_heartbeats": {"type": "p", "columns": ["worker_id"]},
        "fk_worker_heartbeats_current_job_id_jobs": {
            "type": "f",
            "columns": ["current_job_id"],
            "ref_table": "jobs",
            "ref_columns": ["id"],
            "delete_rule": "n",
        },
        "ck_worker_heartbeats_worker_id_format": {
            "type": "c",
            "tokens": ("worker_id", "128"),
        },
        "ck_worker_heartbeats_worker_name_length": {
            "type": "c",
            "tokens": ("worker_name", "80"),
        },
        "ck_worker_heartbeats_status": {
            "type": "c",
            "tokens": ("status", "'idle'", "'busy'", "'draining'", "'offline'"),
        },
        "ck_worker_heartbeats_status_current_job": {
            "type": "c",
            "tokens": ("status", "'idle'", "'offline'", "current_job_id"),
        },
        "ck_worker_heartbeats_concurrency_limit_bounds": {
            "type": "c",
            "tokens": ("concurrency_limit", "1", "8"),
        },
        "ck_worker_heartbeats_supported_job_types_max": {
            "type": "c",
            "tokens": ("cardinality(supported_job_types)", "100"),
        },
        "ck_worker_heartbeats_runtime_metadata_valid": {
            "type": "c",
            "tokens": ("jsonb_typeof(runtime_metadata)", "6144"),
        },
        "ck_worker_heartbeats_heartbeat_gte_started_at": {
            "type": "c",
            "tokens": ("last_heartbeat_at", "started_at"),
        },
    },
}

EXPECTED_JOB_QUEUE_BACKING_INDEXES: frozenset[str] = frozenset(
    EXPECTED_CHANNEL_BACKING_INDEXES
    | {
        "pk_jobs",
        "uq_jobs_channel_id_id",
        "uq_jobs_channel_id_idempotency_key",
        "pk_job_attempts",
        "uq_job_attempts_job_id_attempt_number",
        "uq_job_attempts_job_id_lease_token",
        "pk_worker_heartbeats",
    }
)

EXPECTED_JOB_QUEUE_EXPLICIT_INDEXES: dict[str, dict[str, object]] = {
    **EXPECTED_CHANNEL_EXPLICIT_INDEXES,
    "ix_jobs_claimable": {
        "table": "jobs",
        "unique": False,
        "columns": ["priority", "scheduled_for", "created_at", "id"],
        "expression_contains": "priority desc",
        "predicate_tokens": ("status", "'queued'", "'retry_scheduled'"),
    },
    "ix_jobs_running_lease_expires": {
        "table": "jobs",
        "unique": False,
        "columns": ["lease_expires_at"],
        "predicate_tokens": ("status", "'running'", "'cancel_requested'"),
    },
    "ix_jobs_channel_active": {
        "table": "jobs",
        "unique": False,
        "columns": ["channel_id"],
        "predicate_tokens": ("status", "'running'", "'cancel_requested'"),
    },
    "ix_jobs_channel_status_created": {
        "table": "jobs",
        "unique": False,
        "columns": ["channel_id", "status", "created_at"],
        "expression_contains": "created_at desc",
        "predicate": None,
    },
    "ix_jobs_status_type_created": {
        "table": "jobs",
        "unique": False,
        "columns": ["status", "job_type", "created_at"],
        "expression_contains": "created_at desc",
        "predicate": None,
    },
    "ix_jobs_retried_from_job_id": {
        "table": "jobs",
        "unique": False,
        "columns": ["retried_from_job_id"],
        "predicate": "retried_from_job_id IS NOT NULL",
    },
    "ix_jobs_terminal_completed_at": {
        "table": "jobs",
        "unique": False,
        "columns": ["completed_at"],
        "predicate_tokens": ("status", "'completed'", "'failed'", "'cancelled'"),
    },
    "ux_job_attempts_one_running_per_job": {
        "table": "job_attempts",
        "unique": True,
        "columns": ["job_id"],
        "predicate": "status = 'running'",
    },
    "ix_job_attempts_job_id_started_at": {
        "table": "job_attempts",
        "unique": False,
        "columns": ["job_id", "started_at"],
        "predicate": None,
    },
    "ix_worker_heartbeats_last_heartbeat": {
        "table": "worker_heartbeats",
        "unique": False,
        "columns": ["last_heartbeat_at"],
        "expression_contains": "last_heartbeat_at desc",
        "predicate": None,
    },
}

EXPECTED_HEAD_COLUMNS: dict[str, list[tuple[str, str, bool, str | None]]] = {
    **EXPECTED_JOB_QUEUE_COLUMNS,
    "trend_sources": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("source_type", "text", False, None),
        ("source_key", "text", False, None),
        ("display_name", "text", False, None),
        ("endpoint_url", "text", True, None),
        ("provider_config", "jsonb", False, "'{}'::jsonb"),
        ("is_enabled", "boolean", False, "false"),
        ("approval_status", "text", False, "'pending_review'"),
        ("collection_permitted", "boolean", False, "false"),
        ("storage_permitted", "boolean", False, "false"),
        ("derived_scoring_permitted", "boolean", False, "false"),
        ("ai_processing_permitted", "boolean", False, "false"),
        ("commercial_reuse_permitted", "boolean", False, "false"),
        ("attribution_requirements", "jsonb", False, "'{}'::jsonb"),
        ("fetch_interval_seconds", "integer", False, "7200"),
        ("retention_max_days", "integer", False, "14"),
        ("etag", "text", True, None),
        ("last_modified_header", "text", True, None),
        ("last_fetched_at", "timestamp with time zone", True, None),
        ("last_failed_at", "timestamp with time zone", True, None),
        ("last_error_code", "text", True, None),
        ("consecutive_failures", "integer", False, "0"),
        ("version", "integer", False, "1"),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
    ],
    "trends": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("source_id", "uuid", False, None),
        ("source_type", "text", False, None),
        ("visibility_scope", "text", False, "'public_shared'"),
        ("owner_id", "uuid", True, None),
        ("channel_id", "uuid", True, None),
        ("external_id", "text", True, None),
        ("canonical_url", "text", True, None),
        ("publisher_name", "text", True, None),
        ("title", "text", False, None),
        ("summary_excerpt", "text", True, None),
        ("topic_fingerprint", "text", False, None),
        ("country_code", "text", True, None),
        ("language", "text", True, None),
        ("derived_scoring_permitted", "boolean", False, "false"),
        ("ai_processing_permitted", "boolean", False, "false"),
        ("policy_metadata", "jsonb", False, "'{}'::jsonb"),
        ("manual_evidence_refs", "jsonb", False, "'[]'::jsonb"),
        ("status", "text", False, "'active'"),
        ("first_seen_at", "timestamp with time zone", False, "now()"),
        ("last_seen_at", "timestamp with time zone", False, "now()"),
        ("provider_refreshed_at", "timestamp with time zone", False, "now()"),
        ("expires_at", "timestamp with time zone", False, None),
        ("version", "integer", False, "1"),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
    ],
    "trend_observations": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("trend_id", "uuid", False, None),
        ("derived_scoring_permitted", "boolean", False, "true"),
        ("observed_at", "timestamp with time zone", False, "now()"),
        ("observation_bucket", "timestamp with time zone", False, None),
        ("rank_position", "integer", True, None),
        ("popularity_value", "numeric(18,4)", True, None),
        ("popularity_unit", "text", True, None),
        ("created_at", "timestamp with time zone", False, "now()"),
    ],
    "content_ideas": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("channel_id", "uuid", False, None),
        ("primary_trend_id", "uuid", True, None),
        ("source_job_id", "uuid", True, None),
        ("retried_from_idea_id", "uuid", True, None),
        ("niche_slug", "text", False, None),
        ("title", "text", False, None),
        ("hook", "text", False, None),
        ("creative_angle", "text", False, None),
        ("concept_summary", "text", False, None),
        ("suggested_format", "text", False, None),
        ("target_language", "text", False, None),
        ("target_audience", "jsonb", False, "'{}'::jsonb"),
        ("content_classification", "text", False, None),
        ("fingerprint", "text", False, None),
        ("similarity_tokens", "text[]", False, "'{}'::text[]"),
        ("evidence_refs", "jsonb", False, "'[]'::jsonb"),
        ("factual_claims", "jsonb", False, "'[]'::jsonb"),
        ("originality_report", "jsonb", False, "'{}'::jsonb"),
        ("quality_assessment", "jsonb", False, "'{}'::jsonb"),
        ("risk_flags", "text[]", False, "'{}'::text[]"),
        ("safety_status", "text", False, "'review_required'"),
        ("editorial_status", "text", False, "'proposed'"),
        ("provider_name", "text", True, None),
        ("model_id", "text", True, None),
        ("prompt_version", "text", True, None),
        ("reviewed_by", "uuid", True, None),
        ("reviewed_at", "timestamp with time zone", True, None),
        ("review_note", "text", True, None),
        ("version", "integer", False, "1"),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
    ],
    "api_usage": [
        ("id", "uuid", False, "gen_random_uuid()"),
        ("provider", "text", False, None),
        ("model_id", "text", False, "''"),
        ("quota_scope", "text", False, None),
        ("metric", "text", False, None),
        ("logical_operation_id", "text", False, None),
        ("physical_attempt_id", "uuid", False, None),
        ("request_key", "text", False, None),
        ("channel_id", "uuid", True, None),
        ("job_id", "uuid", True, None),
        ("job_attempt_id", "uuid", True, None),
        ("window_kind", "text", False, None),
        ("bucket_start", "timestamp with time zone", False, None),
        ("bucket_end", "timestamp with time zone", False, None),
        ("units_reserved", "bigint", False, None),
        ("units_confirmed", "bigint", True, None),
        ("dispatched_at", "timestamp with time zone", True, None),
        ("state", "text", False, "'reserved'"),
        ("expires_at", "timestamp with time zone", False, None),
        ("reconciled_at", "timestamp with time zone", True, None),
        ("provider_status_code", "integer", True, None),
        ("failure_code", "text", True, None),
        ("created_at", "timestamp with time zone", False, "now()"),
        ("updated_at", "timestamp with time zone", False, "now()"),
    ],
}

EXPECTED_HEAD_CONSTRAINTS: dict[str, dict[str, dict[str, object]]] = {
    **EXPECTED_JOB_QUEUE_CONSTRAINTS,
    "channels": {
        **EXPECTED_JOB_QUEUE_CONSTRAINTS["channels"],
        "uq_channels_owner_id_id": {"type": "u", "columns": ["owner_id", "id"]},
    },
    "trend_sources": {
        "pk_trend_sources": {"type": "p", "columns": ["id"]},
        "uq_trend_sources_source_type_source_key": {
            "type": "u",
            "columns": ["source_type", "source_key"],
        },
        "uq_trend_sources_id_source_type": {
            "type": "u",
            "columns": ["id", "source_type"],
        },
        "ck_trend_sources_source_type": {
            "type": "c",
            "tokens": (
                "source_type",
                "'google_trends_rss'",
                "'youtube_most_popular'",
                "'curated_rss'",
                "'wikimedia_pageviews'",
                "'wikimedia_featured'",
                "'manual_topic'",
            ),
        },
        "ck_trend_sources_source_key_format": {
            "type": "c",
            "tokens": ("source_key", "^[a-z0-9][a-z0-9_.:-]{1,127}$"),
        },
        "ck_trend_sources_display_name_length": {
            "type": "c",
            "tokens": ("display_name", "120"),
        },
        "ck_trend_sources_endpoint_url_valid": {
            "type": "c",
            "tokens": ("endpoint_url", "^https://", "2048"),
        },
        "ck_trend_sources_curated_rss_requires_endpoint": {
            "type": "c",
            "tokens": ("'curated_rss'", "endpoint_url"),
        },
        "ck_trend_sources_manual_topic_forbids_endpoint": {
            "type": "c",
            "tokens": ("'manual_topic'", "endpoint_url"),
        },
        "ck_trend_sources_provider_config_valid": {
            "type": "c",
            "tokens": ("jsonb_typeof(provider_config)", "12288"),
        },
        "ck_trend_sources_attribution_requirements_valid": {
            "type": "c",
            "tokens": ("jsonb_typeof(attribution_requirements)", "12288"),
        },
        "ck_trend_sources_approval_status": {
            "type": "c",
            "tokens": (
                "approval_status",
                "'suggested_disabled'",
                "'pending_review'",
                "'approved'",
                "'revoked'",
            ),
        },
        "ck_trend_sources_fetch_interval_bounds": {
            "type": "c",
            "tokens": ("fetch_interval_seconds", "900", "86400"),
        },
        "ck_trend_sources_retention_max_days_bounds": {
            "type": "c",
            "tokens": ("retention_max_days", "1", "90"),
        },
        "ck_trend_sources_etag_length": {"type": "c", "tokens": ("etag", "256")},
        "ck_trend_sources_last_modified_header_length": {
            "type": "c",
            "tokens": ("last_modified_header", "128"),
        },
        "ck_trend_sources_last_error_code_length": {
            "type": "c",
            "tokens": ("last_error_code", "128"),
        },
        "ck_trend_sources_consecutive_failures_non_negative": {
            "type": "c",
            "tokens": ("consecutive_failures", ">= 0"),
        },
        "ck_trend_sources_version_positive": {
            "type": "c",
            "tokens": ("version", ">= 1"),
        },
        "ck_trend_sources_youtube_policy": {
            "type": "c",
            "tokens": (
                "'youtube_most_popular'",
                "derived_scoring_permitted",
                "ai_processing_permitted",
                "retention_max_days",
                "30",
            ),
        },
        "ck_trend_sources_enabled_requires_approved": {
            "type": "c",
            "tokens": (
                "is_enabled",
                "'approved'",
                "collection_permitted",
                "storage_permitted",
            ),
        },
    },
    "trends": {
        "pk_trends": {"type": "p", "columns": ["id"]},
        "fk_trends_source_id_source_type": {
            "type": "f",
            "columns": ["source_id", "source_type"],
            "ref_table": "trend_sources",
            "ref_columns": ["id", "source_type"],
            "delete_rule": "r",
        },
        "fk_trends_owner_channel": {
            "type": "f",
            "columns": ["owner_id", "channel_id"],
            "ref_table": "channels",
            "ref_columns": ["owner_id", "id"],
            "delete_rule": "r",
        },
        "uq_trends_id_derived_eligible": {
            "type": "u",
            "columns": ["id", "derived_scoring_permitted"],
        },
        "ck_trends_source_type": {
            "type": "c",
            "tokens": ("source_type", "'youtube_most_popular'", "'manual_topic'"),
        },
        "ck_trends_visibility_scope": {
            "type": "c",
            "tokens": ("visibility_scope", "'public_shared'", "'private_channel'"),
        },
        "ck_trends_visibility_ownership": {
            "type": "c",
            "tokens": ("visibility_scope", "owner_id", "channel_id", "'manual_topic'"),
        },
        "ck_trends_external_id_length": {
            "type": "c",
            "tokens": ("external_id", "256"),
        },
        "ck_trends_canonical_url_valid": {
            "type": "c",
            "tokens": ("canonical_url", "^https://", "2048"),
        },
        "ck_trends_publisher_name_length": {
            "type": "c",
            "tokens": ("publisher_name", "160"),
        },
        "ck_trends_title_length": {"type": "c", "tokens": ("title", "300")},
        "ck_trends_summary_excerpt_length": {
            "type": "c",
            "tokens": ("summary_excerpt", "600"),
        },
        "ck_trends_topic_fingerprint_format": {
            "type": "c",
            "tokens": ("topic_fingerprint", "^[0-9a-f]{64}$"),
        },
        "ck_trends_country_code_format": {
            "type": "c",
            "tokens": ("country_code", "^[A-Z]{2}$"),
        },
        "ck_trends_language_format": {
            "type": "c",
            "tokens": ("language", "^[a-z]{2,3}"),
        },
        "ck_trends_policy_metadata_valid": {
            "type": "c",
            "tokens": ("jsonb_typeof(policy_metadata)", "12288"),
        },
        "ck_trends_manual_evidence_scope": {
            "type": "c",
            "tokens": ("jsonb_typeof(manual_evidence_refs)", "18432", "'manual_topic'"),
        },
        "ck_trends_status": {
            "type": "c",
            "tokens": ("status", "'active'", "'expired'", "'suppressed'", "'deleted'"),
        },
        "ck_trends_timestamps_order": {
            "type": "c",
            "tokens": ("last_seen_at", "first_seen_at", "expires_at"),
        },
        "ck_trends_youtube_policy": {
            "type": "c",
            "tokens": (
                "'youtube_most_popular'",
                "derived_scoring_permitted",
                "ai_processing_permitted",
                "provider_refreshed_at",
                "30 days",
            ),
        },
        "ck_trends_version_positive": {"type": "c", "tokens": ("version", ">= 1")},
    },
    "trend_observations": {
        "pk_trend_observations": {"type": "p", "columns": ["id"]},
        "fk_trend_observations_trend_derived_eligible": {
            "type": "f",
            "columns": ["trend_id", "derived_scoring_permitted"],
            "ref_table": "trends",
            "ref_columns": ["id", "derived_scoring_permitted"],
            "delete_rule": "r",
        },
        "uq_trend_observations_trend_bucket": {
            "type": "u",
            "columns": ["trend_id", "observation_bucket"],
        },
        "ck_trend_observations_derived_scoring_permitted_true": {
            "type": "c",
            "tokens": ("derived_scoring_permitted", "true"),
        },
        "ck_trend_observations_observed_ge_bucket": {
            "type": "c",
            "tokens": ("observed_at", "observation_bucket"),
        },
        "ck_trend_observations_rank_position_positive": {
            "type": "c",
            "tokens": ("rank_position", ">= 1"),
        },
        "ck_trend_observations_popularity_value_non_negative": {
            "type": "c",
            # PostgreSQL 17 deparses the literal with a cast for NUMERIC(18,4).
            "tokens": ("popularity_value", ">= (0)::numeric"),
        },
        "ck_trend_observations_popularity_unit_consistency": {
            "type": "c",
            "tokens": ("popularity_value", "popularity_unit", "64"),
        },
    },
    "content_ideas": {
        "pk_content_ideas": {"type": "p", "columns": ["id"]},
        "fk_content_ideas_channel_id_channels": {
            "type": "f",
            "columns": ["channel_id"],
            "ref_table": "channels",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "fk_content_ideas_primary_trend_id_trends": {
            "type": "f",
            "columns": ["primary_trend_id"],
            "ref_table": "trends",
            "ref_columns": ["id"],
            "delete_rule": "n",
        },
        "fk_content_ideas_reviewed_by_users": {
            "type": "f",
            "columns": ["reviewed_by"],
            "ref_table": "users",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "fk_content_ideas_channel_source_job": {
            "type": "f",
            "columns": ["channel_id", "source_job_id"],
            "ref_table": "jobs",
            "ref_columns": ["channel_id", "id"],
            "delete_rule": "r",
        },
        "fk_content_ideas_channel_retried_from": {
            "type": "f",
            "columns": ["channel_id", "retried_from_idea_id"],
            "ref_table": "content_ideas",
            "ref_columns": ["channel_id", "id"],
            "delete_rule": "r",
        },
        "uq_content_ideas_channel_id_id": {
            "type": "u",
            "columns": ["channel_id", "id"],
        },
        "uq_content_ideas_channel_id_fingerprint": {
            "type": "u",
            "columns": ["channel_id", "fingerprint"],
        },
        "ck_content_ideas_no_self_retry": {
            "type": "c",
            "tokens": ("retried_from_idea_id", "id"),
        },
        "ck_content_ideas_niche_slug_format": {
            "type": "c",
            "tokens": ("niche_slug", "'^[a-z0-9]+(_[a-z0-9]+)*$'", "48"),
        },
        "ck_content_ideas_title_length": {"type": "c", "tokens": ("title", "160")},
        "ck_content_ideas_hook_length": {"type": "c", "tokens": ("hook", "240")},
        "ck_content_ideas_creative_angle_length": {
            "type": "c",
            "tokens": ("creative_angle", "400"),
        },
        "ck_content_ideas_concept_summary_length": {
            "type": "c",
            "tokens": ("concept_summary", "1200"),
        },
        "ck_content_ideas_suggested_format": {
            "type": "c",
            "tokens": (
                "suggested_format",
                "'explainer'",
                "'story_twist'",
                "'listicle'",
                "'myth_bust'",
                "'satire_skit'",
                "'mystery_breakdown'",
            ),
        },
        "ck_content_ideas_target_language_format": {
            "type": "c",
            "tokens": ("target_language", "^[a-z]{2,3}"),
        },
        "ck_content_ideas_target_audience_valid": {
            "type": "c",
            "tokens": ("jsonb_typeof(target_audience)", "12288"),
        },
        "ck_content_ideas_content_classification": {
            "type": "c",
            "tokens": (
                "content_classification",
                "'factual'",
                "'satire'",
                "'fiction'",
                "'opinion'",
            ),
        },
        "ck_content_ideas_fingerprint_format": {
            "type": "c",
            "tokens": ("fingerprint", "^[0-9a-f]{64}$"),
        },
        "ck_content_ideas_similarity_tokens_bounds": {
            "type": "c",
            "tokens": ("cardinality(similarity_tokens)", "128"),
        },
        "ck_content_ideas_evidence_refs_valid": {
            "type": "c",
            "tokens": ("jsonb_typeof(evidence_refs)", "24576"),
        },
        "ck_content_ideas_factual_claims_valid": {
            "type": "c",
            "tokens": ("jsonb_typeof(factual_claims)", "24576"),
        },
        "ck_content_ideas_originality_report_valid": {
            "type": "c",
            "tokens": ("jsonb_typeof(originality_report)", "12288"),
        },
        "ck_content_ideas_quality_assessment_valid": {
            "type": "c",
            "tokens": ("jsonb_typeof(quality_assessment)", "12288"),
        },
        "ck_content_ideas_risk_flags_bounds": {
            "type": "c",
            "tokens": ("cardinality(risk_flags)", "32"),
        },
        "ck_content_ideas_safety_status": {
            "type": "c",
            "tokens": ("safety_status", "'passed'", "'review_required'", "'rejected'"),
        },
        "ck_content_ideas_editorial_status": {
            "type": "c",
            "tokens": (
                "editorial_status",
                "'proposed'",
                "'review_required'",
                "'ready'",
                "'rejected'",
                "'archived'",
            ),
        },
        "ck_content_ideas_ready_requires_safety": {
            "type": "c",
            "tokens": ("editorial_status", "'ready'", "safety_status", "'passed'"),
        },
        "ck_content_ideas_provider_metadata_lengths": {
            "type": "c",
            "tokens": ("provider_name", "model_id", "prompt_version"),
        },
        "ck_content_ideas_review_note_length": {
            "type": "c",
            "tokens": ("review_note", "500"),
        },
        "ck_content_ideas_review_timestamp_consistency": {
            "type": "c",
            "tokens": ("reviewed_at", "created_at"),
        },
        "ck_content_ideas_version_positive": {
            "type": "c",
            "tokens": ("version", ">= 1"),
        },
    },
    "api_usage": {
        "pk_api_usage": {"type": "p", "columns": ["id"]},
        "fk_api_usage_channel_id_channels": {
            "type": "f",
            "columns": ["channel_id"],
            "ref_table": "channels",
            "ref_columns": ["id"],
            "delete_rule": "r",
        },
        "fk_api_usage_job_id_jobs": {
            "type": "f",
            "columns": ["job_id"],
            "ref_table": "jobs",
            "ref_columns": ["id"],
            "delete_rule": "n",
        },
        "fk_api_usage_job_attempt_id_job_attempts": {
            "type": "f",
            "columns": ["job_attempt_id"],
            "ref_table": "job_attempts",
            "ref_columns": ["id"],
            "delete_rule": "n",
        },
        "uq_api_usage_scope_metric_request_key": {
            "type": "u",
            "columns": ["provider", "model_id", "quota_scope", "metric", "request_key"],
        },
        "ck_api_usage_provider_format": {
            "type": "c",
            "tokens": ("provider", "^[a-z][a-z0-9_-]{1,63}$"),
        },
        "ck_api_usage_model_id_length": {
            "type": "c",
            "tokens": ("model_id", "128"),
        },
        "ck_api_usage_quota_scope_format": {
            "type": "c",
            "tokens": ("quota_scope", "128"),
        },
        "ck_api_usage_metric": {
            "type": "c",
            "tokens": (
                "metric",
                "'rpm'",
                "'rpd'",
                "'tpm'",
                "'itpm'",
                "'otpm'",
                "'tpd'",
                "'quota_units'",
                "'search_calls_day'",
                "'videos_insert_calls_day'",
            ),
        },
        "ck_api_usage_logical_operation_id_length": {
            "type": "c",
            "tokens": ("logical_operation_id", "128"),
        },
        "ck_api_usage_request_key_format": {
            "type": "c",
            "tokens": ("request_key", "200"),
        },
        "ck_api_usage_window_kind": {
            "type": "c",
            "tokens": ("window_kind", "'rolling_seconds'", "'calendar_day_tz'"),
        },
        "ck_api_usage_bucket_bounds": {
            "type": "c",
            "tokens": ("bucket_end", "bucket_start"),
        },
        "ck_api_usage_units_reserved_non_negative": {
            "type": "c",
            "tokens": ("units_reserved", ">= 0"),
        },
        "ck_api_usage_units_confirmed_non_negative": {
            "type": "c",
            "tokens": ("units_confirmed", ">= 0"),
        },
        "ck_api_usage_state": {
            "type": "c",
            "tokens": (
                "state",
                "'reserved'",
                "'dispatching'",
                "'confirmed'",
                "'released'",
                "'unknown'",
                "'expired'",
            ),
        },
        "ck_api_usage_expires_at_gt_created_at": {
            "type": "c",
            "tokens": ("expires_at", "created_at"),
        },
        "ck_api_usage_dispatched_requires_marker": {
            "type": "c",
            "tokens": ("'dispatching'", "'confirmed'", "'unknown'", "dispatched_at"),
        },
        "ck_api_usage_non_dispatched_forbids_marker": {
            "type": "c",
            "tokens": ("'reserved'", "'released'", "'expired'", "dispatched_at"),
        },
        "ck_api_usage_confirmed_requires_units": {
            "type": "c",
            "tokens": ("'confirmed'", "units_confirmed", "reconciled_at"),
        },
        "ck_api_usage_provider_status_code_bounds": {
            "type": "c",
            "tokens": ("provider_status_code", "100", "599"),
        },
        "ck_api_usage_failure_code_length": {
            "type": "c",
            "tokens": ("failure_code", "128"),
        },
    },
}

EXPECTED_HEAD_BACKING_INDEXES: frozenset[str] = frozenset(
    EXPECTED_JOB_QUEUE_BACKING_INDEXES
    | {
        "uq_channels_owner_id_id",
        "pk_trend_sources",
        "uq_trend_sources_source_type_source_key",
        "uq_trend_sources_id_source_type",
        "pk_trends",
        "uq_trends_id_derived_eligible",
        "pk_trend_observations",
        "uq_trend_observations_trend_bucket",
        "pk_content_ideas",
        "uq_content_ideas_channel_id_id",
        "uq_content_ideas_channel_id_fingerprint",
        "pk_api_usage",
        "uq_api_usage_scope_metric_request_key",
    }
)

EXPECTED_HEAD_EXPLICIT_INDEXES: dict[str, dict[str, object]] = {
    **EXPECTED_JOB_QUEUE_EXPLICIT_INDEXES,
    "ix_trend_sources_enabled_type_fetched": {
        "table": "trend_sources",
        "unique": False,
        "columns": ["is_enabled", "source_type", "last_fetched_at"],
        "predicate": None,
    },
    "ux_trends_source_external_id": {
        "table": "trends",
        "unique": True,
        "columns": ["source_id", "external_id"],
        "predicate": "external_id IS NOT NULL",
    },
    "ux_trends_public_fingerprint_no_ext": {
        "table": "trends",
        "unique": True,
        "columns": ["source_id", "topic_fingerprint"],
        "predicate_tokens": ("external_id", "visibility_scope", "'public_shared'"),
    },
    "ux_trends_private_channel_fingerprint": {
        "table": "trends",
        "unique": True,
        "columns": ["channel_id", "topic_fingerprint"],
        "predicate_tokens": ("visibility_scope", "'private_channel'", "status", "'active'"),
    },
    "ix_trends_type_country_expires": {
        "table": "trends",
        "unique": False,
        "columns": ["source_type", "country_code", "expires_at"],
        "predicate": None,
    },
    "ix_trends_topic_fingerprint": {
        "table": "trends",
        "unique": False,
        "columns": ["topic_fingerprint"],
        "predicate": None,
    },
    "ix_trends_private_owner_channel": {
        "table": "trends",
        "unique": False,
        "columns": ["owner_id", "channel_id", "status"],
        "predicate": "visibility_scope = 'private_channel'",
    },
    "ix_trends_active_expires_at": {
        "table": "trends",
        "unique": False,
        "columns": ["expires_at"],
        "predicate": "status = 'active'",
    },
    "ix_trend_observations_trend_observed": {
        "table": "trend_observations",
        "unique": False,
        "columns": ["trend_id", "observed_at"],
        "expression_contains": "observed_at desc",
        "predicate": None,
    },
    "ix_content_ideas_channel_editorial_created": {
        "table": "content_ideas",
        "unique": False,
        "columns": ["channel_id", "editorial_status", "created_at"],
        "expression_contains": "created_at desc",
        "predicate": None,
    },
    "ix_content_ideas_primary_trend_id": {
        "table": "content_ideas",
        "unique": False,
        "columns": ["primary_trend_id"],
        "predicate": "primary_trend_id IS NOT NULL",
    },
    "ix_content_ideas_channel_source_job": {
        "table": "content_ideas",
        "unique": False,
        "columns": ["channel_id", "source_job_id"],
        "predicate": "source_job_id IS NOT NULL",
    },
    "ix_content_ideas_retried_from": {
        "table": "content_ideas",
        "unique": False,
        "columns": ["retried_from_idea_id"],
        "predicate": "retried_from_idea_id IS NOT NULL",
    },
    "ix_api_usage_calendar_lookup": {
        "table": "api_usage",
        "unique": False,
        "columns": ["provider", "model_id", "quota_scope", "metric", "bucket_start", "state"],
        "predicate": None,
    },
    "ix_api_usage_rolling_dispatched": {
        "table": "api_usage",
        "unique": False,
        "columns": ["provider", "model_id", "quota_scope", "metric", "dispatched_at"],
        "predicate": "dispatched_at IS NOT NULL",
    },
    "ix_api_usage_rolling_reserved": {
        "table": "api_usage",
        "unique": False,
        "columns": ["provider", "model_id", "quota_scope", "metric", "created_at"],
        "predicate": "state = 'reserved'",
    },
    "ix_api_usage_channel_created": {
        "table": "api_usage",
        "unique": False,
        "columns": ["channel_id", "created_at"],
        "predicate": "channel_id IS NOT NULL",
    },
    "ix_api_usage_job_id": {
        "table": "api_usage",
        "unique": False,
        "columns": ["job_id"],
        "predicate": "job_id IS NOT NULL",
    },
    "ix_api_usage_job_attempt_id": {
        "table": "api_usage",
        "unique": False,
        "columns": ["job_attempt_id"],
        "predicate": "job_attempt_id IS NOT NULL",
    },
}

_SAFE_SUBPROCESS_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "SYSTEMROOT",
    "PATHEXT",
    "TMP",
    "TEMP",
    "HOME",
    "LANG",
    "LC_ALL",
    "PYTHONUTF8",
    "VIRTUAL_ENV",
)


class SafetyGuardError(RuntimeError):
    """Raised when CI environment guards or disposable target invariants fail."""


class VerificationError(AssertionError):
    """Raised when migration execution, catalog introspection, or checks fail."""


def _normalize_pg_default(raw_default: str | None) -> str | None:
    """Normalize PostgreSQL pg_get_expr default strings for deterministic comparison."""
    if raw_default is None:
        return None
    normalized = raw_default.strip()
    if normalized.endswith("::text"):
        normalized = normalized[: -len("::text")]
    return normalized


def _normalize_pg_predicate(raw_predicate: str | None) -> str | None:
    """Normalize PostgreSQL index predicate strings such as '(status = ''active''::text)'."""
    if raw_predicate is None:
        return None
    normalized = raw_predicate.strip()
    while normalized.startswith("(") and normalized.endswith(")"):
        normalized = normalized[1:-1].strip()
    normalized = normalized.replace("::text", "")
    return normalized


def build_ci_database_url(env: Mapping[str, str]) -> URL:
    """Construct the fixed loopback disposable CI PostgreSQL URL from CI-only inputs.

    Refuses execution unless GitHub Actions and explicit opt-in are set, rejects
    any inherited DATABASE_URL, and validates the mapped loopback TCP port and
    ephemeral CI password without printing credentials.
    """
    if env.get("GITHUB_ACTIONS") != "true":
        raise SafetyGuardError(
            "Refusing to run CI migration verification: GITHUB_ACTIONS must be 'true'."
        )
    if env.get("VIRALFLOW_ALLOW_CI_MIGRATION_TEST") != "1":
        raise SafetyGuardError(
            "Refusing to run CI migration verification: "
            "VIRALFLOW_ALLOW_CI_MIGRATION_TEST must be '1'."
        )
    if env.get("DATABASE_URL", "").strip():
        raise SafetyGuardError(
            "Refusing to run CI migration verification: inherited DATABASE_URL "
            "must not be set in the verifier environment."
        )

    raw_port = env.get("VIRALFLOW_CI_PG_PORT", "").strip()
    if not re.fullmatch(r"[0-9]{1,5}", raw_port):
        raise SafetyGuardError(
            "VIRALFLOW_CI_PG_PORT must be set to a numeric TCP port (1-65535)."
        )
    port = int(raw_port)
    if not (1 <= port <= 65535):
        raise SafetyGuardError("VIRALFLOW_CI_PG_PORT must be between 1 and 65535.")

    password = env.get("VIRALFLOW_CI_PG_PASSWORD", "")
    if not password or password.strip() != password or any(ch.isspace() for ch in password):
        raise SafetyGuardError(
            "VIRALFLOW_CI_PG_PASSWORD must be set to a non-empty CI credential "
            "without whitespace."
        )

    return URL.create(
        drivername="postgresql+psycopg",
        username=CI_PG_USER,
        password=password,
        host=CI_PG_HOST,
        port=port,
        database=CI_PG_DATABASE,
    )


def build_alembic_subprocess_env(
    url: URL,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build an isolated subprocess environment passing the verified CI URL explicitly."""
    source = os.environ if base_env is None else base_env
    sub_env: dict[str, str] = {}
    for key in _SAFE_SUBPROCESS_ENV_KEYS:
        if key in source:
            sub_env[key] = source[key]

    sub_env.update(
        {
            "APP_ENV": "testing",
            "DEBUG": "false",
            "LOG_LEVEL": "INFO",
            "API_DOCS_ENABLED": "false",
            "DB_ECHO": "false",
            "GEMINI_API_KEY": "",
            "DATABASE_URL": url.render_as_string(hide_password=False),
        }
    )
    return sub_env


def verify_target_identity(
    conn: Connection,
    *,
    require_empty_schema: bool,
    allowed_tables: frozenset[str] | None = None,
) -> None:
    """Verify the connected server is the disposable PostgreSQL 17 CI target."""
    row = conn.execute(
        text(
            "SELECT current_database(), current_user, "
            "current_setting('server_version_num')::int, current_schema()"
        )
    ).one()
    db_name, user_name, version_num, schema_name = row

    if db_name != CI_PG_DATABASE:
        raise SafetyGuardError(
            f"Unexpected database target '{db_name}'; expected '{CI_PG_DATABASE}'."
        )
    if user_name != CI_PG_USER:
        raise SafetyGuardError(
            f"Unexpected database role '{user_name}'; expected '{CI_PG_USER}'."
        )
    major_version = int(version_num) // 10000
    if major_version != EXPECTED_PG_MAJOR:
        raise SafetyGuardError(
            f"Unexpected PostgreSQL major version {major_version}; "
            f"expected {EXPECTED_PG_MAJOR}."
        )
    if schema_name != CI_PG_SCHEMA:
        raise SafetyGuardError(
            f"Unexpected active schema '{schema_name}'; expected '{CI_PG_SCHEMA}'."
        )

    extra_schemas = [
        r[0]
        for r in conn.execute(
            text(
                "SELECT nspname FROM pg_namespace "
                "WHERE nspname NOT LIKE 'pg_%' "
                "AND nspname NOT IN ('information_schema', 'public') "
                "ORDER BY nspname"
            )
        ).all()
    ]
    if extra_schemas:
        raise SafetyGuardError(
            f"Unexpected non-system schemas present: {extra_schemas}."
        )

    public_objects = [
        (r[0], r[1])
        for r in conn.execute(
            text(
                "SELECT c.relname, c.relkind "
                "FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' "
                "AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f') "
                "ORDER BY c.relname"
            )
        ).all()
    ]

    if require_empty_schema:
        if public_objects:
            raise SafetyGuardError(
                f"Expected clean empty 'public' schema before DDL, found: {public_objects}."
            )
        return

    if allowed_tables is not None:
        non_tables = [obj for obj in public_objects if obj[1] != "r"]
        if non_tables:
            raise SafetyGuardError(
                f"Unexpected non-table objects in 'public' schema: {non_tables}."
            )
        actual_tables = {obj[0] for obj in public_objects}
        if actual_tables != set(allowed_tables):
            raise SafetyGuardError(
                f"Unexpected table set in 'public' schema: {sorted(actual_tables)}; "
                f"expected {sorted(allowed_tables)}."
            )


def _redact(text_value: str, secret: str) -> str:
    """Redact the ephemeral CI password from any subprocess diagnostic output."""
    if secret and secret in text_value:
        return text_value.replace(secret, "***REDACTED***")
    return text_value


def run_alembic(
    args: list[str],
    alembic_env: Mapping[str, str],
    *,
    password_to_redact: str,
) -> str:
    """Execute the real Alembic CLI as a subprocess using explicit CI settings."""
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_DIR,
        env=dict(alembic_env),
        capture_output=True,
        text=True,
        check=False,
    )
    stdout = _redact(result.stdout, password_to_redact)
    stderr = _redact(result.stderr, password_to_redact)
    if result.returncode != 0:
        raise VerificationError(
            f"Command 'alembic {' '.join(args)}' failed with exit code "
            f"{result.returncode}.\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
        )
    return stdout


def _verify_schema_snapshot(
    conn: Connection,
    *,
    expected_revision: str,
    expected_app_tables: tuple[str, ...],
    expected_columns: dict[str, list[tuple[str, str, bool, str | None]]],
    expected_column_count: int,
    expected_constraints: dict[str, dict[str, dict[str, object]]],
    expected_constraint_count: int,
    expected_backing_indexes: frozenset[str],
    expected_explicit_indexes: dict[str, dict[str, object]],
) -> None:
    """Introspect PostgreSQL catalogs to verify tables, columns, constraints, and indexes."""
    # 1. Verify alembic_version separately.
    versions = [
        r[0] for r in conn.execute(text("SELECT version_num FROM alembic_version")).all()
    ]
    if versions != [expected_revision]:
        raise VerificationError(
            f"Expected alembic_version [{expected_revision!r}], got {versions!r}."
        )

    # 2. Verify exact application tables and alembic_version separately.
    all_tables = {
        r[0]
        for r in conn.execute(
            text(
                "SELECT tablename FROM pg_tables "
                "WHERE schemaname = 'public' ORDER BY tablename"
            )
        ).all()
    }
    if "alembic_version" not in all_tables:
        raise VerificationError("Missing alembic_version table in public schema.")
    app_tables = all_tables - {"alembic_version"}
    if app_tables != set(expected_app_tables):
        raise VerificationError(
            f"Expected application tables {sorted(expected_app_tables)}, "
            f"got {sorted(app_tables)}."
        )

    # 3. Verify all expected columns (order, PostgreSQL type, nullability, defaults).
    total_columns = 0
    for table_name in expected_app_tables:
        col_rows = conn.execute(
            text(
                "SELECT a.attname, "
                "       format_type(a.atttypid, a.atttypmod) AS pg_type, "
                "       NOT a.attnotnull AS is_nullable, "
                "       pg_get_expr(ad.adbin, ad.adrelid) AS col_default "
                "FROM pg_attribute a "
                "JOIN pg_class c ON c.oid = a.attrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum "
                "WHERE n.nspname = 'public' "
                "  AND c.relname = :table_name "
                "  AND a.attnum > 0 "
                "  AND NOT a.attisdropped "
                "ORDER BY a.attnum"
            ),
            {"table_name": table_name},
        ).all()
        actual_cols = [
            (r[0], r[1], bool(r[2]), _normalize_pg_default(r[3])) for r in col_rows
        ]
        expected_cols = expected_columns[table_name]
        if actual_cols != expected_cols:
            raise VerificationError(
                f"Column mismatch on '{table_name}'.\n"
                f"Expected: {expected_cols}\nActual:   {actual_cols}"
            )
        total_columns += len(actual_cols)

    if total_columns != expected_column_count:
        raise VerificationError(
            f"Expected {expected_column_count} columns total, got {total_columns}."
        )

    # 4. Verify all named constraints (PK, FK targets/order/RESTRICT, UNIQUE order, CHECKs).
    total_constraints = 0
    for table_name in expected_app_tables:
        con_rows = conn.execute(
            text(
                "SELECT c.conname, "
                "       c.contype, "
                "       c.confdeltype, "
                "       ref_rel.relname AS ref_table, "
                "       pg_get_constraintdef(c.oid) AS condef, "
                "       COALESCE(("
                "           SELECT array_agg(a.attname ORDER BY k.ord) "
                "           FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord) "
                "           JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum"
                "       ), ARRAY[]::text[]) AS local_cols, "
                "       COALESCE(("
                "           SELECT array_agg(ra.attname ORDER BY rk.ord) "
                "           FROM unnest(c.confkey) WITH ORDINALITY AS rk(attnum, ord) "
                "           JOIN pg_attribute ra ON ra.attrelid = c.confrelid AND ra.attnum = rk.attnum"
                "       ), ARRAY[]::text[]) AS ref_cols "
                "FROM pg_constraint c "
                "JOIN pg_class rel ON rel.oid = c.conrelid "
                "JOIN pg_namespace n ON n.oid = rel.relnamespace "
                "LEFT JOIN pg_class ref_rel ON ref_rel.oid = c.confrelid "
                "WHERE n.nspname = 'public' "
                "  AND rel.relname = :table_name "
                "  AND c.contype IN ('p', 'f', 'u', 'c') "
                "ORDER BY c.conname"
            ),
            {"table_name": table_name},
        ).all()

        actual_map = {
            r[0]: {
                "type": r[1],
                "delete_rule": r[2],
                "ref_table": r[3],
                "condef": r[4],
                "columns": list(r[5]),
                "ref_columns": list(r[6]),
            }
            for r in con_rows
        }
        expected_map = expected_constraints[table_name]
        if set(actual_map.keys()) != set(expected_map.keys()):
            raise VerificationError(
                f"Constraint set mismatch on '{table_name}'.\n"
                f"Expected: {sorted(expected_map.keys())}\n"
                f"Actual:   {sorted(actual_map.keys())}"
            )

        for con_name, expected_spec in expected_map.items():
            actual = actual_map[con_name]
            if actual["type"] != expected_spec["type"]:
                raise VerificationError(
                    f"Constraint '{con_name}' type mismatch: "
                    f"expected {expected_spec['type']!r}, got {actual['type']!r}."
                )
            if "columns" in expected_spec and actual["columns"] != expected_spec["columns"]:
                raise VerificationError(
                    f"Constraint '{con_name}' column order mismatch: "
                    f"expected {expected_spec['columns']}, got {actual['columns']}."
                )
            if expected_spec["type"] == "f":
                if actual["ref_table"] != expected_spec["ref_table"]:
                    raise VerificationError(
                        f"FK '{con_name}' target table mismatch: "
                        f"expected {expected_spec['ref_table']}, got {actual['ref_table']}."
                    )
                if actual["ref_columns"] != expected_spec["ref_columns"]:
                    raise VerificationError(
                        f"FK '{con_name}' target columns mismatch: "
                        f"expected {expected_spec['ref_columns']}, got {actual['ref_columns']}."
                    )
                if actual["delete_rule"] != expected_spec["delete_rule"]:
                    raise VerificationError(
                        f"FK '{con_name}' delete rule mismatch: "
                        f"expected {expected_spec['delete_rule']!r}, got {actual['delete_rule']!r}."
                    )
            if expected_spec["type"] == "c":
                condef = str(actual["condef"])
                tokens = expected_spec["tokens"]
                assert isinstance(tokens, tuple)
                for token in tokens:
                    if token not in condef:
                        raise VerificationError(
                            f"CHECK '{con_name}' missing token {token!r} in {condef!r}."
                        )

        total_constraints += len(actual_map)

    if total_constraints != expected_constraint_count:
        raise VerificationError(
            f"Expected {expected_constraint_count} named constraints total, "
            f"got {total_constraints}."
        )

    # 5. Verify indexes: separate alembic_version, PK/UNIQUE backing indexes, explicit indexes.
    idx_rows = conn.execute(
        text(
            "SELECT tbl.relname AS table_name, "
            "       idx.relname AS index_name, "
            "       i.indisunique, "
            "       con.conname AS backing_constraint, "
            "       pg_get_indexdef(i.indexrelid) AS indexdef, "
            "       pg_get_expr(i.indpred, i.indrelid) AS predicate, "
            "       COALESCE(("
            "           SELECT array_agg(a.attname ORDER BY k.ord) "
            "           FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord) "
            "           LEFT JOIN pg_attribute a "
            "             ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
            "           WHERE k.ord <= i.indnkeyatts"
            "       ), ARRAY[]::text[]) AS key_cols "
            "FROM pg_index i "
            "JOIN pg_class idx ON idx.oid = i.indexrelid "
            "JOIN pg_class tbl ON tbl.oid = i.indrelid "
            "JOIN pg_namespace n ON n.oid = tbl.relnamespace "
            "LEFT JOIN pg_constraint con ON con.conindid = i.indexrelid "
            "WHERE n.nspname = 'public' "
            "ORDER BY tbl.relname, idx.relname"
        )
    ).all()

    alembic_version_indexes: list[str] = []
    backing_indexes: set[str] = set()
    explicit_indexes: dict[str, dict[str, object]] = {}

    for tbl_name, idx_name, is_unique, backing_con, indexdef, pred, key_cols in idx_rows:
        if tbl_name == "alembic_version":
            alembic_version_indexes.append(idx_name)
            continue
        if backing_con is not None:
            backing_indexes.add(idx_name)
        else:
            explicit_indexes[idx_name] = {
                "table": tbl_name,
                "unique": bool(is_unique),
                "indexdef": indexdef,
                "predicate": _normalize_pg_predicate(pred),
                "columns": list(key_cols),
            }

    if alembic_version_indexes != ["alembic_version_pkc"]:
        raise VerificationError(
            f"Expected alembic_version index ['alembic_version_pkc'], "
            f"got {alembic_version_indexes}."
        )
    if backing_indexes != expected_backing_indexes:
        raise VerificationError(
            f"PK/UNIQUE backing index mismatch.\n"
            f"Expected: {sorted(expected_backing_indexes)}\n"
            f"Actual:   {sorted(backing_indexes)}"
        )
    if set(explicit_indexes.keys()) != set(expected_explicit_indexes.keys()):
        raise VerificationError(
            f"Explicit index mismatch.\n"
            f"Expected: {sorted(expected_explicit_indexes.keys())}\n"
            f"Actual:   {sorted(explicit_indexes.keys())}"
        )

    for idx_name, spec in expected_explicit_indexes.items():
        actual = explicit_indexes[idx_name]
        if actual["table"] != spec["table"]:
            raise VerificationError(
                f"Index '{idx_name}' table mismatch: expected {spec['table']}, "
                f"got {actual['table']}."
            )
        if actual["unique"] != spec["unique"]:
            raise VerificationError(
                f"Index '{idx_name}' uniqueness mismatch: expected {spec['unique']}, "
                f"got {actual['unique']}."
            )
        if "predicate_tokens" in spec:
            actual_pred = str(actual["predicate"] or "")
            tokens = spec["predicate_tokens"]
            assert isinstance(tokens, tuple)
            for token in tokens:
                if token not in actual_pred:
                    raise VerificationError(
                        f"Index '{idx_name}' predicate missing {token!r}: {actual_pred!r}."
                    )
        elif actual["predicate"] != spec["predicate"]:
            raise VerificationError(
                f"Index '{idx_name}' predicate mismatch: expected {spec['predicate']!r}, "
                f"got {actual['predicate']!r}."
            )
        if "columns" in spec and actual["columns"] != spec["columns"]:
            raise VerificationError(
                f"Index '{idx_name}' column order mismatch: expected {spec['columns']}, "
                f"got {actual['columns']}."
            )
        if "expression_contains" in spec:
            expr = str(spec["expression_contains"])
            if expr not in str(actual["indexdef"]).lower():
                raise VerificationError(
                    f"Index '{idx_name}' definition missing {expr!r}: "
                    f"{actual['indexdef']!r}."
                )


def verify_upgraded_schema(conn: Connection) -> None:
    """Introspect PostgreSQL catalogs to verify historical revision c6706b1eb6ae."""
    _verify_schema_snapshot(
        conn,
        expected_revision=EXPECTED_REVISION,
        expected_app_tables=EXPECTED_APP_TABLES,
        expected_columns=EXPECTED_COLUMNS,
        expected_column_count=34,
        expected_constraints=EXPECTED_CONSTRAINTS,
        expected_constraint_count=16,
        expected_backing_indexes=EXPECTED_BACKING_INDEXES,
        expected_explicit_indexes=EXPECTED_EXPLICIT_INDEXES,
    )


def _expect_pg_error(
    conn: Connection,
    sql: str,
    params: Mapping[str, object],
    *,
    expected_sqlstate: str,
    expected_constraint: str,
    case_name: str,
) -> None:
    """Execute SQL inside a SAVEPOINT and assert exact PostgreSQL SQLSTATE and constraint."""
    try:
        with conn.begin_nested():
            conn.execute(text(sql), params)
    except IntegrityError as exc:
        orig = exc.orig
        if not isinstance(orig, psycopg.errors.Error):
            raise VerificationError(
                f"Case '{case_name}' raised IntegrityError with unexpected driver error: "
                f"{type(orig).__name__}."
            ) from exc
        actual_sqlstate = orig.sqlstate
        actual_constraint = orig.diag.constraint_name
        if actual_sqlstate != expected_sqlstate:
            raise VerificationError(
                f"Case '{case_name}' expected SQLSTATE {expected_sqlstate}, "
                f"got {actual_sqlstate}."
            ) from exc
        if actual_constraint != expected_constraint:
            raise VerificationError(
                f"Case '{case_name}' expected constraint/index '{expected_constraint}', "
                f"got '{actual_constraint}'."
            ) from exc
        return

    raise VerificationError(
        f"Case '{case_name}' succeeded unexpectedly; expected SQLSTATE "
        f"{expected_sqlstate} on '{expected_constraint}'."
    )


def verify_runtime_constraints(engine: Engine) -> None:
    """Verify synthetic inserts, defaults, uniqueness, CHECKs, and RESTRICT deletes."""
    with engine.connect() as conn:
        outer_tx = conn.begin()
        try:
            # 1. Valid synthetic inserts & server defaults verification.
            user_row = conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES (:email, :password_hash) "
                    "RETURNING id, is_active, last_login_at, created_at, updated_at"
                ),
                {
                    "email": "ci-owner@example.invalid",
                    "password_hash": "synthetic-argon2id-hash-not-a-secret",
                },
            ).one()
            user_id, is_active, last_login_at, user_created, user_updated = user_row
            if not isinstance(user_id, uuid.UUID) or is_active is not True:
                raise VerificationError("users defaults (UUID/is_active) did not apply.")
            if last_login_at is not None or user_created is None or user_updated is None:
                raise VerificationError("users timestamp defaults did not apply.")

            ch1_row = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name) "
                    "VALUES (:owner_id, :slug, :display_name) "
                    "RETURNING id, status, created_at, updated_at"
                ),
                {
                    "owner_id": user_id,
                    "slug": "twistloop",
                    "display_name": "TwistLoop",
                },
            ).one()
            ch1_id, ch1_status, ch1_created, ch1_updated = ch1_row
            if ch1_status != "draft" or ch1_created is None or ch1_updated is None:
                raise VerificationError("channels defaults did not apply.")

            # Second channel (for cross-channel social_accounts uniqueness & RESTRICT tests).
            ch2_id = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name, status) "
                    "VALUES (:owner_id, :slug, :display_name, 'active') RETURNING id"
                ),
                {
                    "owner_id": user_id,
                    "slug": "second-brand",
                    "display_name": "Second Brand",
                },
            ).scalar_one()

            # Third channel (settings-only) to test channels RESTRICT via channel_settings.
            ch3_id = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name) "
                    "VALUES (:owner_id, :slug, :display_name) RETURNING id"
                ),
                {
                    "owner_id": user_id,
                    "slug": "settings-only-brand",
                    "display_name": "Settings Only",
                },
            ).scalar_one()

            # Insert channel_settings on ch1 and ch3.
            settings_row = conn.execute(
                text(
                    "INSERT INTO channel_settings (channel_id, categories, time_windows) "
                    "VALUES (:channel_id, :categories, CAST(:time_windows AS jsonb)) "
                    "RETURNING language, timezone, daily_target, retention_hours, auto_publish"
                ),
                {
                    "channel_id": ch1_id,
                    "categories": [
                        "Interesting facts and mysteries",
                        "Technology and AI trends",
                    ],
                    "time_windows": '[{"start": "09:00", "end": "11:00"}]',
                },
            ).one()
            if settings_row != ("en", "Asia/Colombo", 2, 24, True):
                raise VerificationError(
                    f"channel_settings defaults mismatch: {settings_row!r}."
                )

            conn.execute(
                text(
                    "INSERT INTO channel_settings (channel_id, categories, time_windows) "
                    "VALUES (:channel_id, :categories, CAST(:time_windows AS jsonb))"
                ),
                {
                    "channel_id": ch3_id,
                    "categories": ["What-if scenarios"],
                    "time_windows": '[{"start": "18:00", "end": "20:00"}]',
                },
            )

            # Insert active social account on ch1 (youtube) and ch2 (facebook).
            sa1_row = conn.execute(
                text(
                    "INSERT INTO social_accounts "
                    "(channel_id, platform, external_account_id, display_name, credential_ref) "
                    "VALUES (:channel_id, 'youtube', 'UC_SYNTH_001', 'TwistLoop YT', 'vault://ci/yt-1') "
                    "RETURNING id, status, token_expires_at"
                ),
                {"channel_id": ch1_id},
            ).one()
            if not isinstance(sa1_row[0], uuid.UUID) or sa1_row[1] != "active" or sa1_row[2] is not None:
                raise VerificationError(
                    f"social_accounts defaults mismatch: {sa1_row!r}."
                )

            conn.execute(
                text(
                    "INSERT INTO social_accounts "
                    "(channel_id, platform, external_account_id, display_name, credential_ref) "
                    "VALUES (:channel_id, 'facebook', 'FB_SYNTH_001', 'Second FB', 'vault://ci/fb-1')"
                ),
                {"channel_id": ch2_id},
            )

            # 2. Disconnected account on SAME (channel_id, platform) must coexist with active.
            conn.execute(
                text(
                    "INSERT INTO social_accounts "
                    "(channel_id, platform, external_account_id, display_name, credential_ref, status) "
                    "VALUES (:channel_id, 'youtube', 'UC_SYNTH_OLD_001', 'Old YT', 'vault://ci/yt-old', 'disconnected')"
                ),
                {"channel_id": ch1_id},
            )

            # 3. Uniqueness & partial/expression index rejections (SQLSTATE 23505).
            _expect_pg_error(
                conn,
                "INSERT INTO users (email, password_hash) VALUES (:email, :pw)",
                {"email": "CI-Owner@Example.Invalid", "pw": "synthetic-hash-2"},
                expected_sqlstate="23505",
                expected_constraint="ux_users_email_lower",
                case_name="case-insensitive email collision",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO channels (owner_id, slug, display_name) "
                "VALUES (:owner_id, 'twistloop', 'Duplicate')",
                {"owner_id": user_id},
                expected_sqlstate="23505",
                expected_constraint="uq_channels_slug",
                case_name="duplicate channel slug",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO social_accounts "
                "(channel_id, platform, external_account_id, display_name, credential_ref) "
                "VALUES (:channel_id, 'youtube', 'UC_SYNTH_001', 'Dup Ext ID', 'vault://ci/dup')",
                {"channel_id": ch2_id},
                expected_sqlstate="23505",
                expected_constraint="uq_social_accounts_platform_external_account_id",
                case_name="duplicate platform/external_account_id",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO social_accounts "
                "(channel_id, platform, external_account_id, display_name, credential_ref, status) "
                "VALUES (:channel_id, 'youtube', 'UC_SYNTH_DIFF_002', 'Second Active YT', 'vault://ci/yt-2', 'active')",
                {"channel_id": ch1_id},
                expected_sqlstate="23505",
                expected_constraint="ux_social_accounts_channel_id_platform_active",
                case_name="second active social account on same channel/platform with different external ID",
            )

            # 4. CHECK constraint rejections (SQLSTATE 23514).
            _expect_pg_error(
                conn,
                "INSERT INTO channels (owner_id, slug, display_name, status) "
                "VALUES (:owner_id, 'bad-status', 'Bad Status', 'live')",
                {"owner_id": user_id},
                expected_sqlstate="23514",
                expected_constraint="ck_channels_status",
                case_name="invalid channel status",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO social_accounts "
                "(channel_id, platform, external_account_id, display_name, credential_ref) "
                "VALUES (:channel_id, 'tiktok', 'TT_001', 'Bad Platform', 'vault://ci/tt')",
                {"channel_id": ch1_id},
                expected_sqlstate="23514",
                expected_constraint="ck_social_accounts_platform",
                case_name="invalid social platform",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO social_accounts "
                "(channel_id, platform, external_account_id, display_name, credential_ref, status) "
                "VALUES (:channel_id, 'facebook', 'FB_BAD_STAT', 'Bad Status', 'vault://ci/fb-bad', 'expired')",
                {"channel_id": ch1_id},
                expected_sqlstate="23514",
                expected_constraint="ck_social_accounts_status",
                case_name="invalid social account status",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO channel_settings (channel_id, categories, time_windows, daily_target) "
                "VALUES (:channel_id, :categories, CAST(:tw AS jsonb), 0)",
                {
                    "channel_id": ch2_id,
                    "categories": ["What-if scenarios"],
                    "tw": "[]",
                },
                expected_sqlstate="23514",
                expected_constraint="ck_channel_settings_daily_target_positive",
                case_name="daily_target = 0",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO channel_settings (channel_id, categories, time_windows, retention_hours) "
                "VALUES (:channel_id, :categories, CAST(:tw AS jsonb), -1)",
                {
                    "channel_id": ch2_id,
                    "categories": ["What-if scenarios"],
                    "tw": "[]",
                },
                expected_sqlstate="23514",
                expected_constraint="ck_channel_settings_retention_hours_non_negative",
                case_name="negative retention_hours",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO channel_settings (channel_id, categories, time_windows) "
                "VALUES (:channel_id, ARRAY[]::text[], CAST(:tw AS jsonb))",
                {"channel_id": ch2_id, "tw": "[]"},
                expected_sqlstate="23514",
                expected_constraint="ck_channel_settings_categories_non_empty",
                case_name="empty categories array",
            )

            # 5. Foreign key orphan rejections & ON DELETE RESTRICT (SQLSTATE 23503).
            missing_uuid = uuid.uuid4()
            _expect_pg_error(
                conn,
                "INSERT INTO channels (owner_id, slug, display_name) "
                "VALUES (:owner_id, 'orphan-ch', 'Orphan')",
                {"owner_id": missing_uuid},
                expected_sqlstate="23503",
                expected_constraint="fk_channels_owner_id_users",
                case_name="orphan channels.owner_id",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO channel_settings (channel_id, categories, time_windows) "
                "VALUES (:channel_id, :categories, CAST(:tw AS jsonb))",
                {
                    "channel_id": missing_uuid,
                    "categories": ["What-if scenarios"],
                    "tw": "[]",
                },
                expected_sqlstate="23503",
                expected_constraint="fk_channel_settings_channel_id_channels",
                case_name="orphan channel_settings.channel_id",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO social_accounts "
                "(channel_id, platform, external_account_id, display_name, credential_ref) "
                "VALUES (:channel_id, 'youtube', 'UC_ORPHAN', 'Orphan SA', 'vault://ci/orphan')",
                {"channel_id": missing_uuid},
                expected_sqlstate="23503",
                expected_constraint="fk_social_accounts_channel_id_channels",
                case_name="orphan social_accounts.channel_id",
            )
            _expect_pg_error(
                conn,
                "DELETE FROM users WHERE id = :user_id",
                {"user_id": user_id},
                expected_sqlstate="23503",
                expected_constraint="fk_channels_owner_id_users",
                case_name="restricted delete on users referenced by channels",
            )
            _expect_pg_error(
                conn,
                "DELETE FROM channels WHERE id = :channel_id",
                {"channel_id": ch3_id},
                expected_sqlstate="23503",
                expected_constraint="fk_channel_settings_channel_id_channels",
                case_name="restricted delete on channels referenced by channel_settings",
            )
            _expect_pg_error(
                conn,
                "DELETE FROM channels WHERE id = :channel_id",
                {"channel_id": ch2_id},
                expected_sqlstate="23503",
                expected_constraint="fk_social_accounts_channel_id_channels",
                case_name="restricted delete on channels referenced by social_accounts",
            )
        finally:
            outer_tx.rollback()

    # Confirm rollback left zero synthetic rows behind.
    with engine.connect() as conn:
        for table_name in EXPECTED_APP_TABLES:
            count = conn.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar_one()
            if count != 0:
                raise VerificationError(
                    f"Expected 0 rows in '{table_name}' after rollback, found {count}."
                )


def verify_downgraded_schema(conn: Connection) -> None:
    """Confirm downgrade to base removed all app tables/indexes and cleared alembic_version."""
    tables = {
        r[0]
        for r in conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        ).all()
    }
    remaining_app_tables = tables - {"alembic_version"}
    if remaining_app_tables:
        raise VerificationError(
            f"Application tables still exist after downgrade: {sorted(remaining_app_tables)}."
        )

    indexes = {
        r[0]
        for r in conn.execute(
            text(
                "SELECT indexname FROM pg_indexes "
                "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
            )
        ).all()
    }
    if indexes:
        raise VerificationError(
            f"Application indexes still exist after downgrade: {sorted(indexes)}."
        )

    if "alembic_version" in tables:
        version_rows = conn.execute(
            text("SELECT version_num FROM alembic_version")
        ).all()
        if version_rows:
            raise VerificationError(
                f"Expected empty alembic_version after downgrade, found {version_rows!r}."
            )


def verify_auth_schema(conn: Connection) -> None:
    """Introspect PostgreSQL catalogs to verify revision 41b22b63caf2 (10 tables)."""
    _verify_schema_snapshot(
        conn,
        expected_revision=EXPECTED_AUTH_REVISION,
        expected_app_tables=EXPECTED_AUTH_APP_TABLES,
        expected_columns=EXPECTED_AUTH_COLUMNS,
        expected_column_count=96,
        expected_constraints=EXPECTED_AUTH_CONSTRAINTS,
        expected_constraint_count=62,
        expected_backing_indexes=EXPECTED_AUTH_BACKING_INDEXES,
        expected_explicit_indexes=EXPECTED_AUTH_EXPLICIT_INDEXES,
    )


def verify_channel_schema(conn: Connection) -> None:
    """Introspect PostgreSQL catalogs to verify revision 7e3c9b4d1a2f (11 tables)."""
    _verify_schema_snapshot(
        conn,
        expected_revision=EXPECTED_CHANNEL_REVISION,
        expected_app_tables=EXPECTED_CHANNEL_APP_TABLES,
        expected_columns=EXPECTED_CHANNEL_COLUMNS,
        expected_column_count=129,
        expected_constraints=EXPECTED_CHANNEL_CONSTRAINTS,
        expected_constraint_count=85,
        expected_backing_indexes=EXPECTED_CHANNEL_BACKING_INDEXES,
        expected_explicit_indexes=EXPECTED_CHANNEL_EXPLICIT_INDEXES,
    )


def verify_job_queue_schema(conn: Connection) -> None:
    """Introspect PostgreSQL catalogs to verify revision 9f4a2c8e6b1d (14 tables)."""
    _verify_schema_snapshot(
        conn,
        expected_revision=EXPECTED_JOB_QUEUE_REVISION,
        expected_app_tables=EXPECTED_JOB_QUEUE_APP_TABLES,
        expected_columns=EXPECTED_JOB_QUEUE_COLUMNS,
        expected_column_count=188,
        expected_constraints=EXPECTED_JOB_QUEUE_CONSTRAINTS,
        expected_constraint_count=141,
        expected_backing_indexes=EXPECTED_JOB_QUEUE_BACKING_INDEXES,
        expected_explicit_indexes=EXPECTED_JOB_QUEUE_EXPLICIT_INDEXES,
    )


def verify_head_schema(conn: Connection) -> None:
    """Introspect PostgreSQL catalogs to verify head revision c3d8e1f4a7b2 (19 tables)."""
    _verify_schema_snapshot(
        conn,
        expected_revision=EXPECTED_HEAD_REVISION,
        expected_app_tables=EXPECTED_HEAD_APP_TABLES,
        expected_columns=EXPECTED_HEAD_COLUMNS,
        expected_column_count=304,
        expected_constraints=EXPECTED_HEAD_CONSTRAINTS,
        expected_constraint_count=246,
        expected_backing_indexes=EXPECTED_HEAD_BACKING_INDEXES,
        expected_explicit_indexes=EXPECTED_HEAD_EXPLICIT_INDEXES,
    )


def verify_multi_user_precheck(
    engine: Engine,
    alembic_env: Mapping[str, str],
    *,
    password_to_redact: str,
) -> None:
    """Verify 41b22b63caf2 safely rejects a multi-user database without modifying rows."""
    email_1 = "ci-precheck-1@example.invalid"
    email_2 = "ci-precheck-2@example.invalid"
    inserted_ids: list[uuid.UUID] = []
    with engine.begin() as conn:
        inserted_ids = [
            row[0]
            for row in conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES (:e1, 'h1'), (:e2, 'h2') RETURNING id"
                ),
                {"e1": email_1, "e2": email_2},
            ).all()
        ]
    if len(inserted_ids) != 2:
        raise VerificationError(
            f"Expected 2 synthetic user IDs from precheck fixture insert, got {len(inserted_ids)}."
        )

    scoped_count_stmt = text(
        "SELECT COUNT(*) FROM users WHERE id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    scoped_delete_stmt = text(
        "DELETE FROM users WHERE id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))

    try:
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND_DIR,
            env=dict(alembic_env),
            capture_output=True,
            text=True,
            check=False,
        )
        combined = _redact(f"{result.stdout}\n{result.stderr}", password_to_redact)
        if result.returncode == 0:
            raise VerificationError(
                "Expected upgrade head to fail when users already contains 2 rows."
            )
        if "ux_users_single_admin" not in combined or "existing user data was not modified" not in combined:
            raise VerificationError(
                "Multi-user migration precheck did not emit the expected sanitized error.\n"
                f"Output:\n{combined}"
            )
        if email_1 in combined or email_2 in combined:
            raise VerificationError(
                "Multi-user migration precheck leaked user email addresses into error output."
            )

        with engine.connect() as conn:
            remaining_count = conn.execute(
                scoped_count_stmt, {"ids": inserted_ids}
            ).scalar_one()
            if remaining_count != 2:
                raise VerificationError(
                    f"Expected multi-user precheck failure to preserve 2 synthetic user rows, found {remaining_count}."
                )
            versions = [
                r[0]
                for r in conn.execute(text("SELECT version_num FROM alembic_version")).all()
            ]
            if versions != [EXPECTED_REVISION]:
                raise VerificationError(
                    f"Expected alembic_version to remain [{EXPECTED_REVISION!r}] after precheck failure, got {versions!r}."
                )
    finally:
        if inserted_ids:
            with engine.begin() as conn:
                conn.execute(scoped_delete_stmt, {"ids": inserted_ids})


def verify_head_runtime_constraints(engine: Engine) -> None:
    """Verify single-admin enforcement, TOTP ORM flushes, enrollment bindings, and partial uniques.

    Each negative assertion is ordered so that it violates exactly one database
    constraint (avoiding overlapping partial-unique vs CHECK/FK collisions).
    """
    now = datetime.now(UTC)
    with engine.connect() as conn:
        outer_tx = conn.begin()
        try:
            with Session(bind=conn, autoflush=False, expire_on_commit=False) as session:
                # 1. Insert single administrator & challenges via ORM (0 TOTP credentials exist yet).
                user = User(
                    email="ci-admin-1@example.invalid",
                    password_hash="synthetic-argon2id-hash-1",
                )
                challenge_1 = AuthChallenge(
                    user=user,
                    token_digest="ci-challenge-digest-001",
                    purpose=AuthChallengePurpose.MFA_ENROLL.value,
                    device_label="CI Desktop",
                    expires_at=now + timedelta(minutes=5),
                )
                challenge_2 = AuthChallenge(
                    user=user,
                    token_digest="ci-challenge-digest-002",
                    purpose=AuthChallengePurpose.MFA_ENROLL.value,
                    device_label="CI Mobile",
                    expires_at=now + timedelta(minutes=5),
                )
                session.add_all([user, challenge_1, challenge_2])
                session.flush()
                user_id = user.id

                # 2. Single-admin expression unique index rejects a second user.
                _expect_pg_error(
                    conn,
                    "INSERT INTO users (email, password_hash) VALUES (:email, :pw)",
                    {"email": "ci-admin-2@example.invalid", "pw": "synthetic-hash-2"},
                    expected_sqlstate="23505",
                    expected_constraint="ux_users_single_admin",
                    case_name="second administrator rejected by ux_users_single_admin",
                )

                # 3. Pre-enrollment isolated negative checks (0 pending and 0 active TOTP rows exist).
                #    Each insert below violates strictly one constraint without colliding with
                #    ux_auth_totp_credentials_user_pending or ux_auth_totp_credentials_user_active.
                _expect_pg_error(
                    conn,
                    "INSERT INTO auth_totp_credentials "
                    "(user_id, enrollment_challenge_id, secret_ciphertext, key_version, status) "
                    "VALUES (:u, NULL, 'ci-cipher-null-pending', 'v1', 'pending')",
                    {"u": user_id},
                    expected_sqlstate="23514",
                    expected_constraint="ck_auth_totp_credentials_pending_requires_challenge",
                    case_name="pending TOTP without enrollment_challenge_id rejected",
                )
                _expect_pg_error(
                    conn,
                    "INSERT INTO auth_totp_credentials "
                    "(user_id, enrollment_challenge_id, secret_ciphertext, key_version, status) "
                    "VALUES (:u, :missing_c, 'ci-cipher-orphan-pending', 'v1', 'pending')",
                    {"u": user_id, "missing_c": uuid.uuid4()},
                    expected_sqlstate="23503",
                    expected_constraint="fk_auth_totp_credentials_enrollment_challenge",
                    case_name="pending TOTP with unrelated/non-existent challenge rejected",
                )
                _expect_pg_error(
                    conn,
                    "INSERT INTO auth_totp_credentials "
                    "(user_id, enrollment_challenge_id, secret_ciphertext, key_version, status, confirmed_at) "
                    "VALUES (:u, :c, 'ci-cipher-active-bound', 'v1', 'active', :confirmed_at)",
                    {"u": user_id, "c": challenge_2.id, "confirmed_at": now},
                    expected_sqlstate="23514",
                    expected_constraint="ck_auth_totp_credentials_pending_requires_challenge",
                    case_name="active TOTP with non-null enrollment_challenge_id rejected",
                )

                # 4. Successful pending TOTP enrollment binding via ORM.
                cred_1 = AuthTotpCredential(
                    user=user,
                    enrollment_challenge=challenge_1,
                    secret_ciphertext="ci-synthetic-aead-ciphertext-1",
                    key_version="v1",
                    algorithm=TotpAlgorithm.SHA1.value,
                    digits=6,
                    period_seconds=30,
                    status=TotpCredentialStatus.PENDING.value,
                )
                session.add(cred_1)
                session.flush()

                if cred_1.user_id != user_id or cred_1.enrollment_challenge_id != challenge_1.id:
                    raise VerificationError(
                        "Pending TOTP credential did not persist expected user_id and challenge binding."
                    )

                # 5. Partial unique index rejects second pending TOTP (valid FK & CHECK; sole violation is 23505).
                _expect_pg_error(
                    conn,
                    "INSERT INTO auth_totp_credentials "
                    "(user_id, enrollment_challenge_id, secret_ciphertext, key_version, status) "
                    "VALUES (:u, :c, 'ci-cipher-dup-pending', 'v1', 'pending')",
                    {"u": user_id, "c": challenge_2.id},
                    expected_sqlstate="23505",
                    expected_constraint="ux_auth_totp_credentials_user_pending",
                    case_name="second pending TOTP credential rejected",
                )

                # 6. Pending -> active ORM flush clears enrollment_challenge while preserving user_id.
                cred_1.status = TotpCredentialStatus.ACTIVE.value
                cred_1.confirmed_at = now
                cred_1.last_used_step = 59000000
                cred_1.enrollment_challenge = None
                session.flush()

                persisted_active = conn.execute(
                    select(
                        AuthTotpCredential.user_id,
                        AuthTotpCredential.status,
                        AuthTotpCredential.enrollment_challenge_id,
                    ).where(AuthTotpCredential.id == cred_1.id)
                ).one()
                if persisted_active != (user_id, "active", None):
                    raise VerificationError(
                        f"Pending->active ORM flush persisted unexpected row: {persisted_active!r}."
                    )

                # 7. Partial unique index rejects second active TOTP (valid CHECK; sole violation is 23505).
                _expect_pg_error(
                    conn,
                    "INSERT INTO auth_totp_credentials "
                    "(user_id, enrollment_challenge_id, secret_ciphertext, key_version, status, confirmed_at) "
                    "VALUES (:u, NULL, 'ci-cipher-dup-active', 'v1', 'active', :confirmed_at)",
                    {"u": user_id, "confirmed_at": now},
                    expected_sqlstate="23505",
                    expected_constraint="ux_auth_totp_credentials_user_active",
                    case_name="second active TOTP credential rejected",
                )

                # 8. Pending -> disabled ORM flush via inverse side clears binding & preserves user_id.
                cred_2 = AuthTotpCredential(
                    user=user,
                    enrollment_challenge=challenge_2,
                    secret_ciphertext="ci-synthetic-aead-ciphertext-2",
                    key_version="v1",
                    algorithm=TotpAlgorithm.SHA1.value,
                    digits=6,
                    period_seconds=30,
                    status=TotpCredentialStatus.PENDING.value,
                )
                session.add(cred_2)
                session.flush()

                cred_2.status = TotpCredentialStatus.DISABLED.value
                cred_2.disabled_at = now
                challenge_2.pending_totp_credential = None
                session.flush()

                persisted_disabled = conn.execute(
                    select(
                        AuthTotpCredential.user_id,
                        AuthTotpCredential.status,
                        AuthTotpCredential.enrollment_challenge_id,
                    ).where(AuthTotpCredential.id == cred_2.id)
                ).one()
                if persisted_disabled != (user_id, "disabled", None):
                    raise VerificationError(
                        f"Pending->disabled ORM flush persisted unexpected row: {persisted_disabled!r}."
                    )
        finally:
            outer_tx.rollback()

    # Confirm rollback left zero synthetic rows behind across all 10 tables.
    with engine.connect() as conn:
        for table_name in EXPECTED_HEAD_APP_TABLES:
            count = conn.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar_one()
            if count != 0:
                raise VerificationError(
                    f"Expected 0 rows in '{table_name}' after head runtime rollback, found {count}."
                )


def verify_channel_legacy_upgrade_and_preflight(
    engine: Engine,
    alembic_env: Mapping[str, str],
    *,
    password_to_redact: str,
) -> None:
    """Verify 7e3c9b4d1a2f preflight rejects invalid slugs and upgrades populated legacy data safely."""
    # Phase A: Invalid legacy slug fails preflight without mutating rows or alembic_version.
    user_id_bad: uuid.UUID | None = None
    channel_id_bad: uuid.UUID | None = None
    try:
        with engine.begin() as conn:
            user_id_bad = conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('ci-legacy-bad@example.invalid', 'h-bad') RETURNING id"
                )
            ).scalar_one()
            channel_id_bad = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name, status) "
                    "VALUES (:u, 'BadLegacySlug', 'Bad Slug Channel', 'draft') RETURNING id"
                ),
                {"u": user_id_bad},
            ).scalar_one()

        bad_res = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND_DIR,
            env=dict(alembic_env),
            capture_output=True,
            text=True,
            check=False,
        )
        bad_out = _redact(f"{bad_res.stdout}\n{bad_res.stderr}", password_to_redact)
        if bad_res.returncode == 0:
            raise VerificationError(
                "Expected upgrade head to fail preflight on non-normalized legacy channel slug."
            )
        if "ck_channels_slug_format" not in bad_out:
            raise VerificationError(
                f"Preflight failure did not reference ck_channels_slug_format.\nOutput:\n{bad_out}"
            )
        with engine.connect() as conn:
            slug_after = conn.execute(
                text("SELECT slug FROM channels WHERE id = :cid"),
                {"cid": channel_id_bad},
            ).scalar_one()
            if slug_after != "BadLegacySlug":
                raise VerificationError("Preflight modified existing channel slug unexpectedly.")
            versions = [
                r[0]
                for r in conn.execute(text("SELECT version_num FROM alembic_version")).all()
            ]
            if versions != [EXPECTED_AUTH_REVISION]:
                raise VerificationError(
                    f"Expected alembic_version to stay at {EXPECTED_AUTH_REVISION}, got {versions!r}."
                )
    finally:
        with engine.begin() as conn:
            if channel_id_bad is not None:
                conn.execute(text("DELETE FROM channels WHERE id = :cid"), {"cid": channel_id_bad})
            if user_id_bad is not None:
                conn.execute(text("DELETE FROM users WHERE id = :uid"), {"uid": user_id_bad})

    # Phase B: Populated valid legacy 41b22b63caf2 rows upgrade cleanly preserving legacy values.
    legacy_user_id: uuid.UUID | None = None
    legacy_channel_id: uuid.UUID | None = None
    legacy_account_id: uuid.UUID | None = None
    try:
        with engine.begin() as conn:
            legacy_user_id = conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('ci-legacy-ok@example.invalid', 'h-ok') RETURNING id"
                )
            ).scalar_one()
            legacy_channel_id = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name, status) "
                    "VALUES (:u, 'legacy-twistloop', 'Legacy TwistLoop', 'active') RETURNING id"
                ),
                {"u": legacy_user_id},
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO channel_settings "
                    "(channel_id, language, timezone, categories, daily_target, time_windows, retention_hours, auto_publish) "
                    "VALUES (:c, 'en', 'America/New_York', ARRAY['comedy_memes']::text[], 5, "
                    "'[{\"start\": \"09:00\", \"end\": \"11:00\"}]'::jsonb, 48, true)"
                ),
                {"c": legacy_channel_id},
            )
            legacy_account_id = conn.execute(
                text(
                    "INSERT INTO social_accounts "
                    "(channel_id, platform, external_account_id, display_name, credential_ref, status) "
                    "VALUES (:c, 'youtube', 'UC_LEGACY_123', 'Legacy YT', 'vault://ci/legacy-yt', 'active') "
                    "RETURNING id"
                ),
                {"c": legacy_channel_id},
            ).scalar_one()

        run_alembic(
            ["upgrade", EXPECTED_CHANNEL_REVISION],
            alembic_env,
            password_to_redact=password_to_redact,
        )

        with engine.connect() as conn:
            ch_legacy = conn.execute(
                text(
                    "SELECT status, created_at, activated_at, paused_at, archived_at "
                    "FROM channels WHERE id = :c"
                ),
                {"c": legacy_channel_id},
            ).one()
            if ch_legacy[0] != "active" or ch_legacy[2] != ch_legacy[1]:
                raise VerificationError(
                    f"Legacy active channel did not backfill activated_at from created_at: {ch_legacy!r}."
                )

            row = conn.execute(
                text(
                    "SELECT auto_publish, automation_mode, auto_generate, require_manual_review, "
                    "daily_target, daily_generation_limit, time_windows::text, target_regions "
                    "FROM channel_settings WHERE channel_id = :c"
                ),
                {"c": legacy_channel_id},
            ).one()
            (
                auto_publish,
                automation_mode,
                auto_generate,
                require_manual_review,
                daily_target,
                daily_generation_limit,
                time_windows_text,
                target_regions,
            ) = row
            if (
                auto_publish is not True
                or automation_mode != "manual"
                or auto_generate is not False
                or require_manual_review is not True
                or daily_target != 5
                or daily_generation_limit != 5
                or "09:00" not in time_windows_text
                or target_regions != ["US"]
            ):
                raise VerificationError(
                    f"Legacy channel_settings migration preserved unexpected values: {row!r}."
                )
    finally:
        with engine.begin() as conn:
            if legacy_account_id is not None:
                conn.execute(
                    text("DELETE FROM social_accounts WHERE id = :aid"),
                    {"aid": legacy_account_id},
                )
            if legacy_channel_id is not None:
                conn.execute(
                    text("DELETE FROM channel_settings WHERE channel_id = :cid"),
                    {"cid": legacy_channel_id},
                )
                conn.execute(
                    text("DELETE FROM channels WHERE id = :cid"),
                    {"cid": legacy_channel_id},
                )
            if legacy_user_id is not None:
                conn.execute(
                    text("DELETE FROM users WHERE id = :uid"),
                    {"uid": legacy_user_id},
                )


def verify_channel_head_runtime_constraints(engine: Engine) -> None:
    """Verify Milestone 04 channel, settings, schedule slot, and social account constraints."""
    with engine.connect() as conn:
        outer_tx = conn.begin()
        try:
            user_id = conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('ci-ch-owner@example.invalid', 'h-ch') RETURNING id"
                )
            ).scalar_one()

            # 1. Safe channel defaults + case-insensitive slug uniqueness + slug format.
            ch_row = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name) "
                    "VALUES (:u, 'twistloop-main', 'TwistLoop Main') "
                    "RETURNING id, status, version, branding_config::text"
                ),
                {"u": user_id},
            ).one()
            ch_id, ch_status, ch_version, ch_brand = ch_row
            if ch_status != "draft" or ch_version != 1 or ch_brand != "{}":
                raise VerificationError(f"Unexpected channels defaults: {ch_row!r}.")

            _expect_pg_error(
                conn,
                "INSERT INTO channels (owner_id, slug, display_name) "
                "VALUES (:u, 'Bad_Slug!', 'Bad')",
                {"u": user_id},
                expected_sqlstate="23514",
                expected_constraint="ck_channels_slug_format",
                case_name="invalid channel slug rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO channels (owner_id, slug, display_name, status) "
                "VALUES (:u, 'active-no-ts', 'Active No TS', 'active')",
                {"u": user_id},
                expected_sqlstate="23514",
                expected_constraint="ck_channels_active_requires_activated_at",
                case_name="active channel without activated_at rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO channels (owner_id, slug, display_name) "
                "VALUES (:u, 'twistloop-main', 'Dup')",
                {"u": user_id},
                expected_sqlstate="23505",
                expected_constraint="uq_channels_slug",
                case_name="duplicate channel slug rejected",
            )

            # 2. Safe channel_settings defaults + duration/quota/niche bounds.
            cs_row = conn.execute(
                text(
                    "INSERT INTO channel_settings (channel_id, categories) "
                    "VALUES (:c, ARRAY['comedy_memes', 'deep_sea_mysteries']::text[]) "
                    "RETURNING daily_target, daily_generation_limit, automation_mode, "
                    "auto_generate, auto_publish, require_manual_review, "
                    "schedule_optimization_enabled, min_duration_seconds, "
                    "target_duration_seconds, max_duration_seconds, version"
                ),
                {"c": ch_id},
            ).one()
            if cs_row != (2, 3, "manual", False, False, True, False, 20, 35, 55, 1):
                raise VerificationError(f"Unexpected safe channel_settings defaults: {cs_row!r}.")

            _expect_pg_error(
                conn,
                "UPDATE channel_settings SET daily_generation_limit = 1 WHERE channel_id = :c",
                {"c": ch_id},
                expected_sqlstate="23514",
                expected_constraint="ck_channel_settings_daily_generation_limit_bounds",
                case_name="daily_generation_limit < daily_target rejected",
            )
            _expect_pg_error(
                conn,
                "UPDATE channel_settings SET min_duration_seconds = 40, target_duration_seconds = 30 "
                "WHERE channel_id = :c",
                {"c": ch_id},
                expected_sqlstate="23514",
                expected_constraint="ck_channel_settings_duration_bounds",
                case_name="invalid duration ordering rejected",
            )
            _expect_pg_error(
                conn,
                "UPDATE channel_settings SET custom_niches = '{}'::jsonb WHERE channel_id = :c",
                {"c": ch_id},
                expected_sqlstate="23514",
                expected_constraint="ck_channel_settings_custom_niches_is_array",
                case_name="non-array custom_niches rejected",
            )

            # 3. channel_schedule_slots uniqueness, day/source checks, and RESTRICT FK.
            conn.execute(
                text(
                    "INSERT INTO channel_schedule_slots "
                    "(channel_id, day_of_week, slot_time_local, source) "
                    "VALUES (:c, 0, '12:00:00', 'manual'), "
                    "       (:c, 2, '18:30:00', 'analytics_suggested')"
                ),
                {"c": ch_id},
            )
            _expect_pg_error(
                conn,
                "INSERT INTO channel_schedule_slots (channel_id, day_of_week, slot_time_local) "
                "VALUES (:c, 0, '12:00:00')",
                {"c": ch_id},
                expected_sqlstate="23505",
                expected_constraint="uq_channel_schedule_slots_channel_day_time",
                case_name="duplicate schedule slot rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO channel_schedule_slots (channel_id, day_of_week, slot_time_local) "
                "VALUES (:c, 7, '12:00:00')",
                {"c": ch_id},
                expected_sqlstate="23514",
                expected_constraint="ck_channel_schedule_slots_day_of_week",
                case_name="out-of-range day_of_week rejected",
            )

            # 4. social_accounts: pending NULL credentials allowed, active requires credentials,
            # extensible platform allowed, duplicate active prevented.
            pending_yt = conn.execute(
                text(
                    "INSERT INTO social_accounts (channel_id, platform, display_name) "
                    "VALUES (:c, 'youtube', 'Pending YT') RETURNING id, status, version"
                ),
                {"c": ch_id},
            ).one()
            if pending_yt[1] != "pending" or pending_yt[2] != 1:
                raise VerificationError(f"Unexpected pending social_account defaults: {pending_yt!r}.")

            # Second pending row with NULL external_account_id on another extensible platform succeeds.
            conn.execute(
                text(
                    "INSERT INTO social_accounts (channel_id, platform, display_name) "
                    "VALUES (:c, 'tiktok', 'Future TikTok')"
                ),
                {"c": ch_id},
            )

            _expect_pg_error(
                conn,
                "INSERT INTO social_accounts (channel_id, platform, display_name, status) "
                "VALUES (:c, 'facebook', 'Bad Active FB', 'active')",
                {"c": ch_id},
                expected_sqlstate="23514",
                expected_constraint="ck_social_accounts_active_requires_credentials",
                case_name="active social_account without credentials rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO social_accounts (channel_id, platform, display_name) "
                "VALUES (:c, 'BadPlatform!', 'Bad Platform')",
                {"c": ch_id},
                expected_sqlstate="23514",
                expected_constraint="ck_social_accounts_platform",
                case_name="invalid platform slug rejected",
            )

            conn.execute(
                text(
                    "INSERT INTO social_accounts "
                    "(channel_id, platform, external_account_id, display_name, credential_ref, status) "
                    "VALUES (:c, 'facebook', 'FB_CI_1', 'Active FB', 'vault://ci/fb-1', 'active')"
                ),
                {"c": ch_id},
            )
            _expect_pg_error(
                conn,
                "INSERT INTO social_accounts "
                "(channel_id, platform, external_account_id, display_name, credential_ref, status) "
                "VALUES (:c, 'facebook', 'FB_CI_2', 'Dup Active FB', 'vault://ci/fb-2', 'active')",
                {"c": ch_id},
                expected_sqlstate="23505",
                expected_constraint="ux_social_accounts_channel_id_platform_active",
                case_name="duplicate active platform destination rejected",
            )
            # Deterministic ON DELETE RESTRICT check on channel_schedule_slots FK.
            ch_slot_only_id = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name) "
                    "VALUES (:u, 'slot-fk-guard', 'Slot FK Guard') RETURNING id"
                ),
                {"u": user_id},
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO channel_schedule_slots (channel_id, day_of_week, slot_time_local) "
                    "VALUES (:c, 3, '09:30:00')"
                ),
                {"c": ch_slot_only_id},
            )
            _expect_pg_error(
                conn,
                "DELETE FROM channels WHERE id = :c",
                {"c": ch_slot_only_id},
                expected_sqlstate="23503",
                expected_constraint="fk_channel_schedule_slots_channel_id_channels",
                case_name="ON DELETE RESTRICT blocks channel deletion with schedule slots",
            )
        finally:
            outer_tx.rollback()

    with engine.connect() as conn:
        for table_name in EXPECTED_HEAD_APP_TABLES:
            count = conn.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar_one()
            if count != 0:
                raise VerificationError(
                    f"Expected 0 rows in '{table_name}' after channel constraint rollback, found {count}."
                )


def verify_channel_downgrade_safeguard(
    engine: Engine,
    alembic_env: Mapping[str, str],
    *,
    password_to_redact: str,
) -> None:
    """Verify 7e3c9b4d1a2f downgrade refuses silent loss across schedule, settings, and social data."""
    uid: uuid.UUID | None = None
    cid: uuid.UUID | None = None
    sid: uuid.UUID | None = None
    aid: uuid.UUID | None = None
    try:
        with engine.begin() as conn:
            uid = conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('ci-down-guard@example.invalid', 'h-dg') RETURNING id"
                )
            ).scalar_one()
            cid = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name) "
                    "VALUES (:u, 'downgrade-guard-ch', 'Downgrade Guard') RETURNING id"
                ),
                {"u": uid},
            ).scalar_one()
            sid = conn.execute(
                text(
                    "INSERT INTO channel_schedule_slots (channel_id, day_of_week, slot_time_local) "
                    "VALUES (:c, 1, '14:00:00') RETURNING id"
                ),
                {"c": cid},
            ).scalar_one()

        # 1. Blocked by channel_schedule_slots row.
        res1 = subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", EXPECTED_AUTH_REVISION],
            cwd=BACKEND_DIR,
            env=dict(alembic_env),
            capture_output=True,
            text=True,
            check=False,
        )
        out1 = _redact(f"{res1.stdout}\n{res1.stderr}", password_to_redact)
        if res1.returncode == 0 or "channel_schedule_slots" not in out1:
            raise VerificationError(f"Expected downgrade guard on channel_schedule_slots.\n{out1}")

        # 2. Remove slot; add non-default channel_settings preference -> still blocked!
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM channel_schedule_slots WHERE id = :sid"), {"sid": sid})
            sid = None
            conn.execute(
                text(
                    "INSERT INTO channel_settings (channel_id, categories, content_preferences) "
                    "VALUES (:c, ARRAY['comedy_memes']::text[], '{\"tone\": \"humorous\"}'::jsonb)"
                ),
                {"c": cid},
            )
        res2 = subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", EXPECTED_AUTH_REVISION],
            cwd=BACKEND_DIR,
            env=dict(alembic_env),
            capture_output=True,
            text=True,
            check=False,
        )
        out2 = _redact(f"{res2.stdout}\n{res2.stderr}", password_to_redact)
        if res2.returncode == 0 or "channel_settings" not in out2:
            raise VerificationError(f"Expected downgrade guard on channel_settings.\n{out2}")

        # 3. Remove settings; add active social_account with Milestone 04 platform_config -> still blocked!
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM channel_settings WHERE channel_id = :cid"), {"cid": cid})
            aid = conn.execute(
                text(
                    "INSERT INTO social_accounts "
                    "(channel_id, platform, external_account_id, display_name, credential_ref, status, platform_config) "
                    "VALUES (:c, 'youtube', 'UC_DG_1', 'DG YT', 'vault://ci/dg', 'active', '{\"default_privacy\": \"private\"}'::jsonb) "
                    "RETURNING id"
                ),
                {"c": cid},
            ).scalar_one()
        res3 = subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", EXPECTED_AUTH_REVISION],
            cwd=BACKEND_DIR,
            env=dict(alembic_env),
            capture_output=True,
            text=True,
            check=False,
        )
        out3 = _redact(f"{res3.stdout}\n{res3.stderr}", password_to_redact)
        if res3.returncode == 0 or "social_accounts" not in out3:
            raise VerificationError(f"Expected downgrade guard on social_accounts.\n{out3}")
    finally:
        with engine.begin() as conn:
            if aid is not None:
                conn.execute(text("DELETE FROM social_accounts WHERE id = :aid"), {"aid": aid})
            if sid is not None:
                conn.execute(text("DELETE FROM channel_schedule_slots WHERE id = :sid"), {"sid": sid})
            if cid is not None:
                conn.execute(text("DELETE FROM channel_settings WHERE channel_id = :cid"), {"cid": cid})
                conn.execute(text("DELETE FROM channels WHERE id = :cid"), {"cid": cid})
            if uid is not None:
                conn.execute(text("DELETE FROM users WHERE id = :uid"), {"uid": uid})


def verify_job_queue_populated_upgrade(
    engine: Engine,
    alembic_env: Mapping[str, str],
    *,
    password_to_redact: str,
) -> None:
    """Upgrade 7e3c9b4d1a2f -> 9f4a2c8e6b1d with populated legacy rows and assert zero alteration."""
    uid: uuid.UUID | None = None
    cid: uuid.UUID | None = None
    slot_id: uuid.UUID | None = None
    acc_id: uuid.UUID | None = None
    audit_id: uuid.UUID | None = None
    try:
        with engine.begin() as conn:
            uid = conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('ci-m05-legacy@example.invalid', 'h-m05') RETURNING id"
                )
            ).scalar_one()
            cid = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name, status, activated_at) "
                    "VALUES (:u, 'm05-legacy-ch', 'M05 Legacy Channel', 'active', now()) RETURNING id"
                ),
                {"u": uid},
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO channel_settings (channel_id, categories) "
                    "VALUES (:c, ARRAY['comedy_memes']::text[])"
                ),
                {"c": cid},
            )
            slot_id = conn.execute(
                text(
                    "INSERT INTO channel_schedule_slots (channel_id, day_of_week, slot_time_local) "
                    "VALUES (:c, 1, '10:00:00') RETURNING id"
                ),
                {"c": cid},
            ).scalar_one()
            acc_id = conn.execute(
                text(
                    "INSERT INTO social_accounts (channel_id, platform, display_name) "
                    "VALUES (:c, 'youtube', 'M05 Legacy YT') RETURNING id"
                ),
                {"c": cid},
            ).scalar_one()
            audit_id = conn.execute(
                text(
                    "INSERT INTO audit_logs (actor_id, channel_id, action, entity_type, entity_id, details) "
                    "VALUES (:u, :c, 'channel.activated', 'channel', :c, '{\"source\": \"ci\"}'::jsonb) RETURNING id"
                ),
                {"u": uid, "c": cid},
            ).scalar_one()

        run_alembic(
            ["upgrade", EXPECTED_JOB_QUEUE_REVISION],
            alembic_env,
            password_to_redact=password_to_redact,
        )

        with engine.connect() as conn:
            if (
                conn.execute(text("SELECT slug FROM channels WHERE id = :c"), {"c": cid}).scalar_one()
                != "m05-legacy-ch"
            ):
                raise VerificationError("Populated channel row altered unexpectedly during VF-038 upgrade.")
            if (
                conn.execute(
                    text("SELECT automation_mode, auto_publish FROM channel_settings WHERE channel_id = :c"),
                    {"c": cid},
                ).one()
                != ("manual", False)
            ):
                raise VerificationError("Populated channel_settings altered unexpectedly during VF-038 upgrade.")
            if (
                conn.execute(
                    text("SELECT COUNT(*) FROM channel_schedule_slots WHERE id = :s"),
                    {"s": slot_id},
                ).scalar_one()
                != 1
            ):
                raise VerificationError("Populated channel_schedule_slots lost during VF-038 upgrade.")
            if (
                conn.execute(
                    text("SELECT status FROM social_accounts WHERE id = :a"),
                    {"a": acc_id},
                ).scalar_one()
                != "pending"
            ):
                raise VerificationError("Populated social_accounts altered unexpectedly during VF-038 upgrade.")
            if (
                conn.execute(
                    text("SELECT action FROM audit_logs WHERE id = :aid"),
                    {"aid": audit_id},
                ).scalar_one()
                != "channel.activated"
            ):
                raise VerificationError("Populated audit_logs altered unexpectedly during VF-038 upgrade.")
    finally:
        with engine.begin() as conn:
            if audit_id is not None:
                conn.execute(text("DELETE FROM audit_logs WHERE id = :id"), {"id": audit_id})
            if acc_id is not None:
                conn.execute(text("DELETE FROM social_accounts WHERE id = :id"), {"id": acc_id})
            if slot_id is not None:
                conn.execute(text("DELETE FROM channel_schedule_slots WHERE id = :id"), {"id": slot_id})
            if cid is not None:
                conn.execute(text("DELETE FROM channel_settings WHERE channel_id = :c"), {"c": cid})
                conn.execute(text("DELETE FROM channels WHERE id = :c"), {"c": cid})
            if uid is not None:
                conn.execute(text("DELETE FROM users WHERE id = :u"), {"u": uid})


def verify_job_queue_head_runtime_constraints(engine: Engine) -> None:
    """Verify Milestone 05 VF-038 jobs, job_attempts, and worker_heartbeats constraints on PG 17."""
    fp = "a" * 64
    now = datetime.now(UTC)

    # Part A: Single-connection transactional constraint, FK, JSONB, and SET NULL checks.
    with engine.connect() as conn:
        outer_tx = conn.begin()
        try:
            user_id = conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('ci-m05-owner@example.invalid', 'h-m05-rt') RETURNING id"
                )
            ).scalar_one()
            ch1_id = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name, status, activated_at) "
                    "VALUES (:u, 'm05-ch-one', 'M05 Channel One', 'active', now()) RETURNING id"
                ),
                {"u": user_id},
            ).scalar_one()
            ch2_id = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name, status, activated_at) "
                    "VALUES (:u, 'm05-ch-two', 'M05 Channel Two', 'active', now()) RETURNING id"
                ),
                {"u": user_id},
            ).scalar_one()

            # 1. Valid queued job & server defaults.
            j1_row = conn.execute(
                text(
                    "INSERT INTO jobs (channel_id, created_by_user_id, job_type, idempotency_key, request_fingerprint) "
                    "VALUES (:c, :u, 'mock_noop', 'idem-1', :fp) "
                    "RETURNING id, status, priority, progress_percent, attempt_count, max_attempts, timeout_seconds, version"
                ),
                {"c": ch1_id, "u": user_id, "fp": fp},
            ).one()
            j1_id = j1_row[0]
            if j1_row[1:] != ("queued", 50, 0, 0, 3, 300, 1):
                raise VerificationError(f"Unexpected jobs server defaults: {j1_row!r}.")

            # Same idempotency_key on a DIFFERENT channel succeeds.
            j_ch2_id = conn.execute(
                text(
                    "INSERT INTO jobs (channel_id, job_type, idempotency_key, request_fingerprint) "
                    "VALUES (:c, 'mock_noop', 'idem-1', :fp) RETURNING id"
                ),
                {"c": ch2_id, "fp": fp},
            ).scalar_one()

            # Duplicate (channel_id, idempotency_key) rejected.
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 'idem-1', :fp)",
                {"c": ch1_id, "fp": fp},
                expected_sqlstate="23505",
                expected_constraint="uq_jobs_channel_id_idempotency_key",
                case_name="duplicate per-channel idempotency_key rejected",
            )

            # Invalid job_type, status, priority, idempotency_key, fingerprint, attempts, timeout, progress, version.
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'Bad-Type', 'idem-bad-type', :fp)",
                {"c": ch1_id, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_job_type_format",
                case_name="invalid job_type format rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, status, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 'paused', 'idem-bad-status', :fp)",
                {"c": ch1_id, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_status",
                case_name="invalid job status rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, priority, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 101, 'idem-bad-prio', :fp)",
                {"c": ch1_id, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_priority_bounds",
                case_name="priority > 100 rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 'bad key with space', :fp)",
                {"c": ch1_id, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_idempotency_key_format",
                case_name="idempotency_key with whitespace rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 'idem-bad-fp', 'NOT-A-SHA256')",
                {"c": ch1_id},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_request_fingerprint_format",
                case_name="invalid request_fingerprint rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, attempt_count, max_attempts, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 4, 3, 'idem-bad-att', :fp)",
                {"c": ch1_id, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_attempt_count_bounds",
                case_name="attempt_count > max_attempts rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, timeout_seconds, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 4, 'idem-bad-to', :fp)",
                {"c": ch1_id, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_timeout_seconds_bounds",
                case_name="timeout_seconds < 5 rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, progress_percent, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 101, 'idem-bad-prog', :fp)",
                {"c": ch1_id, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_progress_percent_bounds",
                case_name="progress_percent > 100 rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, created_at, expires_at, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', :t2, :t1, 'idem-bad-exp', :fp)",
                {"c": ch1_id, "t1": now, "t2": now + timedelta(seconds=10), "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_expires_at_gt_created_at",
                case_name="expires_at <= created_at rejected",
            )

            # Lease, deadline, terminal, and cancel metadata invariants.
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, status, attempt_count, started_at, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 'running', 1, now(), 'idem-run-nolease', :fp)",
                {"c": ch1_id, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_lease_status_consistency",
                case_name="running job missing lease fields rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, status, locked_by, lease_token, lease_expires_at, execution_deadline_at, started_at, attempt_count, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 'running', 'w-1', gen_random_uuid(), :t2, :t1, :t0, 1, 'idem-lease-gt-dl', :fp)",
                {
                    "c": ch1_id,
                    "t0": now,
                    "t1": now + timedelta(seconds=60),
                    "t2": now + timedelta(seconds=90),
                    "fp": fp,
                },
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_lease_status_consistency",
                case_name="lease_expires_at > execution_deadline_at rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, status, locked_by, lease_token, lease_expires_at, execution_deadline_at, created_at, started_at, attempt_count, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 'running', 'w-1', gen_random_uuid(), :t1, :t1, :t0, :t2, 1, 'idem-dl-lt-start', :fp)",
                {
                    "c": ch1_id,
                    "t0": now,
                    "t1": now + timedelta(seconds=10),
                    "t2": now + timedelta(seconds=20),
                    "fp": fp,
                },
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_execution_deadline_gte_started_at",
                case_name="execution_deadline_at < started_at rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, status, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 'completed', 'idem-comp-nots', :fp)",
                {"c": ch1_id, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_terminal_completed_at",
                case_name="completed job missing completed_at rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, status, locked_by, lease_token, lease_expires_at, execution_deadline_at, started_at, attempt_count, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 'cancel_requested', 'w-1', gen_random_uuid(), :t1, :t2, :t0, 1, 'idem-cancel-nots', :fp)",
                {
                    "c": ch1_id,
                    "t0": now,
                    "t1": now + timedelta(seconds=30),
                    "t2": now + timedelta(seconds=60),
                    "fp": fp,
                },
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_cancel_metadata_consistency",
                case_name="cancel_requested without cancel_requested_at rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, cancel_reason, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 'orphan reason', 'idem-cancel-reason-nots', :fp)",
                {"c": ch1_id, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_cancel_metadata_consistency",
                case_name="cancel_reason without cancel_requested_at rejected",
            )

            # JSONB boundary, whitespace expansion, multibyte UTF-8, and numeric expansion tests.
            dense_16k = json.dumps({"a": [0] * 8_180}, separators=(",", ":"))
            unicode_ok = json.dumps({"t": "අ" * 2_000 + "🎬" * 1_000}, ensure_ascii=False, separators=(",", ":"))
            conn.execute(
                text(
                    "INSERT INTO jobs (channel_id, job_type, input_payload, idempotency_key, request_fingerprint) "
                    "VALUES (:c, 'mock_noop', CAST(:p1 AS jsonb), 'idem-dense-16k', :fp), "
                    "       (:c, 'mock_noop', CAST(:p2 AS jsonb), 'idem-unicode-ok', :fp)"
                ),
                {"c": ch1_id, "p1": dense_16k, "p2": unicode_ok, "fp": fp},
            )
            oversized_input = json.dumps({"x": "a" * 24_600})
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, input_payload, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', CAST(:p AS jsonb), 'idem-big-in', :fp)",
                {"c": ch1_id, "p": oversized_input, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_input_payload_valid",
                case_name="oversized input_payload rejected by PG octet_length check",
            )
            # Scientific notation numeric expansion exceeding 24 KiB in PG JSONB::text!
            sci_expand = '{"nums":[' + ",".join(["1e1000"] * 30) + "]}"
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, input_payload, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', CAST(:p AS jsonb), 'idem-sci-expand', :fp)",
                {"c": ch1_id, "p": sci_expand, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_input_payload_valid",
                case_name="scientific-notation JSONB expansion past 24 KiB rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, input_payload, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', '[1,2,3]'::jsonb, 'idem-array-in', :fp)",
                {"c": ch1_id, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_input_payload_valid",
                case_name="non-object input_payload rejected",
            )
            oversized_result = json.dumps({"r": "b" * 49_200})
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, job_type, status, completed_at, result_payload, idempotency_key, request_fingerprint) "
                "VALUES (:c, 'mock_noop', 'completed', now(), CAST(:p AS jsonb), 'idem-big-res', :fp)",
                {"c": ch1_id, "p": oversized_result, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_result_payload_valid",
                case_name="oversized result_payload rejected",
            )

            # Self-referencing retry and cross-channel retry rejected; same-channel retry succeeds.
            self_id = uuid.uuid4()
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (id, channel_id, retried_from_job_id, job_type, idempotency_key, request_fingerprint) "
                "VALUES (:jid, :c, :jid, 'mock_noop', 'idem-self-retry', :fp)",
                {"jid": self_id, "c": ch1_id, "fp": fp},
                expected_sqlstate="23514",
                expected_constraint="ck_jobs_no_self_retry",
                case_name="self-referencing retried_from_job_id rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO jobs (channel_id, retried_from_job_id, job_type, idempotency_key, request_fingerprint) "
                "VALUES (:c2, :parent_ch1, 'mock_noop', 'idem-cross-retry', :fp)",
                {"c2": ch2_id, "parent_ch1": j1_id, "fp": fp},
                expected_sqlstate="23503",
                expected_constraint="fk_jobs_channel_retried_from",
                case_name="cross-channel retried_from_job_id rejected by composite FK",
            )
            conn.execute(
                text(
                    "INSERT INTO jobs (channel_id, retried_from_job_id, job_type, idempotency_key, request_fingerprint) "
                    "VALUES (:c1, :parent_ch1, 'mock_noop', 'idem-valid-retry', :fp)"
                ),
                {"c1": ch1_id, "parent_ch1": j1_id, "fp": fp},
            )
            # Parent job with retry child cannot be deleted (ON DELETE RESTRICT).
            _expect_pg_error(
                conn,
                "DELETE FROM jobs WHERE id = :jid",
                {"jid": j1_id},
                expected_sqlstate="23503",
                expected_constraint="fk_jobs_channel_retried_from",
                case_name="ON DELETE RESTRICT blocks deleting parent job referenced by retry child",
            )

            # 2. job_attempts composite FK, uniques, single-running index, and ON DELETE RESTRICT.
            tok1 = uuid.uuid4()
            _expect_pg_error(
                conn,
                "INSERT INTO job_attempts (job_id, channel_id, attempt_number, worker_id, worker_name, lease_token) "
                "VALUES (:jid, :wrong_c, 1, 'w-1', 'worker-1', :tok)",
                {"jid": j1_id, "wrong_c": ch2_id, "tok": tok1},
                expected_sqlstate="23503",
                expected_constraint="fk_job_attempts_channel_job",
                case_name="cross-channel job_attempt rejected by composite FK",
            )
            conn.execute(
                text(
                    "INSERT INTO job_attempts (job_id, channel_id, attempt_number, worker_id, worker_name, lease_token) "
                    "VALUES (:jid, :c, 1, 'w-1', 'worker-1', :tok)"
                ),
                {"jid": j_ch2_id, "c": ch2_id, "tok": tok1},
            )
            _expect_pg_error(
                conn,
                "INSERT INTO job_attempts (job_id, channel_id, attempt_number, worker_id, worker_name, lease_token, status, finished_at) "
                "VALUES (:jid, :c, 1, 'w-2', 'worker-2', gen_random_uuid(), 'succeeded', now())",
                {"jid": j_ch2_id, "c": ch2_id},
                expected_sqlstate="23505",
                expected_constraint="uq_job_attempts_job_id_attempt_number",
                case_name="duplicate (job_id, attempt_number) rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO job_attempts (job_id, channel_id, attempt_number, worker_id, worker_name, lease_token, status, finished_at) "
                "VALUES (:jid, :c, 2, 'w-2', 'worker-2', :tok, 'succeeded', now())",
                {"jid": j_ch2_id, "c": ch2_id, "tok": tok1},
                expected_sqlstate="23505",
                expected_constraint="uq_job_attempts_job_id_lease_token",
                case_name="duplicate (job_id, lease_token) rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO job_attempts (job_id, channel_id, attempt_number, worker_id, worker_name, lease_token, status) "
                "VALUES (:jid, :c, 2, 'w-2', 'worker-2', gen_random_uuid(), 'running')",
                {"jid": j_ch2_id, "c": ch2_id},
                expected_sqlstate="23505",
                expected_constraint="ux_job_attempts_one_running_per_job",
                case_name="second running attempt rejected by ux_job_attempts_one_running_per_job",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO job_attempts (job_id, channel_id, attempt_number, worker_id, worker_name, lease_token, status, finished_at, duration_ms) "
                "VALUES (:jid, :c, 3, 'w-1', 'worker-1', gen_random_uuid(), 'succeeded', now(), -1)",
                {"jid": j_ch2_id, "c": ch2_id},
                expected_sqlstate="23514",
                expected_constraint="ck_job_attempts_duration_ms_non_negative",
                case_name="negative attempt duration_ms rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO job_attempts (job_id, channel_id, attempt_number, worker_id, worker_name, lease_token, status, finished_at) "
                "VALUES (:jid, :c, 4, 'w-1', 'worker-1', gen_random_uuid(), 'running', now())",
                {"jid": j1_id, "c": ch1_id},
                expected_sqlstate="23514",
                expected_constraint="ck_job_attempts_finished_status_consistency",
                case_name="running attempt with finished_at rejected",
            )
            _expect_pg_error(
                conn,
                "DELETE FROM jobs WHERE id = :jid",
                {"jid": j_ch2_id},
                expected_sqlstate="23503",
                expected_constraint="fk_job_attempts_channel_job",
                case_name="ON DELETE RESTRICT blocks deleting parent job while job_attempts exist",
            )

            # 3. worker_heartbeats bounds, status checks, and ON DELETE SET NULL compatibility.
            _expect_pg_error(
                conn,
                "INSERT INTO worker_heartbeats (worker_id, worker_name, status) "
                "VALUES ('bad id', 'worker', 'idle')",
                {},
                expected_sqlstate="23514",
                expected_constraint="ck_worker_heartbeats_worker_id_format",
                case_name="worker_id with whitespace rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO worker_heartbeats (worker_id, worker_name, status) "
                "VALUES ('w-bad-st', 'worker', 'crashed')",
                {},
                expected_sqlstate="23514",
                expected_constraint="ck_worker_heartbeats_status",
                case_name="invalid worker status rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO worker_heartbeats (worker_id, worker_name, concurrency_limit) "
                "VALUES ('w-bad-conc', 'worker', 9)",
                {},
                expected_sqlstate="23514",
                expected_constraint="ck_worker_heartbeats_concurrency_limit_bounds",
                case_name="concurrency_limit > 8 rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO worker_heartbeats (worker_id, worker_name, status, current_job_id) "
                "VALUES ('w-idle-job', 'worker', 'idle', :jid)",
                {"jid": j1_id},
                expected_sqlstate="23514",
                expected_constraint="ck_worker_heartbeats_status_current_job",
                case_name="idle worker with current_job_id rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO worker_heartbeats (worker_id, worker_name, started_at, last_heartbeat_at) "
                "VALUES ('w-bad-ts', 'worker', :t2, :t1)",
                {"t1": now, "t2": now + timedelta(seconds=30)},
                expected_sqlstate="23514",
                expected_constraint="ck_worker_heartbeats_heartbeat_gte_started_at",
                case_name="last_heartbeat_at < started_at rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO worker_heartbeats (worker_id, worker_name, runtime_metadata) "
                "VALUES ('w-big-meta', 'worker', CAST(:m AS jsonb))",
                {"m": json.dumps({"k": "z" * 6_200})},
                expected_sqlstate="23514",
                expected_constraint="ck_worker_heartbeats_runtime_metadata_valid",
                case_name="oversized runtime_metadata rejected",
            )

            # Verify ON DELETE SET NULL clears current_job_id cleanly on a busy worker row!
            j_ephem_id = conn.execute(
                text(
                    "INSERT INTO jobs (channel_id, job_type, idempotency_key, request_fingerprint) "
                    "VALUES (:c, 'mock_noop', 'idem-set-null', :fp) RETURNING id"
                ),
                {"c": ch2_id, "fp": fp},
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO worker_heartbeats (worker_id, worker_name, status, current_job_id, supported_job_types) "
                    "VALUES ('w-busy-setnull', 'worker-local', 'busy', :jid, ARRAY['mock_noop']::text[])"
                ),
                {"jid": j_ephem_id},
            )
            conn.execute(text("DELETE FROM jobs WHERE id = :jid"), {"jid": j_ephem_id})
            hb_after = conn.execute(
                text("SELECT status, current_job_id FROM worker_heartbeats WHERE worker_id = 'w-busy-setnull'")
            ).one()
            if hb_after != ("busy", None):
                raise VerificationError(
                    f"Expected ON DELETE SET NULL to clear current_job_id on busy worker, got {hb_after!r}."
                )
        finally:
            outer_tx.rollback()

    # Part B: Real multi-connection concurrent race on ux_job_attempts_one_running_per_job.
    c_uid: uuid.UUID | None = None
    c_cid: uuid.UUID | None = None
    c_jid: uuid.UUID | None = None
    try:
        with engine.begin() as conn:
            c_uid = conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('ci-m05-race@example.invalid', 'h-race') RETURNING id"
                )
            ).scalar_one()
            c_cid = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name, status, activated_at) "
                    "VALUES (:u, 'm05-race-ch', 'M05 Race Channel', 'active', now()) RETURNING id"
                ),
                {"u": c_uid},
            ).scalar_one()
            c_jid = conn.execute(
                text(
                    "INSERT INTO jobs (channel_id, job_type, idempotency_key, request_fingerprint) "
                    "VALUES (:c, 'mock_noop', 'idem-race', :fp) RETURNING id"
                ),
                {"c": c_cid, "fp": fp},
            ).scalar_one()

        barrier = threading.Barrier(2, timeout=10.0)

        def _race_insert(attempt_num: int) -> tuple[str, str | None, str | None]:
            with engine.connect() as worker_conn:
                tx = worker_conn.begin()
                try:
                    barrier.wait()
                    worker_conn.execute(
                        text(
                            "INSERT INTO job_attempts "
                            "(job_id, channel_id, attempt_number, worker_id, worker_name, lease_token, status) "
                            "VALUES (:jid, :cid, :num, :wid, 'worker-race', gen_random_uuid(), 'running')"
                        ),
                        {"jid": c_jid, "cid": c_cid, "num": attempt_num, "wid": f"w-race-{attempt_num}"},
                    )
                    tx.commit()
                    return ("committed", None, None)
                except IntegrityError as exc:
                    tx.rollback()
                    orig = exc.orig
                    if isinstance(orig, psycopg.errors.Error):
                        return ("rejected", orig.sqlstate, orig.diag.constraint_name)
                    return ("rejected", None, None)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_race_insert, 1)
            f2 = pool.submit(_race_insert, 2)
            outcomes = [f1.result(timeout=15.0), f2.result(timeout=15.0)]

        committed = [o for o in outcomes if o[0] == "committed"]
        rejected = [o for o in outcomes if o[0] == "rejected"]
        if len(committed) != 1 or rejected != [("rejected", "23505", "ux_job_attempts_one_running_per_job")]:
            raise VerificationError(
                f"Concurrent ux_job_attempts_one_running_per_job race produced unexpected outcomes: {outcomes!r}."
            )
    finally:
        with engine.begin() as conn:
            if c_jid is not None:
                conn.execute(text("DELETE FROM job_attempts WHERE job_id = :jid"), {"jid": c_jid})
                conn.execute(text("DELETE FROM jobs WHERE id = :jid"), {"jid": c_jid})
            if c_cid is not None:
                conn.execute(text("DELETE FROM channels WHERE id = :cid"), {"cid": c_cid})
            if c_uid is not None:
                conn.execute(text("DELETE FROM users WHERE id = :uid"), {"uid": c_uid})

    with engine.connect() as conn:
        for table_name in EXPECTED_HEAD_APP_TABLES:
            count = conn.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar_one()
            if count != 0:
                raise VerificationError(
                    f"Expected 0 rows in '{table_name}' after job queue constraint cleanup, found {count}."
                )


def verify_job_queue_downgrade_safeguard(
    engine: Engine,
    alembic_env: Mapping[str, str],
    *,
    password_to_redact: str,
) -> None:
    """Verify 9f4a2c8e6b1d downgrade fails closed whenever job_attempts, jobs, or worker_heartbeats has rows."""
    uid: uuid.UUID | None = None
    cid: uuid.UUID | None = None
    jid: uuid.UUID | None = None
    aid: uuid.UUID | None = None
    wid = "w-dg-guard"
    try:
        with engine.begin() as conn:
            uid = conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('ci-m05-dg@example.invalid', 'h-m05-dg') RETURNING id"
                )
            ).scalar_one()
            cid = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name) "
                    "VALUES (:u, 'm05-dg-ch', 'M05 DG Channel') RETURNING id"
                ),
                {"u": uid},
            ).scalar_one()
            jid = conn.execute(
                text(
                    "INSERT INTO jobs (channel_id, job_type, idempotency_key, request_fingerprint) "
                    "VALUES (:c, 'mock_noop', 'idem-dg', :fp) RETURNING id"
                ),
                {"c": cid, "fp": "b" * 64},
            ).scalar_one()
            aid = conn.execute(
                text(
                    "INSERT INTO job_attempts (job_id, channel_id, attempt_number, worker_id, worker_name, lease_token) "
                    "VALUES (:j, :c, 1, 'w-dg', 'worker-dg', gen_random_uuid()) RETURNING id"
                ),
                {"j": jid, "c": cid},
            ).scalar_one()

        # 1. Blocked by job_attempts row (and preserves row).
        res1 = subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", EXPECTED_CHANNEL_REVISION],
            cwd=BACKEND_DIR,
            env=dict(alembic_env),
            capture_output=True,
            text=True,
            check=False,
        )
        out1 = _redact(f"{res1.stdout}\n{res1.stderr}", password_to_redact)
        if res1.returncode == 0 or "job_attempts" not in out1:
            raise VerificationError(f"Expected VF-038 downgrade guard on job_attempts.\n{out1}")
        with engine.connect() as conn:
            if conn.execute(text("SELECT COUNT(*) FROM job_attempts WHERE id = :id"), {"id": aid}).scalar_one() != 1:
                raise VerificationError("Failed downgrade unexpectedly deleted job_attempts row.")

        # 2. Remove attempt; populated jobs row still blocks downgrade!
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM job_attempts WHERE id = :id"), {"id": aid})
            aid = None
        res2 = subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", EXPECTED_CHANNEL_REVISION],
            cwd=BACKEND_DIR,
            env=dict(alembic_env),
            capture_output=True,
            text=True,
            check=False,
        )
        out2 = _redact(f"{res2.stdout}\n{res2.stderr}", password_to_redact)
        if res2.returncode == 0 or "jobs" not in out2:
            raise VerificationError(f"Expected VF-038 downgrade guard on jobs.\n{out2}")

        # 3. Remove job; populated worker_heartbeats row still blocks downgrade!
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM jobs WHERE id = :id"), {"id": jid})
            jid = None
            conn.execute(
                text(
                    "INSERT INTO worker_heartbeats (worker_id, worker_name, status) "
                    "VALUES (:wid, 'worker-dg', 'idle')"
                ),
                {"wid": wid},
            )
        res3 = subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", EXPECTED_CHANNEL_REVISION],
            cwd=BACKEND_DIR,
            env=dict(alembic_env),
            capture_output=True,
            text=True,
            check=False,
        )
        out3 = _redact(f"{res3.stdout}\n{res3.stderr}", password_to_redact)
        if res3.returncode == 0 or "worker_heartbeats" not in out3:
            raise VerificationError(f"Expected VF-038 downgrade guard on worker_heartbeats.\n{out3}")

        # Clear worker_heartbeats so all 3 tables are empty for concurrent locking regression tests.
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM worker_heartbeats WHERE worker_id = :wid"), {"wid": wid})

        # 4. Concurrent TOCTOU regression: an in-flight INSERT on jobs that commits while
        # downgrade waits for ACCESS EXCLUSIVE MUST be observed post-lock and cause 22023 rejection
        # (never silently dropped!).
        race_jid: uuid.UUID | None = None
        with engine.connect() as writer_conn:
            writer_tx = writer_conn.begin()
            try:
                race_jid = writer_conn.execute(
                    text(
                        "INSERT INTO jobs (channel_id, job_type, idempotency_key, request_fingerprint) "
                        "VALUES (:c, 'mock_noop', 'idem-dg-race', :fp) RETURNING id"
                    ),
                    {"c": cid, "fp": "c" * 64},
                ).scalar_one()

                downgrade_result: dict[str, subprocess.CompletedProcess[str]] = {}

                def _run_concurrent_downgrade() -> None:
                    downgrade_result["res"] = subprocess.run(
                        [sys.executable, "-m", "alembic", "downgrade", EXPECTED_CHANNEL_REVISION],
                        cwd=BACKEND_DIR,
                        env=dict(alembic_env),
                        capture_output=True,
                        text=True,
                        check=False,
                    )

                dg_thread = threading.Thread(target=_run_concurrent_downgrade, daemon=True)
                dg_thread.start()

                # Wait deterministically until PostgreSQL reports the downgrade session is blocked
                # waiting for an AccessExclusiveLock on jobs (proving LOCK TABLE ran BEFORE COUNT(*)).
                lock_wait_observed = False
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    with engine.connect() as probe_conn:
                        waiter_count = probe_conn.execute(
                            text(
                                "SELECT COUNT(*) "
                                "FROM pg_locks l "
                                "JOIN pg_class c ON c.oid = l.relation "
                                "WHERE c.relname = 'jobs' "
                                "  AND l.mode = 'AccessExclusiveLock' "
                                "  AND NOT l.granted"
                            )
                        ).scalar_one()
                    if waiter_count >= 1:
                        lock_wait_observed = True
                        break
                    if not dg_thread.is_alive():
                        break
                    time.sleep(0.05)

                if not lock_wait_observed:
                    writer_tx.rollback()
                    dg_thread.join(timeout=10.0)
                    raise VerificationError(
                        "Expected concurrent downgrade to block waiting for AccessExclusiveLock on jobs."
                    )

                # Commit the in-flight insert while downgrade is waiting on the lock!
                writer_tx.commit()
                dg_thread.join(timeout=10.0)
                if dg_thread.is_alive() or "res" not in downgrade_result:
                    raise VerificationError("Concurrent downgrade thread did not finish in time.")

                res_race = downgrade_result["res"]
                out_race = _redact(f"{res_race.stdout}\n{res_race.stderr}", password_to_redact)
                if res_race.returncode == 0 or "Refusing downgrade to 7e3c9b4d1a2f" not in out_race or "jobs" not in out_race:
                    raise VerificationError(
                        f"Concurrent in-flight INSERT was not caught by post-lock downgrade guard.\n{out_race}"
                    )
                with engine.connect() as verify_conn:
                    surviving = verify_conn.execute(
                        text("SELECT COUNT(*) FROM jobs WHERE id = :jid"),
                        {"jid": race_jid},
                    ).scalar_one()
                    if surviving != 1:
                        raise VerificationError(
                            f"Committed concurrent job row was lost during failed downgrade (count={surviving})."
                        )
                    versions = [
                        r[0]
                        for r in verify_conn.execute(text("SELECT version_num FROM alembic_version")).all()
                    ]
                    if versions != [EXPECTED_JOB_QUEUE_REVISION]:
                        raise VerificationError(
                            f"Expected alembic_version to stay at {EXPECTED_JOB_QUEUE_REVISION}, got {versions!r}."
                        )
            except BaseException:
                if writer_tx.is_active:
                    writer_tx.rollback()
                raise
            finally:
                if race_jid is not None:
                    with engine.begin() as cleanup_conn:
                        cleanup_conn.execute(text("DELETE FROM jobs WHERE id = :jid"), {"jid": race_jid})

        # 5. Bounded lock_timeout fail-safe: when a blocking transaction holds a conflicting lock
        # past lock_timeout, downgrade fails cleanly with SQLSTATE 55P03 leaving schema intact.
        with engine.connect() as blocker_conn:
            blocker_tx = blocker_conn.begin()
            try:
                blocker_conn.execute(text("SELECT COUNT(*) FROM jobs")).scalar_one()
                with engine.connect() as timed_conn:
                    timed_conn.execute(text("SET lock_timeout = '250ms'"))
                    timed_conn.commit()
                    cfg = AlembicConfig(str(BACKEND_DIR / "alembic.ini"))
                    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
                    cfg.attributes["configure_logger"] = False
                    cfg.attributes["connection"] = timed_conn
                    try:
                        alembic_command.downgrade(cfg, EXPECTED_CHANNEL_REVISION)
                    except DBAPIError as exc:
                        orig = exc.orig
                        if not isinstance(orig, psycopg.errors.Error) or orig.sqlstate != "55P03":
                            raise VerificationError(
                                f"Expected SQLSTATE 55P03 on downgrade lock timeout, got: {exc!r}."
                            ) from exc
                    else:
                        raise VerificationError(
                            "Expected downgrade to fail with 55P03 when jobs is locked past lock_timeout."
                        )
            finally:
                blocker_tx.rollback()

        # 6. Isolation guard: REPEATABLE READ isolation fails closed (SQLSTATE 25001) so a
        # pre-lock snapshot can never hide concurrent commits.
        rr_engine = create_engine(
            engine.url,
            poolclass=NullPool,
            isolation_level="REPEATABLE READ",
            hide_parameters=True,
        )
        try:
            with rr_engine.connect() as rr_conn:
                cfg = AlembicConfig(str(BACKEND_DIR / "alembic.ini"))
                cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
                cfg.attributes["configure_logger"] = False
                cfg.attributes["connection"] = rr_conn
                try:
                    alembic_command.downgrade(cfg, EXPECTED_CHANNEL_REVISION)
                except DBAPIError as exc:
                    orig = exc.orig
                    if not isinstance(orig, psycopg.errors.Error) or orig.sqlstate != "25001":
                        raise VerificationError(
                            f"Expected SQLSTATE 25001 under REPEATABLE READ downgrade, got: {exc!r}."
                        ) from exc
                else:
                    raise VerificationError(
                        "Expected downgrade under REPEATABLE READ isolation to fail closed."
                    )
        finally:
            rr_engine.dispose()

        # Confirm schema and revision are completely intact after all failed downgrade attempts.
        with engine.connect() as verify_conn:
            verify_job_queue_schema(verify_conn)
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM worker_heartbeats WHERE worker_id = :wid"), {"wid": wid})
            if aid is not None:
                conn.execute(text("DELETE FROM job_attempts WHERE id = :id"), {"id": aid})
            if jid is not None:
                conn.execute(text("DELETE FROM jobs WHERE id = :id"), {"id": jid})
            if cid is not None:
                conn.execute(text("DELETE FROM channels WHERE id = :id"), {"id": cid})
            if uid is not None:
                conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": uid})


def verify_ideation_populated_upgrade(
    engine: Engine,
    alembic_env: Mapping[str, str],
    *,
    password_to_redact: str,
) -> None:
    """Upgrade 9f4a2c8e6b1d -> c3d8e1f4a7b2 with populated Milestone 05 rows and assert zero alteration."""
    uid: uuid.UUID | None = None
    cid: uuid.UUID | None = None
    jid: uuid.UUID | None = None
    aid: uuid.UUID | None = None
    audit_id: uuid.UUID | None = None
    wid = "ci-m06-pop-worker"
    try:
        with engine.begin() as conn:
            uid = conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('ci-m06-legacy@example.invalid', 'h-m06') RETURNING id"
                )
            ).scalar_one()
            cid = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name, status, activated_at) "
                    "VALUES (:u, 'm06-legacy-ch', 'M06 Legacy Channel', 'active', now()) RETURNING id"
                ),
                {"u": uid},
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO channel_settings (channel_id, categories) "
                    "VALUES (:c, ARRAY['comedy_memes']::text[])"
                ),
                {"c": cid},
            )
            jid = conn.execute(
                text(
                    "INSERT INTO jobs (channel_id, created_by_user_id, job_type, status, "
                    "idempotency_key, request_fingerprint, attempt_count, started_at, completed_at) "
                    "VALUES (:c, :u, 'mock_noop', 'completed', 'm06-pop-key', :fp, 1, now(), now()) RETURNING id"
                ),
                {"c": cid, "u": uid, "fp": "b" * 64},
            ).scalar_one()
            aid = conn.execute(
                text(
                    "INSERT INTO job_attempts (job_id, channel_id, attempt_number, worker_id, "
                    "worker_name, lease_token, status, started_at, finished_at, duration_ms) "
                    "VALUES (:j, :c, 1, :w, 'ci-worker', gen_random_uuid(), 'succeeded', now(), now(), 12) "
                    "RETURNING id"
                ),
                {"j": jid, "c": cid, "w": wid},
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO worker_heartbeats (worker_id, worker_name, status) "
                    "VALUES (:w, 'ci-worker', 'idle')"
                ),
                {"w": wid},
            )
            audit_id = conn.execute(
                text(
                    "INSERT INTO audit_logs (actor_id, channel_id, action, entity_type, entity_id, details) "
                    "VALUES (:u, :c, 'job.enqueued', 'job', :j, '{\"source\": \"ci-m06\"}'::jsonb) RETURNING id"
                ),
                {"u": uid, "c": cid, "j": jid},
            ).scalar_one()

        run_alembic(
            ["upgrade", EXPECTED_HEAD_REVISION],
            alembic_env,
            password_to_redact=password_to_redact,
        )

        with engine.connect() as conn:
            if (
                conn.execute(text("SELECT slug FROM channels WHERE id = :c"), {"c": cid}).scalar_one()
                != "m06-legacy-ch"
            ):
                raise VerificationError("Populated channels row altered during VF-048 upgrade.")
            if (
                conn.execute(text("SELECT status FROM jobs WHERE id = :j"), {"j": jid}).scalar_one()
                != "completed"
            ):
                raise VerificationError("Populated jobs row altered during VF-048 upgrade.")
            if (
                conn.execute(text("SELECT status FROM job_attempts WHERE id = :a"), {"a": aid}).scalar_one()
                != "succeeded"
            ):
                raise VerificationError("Populated job_attempts row altered during VF-048 upgrade.")
            if (
                conn.execute(text("SELECT status FROM worker_heartbeats WHERE worker_id = :w"), {"w": wid}).scalar_one()
                != "idle"
            ):
                raise VerificationError("Populated worker_heartbeats row altered during VF-048 upgrade.")
            if (
                conn.execute(text("SELECT action FROM audit_logs WHERE id = :a"), {"a": audit_id}).scalar_one()
                != "job.enqueued"
            ):
                raise VerificationError("Populated audit_logs row altered during VF-048 upgrade.")
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM worker_heartbeats WHERE worker_id = :w"), {"w": wid})
            if audit_id is not None:
                conn.execute(text("DELETE FROM audit_logs WHERE id = :id"), {"id": audit_id})
            if aid is not None:
                conn.execute(text("DELETE FROM job_attempts WHERE id = :id"), {"id": aid})
            if jid is not None:
                conn.execute(text("DELETE FROM jobs WHERE id = :id"), {"id": jid})
            if cid is not None:
                conn.execute(text("DELETE FROM channel_settings WHERE channel_id = :c"), {"c": cid})
                conn.execute(text("DELETE FROM channels WHERE id = :c"), {"c": cid})
            if uid is not None:
                conn.execute(text("DELETE FROM users WHERE id = :u"), {"u": uid})


def verify_ideation_head_runtime_constraints(engine: Engine) -> None:
    """Verify Milestone 06 VF-048 constraints, policy locks, FKs, and retention detachment on PG 17."""
    from app.jobs.service import JobLifecycleService

    now = datetime.now(UTC)
    fp1 = "1" * 64
    fp2 = "2" * 64
    fp3 = "3" * 64

    # Part A: Single-connection transactional constraint, FK, policy, and uniqueness checks.
    with engine.connect() as conn:
        outer_tx = conn.begin()
        try:
            owner1 = conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('ci-m06-owner@example.invalid', 'h-m06-rt') RETURNING id"
                )
            ).scalar_one()
            ch1 = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name, status, activated_at) "
                    "VALUES (:u, 'm06-ch1', 'M06 Ch1', 'active', now()) RETURNING id"
                ),
                {"u": owner1},
            ).scalar_one()
            ch2 = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name, status, activated_at) "
                    "VALUES (:u, 'm06-ch2', 'M06 Ch2', 'active', now()) RETURNING id"
                ),
                {"u": owner1},
            ).scalar_one()
            job1 = conn.execute(
                text(
                    "INSERT INTO jobs (channel_id, created_by_user_id, job_type, status, "
                    "idempotency_key, request_fingerprint, attempt_count, started_at, completed_at) "
                    "VALUES (:c, :u, 'mock_noop', 'completed', 'm06-rt-j1', :fp, 1, now(), now()) RETURNING id"
                ),
                {"c": ch1, "u": owner1, "fp": fp1},
            ).scalar_one()
            job2 = conn.execute(
                text(
                    "INSERT INTO jobs (channel_id, created_by_user_id, job_type, status, "
                    "idempotency_key, request_fingerprint, attempt_count, started_at, completed_at) "
                    "VALUES (:c, :u, 'mock_noop', 'completed', 'm06-rt-j2', :fp, 1, now(), now()) RETURNING id"
                ),
                {"c": ch2, "u": owner1, "fp": fp2},
            ).scalar_one()

            # 1. trend_sources: fail-closed defaults, curated_rss/manual_topic URL rules, YouTube policy.
            wiki_src = conn.execute(
                text(
                    "INSERT INTO trend_sources (source_type, source_key, display_name, "
                    "approval_status, collection_permitted, storage_permitted, "
                    "derived_scoring_permitted, ai_processing_permitted, is_enabled) "
                    "VALUES ('wikimedia_pageviews', 'enwiki_top', 'Wikimedia EN Top', "
                    "'approved', true, true, true, true, true) RETURNING id"
                )
            ).scalar_one()
            yt_src = conn.execute(
                text(
                    "INSERT INTO trend_sources (source_type, source_key, display_name, "
                    "approval_status, collection_permitted, storage_permitted, "
                    "derived_scoring_permitted, ai_processing_permitted, retention_max_days, is_enabled) "
                    "VALUES ('youtube_most_popular', 'yt_us', 'YouTube US Popular', "
                    "'approved', true, true, false, false, 30, true) RETURNING id"
                )
            ).scalar_one()
            manual_src = conn.execute(
                text(
                    "INSERT INTO trend_sources (source_type, source_key, display_name, "
                    "approval_status, collection_permitted, storage_permitted, "
                    "derived_scoring_permitted, ai_processing_permitted, is_enabled) "
                    "VALUES ('manual_topic', 'manual_default', 'Manual Operator Topics', "
                    "'approved', true, true, true, true, true) RETURNING id"
                )
            ).scalar_one()

            # Fail-closed defaults on minimal insert
            default_flags = conn.execute(
                text(
                    "INSERT INTO trend_sources (source_type, source_key, display_name, endpoint_url) "
                    "VALUES ('curated_rss', 'rss_feed_1', 'Curated Feed', 'https://feeds.example.com/rss.xml') "
                    "RETURNING is_enabled, approval_status, collection_permitted, storage_permitted, "
                    "derived_scoring_permitted, ai_processing_permitted, commercial_reuse_permitted"
                )
            ).one()
            if default_flags != (False, "pending_review", False, False, False, False, False):
                raise VerificationError(f"Expected fail-closed trend_sources defaults, got {default_flags!r}.")

            _expect_pg_error(
                conn,
                "INSERT INTO trend_sources (source_type, source_key, display_name) "
                "VALUES ('curated_rss', 'rss_no_url', 'No URL RSS')",
                {},
                expected_sqlstate="23514",
                expected_constraint="ck_trend_sources_curated_rss_requires_endpoint",
                case_name="curated_rss requires endpoint_url",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO trend_sources (source_type, source_key, display_name, endpoint_url) "
                "VALUES ('manual_topic', 'manual_with_url', 'Bad Manual', 'https://example.com')",
                {},
                expected_sqlstate="23514",
                expected_constraint="ck_trend_sources_manual_topic_forbids_endpoint",
                case_name="manual_topic forbids endpoint_url",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO trend_sources (source_type, source_key, display_name, endpoint_url) "
                "VALUES ('curated_rss', 'rss_http', 'HTTP RSS', 'http://example.com/feed.xml')",
                {},
                expected_sqlstate="23514",
                expected_constraint="ck_trend_sources_endpoint_url_valid",
                case_name="non-https endpoint_url rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO trend_sources (source_type, source_key, display_name, is_enabled) "
                "VALUES ('google_trends_rss', 'gt_unapproved', 'Unapproved GT', true)",
                {},
                expected_sqlstate="23514",
                expected_constraint="ck_trend_sources_enabled_requires_approved",
                case_name="enabled source requires approved+collection+storage",
            )
            for bad_field, bad_val in (
                ("derived_scoring_permitted", "true"),
                ("ai_processing_permitted", "true"),
                ("retention_max_days", "31"),
            ):
                _expect_pg_error(
                    conn,
                    f"INSERT INTO trend_sources (source_type, source_key, display_name, {bad_field}) "
                    f"VALUES ('youtube_most_popular', 'yt_bad_{bad_field}', 'Bad YT', {bad_val})",
                    {},
                    expected_sqlstate="23514",
                    expected_constraint="ck_trend_sources_youtube_policy",
                    case_name=f"youtube trend_source rejects {bad_field}={bad_val}",
                )

            # 2. trends: composite source_type FK, composite owner+channel FK, YouTube policy, partial uniques.
            wiki_trend = conn.execute(
                text(
                    "INSERT INTO trends (source_id, source_type, visibility_scope, external_id, "
                    "title, topic_fingerprint, derived_scoring_permitted, ai_processing_permitted, "
                    "first_seen_at, last_seen_at, provider_refreshed_at, expires_at) "
                    "VALUES (:sid, 'wikimedia_pageviews', 'public_shared', 'en:Test_Topic', "
                    "'Test Topic', :fp, true, true, :t0, :t0, :t0, :exp) RETURNING id"
                ),
                {"sid": wiki_src, "fp": fp1, "t0": now, "exp": now + timedelta(days=14)},
            ).scalar_one()
            yt_trend = conn.execute(
                text(
                    "INSERT INTO trends (source_id, source_type, visibility_scope, external_id, "
                    "title, topic_fingerprint, derived_scoring_permitted, ai_processing_permitted, "
                    "first_seen_at, last_seen_at, provider_refreshed_at, expires_at) "
                    "VALUES (:sid, 'youtube_most_popular', 'public_shared', 'vid123', "
                    "'YT Video', :fp, false, false, :t0, :t0, :t0, :exp) RETURNING id"
                ),
                {"sid": yt_src, "fp": fp2, "t0": now, "exp": now + timedelta(days=29)},
            ).scalar_one()
            manual_trend = conn.execute(
                text(
                    "INSERT INTO trends (source_id, source_type, visibility_scope, owner_id, channel_id, "
                    "title, topic_fingerprint, derived_scoring_permitted, ai_processing_permitted, "
                    "manual_evidence_refs, first_seen_at, last_seen_at, provider_refreshed_at, expires_at) "
                    "VALUES (:sid, 'manual_topic', 'private_channel', :u, :c, "
                    "'Manual Topic', :fp, true, true, "
                    "'[{\"url\": \"https://example.com/ref\", \"label\": \"Ref\"}]'::jsonb, "
                    ":t0, :t0, :t0, :exp) RETURNING id"
                ),
                {
                    "sid": manual_src,
                    "u": owner1,
                    "c": ch1,
                    "fp": fp3,
                    "t0": now,
                    "exp": now + timedelta(days=30),
                },
            ).scalar_one()

            _expect_pg_error(
                conn,
                "INSERT INTO trends (source_id, source_type, visibility_scope, title, topic_fingerprint, "
                "first_seen_at, last_seen_at, provider_refreshed_at, expires_at) "
                "VALUES (:sid, 'google_trends_rss', 'public_shared', 'Mismatch', :fp, :t0, :t0, :t0, :exp)",
                {"sid": wiki_src, "fp": fp2, "t0": now, "exp": now + timedelta(days=7)},
                expected_sqlstate="23503",
                expected_constraint="fk_trends_source_id_source_type",
                case_name="mismatched source_type rejected by composite FK",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO trends (source_id, source_type, visibility_scope, owner_id, channel_id, "
                "title, topic_fingerprint, first_seen_at, last_seen_at, provider_refreshed_at, expires_at) "
                "VALUES (:sid, 'manual_topic', 'private_channel', :wrong_owner, :c, 'Wrong Owner', :fp, :t0, :t0, :t0, :exp)",
                {
                    "sid": manual_src,
                    "wrong_owner": uuid.uuid4(),
                    "c": ch1,
                    "fp": fp1,
                    "t0": now,
                    "exp": now + timedelta(days=7),
                },
                expected_sqlstate="23503",
                expected_constraint="fk_trends_owner_channel",
                case_name="cross-owner private manual topic rejected by composite owner+channel FK",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO trends (source_id, source_type, visibility_scope, owner_id, channel_id, "
                "title, topic_fingerprint, first_seen_at, last_seen_at, provider_refreshed_at, expires_at) "
                "VALUES (:sid, 'wikimedia_pageviews', 'public_shared', :u, :c, 'Leaked Owner', :fp, :t0, :t0, :t0, :exp)",
                {"sid": wiki_src, "u": owner1, "c": ch1, "fp": fp3, "t0": now, "exp": now + timedelta(days=7)},
                expected_sqlstate="23514",
                expected_constraint="ck_trends_visibility_ownership",
                case_name="public_shared trend forbids owner_id/channel_id",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO trends (source_id, source_type, visibility_scope, title, topic_fingerprint, "
                "manual_evidence_refs, first_seen_at, last_seen_at, provider_refreshed_at, expires_at) "
                "VALUES (:sid, 'wikimedia_pageviews', 'public_shared', 'Public Evidence', :fp, "
                "'[{\"url\": \"https://example.com\"}]'::jsonb, :t0, :t0, :t0, :exp)",
                {"sid": wiki_src, "fp": fp3, "t0": now, "exp": now + timedelta(days=7)},
                expected_sqlstate="23514",
                expected_constraint="ck_trends_manual_evidence_scope",
                case_name="non-manual trend forbids non-empty manual_evidence_refs",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO trends (source_id, source_type, visibility_scope, title, topic_fingerprint, "
                "derived_scoring_permitted, ai_processing_permitted, "
                "first_seen_at, last_seen_at, provider_refreshed_at, expires_at) "
                "VALUES (:sid, 'youtube_most_popular', 'public_shared', 'YT >30d', :fp, false, false, "
                ":t0, :t0, :t0, :exp)",
                {"sid": yt_src, "fp": fp3, "t0": now, "exp": now + timedelta(days=31)},
                expected_sqlstate="23514",
                expected_constraint="ck_trends_youtube_policy",
                case_name="youtube trend rejects expires_at > provider_refreshed_at + 30 days",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO trends (source_id, source_type, visibility_scope, external_id, "
                "title, topic_fingerprint, first_seen_at, last_seen_at, provider_refreshed_at, expires_at) "
                "VALUES (:sid, 'wikimedia_pageviews', 'public_shared', 'en:Test_Topic', "
                "'Dup Ext', :fp, :t0, :t0, :t0, :exp)",
                {"sid": wiki_src, "fp": fp3, "t0": now, "exp": now + timedelta(days=7)},
                expected_sqlstate="23505",
                expected_constraint="ux_trends_source_external_id",
                case_name="duplicate (source_id, external_id) rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO trends (source_id, source_type, visibility_scope, owner_id, channel_id, "
                "title, topic_fingerprint, first_seen_at, last_seen_at, provider_refreshed_at, expires_at) "
                "VALUES (:sid, 'manual_topic', 'private_channel', :u, :c, 'Dup Manual', :fp, :t0, :t0, :t0, :exp)",
                {"sid": manual_src, "u": owner1, "c": ch1, "fp": fp3, "t0": now, "exp": now + timedelta(days=7)},
                expected_sqlstate="23505",
                expected_constraint="ux_trends_private_channel_fingerprint",
                case_name="duplicate active private manual topic rejected",
            )

            # 3. trend_observations: permitted trend succeeds; YouTube trend structurally rejected!
            bucket = now.replace(minute=0, second=0, microsecond=0)
            conn.execute(
                text(
                    "INSERT INTO trend_observations (trend_id, derived_scoring_permitted, "
                    "observed_at, observation_bucket, rank_position, popularity_value, popularity_unit) "
                    "VALUES (:tid, true, :obs, :bkt, 1, NULL, NULL)"
                ),
                {"tid": wiki_trend, "obs": max(now, bucket), "bkt": bucket},
            )
            _expect_pg_error(
                conn,
                "INSERT INTO trend_observations (trend_id, derived_scoring_permitted, "
                "observed_at, observation_bucket) VALUES (:tid, true, :obs, :bkt)",
                {"tid": yt_trend, "obs": max(now, bucket), "bkt": bucket},
                expected_sqlstate="23503",
                expected_constraint="fk_trend_observations_trend_derived_eligible",
                case_name="youtube trend structurally blocked from trend_observations",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO trend_observations (trend_id, derived_scoring_permitted, "
                "observed_at, observation_bucket) VALUES (:tid, false, :obs, :bkt)",
                {"tid": yt_trend, "obs": max(now, bucket), "bkt": bucket},
                expected_sqlstate="23514",
                expected_constraint="ck_trend_observations_derived_scoring_permitted_true",
                case_name="trend_observations forbids derived_scoring_permitted=false",
            )
            # Keep each negative fixture valid except for the constraint under test.
            next_bucket = bucket + timedelta(hours=1)
            _expect_pg_error(
                conn,
                "INSERT INTO trend_observations (trend_id, observed_at, observation_bucket) "
                "VALUES (:tid, :obs, :bkt)",
                {"tid": wiki_trend, "obs": now, "bkt": next_bucket},
                expected_sqlstate="23514",
                expected_constraint="ck_trend_observations_observed_ge_bucket",
                case_name="observation earlier than its bucket rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO trend_observations (trend_id, observed_at, observation_bucket, "
                "popularity_value, popularity_unit) VALUES (:tid, :t, :t, -1, 'views')",
                {"tid": wiki_trend, "t": next_bucket},
                expected_sqlstate="23514",
                expected_constraint="ck_trend_observations_popularity_value_non_negative",
                case_name="negative popularity rejected with valid unit",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO trend_observations (trend_id, derived_scoring_permitted, "
                "observed_at, observation_bucket, popularity_value, popularity_unit) "
                "VALUES (:tid, true, :obs, :bkt, 100, NULL)",
                {"tid": wiki_trend, "obs": next_bucket, "bkt": next_bucket},
                expected_sqlstate="23514",
                expected_constraint="ck_trend_observations_popularity_unit_consistency",
                case_name="popularity_value without popularity_unit rejected",
            )

            # 4. content_ideas: same-channel job & retry FKs, safety-before-ready, self-retry guard.
            idea1 = conn.execute(
                text(
                    "INSERT INTO content_ideas (channel_id, primary_trend_id, source_job_id, "
                    "niche_slug, title, hook, creative_angle, concept_summary, suggested_format, "
                    "target_language, content_classification, fingerprint, safety_status, editorial_status) "
                    "VALUES (:c, :t, :j, 'mystery_horror', 'Valid Short Idea Title', "
                    "'Did you know this happened?', 'A sharp documentary twist on verified archives.', "
                    "'A concise original short concept grounded in public archive sources.', "
                    "'mystery_breakdown', 'en', 'factual', :fp, 'passed', 'ready') RETURNING id"
                ),
                {"c": ch1, "t": manual_trend, "j": job1, "fp": fp1},
            ).scalar_one()

            _expect_pg_error(
                conn,
                "UPDATE content_ideas SET niche_slug = 'double__underscore' WHERE id = :id",
                {"id": idea1},
                expected_sqlstate="23514",
                expected_constraint="ck_content_ideas_niche_slug_format",
                case_name="invalid niche slug rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO content_ideas (channel_id, source_job_id, niche_slug, title, hook, "
                "creative_angle, concept_summary, suggested_format, target_language, "
                "content_classification, fingerprint, safety_status, editorial_status) "
                "VALUES (:c, :j_other, 'mystery_horror', 'Cross Channel Job', 'Hook text here!', "
                "'An original angle with enough length.', 'A concise original short concept summary text.', "
                "'explainer', 'en', 'factual', :fp, 'passed', 'proposed')",
                {"c": ch1, "j_other": job2, "fp": fp2},
                expected_sqlstate="23503",
                expected_constraint="fk_content_ideas_channel_source_job",
                case_name="cross-channel source_job_id rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO content_ideas (channel_id, retried_from_idea_id, niche_slug, title, hook, "
                "creative_angle, concept_summary, suggested_format, target_language, "
                "content_classification, fingerprint, safety_status, editorial_status) "
                "VALUES (:c_other, :i1, 'mystery_horror', 'Cross Channel Retry', 'Hook text here!', "
                "'An original angle with enough length.', 'A concise original short concept summary text.', "
                "'explainer', 'en', 'factual', :fp, 'passed', 'proposed')",
                {"c_other": ch2, "i1": idea1, "fp": fp2},
                expected_sqlstate="23503",
                expected_constraint="fk_content_ideas_channel_retried_from",
                case_name="cross-channel retried_from_idea_id rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO content_ideas (channel_id, niche_slug, title, hook, "
                "creative_angle, concept_summary, suggested_format, target_language, "
                "content_classification, fingerprint, safety_status, editorial_status) "
                "VALUES (:c, 'mystery_horror', 'Unsafe Ready Idea', 'Hook text here!', "
                "'An original angle with enough length.', 'A concise original short concept summary text.', "
                "'explainer', 'en', 'factual', :fp, 'review_required', 'ready')",
                {"c": ch1, "fp": fp3},
                expected_sqlstate="23514",
                expected_constraint="ck_content_ideas_ready_requires_safety",
                case_name="ready idea requires safety_status=passed",
            )
            _expect_pg_error(
                conn,
                "UPDATE content_ideas SET retried_from_idea_id = id WHERE id = :i1",
                {"i1": idea1},
                expected_sqlstate="23514",
                expected_constraint="ck_content_ideas_no_self_retry",
                case_name="content_ideas self-retry rejected",
            )
            _expect_pg_error(
                conn,
                "DELETE FROM jobs WHERE id = :j1",
                {"j1": job1},
                expected_sqlstate="23503",
                expected_constraint="fk_content_ideas_channel_source_job",
                case_name="direct job delete blocked by content_ideas ON DELETE RESTRICT",
            )

            # 5. api_usage: multi-metric per physical_attempt_id, empty-string model_id uniqueness, markers.
            attempt_uuid = uuid.uuid4()
            b_start = now.replace(minute=0, second=0, microsecond=0)
            b_end = b_start + timedelta(minutes=1)
            conn.execute(
                text(
                    "INSERT INTO api_usage (provider, model_id, quota_scope, metric, "
                    "logical_operation_id, physical_attempt_id, request_key, channel_id, job_id, "
                    "window_kind, bucket_start, bucket_end, units_reserved, state, expires_at) "
                    "VALUES ('gemini', '', 'project_default', 'rpm', 'op-1', :pa, 'rk-1', :c, :j, "
                    "'rolling_seconds', :bs, :be, 1, 'reserved', :exp), "
                    "('gemini', 'gemini-2.5-flash', 'project_default', 'tpm', 'op-1', :pa, 'rk-1', :c, :j, "
                    "'rolling_seconds', :bs, :be, 1200, 'reserved', :exp)"
                ),
                {
                    "pa": attempt_uuid,
                    "c": ch1,
                    "j": job1,
                    "bs": b_start,
                    "be": b_end,
                    "exp": now + timedelta(minutes=5),
                },
            )
            _expect_pg_error(
                conn,
                "INSERT INTO api_usage (provider, model_id, quota_scope, metric, "
                "logical_operation_id, physical_attempt_id, request_key, window_kind, "
                "bucket_start, bucket_end, units_reserved, state, expires_at) "
                "VALUES ('gemini', '', 'project_default', 'rpm', 'op-2', :pa, 'rk-1', "
                "'rolling_seconds', :bs, :be, 1, 'reserved', :exp)",
                {"pa": uuid.uuid4(), "bs": b_start, "be": b_end, "exp": now + timedelta(minutes=5)},
                expected_sqlstate="23505",
                expected_constraint="uq_api_usage_scope_metric_request_key",
                case_name="duplicate api_usage with empty-string model_id rejected",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO api_usage (provider, model_id, quota_scope, metric, "
                "logical_operation_id, physical_attempt_id, request_key, window_kind, "
                "bucket_start, bucket_end, units_reserved, state, dispatched_at, expires_at) "
                "VALUES ('gemini', 'gemini-2.5-flash', 'project_default', 'rpd', 'op-3', :pa, 'rk-bad-rel', "
                "'calendar_day_tz', :bs, :be, 1, 'released', :t0, :exp)",
                {"pa": uuid.uuid4(), "bs": b_start, "be": b_end, "t0": now, "exp": now + timedelta(minutes=5)},
                expected_sqlstate="23514",
                expected_constraint="ck_api_usage_non_dispatched_forbids_marker",
                case_name="released api_usage forbids dispatched_at",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO api_usage (provider, model_id, quota_scope, metric, "
                "logical_operation_id, physical_attempt_id, request_key, window_kind, "
                "bucket_start, bucket_end, units_reserved, state, dispatched_at, expires_at) "
                "VALUES ('gemini', 'gemini-2.5-flash', 'project_default', 'rpd', 'op-4', :pa, 'rk-bad-disp', "
                "'calendar_day_tz', :bs, :be, 1, 'dispatching', NULL, :exp)",
                {"pa": uuid.uuid4(), "bs": b_start, "be": b_end, "exp": now + timedelta(minutes=5)},
                expected_sqlstate="23514",
                expected_constraint="ck_api_usage_dispatched_requires_marker",
                case_name="dispatching api_usage requires dispatched_at",
            )
            _expect_pg_error(
                conn,
                "INSERT INTO api_usage (provider, model_id, quota_scope, metric, "
                "logical_operation_id, physical_attempt_id, request_key, window_kind, "
                "bucket_start, bucket_end, units_reserved, state, dispatched_at, expires_at) "
                "VALUES ('gemini', 'gemini-2.5-flash', 'project_default', 'rpd', 'op-5', :pa, 'rk-bad-conf', "
                "'calendar_day_tz', :bs, :be, 1, 'confirmed', :t0, :exp)",
                {"pa": uuid.uuid4(), "bs": b_start, "be": b_end, "t0": now, "exp": now + timedelta(minutes=5)},
                expected_sqlstate="23514",
                expected_constraint="ck_api_usage_confirmed_requires_units",
                case_name="confirmed api_usage requires units_confirmed and reconciled_at",
            )
        finally:
            outer_tx.rollback()

    # Part B: Committed transactional retention detachment & rollback atomicity on PG 17.
    old_ts = now - timedelta(days=45)
    ret_uid: uuid.UUID | None = None
    ret_cid: uuid.UUID | None = None
    ret_jid: uuid.UUID | None = None
    ret_aid: uuid.UUID | None = None
    ret_idea_id: uuid.UUID | None = None
    ret_usage_id: uuid.UUID | None = None
    try:
        with engine.begin() as conn:
            ret_uid = conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('ci-m06-ret@example.invalid', 'h-ret') RETURNING id"
                )
            ).scalar_one()
            ret_cid = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name, status, activated_at) "
                    "VALUES (:u, 'm06-ret-ch', 'M06 Ret', 'active', :t) RETURNING id"
                ),
                {"u": ret_uid, "t": old_ts},
            ).scalar_one()
            ret_jid = conn.execute(
                text(
                    "INSERT INTO jobs (channel_id, created_by_user_id, job_type, status, "
                    "idempotency_key, request_fingerprint, attempt_count, created_at, started_at, completed_at) "
                    "VALUES (:c, :u, 'mock_noop', 'completed', 'm06-ret-job', :fp, 1, :t, :t, :t) RETURNING id"
                ),
                {"c": ret_cid, "u": ret_uid, "fp": fp1, "t": old_ts},
            ).scalar_one()
            ret_aid = conn.execute(
                text(
                    "INSERT INTO job_attempts (job_id, channel_id, attempt_number, worker_id, "
                    "worker_name, lease_token, status, started_at, finished_at, duration_ms, created_at) "
                    "VALUES (:j, :c, 1, 'ret-worker', 'ret-worker', gen_random_uuid(), 'succeeded', "
                    ":t, :t, 5, :t) RETURNING id"
                ),
                {"j": ret_jid, "c": ret_cid, "t": old_ts},
            ).scalar_one()
            ret_idea_id = conn.execute(
                text(
                    "INSERT INTO content_ideas (channel_id, source_job_id, niche_slug, title, hook, "
                    "creative_angle, concept_summary, suggested_format, target_language, "
                    "content_classification, fingerprint, safety_status, editorial_status) "
                    "VALUES (:c, :j, 'comedy_memes', 'Retained Content Idea', 'Why this joke lands fast', "
                    "'Original comedic angle built for retention testing.', "
                    "'A concise concept summary proving ideas survive 30-day job cleanup.', "
                    "'satire_skit', 'en', 'satire', :fp, 'passed', 'ready') RETURNING id"
                ),
                {"c": ret_cid, "j": ret_jid, "fp": fp1},
            ).scalar_one()
            ret_usage_id = conn.execute(
                text(
                    "INSERT INTO api_usage (provider, model_id, quota_scope, metric, "
                    "logical_operation_id, physical_attempt_id, request_key, channel_id, job_id, job_attempt_id, "
                    "window_kind, bucket_start, bucket_end, units_reserved, units_confirmed, dispatched_at, "
                    "reconciled_at, state, expires_at) "
                    "VALUES ('groq', 'llama-3.1-8b-instant', 'project_default', 'rpd', 'ret-op', :pa, "
                    "'ret-rk', :c, :j, :a, 'calendar_day_tz', :bs, :be, 1, 1, :t, :t, 'confirmed', :exp) "
                    "RETURNING id"
                ),
                {
                    "pa": uuid.uuid4(),
                    "c": ret_cid,
                    "j": ret_jid,
                    "a": ret_aid,
                    "bs": old_ts.replace(hour=0, minute=0, second=0, microsecond=0),
                    "be": old_ts.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1),
                    "t": old_ts,
                    "exp": now + timedelta(days=30),
                },
            ).scalar_one()

        svc = JobLifecycleService()
        # Rollback check: calling purge then rolling back preserves job, attempt, and source_job_id.
        with Session(engine) as rb_db:
            rb_res = svc.purge_expired_terminal_jobs(rb_db, retention_days=30, batch_size=50)
            if rb_res.deleted_jobs_count != 1 or rb_res.detached_ideas_count != 1:
                raise VerificationError(f"Unexpected pre-rollback purge result: {rb_res!r}.")
            rb_db.rollback()

        with engine.connect() as conn:
            if conn.execute(text("SELECT source_job_id FROM content_ideas WHERE id = :i"), {"i": ret_idea_id}).scalar_one() != ret_jid:
                raise VerificationError("Rollback failed to restore content_ideas.source_job_id.")
            if conn.execute(text("SELECT COUNT(*) FROM jobs WHERE id = :j"), {"j": ret_jid}).scalar_one() != 1:
                raise VerificationError("Rollback failed to preserve jobs row.")

        # Commit check: purge detaches content_ideas.source_job_id=NULL, preserves idea & api_usage, deletes job+attempt.
        with Session(engine) as commit_db:
            res = svc.purge_expired_terminal_jobs(commit_db, retention_days=30, batch_size=50)
            commit_db.commit()
        if (res.deleted_attempts_count, res.deleted_jobs_count, res.detached_ideas_count) != (1, 1, 1):
            raise VerificationError(f"Unexpected committed purge result: {res!r}.")

        with engine.connect() as conn:
            if conn.execute(text("SELECT COUNT(*) FROM jobs WHERE id = :j"), {"j": ret_jid}).scalar_one() != 0:
                raise VerificationError("Expected expired terminal job to be deleted.")
            if conn.execute(text("SELECT COUNT(*) FROM job_attempts WHERE id = :a"), {"a": ret_aid}).scalar_one() != 0:
                raise VerificationError("Expected expired job attempt to be deleted.")
            if conn.execute(text("SELECT source_job_id FROM content_ideas WHERE id = :i"), {"i": ret_idea_id}).scalar_one() is not None:
                raise VerificationError("Expected content_ideas.source_job_id to be detached to NULL.")
            usage_row = conn.execute(
                text("SELECT job_id, job_attempt_id, state FROM api_usage WHERE id = :u"),
                {"u": ret_usage_id},
            ).one()
            if usage_row != (None, None, "confirmed"):
                raise VerificationError(f"Expected api_usage history to survive with NULL job refs, got {usage_row!r}.")
    finally:
        with engine.begin() as conn:
            if ret_usage_id is not None:
                conn.execute(text("DELETE FROM api_usage WHERE id = :id"), {"id": ret_usage_id})
            if ret_idea_id is not None:
                conn.execute(text("DELETE FROM content_ideas WHERE id = :id"), {"id": ret_idea_id})
            if ret_aid is not None:
                conn.execute(text("DELETE FROM job_attempts WHERE id = :id"), {"id": ret_aid})
            if ret_jid is not None:
                conn.execute(text("DELETE FROM jobs WHERE id = :id"), {"id": ret_jid})
            if ret_cid is not None:
                conn.execute(text("DELETE FROM channels WHERE id = :id"), {"id": ret_cid})
            if ret_uid is not None:
                conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": ret_uid})

    # Verify zero leftover rows across all 19 tables.
    with engine.connect() as conn:
        for table_name in EXPECTED_HEAD_APP_TABLES:
            count = conn.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar_one()
            if count != 0:
                raise VerificationError(
                    f"Expected 0 rows in '{table_name}' after Milestone 06 runtime checks, found {count}."
                )


def verify_ideation_downgrade_safeguard(
    engine: Engine,
    alembic_env: Mapping[str, str],
    *,
    password_to_redact: str,
) -> None:
    """Verify c3d8e1f4a7b2 downgrade refuses data loss on all 5 tables, enforces lock_timeout & isolation."""
    now = datetime.now(UTC)
    fp = "9" * 64
    uid: uuid.UUID | None = None
    cid: uuid.UUID | None = None
    src_id: uuid.UUID | None = None
    trend_id: uuid.UUID | None = None
    obs_id: uuid.UUID | None = None
    idea_id: uuid.UUID | None = None
    usage_id: uuid.UUID | None = None
    try:
        with engine.begin() as conn:
            uid = conn.execute(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('ci-m06-dg@example.invalid', 'h-m06-dg') RETURNING id"
                )
            ).scalar_one()
            cid = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name, status, activated_at) "
                    "VALUES (:u, 'm06-dg-ch', 'M06 DG', 'active', now()) RETURNING id"
                ),
                {"u": uid},
            ).scalar_one()
            src_id = conn.execute(
                text(
                    "INSERT INTO trend_sources (source_type, source_key, display_name, "
                    "approval_status, collection_permitted, storage_permitted, "
                    "derived_scoring_permitted, ai_processing_permitted, is_enabled) "
                    "VALUES ('wikimedia_pageviews', 'dg_wiki', 'DG Wiki', "
                    "'approved', true, true, true, true, true) RETURNING id"
                )
            ).scalar_one()
            trend_id = conn.execute(
                text(
                    "INSERT INTO trends (source_id, source_type, visibility_scope, title, "
                    "topic_fingerprint, derived_scoring_permitted, ai_processing_permitted, "
                    "first_seen_at, last_seen_at, provider_refreshed_at, expires_at) "
                    "VALUES (:sid, 'wikimedia_pageviews', 'public_shared', 'DG Trend', :fp, true, true, "
                    ":t0, :t0, :t0, :exp) RETURNING id"
                ),
                {"sid": src_id, "fp": fp, "t0": now, "exp": now + timedelta(days=7)},
            ).scalar_one()
            bucket = now.replace(minute=0, second=0, microsecond=0)
            obs_id = conn.execute(
                text(
                    "INSERT INTO trend_observations (trend_id, derived_scoring_permitted, "
                    "observed_at, observation_bucket) VALUES (:tid, true, :obs, :bkt) RETURNING id"
                ),
                {"tid": trend_id, "obs": max(now, bucket), "bkt": bucket},
            ).scalar_one()
            idea_id = conn.execute(
                text(
                    "INSERT INTO content_ideas (channel_id, primary_trend_id, niche_slug, title, hook, "
                    "creative_angle, concept_summary, suggested_format, target_language, "
                    "content_classification, fingerprint, safety_status, editorial_status) "
                    "VALUES (:c, :t, 'trending_topics', 'DG Idea Title', 'DG Hook text here!', "
                    "'DG original creative angle text.', 'DG original concept summary with enough length.', "
                    "'explainer', 'en', 'factual', :fp, 'passed', 'proposed') RETURNING id"
                ),
                {"c": cid, "t": trend_id, "fp": fp},
            ).scalar_one()
            usage_id = conn.execute(
                text(
                    "INSERT INTO api_usage (provider, model_id, quota_scope, metric, "
                    "logical_operation_id, physical_attempt_id, request_key, window_kind, "
                    "bucket_start, bucket_end, units_reserved, state, expires_at) "
                    "VALUES ('gemini', 'gemini-2.5-flash', 'project_default', 'rpm', 'dg-op', :pa, "
                    "'dg-rk', 'rolling_seconds', :bs, :be, 1, 'reserved', :exp) RETURNING id"
                ),
                {
                    "pa": uuid.uuid4(),
                    "bs": bucket,
                    "be": bucket + timedelta(minutes=1),
                    "exp": now + timedelta(minutes=5),
                },
            ).scalar_one()

        def _assert_downgrade_refused(expected_table: str) -> None:
            res = subprocess.run(
                [sys.executable, "-m", "alembic", "downgrade", EXPECTED_JOB_QUEUE_REVISION],
                cwd=BACKEND_DIR,
                env=dict(alembic_env),
                capture_output=True,
                text=True,
                check=False,
            )
            out = _redact(f"{res.stdout}\n{res.stderr}", password_to_redact)
            if (
                res.returncode == 0
                or f"Refusing downgrade to {EXPECTED_JOB_QUEUE_REVISION}" not in out
                or expected_table not in out
            ):
                raise VerificationError(
                    f"Expected downgrade refusal mentioning '{expected_table}'.\nOutput:\n{out}"
                )

        # Populated refusal across all 5 tables in check order (api_usage -> content_ideas -> trend_observations -> trends -> trend_sources).
        _assert_downgrade_refused("api_usage")
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM api_usage WHERE id = :id"), {"id": usage_id})
            usage_id = None

        _assert_downgrade_refused("content_ideas")
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM content_ideas WHERE id = :id"), {"id": idea_id})
            idea_id = None

        _assert_downgrade_refused("trend_observations")
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM trend_observations WHERE id = :id"), {"id": obs_id})
            obs_id = None

        _assert_downgrade_refused("trends")
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM trends WHERE id = :id"), {"id": trend_id})
            trend_id = None

        _assert_downgrade_refused("trend_sources")
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM trend_sources WHERE id = :id"), {"id": src_id})
            src_id = None

        # Bounded lock_timeout guard (55P03)
        with engine.connect() as blocker_conn:
            blocker_tx = blocker_conn.begin()
            try:
                blocker_conn.execute(text("SELECT COUNT(*) FROM trend_sources")).scalar_one()
                with engine.connect() as timed_conn:
                    timed_conn.execute(text("SET lock_timeout = '250ms'"))
                    timed_conn.commit()
                    cfg = AlembicConfig(str(BACKEND_DIR / "alembic.ini"))
                    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
                    cfg.attributes["configure_logger"] = False
                    cfg.attributes["connection"] = timed_conn
                    try:
                        alembic_command.downgrade(cfg, EXPECTED_JOB_QUEUE_REVISION)
                    except DBAPIError as exc:
                        orig = exc.orig
                        if not isinstance(orig, psycopg.errors.Error) or orig.sqlstate != "55P03":
                            raise VerificationError(
                                f"Expected SQLSTATE 55P03 on VF-048 downgrade lock timeout, got: {exc!r}."
                            ) from exc
                    else:
                        raise VerificationError(
                            "Expected VF-048 downgrade to fail with 55P03 when trend_sources is locked."
                        )
            finally:
                blocker_tx.rollback()

        # REPEATABLE READ isolation guard (25001)
        rr_engine = create_engine(
            engine.url,
            poolclass=NullPool,
            isolation_level="REPEATABLE READ",
            hide_parameters=True,
        )
        try:
            with rr_engine.connect() as rr_conn:
                cfg = AlembicConfig(str(BACKEND_DIR / "alembic.ini"))
                cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
                cfg.attributes["configure_logger"] = False
                cfg.attributes["connection"] = rr_conn
                try:
                    alembic_command.downgrade(cfg, EXPECTED_JOB_QUEUE_REVISION)
                except DBAPIError as exc:
                    orig = exc.orig
                    if not isinstance(orig, psycopg.errors.Error) or orig.sqlstate != "25001":
                        raise VerificationError(
                            f"Expected SQLSTATE 25001 under REPEATABLE READ VF-048 downgrade, got: {exc!r}."
                        ) from exc
                else:
                    raise VerificationError(
                        "Expected VF-048 downgrade under REPEATABLE READ isolation to fail closed."
                    )
        finally:
            rr_engine.dispose()

        with engine.connect() as verify_conn:
            verify_head_schema(verify_conn)
    finally:
        with engine.begin() as conn:
            if usage_id is not None:
                conn.execute(text("DELETE FROM api_usage WHERE id = :id"), {"id": usage_id})
            if idea_id is not None:
                conn.execute(text("DELETE FROM content_ideas WHERE id = :id"), {"id": idea_id})
            if obs_id is not None:
                conn.execute(text("DELETE FROM trend_observations WHERE id = :id"), {"id": obs_id})
            if trend_id is not None:
                conn.execute(text("DELETE FROM trends WHERE id = :id"), {"id": trend_id})
            if src_id is not None:
                conn.execute(text("DELETE FROM trend_sources WHERE id = :id"), {"id": src_id})
            if cid is not None:
                conn.execute(text("DELETE FROM channels WHERE id = :id"), {"id": cid})
            if uid is not None:
                conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": uid})


def main() -> int:
    """Run full isolated PostgreSQL 17 migration verification end-to-end."""
    url = build_ci_database_url(os.environ)
    password = url.password or ""
    alembic_env = build_alembic_subprocess_env(url)

    engine = create_engine(
        url,
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={"connect_timeout": 10},
    )
    try:
        # 1. Pre-flight target identity and clean empty schema verification.
        with engine.connect() as conn:
            verify_target_identity(conn, require_empty_schema=True)
        print("OK: Verified clean disposable PostgreSQL 17 CI target.")

        # 2. Historical baseline verification: upgrade base -> c6706b1eb6ae.
        run_alembic(["upgrade", EXPECTED_REVISION], alembic_env, password_to_redact=password)
        current_out = run_alembic(
            ["current"], alembic_env, password_to_redact=password
        ).strip()
        if EXPECTED_REVISION not in current_out:
            raise VerificationError(
                f"Expected alembic current to include {EXPECTED_REVISION}, "
                f"got: {current_out!r}."
            )
        print(f"OK: Upgraded base -> {EXPECTED_REVISION}.")

        # 3. Full historical catalog introspection and runtime constraint checks.
        with engine.connect() as conn:
            verify_upgraded_schema(conn)
        print("OK: Verified 4 core tables, 34 columns, 16 constraints, 7 backing + 4 explicit indexes.")

        verify_runtime_constraints(engine)
        print("OK: Verified all historical positive/negative runtime constraints and rollback cleanup.")

        # 4. Verify multi-user single-admin precheck rejects safely before upgrading.
        verify_multi_user_precheck(engine, alembic_env, password_to_redact=password)
        print("OK: Verified 41b22b63caf2 multi-user precheck rejects safely without modifying rows.")

        # 5. Additive authentication migration: upgrade c6706b1eb6ae -> 41b22b63caf2.
        run_alembic(["upgrade", EXPECTED_AUTH_REVISION], alembic_env, password_to_redact=password)
        with engine.connect() as conn:
            verify_auth_schema(conn)
        print(
            f"OK: Upgraded {EXPECTED_REVISION} -> {EXPECTED_AUTH_REVISION} and verified "
            "10 tables, 96 columns, 62 constraints, 18 backing + 21 explicit indexes."
        )

        # 6. Verify 7e3c9b4d1a2f preflight rejection + populated legacy upgrade to 7e3c9b4d1a2f.
        verify_channel_legacy_upgrade_and_preflight(
            engine, alembic_env, password_to_redact=password
        )
        with engine.connect() as conn:
            verify_channel_schema(conn)
        print(
            f"OK: Upgraded {EXPECTED_AUTH_REVISION} -> {EXPECTED_CHANNEL_REVISION} (populated legacy path) "
            "and verified 11 tables, 129 columns, 85 constraints, 19 backing + 24 explicit indexes."
        )

        # 7. Populated upgrade 7e3c9b4d1a2f -> 9f4a2c8e6b1d (VF-038) preserving all legacy rows.
        verify_job_queue_populated_upgrade(
            engine, alembic_env, password_to_redact=password
        )
        with engine.connect() as conn:
            verify_job_queue_schema(conn)
        print(
            f"OK: Upgraded {EXPECTED_CHANNEL_REVISION} -> {EXPECTED_JOB_QUEUE_REVISION} (populated legacy path) "
            "and verified 14 tables, 188 columns, 141 constraints, 26 backing + 34 explicit indexes."
        )

        # 8. Populated upgrade 9f4a2c8e6b1d -> c3d8e1f4a7b2 (VF-048) preserving all Milestone 05 rows.
        verify_ideation_populated_upgrade(
            engine, alembic_env, password_to_redact=password
        )
        head_out = run_alembic(
            ["current"], alembic_env, password_to_redact=password
        ).strip()
        if EXPECTED_HEAD_REVISION not in head_out:
            raise VerificationError(
                f"Expected alembic current to include {EXPECTED_HEAD_REVISION}, "
                f"got: {head_out!r}."
            )
        with engine.connect() as conn:
            verify_head_schema(conn)
        print(
            f"OK: Upgraded {EXPECTED_JOB_QUEUE_REVISION} -> {EXPECTED_HEAD_REVISION} (populated Milestone 05 path) "
            "and verified 19 tables, 304 columns, 246 constraints, 39 backing + 53 explicit indexes."
        )

        # 9. Head runtime constraint checks (auth + channel + background job queue + Milestone 06 ideation/quota).
        verify_head_runtime_constraints(engine)
        verify_channel_head_runtime_constraints(engine)
        verify_job_queue_head_runtime_constraints(engine)
        verify_ideation_head_runtime_constraints(engine)
        print(
            "OK: Verified auth, channel, VF-038 job queue, and VF-048 trend/ideation/quota runtime constraints, "
            "YouTube policy locks, composite FKs, and atomic job-lineage detachment."
        )

        # 10. Verify VF-048 downgrade safeguard, then clean step-down c3d8e1f4a7b2 -> 9f4a2c8e6b1d.
        verify_ideation_downgrade_safeguard(engine, alembic_env, password_to_redact=password)
        with engine.connect() as conn:
            verify_target_identity(
                conn,
                require_empty_schema=False,
                allowed_tables=EXPECTED_HEAD_UPGRADED_TABLES,
            )
        run_alembic(["downgrade", EXPECTED_JOB_QUEUE_REVISION], alembic_env, password_to_redact=password)
        with engine.connect() as conn:
            verify_job_queue_schema(conn)
        print(f"OK: Downgraded {EXPECTED_HEAD_REVISION} -> {EXPECTED_JOB_QUEUE_REVISION} preserving 14 tables.")

        # 11. Verify VF-038 downgrade safeguard, then clean step-down 9f4a2c8e6b1d -> 7e3c9b4d1a2f.
        verify_job_queue_downgrade_safeguard(engine, alembic_env, password_to_redact=password)
        with engine.connect() as conn:
            verify_target_identity(
                conn,
                require_empty_schema=False,
                allowed_tables=EXPECTED_JOB_QUEUE_UPGRADED_TABLES,
            )
        run_alembic(["downgrade", EXPECTED_CHANNEL_REVISION], alembic_env, password_to_redact=password)
        with engine.connect() as conn:
            verify_channel_schema(conn)
        print(f"OK: Downgraded {EXPECTED_JOB_QUEUE_REVISION} -> {EXPECTED_CHANNEL_REVISION} preserving 11 tables.")

        # 12. Verify Milestone 04 downgrade safeguard and clean step-down to 41b22b63caf2 -> c6706b1eb6ae -> base.
        verify_channel_downgrade_safeguard(engine, alembic_env, password_to_redact=password)
        with engine.connect() as conn:
            verify_target_identity(
                conn,
                require_empty_schema=False,
                allowed_tables=EXPECTED_CHANNEL_UPGRADED_TABLES,
            )
        run_alembic(["downgrade", EXPECTED_AUTH_REVISION], alembic_env, password_to_redact=password)
        with engine.connect() as conn:
            verify_auth_schema(conn)
        print(f"OK: Downgraded {EXPECTED_CHANNEL_REVISION} -> {EXPECTED_AUTH_REVISION} preserving 10 tables.")

        run_alembic(["downgrade", EXPECTED_REVISION], alembic_env, password_to_redact=password)
        with engine.connect() as conn:
            verify_upgraded_schema(conn)
        print(f"OK: Downgraded {EXPECTED_AUTH_REVISION} -> {EXPECTED_REVISION} preserving 4 core tables.")

        run_alembic(["downgrade", "base"], alembic_env, password_to_redact=password)
        post_down_current = run_alembic(
            ["current"], alembic_env, password_to_redact=password
        ).strip()
        if post_down_current:
            raise VerificationError(
                f"Expected empty alembic current after downgrade, got: {post_down_current!r}."
            )
        with engine.connect() as conn:
            verify_downgraded_schema(conn)
        print("OK: Revalidated target, downgraded to base, and verified clean removal.")

        # 13. Upgrade empty base -> head directly and repeat complete 19-table verification.
        run_alembic(["upgrade", "head"], alembic_env, password_to_redact=password)
        reupgrade_current = run_alembic(
            ["current"], alembic_env, password_to_redact=password
        ).strip()
        if EXPECTED_HEAD_REVISION not in reupgrade_current:
            raise VerificationError(
                f"Expected alembic current to include {EXPECTED_HEAD_REVISION} after re-upgrade, "
                f"got: {reupgrade_current!r}."
            )
        with engine.connect() as conn:
            verify_head_schema(conn)
        print(f"OK: Re-upgraded empty base -> {EXPECTED_HEAD_REVISION} and re-verified full 19-table schema.")

        # 14. Run alembic check for ORM metadata drift across all 19 tables.
        run_alembic(["check"], alembic_env, password_to_redact=password)
        print("OK: 'alembic check' confirmed zero schema drift against ORM metadata.")
    finally:
        engine.dispose()

    print("ALL POSTGRESQL 17 MIGRATION VERIFICATION CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
