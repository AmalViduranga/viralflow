"""Offline schema, constraint, relationship, and PostgreSQL DDL tests for auth ORM models.

Note: These tests perform offline SQLAlchemy metadata inspection, ORM mapper
verification, safe __repr__ checks, and PostgreSQL dialect DDL compilation
without connecting to any live PostgreSQL server. Compiled SQL validates schema
definitions only and does not prove PostgreSQL runtime constraint enforcement;
live PostgreSQL 17 verification runs separately in CI and controlled dev steps.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import uuid
import warnings

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Integer,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    inspect,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateIndex, CreateTable

from app.db import models as db_models
from app.db.base import Base
from app.models import (
    AuditLog,
    AuthChallenge,
    AuthChallengePurpose,
    AuthRateLimit,
    AuthRateLimitScope,
    AuthRecoveryCode,
    AuthSession,
    AuthSessionRevokeReason,
    AuthTotpCredential,
    Channel,
    ChannelSettings,
    SocialAccount,
    TotpAlgorithm,
    TotpCredentialStatus,
    User,
)

EXPECTED_CORE_TABLES: tuple[str, ...] = (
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
EXPECTED_ALL_TABLES: frozenset[str] = frozenset(
    (*EXPECTED_CORE_TABLES, *EXPECTED_AUTH_TABLES)
)

FORBIDDEN_PLAINTEXT_COLUMNS: frozenset[str] = frozenset(
    {
        "password",
        "raw_password",
        "session_token",
        "raw_token",
        "bearer_token",
        "challenge_token",
        "totp_secret",
        "plaintext_secret",
        "recovery_code",
        "plaintext_code",
        "oauth_token",
        "access_token",
        "refresh_token",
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


def test_all_six_auth_models_registered_and_metadata_has_ten_tables() -> None:
    """Central model hub registers all 6 auth/audit models for 10 total tables."""
    assert db_models.Base is Base
    auth_models = (
        AuthSession,
        AuthChallenge,
        AuthTotpCredential,
        AuthRecoveryCode,
        AuthRateLimit,
        AuditLog,
    )
    for model_cls in auth_models:
        assert issubclass(model_cls, Base)
        assert model_cls.metadata is Base.metadata
        assert hasattr(db_models, model_cls.__name__)

    assert set(Base.metadata.tables.keys()) == EXPECTED_ALL_TABLES
    assert len(Base.metadata.tables) == 10

    # Verify topological FK order places every parent before its children.
    sorted_names = [t.name for t in Base.metadata.sorted_tables]
    assert len(sorted_names) == 10
    assert sorted_names.index("users") < sorted_names.index("auth_sessions")
    assert sorted_names.index("users") < sorted_names.index("auth_challenges")
    assert sorted_names.index("auth_challenges") < sorted_names.index(
        "auth_totp_credentials"
    )
    assert sorted_names.index("users") < sorted_names.index("auth_recovery_codes")
    assert sorted_names.index("users") < sorted_names.index("audit_logs")
    assert sorted_names.index("channels") < sorted_names.index("audit_logs")


def test_mappers_configure_without_any_sqlalchemy_warnings() -> None:
    """SQLAlchemy mappers and overlapping composite FKs configure with zero warnings."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        configure_mappers()

    for model_cls in (
        User,
        Channel,
        ChannelSettings,
        SocialAccount,
        AuthSession,
        AuthChallenge,
        AuthTotpCredential,
        AuthRecoveryCode,
        AuthRateLimit,
        AuditLog,
    ):
        mapper = inspect(model_cls)
        assert mapper.local_table is Base.metadata.tables[model_cls.__tablename__]


def test_users_single_admin_expression_index_defined_and_compiles() -> None:
    """users defines ux_users_single_admin on ((true)) alongside ux_users_email_lower."""
    table = Base.metadata.tables["users"]
    indexes = {idx.name: idx for idx in table.indexes}
    assert {"ux_users_email_lower", "ux_users_single_admin"} <= set(indexes.keys())
    assert indexes["ux_users_single_admin"].unique is True

    ddl = _compile_table_ddl("users")
    assert "CREATE UNIQUE INDEX ux_users_single_admin ON users ((true))" in ddl
    assert "CREATE UNIQUE INDEX ux_users_email_lower ON users (lower(email))" in ddl


