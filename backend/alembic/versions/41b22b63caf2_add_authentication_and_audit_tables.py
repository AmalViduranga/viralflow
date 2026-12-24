"""add authentication and audit tables

Revision ID: 41b22b63caf2
Revises: c6706b1eb6ae
Create Date: 2026-12-18 17:49:45.779213
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "41b22b63caf2"
down_revision: Union[str, Sequence[str], None] = "c6706b1eb6ae"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_SINGLE_ADMIN_PRECHECK_SQL = """
DO $$
DECLARE
    user_count bigint;
BEGIN
    SELECT COUNT(*) INTO user_count FROM users;
    IF user_count > 1 THEN
        RAISE EXCEPTION
            'Cannot enforce single-administrator invariant (ux_users_single_admin): '
            'table users contains % rows. Resolve duplicate accounts manually before '
            're-running this migration; existing user data was not modified.',
            user_count
            USING ERRCODE = '23505';
    END IF;
END $$
""".strip()


def upgrade() -> None:
    """Add single-admin index on users plus authentication and audit tables."""
    # Fail safely with a sanitized, actionable error if multiple users already
    # exist; never automatically delete or modify existing user records.
    op.execute(_SINGLE_ADMIN_PRECHECK_SQL)
    op.create_index(
        op.f("ux_users_single_admin"),
        "users",
        [sa.text("(true)")],
        unique=True,
    )

    op.create_table(
        "auth_sessions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("token_digest", sa.Text(), nullable=False),
        sa.Column("csrf_token", sa.Text(), nullable=False),
        sa.Column("device_label", sa.Text(), nullable=False),
        sa.Column("ip_prefix", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_activity_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("idle_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("absolute_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoke_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "last_activity_at >= created_at",
            name=op.f("ck_auth_sessions_last_activity_at_gte_created_at"),
        ),
        sa.CheckConstraint(
            "idle_expires_at > created_at AND idle_expires_at <= absolute_expires_at",
            name=op.f("ck_auth_sessions_idle_expires_at_bounds"),
        ),
        sa.CheckConstraint(
            "absolute_expires_at > created_at",
            name=op.f("ck_auth_sessions_absolute_expires_at_gt_created_at"),
        ),
        sa.CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at",
            name=op.f("ck_auth_sessions_revoked_at_gte_created_at"),
        ),
        sa.CheckConstraint(
            "revoke_reason IS NULL OR revoke_reason IN ("
            "'logout', 'logout_all', 'remote_revoke', 'password_change', "
            "'password_reset', 'mfa_recovery', 'session_rotated', "
            "'session_limit_exceeded', 'admin_revoke_all', 'admin_disabled'"
            ")",
            name=op.f("ck_auth_sessions_revoke_reason"),
        ),
        sa.CheckConstraint(
            "revoked_at IS NULL OR revoke_reason IS NOT NULL",
            name=op.f("ck_auth_sessions_revoked_requires_reason"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_auth_sessions_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_auth_sessions")),
        sa.UniqueConstraint(
            "token_digest",
            name=op.f("uq_auth_sessions_token_digest"),
        ),
    )
    op.create_index(
        op.f("ix_auth_sessions_user_id_revoked_at_absolute_expires_at"),
        "auth_sessions",
        ["user_id", "revoked_at", "absolute_expires_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_auth_sessions_absolute_expires_at"),
        "auth_sessions",
        ["absolute_expires_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_auth_sessions_idle_expires_at"),
        "auth_sessions",
        ["idle_expires_at"],
        unique=False,
    )

    op.create_table(
        "auth_challenges",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("token_digest", sa.Text(), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "max_attempts",
            sa.Integer(),
            server_default=sa.text("5"),
            nullable=False,
        ),
        sa.Column("device_label", sa.Text(), nullable=False),
        sa.Column("ip_prefix", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "purpose IN ('mfa_verify', 'mfa_enroll')",
            name=op.f("ck_auth_challenges_purpose"),
        ),
        sa.CheckConstraint(
            "attempt_count >= 0 AND attempt_count <= max_attempts",
            name=op.f("ck_auth_challenges_attempt_count_bounds"),
        ),
        sa.CheckConstraint(
            "max_attempts > 0",
            name=op.f("ck_auth_challenges_max_attempts_positive"),
        ),
        sa.CheckConstraint(
            "expires_at > created_at",
            name=op.f("ck_auth_challenges_expires_at_gt_created_at"),
        ),
        sa.CheckConstraint(
            "consumed_at IS NULL OR consumed_at >= created_at",
            name=op.f("ck_auth_challenges_consumed_at_gte_created_at"),
        ),
        sa.CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at",
            name=op.f("ck_auth_challenges_revoked_at_gte_created_at"),
        ),
        sa.CheckConstraint(
            "NOT (consumed_at IS NOT NULL AND revoked_at IS NOT NULL)",
            name=op.f("ck_auth_challenges_consumed_and_revoked_mutually_exclusive"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_auth_challenges_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_auth_challenges")),
        sa.UniqueConstraint(
            "token_digest",
            name=op.f("uq_auth_challenges_token_digest"),
        ),
        sa.UniqueConstraint(
            "user_id",
            "id",
            name=op.f("uq_auth_challenges_user_id_id"),
        ),
    )
    op.create_index(
        op.f("ix_auth_challenges_user_id_expires_at"),
        "auth_challenges",
        ["user_id", "expires_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_auth_challenges_expires_at"),
        "auth_challenges",
        ["expires_at"],
        unique=False,
    )

    op.create_table(
        "auth_totp_credentials",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "enrollment_challenge_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
        sa.Column("secret_ciphertext", sa.Text(), nullable=False),
        sa.Column("key_version", sa.Text(), nullable=False),
        sa.Column(
            "algorithm",
            sa.Text(),
            server_default=sa.text("'SHA1'"),
            nullable=False,
        ),
        sa.Column(
            "digits",
            sa.Integer(),
            server_default=sa.text("6"),
            nullable=False,
        ),
        sa.Column(
            "period_seconds",
            sa.Integer(),
            server_default=sa.text("30"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Text(),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("last_used_step", sa.BigInteger(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True),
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
            "algorithm IN ('SHA1', 'SHA256', 'SHA512')",
            name=op.f("ck_auth_totp_credentials_algorithm"),
        ),
        sa.CheckConstraint(
            "digits IN (6, 8)",
            name=op.f("ck_auth_totp_credentials_digits"),
        ),
        sa.CheckConstraint(
            "period_seconds = 30",
            name=op.f("ck_auth_totp_credentials_period_seconds"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'active', 'disabled')",
            name=op.f("ck_auth_totp_credentials_status"),
        ),
        sa.CheckConstraint(
            "last_used_step IS NULL OR last_used_step >= 0",
            name=op.f("ck_auth_totp_credentials_last_used_step_non_negative"),
        ),
        sa.CheckConstraint(
            "status <> 'active' OR confirmed_at IS NOT NULL",
            name=op.f("ck_auth_totp_credentials_active_requires_confirmed_at"),
        ),
        sa.CheckConstraint(
            "status <> 'disabled' OR disabled_at IS NOT NULL",
            name=op.f("ck_auth_totp_credentials_disabled_requires_disabled_at"),
        ),
        sa.CheckConstraint(
            "(status = 'pending' AND enrollment_challenge_id IS NOT NULL) "
            "OR (status <> 'pending' AND enrollment_challenge_id IS NULL)",
            name=op.f("ck_auth_totp_credentials_pending_requires_challenge"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_auth_totp_credentials_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "enrollment_challenge_id"],
            ["auth_challenges.user_id", "auth_challenges.id"],
            name=op.f("fk_auth_totp_credentials_enrollment_challenge"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_auth_totp_credentials")),
    )
    op.create_index(
        op.f("ux_auth_totp_credentials_user_active"),
        "auth_totp_credentials",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        op.f("ux_auth_totp_credentials_user_pending"),
        "auth_totp_credentials",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        op.f("ux_auth_totp_credentials_enrollment_challenge"),
        "auth_totp_credentials",
        ["enrollment_challenge_id"],
        unique=True,
        postgresql_where=sa.text("enrollment_challenge_id IS NOT NULL"),
    )
    op.create_index(
        op.f("ix_auth_totp_credentials_user_id_status"),
        "auth_totp_credentials",
        ["user_id", "status"],
        unique=False,
    )

    op.create_table(
        "auth_recovery_codes",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("batch_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("code_digest", sa.Text(), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "used_at IS NULL OR used_at >= created_at",
            name=op.f("ck_auth_recovery_codes_used_at_gte_created_at"),
        ),
        sa.CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at",
            name=op.f("ck_auth_recovery_codes_revoked_at_gte_created_at"),
        ),
        sa.CheckConstraint(
            "NOT (used_at IS NOT NULL AND revoked_at IS NOT NULL)",
            name=op.f("ck_auth_recovery_codes_used_and_revoked_mutually_exclusive"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_auth_recovery_codes_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_auth_recovery_codes")),
        sa.UniqueConstraint(
            "user_id",
            "code_digest",
            name=op.f("uq_auth_recovery_codes_user_id_code_digest"),
        ),
    )
    op.create_index(
        op.f("ix_auth_recovery_codes_user_id_batch_id"),
        "auth_recovery_codes",
        ["user_id", "batch_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_auth_recovery_codes_user_id_unused"),
        "auth_recovery_codes",
        ["user_id"],
        unique=False,
        postgresql_where=sa.text("used_at IS NULL AND revoked_at IS NULL"),
    )

    op.create_table(
        "auth_rate_limits",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("bucket_key", sa.Text(), nullable=False),
        sa.Column(
            "failure_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "window_started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("blocked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "last_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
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
            "scope IN ('login_account', 'login_ip', 'mfa_verify', 'recovery_verify')",
            name=op.f("ck_auth_rate_limits_scope"),
        ),
        sa.CheckConstraint(
            "failure_count >= 0",
            name=op.f("ck_auth_rate_limits_failure_count_non_negative"),
        ),
        sa.CheckConstraint(
            "blocked_until IS NULL OR blocked_until >= last_attempt_at",
            name=op.f("ck_auth_rate_limits_blocked_until_gte_last_attempt"),
        ),
        sa.CheckConstraint(
            "last_attempt_at >= window_started_at",
            name=op.f("ck_auth_rate_limits_last_attempt_gte_window_start"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_auth_rate_limits")),
        sa.UniqueConstraint(
            "scope",
            "bucket_key",
            name=op.f("uq_auth_rate_limits_scope_bucket_key"),
        ),
    )
    op.create_index(
        op.f("ix_auth_rate_limits_blocked_until"),
        "auth_rate_limits",
        ["blocked_until"],
        unique=False,
    )
    op.create_index(
        op.f("ix_auth_rate_limits_last_attempt_at"),
        "auth_rate_limits",
        ["last_attempt_at"],
        unique=False,
    )

    op.create_table(
        "audit_logs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("actor_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("channel_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("entity_type", sa.Text(), nullable=False),
        sa.Column("entity_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name=op.f("fk_audit_logs_actor_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_audit_logs_channel_id_channels"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_logs")),
    )
    op.create_index(
        op.f("ix_audit_logs_channel_id_created_at"),
        "audit_logs",
        ["channel_id", "created_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_audit_logs_actor_id_created_at"),
        "audit_logs",
        ["actor_id", "created_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_audit_logs_entity_type_entity_id"),
        "audit_logs",
        ["entity_type", "entity_id"],
        unique=False,
    )


def downgrade() -> None:
    """Revert authentication and audit tables while preserving the four core tables.

    WARNING: Downgrading this revision on a database where authentication has
    been used permanently deletes all rows in ``audit_logs``,
    ``auth_rate_limits``, ``auth_recovery_codes``, ``auth_totp_credentials``,
    ``auth_challenges``, and ``auth_sessions``, and drops the single-admin
    unique index on ``users`` (while preserving ``users``, ``channels``,
    ``channel_settings``, and ``social_accounts``).
    """
    op.drop_index(
        op.f("ix_audit_logs_entity_type_entity_id"),
        table_name="audit_logs",
    )
    op.drop_index(
        op.f("ix_audit_logs_actor_id_created_at"),
        table_name="audit_logs",
    )
    op.drop_index(
        op.f("ix_audit_logs_channel_id_created_at"),
        table_name="audit_logs",
    )
    op.drop_table("audit_logs")

    op.drop_index(
        op.f("ix_auth_rate_limits_last_attempt_at"),
        table_name="auth_rate_limits",
    )
    op.drop_index(
        op.f("ix_auth_rate_limits_blocked_until"),
        table_name="auth_rate_limits",
    )
    op.drop_table("auth_rate_limits")

    op.drop_index(
        op.f("ix_auth_recovery_codes_user_id_unused"),
        table_name="auth_recovery_codes",
        postgresql_where=sa.text("used_at IS NULL AND revoked_at IS NULL"),
    )
    op.drop_index(
        op.f("ix_auth_recovery_codes_user_id_batch_id"),
        table_name="auth_recovery_codes",
    )
    op.drop_table("auth_recovery_codes")

    op.drop_index(
        op.f("ix_auth_totp_credentials_user_id_status"),
        table_name="auth_totp_credentials",
    )
    op.drop_index(
        op.f("ux_auth_totp_credentials_enrollment_challenge"),
        table_name="auth_totp_credentials",
        postgresql_where=sa.text("enrollment_challenge_id IS NOT NULL"),
    )
    op.drop_index(
        op.f("ux_auth_totp_credentials_user_pending"),
        table_name="auth_totp_credentials",
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.drop_index(
        op.f("ux_auth_totp_credentials_user_active"),
        table_name="auth_totp_credentials",
        postgresql_where=sa.text("status = 'active'"),
    )
    op.drop_table("auth_totp_credentials")

    op.drop_index(
        op.f("ix_auth_challenges_expires_at"),
        table_name="auth_challenges",
    )
    op.drop_index(
        op.f("ix_auth_challenges_user_id_expires_at"),
        table_name="auth_challenges",
    )
    op.drop_table("auth_challenges")

    op.drop_index(
        op.f("ix_auth_sessions_idle_expires_at"),
        table_name="auth_sessions",
    )
    op.drop_index(
        op.f("ix_auth_sessions_absolute_expires_at"),
        table_name="auth_sessions",
    )
    op.drop_index(
        op.f("ix_auth_sessions_user_id_revoked_at_absolute_expires_at"),
        table_name="auth_sessions",
    )
    op.drop_table("auth_sessions")

    op.drop_index(
        op.f("ux_users_single_admin"),
        table_name="users",
    )