def test_auth_sessions_columns_constraints_indexes_and_ddl() -> None:
    """auth_sessions enforces expiry bounds, revoke reasons, FKs, and cleanup indexes."""
    table = Base.metadata.tables["auth_sessions"]
    assert list(table.columns.keys()) == [
        "id",
        "user_id",
        "token_digest",
        "csrf_token",
        "device_label",
        "ip_prefix",
        "created_at",
        "last_activity_at",
        "idle_expires_at",
        "absolute_expires_at",
        "revoked_at",
        "revoke_reason",
    ]

    assert isinstance(table.c.id.type, postgresql.UUID)
    assert table.c.id.primary_key is True
    assert "gen_random_uuid()" in str(table.c.id.server_default.arg)

    assert isinstance(table.c.user_id.type, postgresql.UUID)
    assert table.c.user_id.nullable is False
    fks = list(table.c.user_id.foreign_keys)
    assert len(fks) == 1
    assert fks[0].target_fullname == "users.id"
    assert fks[0].ondelete == "RESTRICT"

    for col_name in ("token_digest", "csrf_token", "device_label"):
        assert isinstance(table.c[col_name].type, Text)
        assert table.c[col_name].nullable is False
    assert isinstance(table.c.ip_prefix.type, Text)
    assert table.c.ip_prefix.nullable is True
    assert isinstance(table.c.revoke_reason.type, Text)
    assert table.c.revoke_reason.nullable is True

    for ts_col in (
        "created_at",
        "last_activity_at",
        "idle_expires_at",
        "absolute_expires_at",
        "revoked_at",
    ):
        assert isinstance(table.c[ts_col].type, DateTime)
        assert table.c[ts_col].type.timezone is True
    assert table.c.created_at.nullable is False
    assert table.c.created_at.server_default is not None
    assert table.c.last_activity_at.nullable is False
    assert table.c.last_activity_at.server_default is not None
    assert table.c.idle_expires_at.nullable is False
    assert table.c.absolute_expires_at.nullable is False
    assert table.c.revoked_at.nullable is True

    uniques = {
        c.name: [col.name for col in c.columns]
        for c in table.constraints
        if isinstance(c, UniqueConstraint)
    }
    assert uniques == {"uq_auth_sessions_token_digest": ["token_digest"]}

    checks = {
        c.name: str(c.sqltext)
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    assert (
        checks["ck_auth_sessions_last_activity_at_gte_created_at"]
        == "last_activity_at >= created_at"
    )
    assert (
        checks["ck_auth_sessions_idle_expires_at_bounds"]
        == "idle_expires_at > created_at AND idle_expires_at <= absolute_expires_at"
    )
    assert (
        checks["ck_auth_sessions_absolute_expires_at_gt_created_at"]
        == "absolute_expires_at > created_at"
    )
    assert (
        checks["ck_auth_sessions_revoked_at_gte_created_at"]
        == "revoked_at IS NULL OR revoked_at >= created_at"
    )
    assert (
        checks["ck_auth_sessions_revoked_requires_reason"]
        == "revoked_at IS NULL OR revoke_reason IS NOT NULL"
    )
    expected_reasons = {
        "logout",
        "logout_all",
        "remote_revoke",
        "password_change",
        "password_reset",
        "mfa_recovery",
        "session_rotated",
        "session_limit_exceeded",
        "admin_revoke_all",
        "admin_disabled",
    }
    assert {r.value for r in AuthSessionRevokeReason} == expected_reasons
    for reason in expected_reasons:
        assert f"'{reason}'" in checks["ck_auth_sessions_revoke_reason"]

    indexes = {idx.name: [c.name for c in idx.columns] for idx in table.indexes}
    assert indexes == {
        "ix_auth_sessions_user_id_revoked_at_absolute_expires_at": [
            "user_id",
            "revoked_at",
            "absolute_expires_at",
        ],
        "ix_auth_sessions_absolute_expires_at": ["absolute_expires_at"],
        "ix_auth_sessions_idle_expires_at": ["idle_expires_at"],
    }

    ddl = _compile_table_ddl("auth_sessions")
    assert "CONSTRAINT fk_auth_sessions_user_id_users FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE RESTRICT" in ddl
    assert "CONSTRAINT uq_auth_sessions_token_digest UNIQUE (token_digest)" in ddl


def test_auth_challenges_columns_constraints_indexes_and_composite_unique() -> None:
    """auth_challenges enforces attempts, consumed/revoked exclusion, and (user_id, id) UK."""
    table = Base.metadata.tables["auth_challenges"]
    assert list(table.columns.keys()) == [
        "id",
        "user_id",
        "token_digest",
        "purpose",
        "attempt_count",
        "max_attempts",
        "device_label",
        "ip_prefix",
        "expires_at",
        "consumed_at",
        "revoked_at",
        "created_at",
    ]

    assert isinstance(table.c.attempt_count.type, Integer)
    assert str(table.c.attempt_count.server_default.arg) == "0"
    assert isinstance(table.c.max_attempts.type, Integer)
    assert str(table.c.max_attempts.server_default.arg) == "5"
    assert {p.value for p in AuthChallengePurpose} == {"mfa_verify", "mfa_enroll"}

    fks = list(table.c.user_id.foreign_keys)
    assert len(fks) == 1
    assert fks[0].target_fullname == "users.id"
    assert fks[0].ondelete == "RESTRICT"

    uniques = {
        c.name: [col.name for col in c.columns]
        for c in table.constraints
        if isinstance(c, UniqueConstraint)
    }
    assert uniques == {
        "uq_auth_challenges_token_digest": ["token_digest"],
        "uq_auth_challenges_user_id_id": ["user_id", "id"],
    }

    checks = {
        c.name: str(c.sqltext)
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    assert checks["ck_auth_challenges_purpose"] == "purpose IN ('mfa_verify', 'mfa_enroll')"
    assert (
        checks["ck_auth_challenges_attempt_count_bounds"]
        == "attempt_count >= 0 AND attempt_count <= max_attempts"
    )
    assert checks["ck_auth_challenges_max_attempts_positive"] == "max_attempts > 0"
    assert checks["ck_auth_challenges_expires_at_gt_created_at"] == "expires_at > created_at"
    assert (
        checks["ck_auth_challenges_consumed_at_gte_created_at"]
        == "consumed_at IS NULL OR consumed_at >= created_at"
    )
    assert (
        checks["ck_auth_challenges_revoked_at_gte_created_at"]
        == "revoked_at IS NULL OR revoked_at >= created_at"
    )
    assert (
        checks["ck_auth_challenges_consumed_and_revoked_mutually_exclusive"]
        == "NOT (consumed_at IS NOT NULL AND revoked_at IS NOT NULL)"
    )

    indexes = {idx.name: [c.name for c in idx.columns] for idx in table.indexes}
    assert indexes == {
        "ix_auth_challenges_user_id_expires_at": ["user_id", "expires_at"],
        "ix_auth_challenges_expires_at": ["expires_at"],
    }


def test_auth_totp_credentials_composite_fk_checks_and_partial_uniques() -> None:
    """auth_totp_credentials binds pending rows to auth_challenges and enforces partial uniques."""
    table = Base.metadata.tables["auth_totp_credentials"]
    assert list(table.columns.keys()) == [
        "id",
        "user_id",
        "enrollment_challenge_id",
        "secret_ciphertext",
        "key_version",
        "algorithm",
        "digits",
        "period_seconds",
        "status",
        "last_used_step",
        "confirmed_at",
        "disabled_at",
        "created_at",
        "updated_at",
    ]

    assert isinstance(table.c.enrollment_challenge_id.type, postgresql.UUID)
    assert table.c.enrollment_challenge_id.nullable is True
    assert isinstance(table.c.last_used_step.type, BigInteger)
    assert table.c.last_used_step.nullable is True
    assert str(table.c.algorithm.server_default.arg) == "'SHA1'"
    assert str(table.c.digits.server_default.arg) == "6"
    assert str(table.c.period_seconds.server_default.arg) == "30"
    assert str(table.c.status.server_default.arg) == "'pending'"
    assert table.c.updated_at.onupdate is not None

    assert {a.value for a in TotpAlgorithm} == {"SHA1", "SHA256", "SHA512"}
    assert {s.value for s in TotpCredentialStatus} == {"pending", "active", "disabled"}

    fk_constraints = {
        c.name: (
            [el.parent.name for el in c.elements],
            [el.target_fullname for el in c.elements],
            c.ondelete,
        )
        for c in table.constraints
        if isinstance(c, ForeignKeyConstraint)
    }
    assert fk_constraints == {
        "fk_auth_totp_credentials_user_id_users": (
            ["user_id"],
            ["users.id"],
            "RESTRICT",
        ),
        "fk_auth_totp_credentials_enrollment_challenge": (
            ["user_id", "enrollment_challenge_id"],
            ["auth_challenges.user_id", "auth_challenges.id"],
            "RESTRICT",
        ),
    }

    checks = {
        c.name: str(c.sqltext)
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    assert checks["ck_auth_totp_credentials_algorithm"] == "algorithm IN ('SHA1', 'SHA256', 'SHA512')"
    assert checks["ck_auth_totp_credentials_digits"] == "digits IN (6, 8)"
    assert checks["ck_auth_totp_credentials_period_seconds"] == "period_seconds = 30"
    assert checks["ck_auth_totp_credentials_status"] == "status IN ('pending', 'active', 'disabled')"
    assert (
        checks["ck_auth_totp_credentials_last_used_step_non_negative"]
        == "last_used_step IS NULL OR last_used_step >= 0"
    )
    assert (
        checks["ck_auth_totp_credentials_active_requires_confirmed_at"]
        == "status <> 'active' OR confirmed_at IS NOT NULL"
    )
    assert (
        checks["ck_auth_totp_credentials_disabled_requires_disabled_at"]
        == "status <> 'disabled' OR disabled_at IS NOT NULL"
    )
    assert (
        checks["ck_auth_totp_credentials_pending_requires_challenge"]
        == "(status = 'pending' AND enrollment_challenge_id IS NOT NULL) "
        "OR (status <> 'pending' AND enrollment_challenge_id IS NULL)"
    )

    indexes = {idx.name: idx for idx in table.indexes}
    assert set(indexes.keys()) == {
        "ux_auth_totp_credentials_user_active",
        "ux_auth_totp_credentials_user_pending",
        "ux_auth_totp_credentials_enrollment_challenge",
        "ix_auth_totp_credentials_user_id_status",
    }
    assert indexes["ux_auth_totp_credentials_user_active"].unique is True
    assert (
        str(indexes["ux_auth_totp_credentials_user_active"].dialect_options["postgresql"]["where"])
        == "status = 'active'"
    )
    assert indexes["ux_auth_totp_credentials_user_pending"].unique is True
    assert (
        str(indexes["ux_auth_totp_credentials_user_pending"].dialect_options["postgresql"]["where"])
        == "status = 'pending'"
    )
    assert indexes["ux_auth_totp_credentials_enrollment_challenge"].unique is True
    assert (
        str(
            indexes["ux_auth_totp_credentials_enrollment_challenge"].dialect_options[
                "postgresql"
            ]["where"]
        )
        == "enrollment_challenge_id IS NOT NULL"
    )

    ddl = _compile_table_ddl("auth_totp_credentials")
    assert (
        "CONSTRAINT fk_auth_totp_credentials_enrollment_challenge "
        "FOREIGN KEY(user_id, enrollment_challenge_id) "
        "REFERENCES auth_challenges (user_id, id) ON DELETE RESTRICT"
    ) in ddl
    assert (
        "CREATE UNIQUE INDEX ux_auth_totp_credentials_user_active "
        "ON auth_totp_credentials (user_id) WHERE status = 'active'"
    ) in ddl
    assert (
        "CREATE UNIQUE INDEX ux_auth_totp_credentials_user_pending "
        "ON auth_totp_credentials (user_id) WHERE status = 'pending'"
    ) in ddl
    assert (
        "CREATE UNIQUE INDEX ux_auth_totp_credentials_enrollment_challenge "
        "ON auth_totp_credentials (enrollment_challenge_id) "
        "WHERE enrollment_challenge_id IS NOT NULL"
    ) in ddl


def test_auth_recovery_codes_uniqueness_checks_and_partial_index() -> None:
    """auth_recovery_codes enforces digest uniqueness, mutual exclusion, and unused index."""
    table = Base.metadata.tables["auth_recovery_codes"]
    assert list(table.columns.keys()) == [
        "id",
        "user_id",
        "batch_id",
        "code_digest",
        "used_at",
        "revoked_at",
        "created_at",
    ]
    assert isinstance(table.c.batch_id.type, postgresql.UUID)
    assert table.c.batch_id.nullable is False

    fks = list(table.c.user_id.foreign_keys)
    assert len(fks) == 1
    assert fks[0].target_fullname == "users.id"
    assert fks[0].ondelete == "RESTRICT"

    uniques = {
        c.name: [col.name for col in c.columns]
        for c in table.constraints
        if isinstance(c, UniqueConstraint)
    }
    assert uniques == {
        "uq_auth_recovery_codes_user_id_code_digest": ["user_id", "code_digest"]
    }

    checks = {
        c.name: str(c.sqltext)
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    assert (
        checks["ck_auth_recovery_codes_used_at_gte_created_at"]
        == "used_at IS NULL OR used_at >= created_at"
    )
    assert (
        checks["ck_auth_recovery_codes_revoked_at_gte_created_at"]
        == "revoked_at IS NULL OR revoked_at >= created_at"
    )
    assert (
        checks["ck_auth_recovery_codes_used_and_revoked_mutually_exclusive"]
        == "NOT (used_at IS NOT NULL AND revoked_at IS NOT NULL)"
    )

    indexes = {idx.name: idx for idx in table.indexes}
    assert set(indexes.keys()) == {
        "ix_auth_recovery_codes_user_id_batch_id",
        "ix_auth_recovery_codes_user_id_unused",
    }
    unused_idx = indexes["ix_auth_recovery_codes_user_id_unused"]
    assert unused_idx.unique is False
    assert (
        str(unused_idx.dialect_options["postgresql"]["where"])
        == "used_at IS NULL AND revoked_at IS NULL"
    )


def test_auth_rate_limits_has_no_user_fk_and_enforces_bucket_uniqueness() -> None:
    """auth_rate_limits intentionally omits any users FK and enforces (scope, bucket_key)."""
    table = Base.metadata.tables["auth_rate_limits"]
    assert list(table.columns.keys()) == [
        "id",
        "scope",
        "bucket_key",
        "failure_count",
        "window_started_at",
        "blocked_until",
        "last_attempt_at",
        "created_at",
        "updated_at",
    ]
    assert len(table.foreign_keys) == 0
    assert {s.value for s in AuthRateLimitScope} == {
        "login_account",
        "login_ip",
        "mfa_verify",
        "recovery_verify",
    }
    assert str(table.c.failure_count.server_default.arg) == "0"
    assert table.c.updated_at.onupdate is not None

    uniques = {
        c.name: [col.name for col in c.columns]
        for c in table.constraints
        if isinstance(c, UniqueConstraint)
    }
    assert uniques == {"uq_auth_rate_limits_scope_bucket_key": ["scope", "bucket_key"]}

    checks = {
        c.name: str(c.sqltext)
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    assert (
        checks["ck_auth_rate_limits_scope"]
        == "scope IN ('login_account', 'login_ip', 'mfa_verify', 'recovery_verify')"
    )
    assert checks["ck_auth_rate_limits_failure_count_non_negative"] == "failure_count >= 0"
    assert (
        checks["ck_auth_rate_limits_blocked_until_gte_last_attempt"]
        == "blocked_until IS NULL OR blocked_until >= last_attempt_at"
    )
    assert (
        checks["ck_auth_rate_limits_last_attempt_gte_window_start"]
        == "last_attempt_at >= window_started_at"
    )

    indexes = {idx.name: [c.name for c in idx.columns] for idx in table.indexes}
    assert indexes == {
        "ix_auth_rate_limits_blocked_until": ["blocked_until"],
        "ix_auth_rate_limits_last_attempt_at": ["last_attempt_at"],
    }


def test_audit_logs_supports_nullable_actor_and_channel_and_append_only_jsonb() -> None:
    """audit_logs supports nullable actor_id/channel_id (RESTRICT) and append-only JSONB."""
    table = Base.metadata.tables["audit_logs"]
    assert list(table.columns.keys()) == [
        "id",
        "actor_id",
        "channel_id",
        "action",
        "entity_type",
        "entity_id",
        "details",
        "created_at",
    ]
    assert "updated_at" not in table.columns

    assert table.c.actor_id.nullable is True
    assert table.c.channel_id.nullable is True
    assert table.c.entity_id.nullable is True

    actor_fks = list(table.c.actor_id.foreign_keys)
    assert len(actor_fks) == 1
    assert actor_fks[0].target_fullname == "users.id"
    assert actor_fks[0].ondelete == "RESTRICT"

    channel_fks = list(table.c.channel_id.foreign_keys)
    assert len(channel_fks) == 1
    assert channel_fks[0].target_fullname == "channels.id"
    assert channel_fks[0].ondelete == "RESTRICT"

    assert isinstance(table.c.details.type, postgresql.JSONB)
    assert table.c.details.nullable is False
    assert str(table.c.details.server_default.arg) == "'{}'::jsonb"

    # Confirm default=dict creates independent dicts (no shared mutable default).
    a1 = AuditLog(action="auth.login_failed", entity_type="auth_session")
    a2 = AuditLog(action="worker.job_completed", entity_type="job")
    assert a1.actor_id is None
    assert a2.actor_id is None
    assert a1.channel_id is None
    assert table.c.details.default is not None
    assert callable(table.c.details.default.arg)

    indexes = {idx.name: [c.name for c in idx.columns] for idx in table.indexes}
    assert indexes == {
        "ix_audit_logs_channel_id_created_at": ["channel_id", "created_at"],
        "ix_audit_logs_actor_id_created_at": ["actor_id", "created_at"],
        "ix_audit_logs_entity_type_entity_id": ["entity_type", "entity_id"],
    }


def test_all_ten_tables_identifiers_unique_non_double_prefixed_and_within_pg_limit() -> None:
    """All PK, FK, UQ, CK, and index names across 10 tables fit PostgreSQL's 63-byte limit."""
    seen_names: list[str] = []
    for table_name in sorted(EXPECTED_ALL_TABLES):
        table = Base.metadata.tables[table_name]
        for col in table.columns:
            assert col.name not in FORBIDDEN_PLAINTEXT_COLUMNS, (
                f"Forbidden plaintext credential column {table_name}.{col.name}"
            )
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
                assert len(constraint.name.encode("ascii")) <= 63, (
                    f"Constraint name exceeds 63 bytes: {constraint.name}"
                )
                assert f"ck_{table_name}_ck_" not in constraint.name
                seen_names.append(constraint.name)
        for index in table.indexes:
            assert index.name is not None and index.name != ""
            assert len(index.name.encode("ascii")) <= 63, (
                f"Index name exceeds 63 bytes: {index.name}"
            )
            seen_names.append(index.name)

    assert len(seen_names) == len(set(seen_names))


def test_auth_models_exclude_all_sensitive_fields_from_repr() -> None:
    """None of the authentication or audit model __repr__ outputs leak sensitive values."""
    now = datetime.now(UTC)
    uid = uuid.uuid4()
    cid = uuid.uuid4()

    fake_session_digest = "FAKE_SHA256_SESSION_TOKEN_DIGEST_SECRET_001"
    fake_csrf = "FAKE_SESSION_CSRF_TOKEN_SECRET_002"
    fake_challenge_digest = "FAKE_SHA256_CHALLENGE_DIGEST_SECRET_003"
    fake_ciphertext = "FAKE_AES256GCM_TOTP_CIPHERTEXT_SECRET_004"
    fake_recovery_digest = "FAKE_HMAC_RECOVERY_CODE_DIGEST_SECRET_005"
    fake_bucket_key = "FAKE_HMAC_RATE_LIMIT_BUCKET_KEY_SECRET_006"
    fake_audit_detail = "FAKE_AUDIT_PAYLOAD_VALUE_007"
    fake_ip = "203.0.113.0/24"

    session = AuthSession(
        id=uuid.uuid4(),
        user_id=uid,
        token_digest=fake_session_digest,
        csrf_token=fake_csrf,
        device_label="Chrome on Windows",
        ip_prefix=fake_ip,
        idle_expires_at=now + timedelta(minutes=30),
        absolute_expires_at=now + timedelta(hours=24),
    )
    challenge = AuthChallenge(
        id=cid,
        user_id=uid,
        token_digest=fake_challenge_digest,
        purpose=AuthChallengePurpose.MFA_ENROLL.value,
        device_label="Safari on iOS",
        ip_prefix=fake_ip,
        expires_at=now + timedelta(minutes=5),
    )
    totp = AuthTotpCredential(
        id=uuid.uuid4(),
        user_id=uid,
        enrollment_challenge_id=cid,
        secret_ciphertext=fake_ciphertext,
        key_version="v1",
        status=TotpCredentialStatus.PENDING.value,
    )
    recovery = AuthRecoveryCode(
        id=uuid.uuid4(),
        user_id=uid,
        batch_id=uuid.uuid4(),
        code_digest=fake_recovery_digest,
    )
    rate_limit = AuthRateLimit(
        id=uuid.uuid4(),
        scope=AuthRateLimitScope.LOGIN_ACCOUNT.value,
        bucket_key=fake_bucket_key,
        failure_count=3,
    )
    audit = AuditLog(
        id=uuid.uuid4(),
        actor_id=uid,
        action="auth.login_succeeded",
        entity_type="auth_session",
        details={"note": fake_audit_detail},
    )

    assert fake_session_digest not in repr(session)
    assert fake_csrf not in repr(session)
    assert fake_ip not in repr(session)
    assert "token_digest" not in repr(session)
    assert "csrf_token" not in repr(session)

    assert fake_challenge_digest not in repr(challenge)
    assert fake_ip not in repr(challenge)
    assert "token_digest" not in repr(challenge)

    assert fake_ciphertext not in repr(totp)
    assert "secret_ciphertext" not in repr(totp)
    assert "v1" in repr(totp)

    assert fake_recovery_digest not in repr(recovery)
    assert "code_digest" not in repr(recovery)

    assert fake_bucket_key not in repr(rate_limit)
    assert "bucket_key" not in repr(rate_limit)

    assert fake_audit_detail not in repr(audit)
    assert "details" not in repr(audit)


def test_auth_relationships_wire_cleanly_without_destructive_cascades() -> None:
    """Auth ORM relationships support bidirectional wiring and forbid delete cascades."""
    parent_rels = [
        inspect(User).relationships["auth_sessions"],
        inspect(User).relationships["auth_challenges"],
        inspect(User).relationships["auth_totp_credentials"],
        inspect(User).relationships["auth_recovery_codes"],
        inspect(User).relationships["audit_logs"],
        inspect(Channel).relationships["audit_logs"],
        inspect(AuthChallenge).relationships["pending_totp_credential"],
    ]
    child_rels = [
        inspect(AuthSession).relationships["user"],
        inspect(AuthChallenge).relationships["user"],
        inspect(AuthTotpCredential).relationships["user"],
        inspect(AuthTotpCredential).relationships["enrollment_challenge"],
        inspect(AuthRecoveryCode).relationships["user"],
        inspect(AuditLog).relationships["actor"],
        inspect(AuditLog).relationships["channel"],
    ]

    for rel in (*parent_rels, *child_rels):
        assert rel.cascade.delete is False
        assert rel.cascade.delete_orphan is False
    for rel in parent_rels:
        assert rel.passive_deletes == "all"

    now = datetime.now(UTC)
    user = User(email="admin@example.invalid", password_hash="FAKE_ARGON2_HASH")
    session = AuthSession(
        user=user,
        token_digest="FAKE_S_DIGEST",
        csrf_token="FAKE_CSRF",
        device_label="Chrome on Windows",
        idle_expires_at=now + timedelta(minutes=30),
        absolute_expires_at=now + timedelta(hours=24),
    )
    challenge = AuthChallenge(
        user=user,
        token_digest="FAKE_C_DIGEST",
        purpose=AuthChallengePurpose.MFA_ENROLL.value,
        device_label="Chrome on Windows",
        expires_at=now + timedelta(minutes=5),
    )
    totp = AuthTotpCredential(
        user=user,
        enrollment_challenge=challenge,
        secret_ciphertext="FAKE_CIPHER",
        key_version="v1",
    )
    recovery = AuthRecoveryCode(
        user=user,
        batch_id=uuid.uuid4(),
        code_digest="FAKE_R_DIGEST",
    )
    audit = AuditLog(
        actor=user,
        action="admin.bootstrapped",
        entity_type="user",
    )

    assert session in user.auth_sessions
    assert challenge in user.auth_challenges
    assert totp in user.auth_totp_credentials
    assert challenge.pending_totp_credential is totp
    assert totp.enrollment_challenge is challenge
    assert recovery in user.auth_recovery_codes
    assert audit in user.audit_logs
