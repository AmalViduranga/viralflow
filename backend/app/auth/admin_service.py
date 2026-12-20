"""Atomic database operations for single-administrator bootstrap and password reset."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import uuid

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.exceptions import MfaConfigurationError
from app.auth.mfa_crypto import TotpSecretEncryptor
from app.auth.mfa_service import (
    AUDIT_ACTION_MFA_RESET_CLI,
    AUDIT_ACTION_TOTP_KEY_ROTATED,
)
from app.auth.passwords import PasswordHashingService
from app.auth.sessions import SessionService
from app.auth.validation import normalize_and_validate_email, validate_password
from app.models.audit_log import AuditLog
from app.models.auth_challenge import AuthChallenge
from app.models.auth_recovery_code import AuthRecoveryCode
from app.models.auth_session import AuthSession, AuthSessionRevokeReason
from app.models.auth_totp_credential import AuthTotpCredential, TotpCredentialStatus
from app.models.user import User

AUDIT_ACTION_ADMIN_BOOTSTRAPPED = "admin.bootstrapped"
AUDIT_ACTION_PASSWORD_RESET_CLI = "auth.password_reset_cli"
AUDIT_ACTION_SESSIONS_REVOKED_CLI = "auth.sessions_revoked_cli"
_SINGLE_ADMIN_CONSTRAINTS: frozenset[str] = frozenset(
    {"ux_users_single_admin", "ux_users_email_lower"}
)


class AdminLifecycleError(RuntimeError):
    """Base error for administrator bootstrap and CLI recovery operations."""


class AdminAlreadyExistsError(AdminLifecycleError):
    """Raised when attempting to bootstrap a second administrator account."""


class AdminNotFoundError(AdminLifecycleError):
    """Raised when CLI password reset is invoked with no administrator account."""


@dataclass(frozen=True, slots=True)
class BootstrapAdminResult:
    """Sanitized result returned after bootstrapping the single administrator."""

    user_id: uuid.UUID
    email: str


@dataclass(frozen=True, slots=True)
class PasswordResetResult:
    """Sanitized summary returned after a CLI administrator password reset."""

    user_id: uuid.UUID
    email: str
    revoked_sessions_count: int
    revoked_challenges_count: int
    disabled_pending_totp_count: int


@dataclass(frozen=True, slots=True)
class AdminMfaResetResult:
    """Sanitized summary returned after a CLI emergency MFA reset."""

    user_id: uuid.UUID
    email: str
    disabled_totp_count: int
    revoked_recovery_codes_count: int
    revoked_sessions_count: int
    revoked_challenges_count: int


@dataclass(frozen=True, slots=True)
class AdminTotpKeyRotationResult:
    """Sanitized summary returned after CLI TOTP encryption key rotation."""

    user_id: uuid.UUID
    email: str
    target_key_version: str
    rotated_count: int


@dataclass(frozen=True, slots=True)
class AdminSessionRevokeAllResult:
    """Sanitized summary returned after CLI global session revocation."""

    user_id: uuid.UUID
    email: str
    revoked_sessions_count: int
    revoked_challenges_count: int
    disabled_pending_totp_count: int


def _is_single_admin_conflict(exc: IntegrityError) -> bool:
    """Identify PostgreSQL SQLSTATE 23505 conflicts on administrator unique indexes.

    Requires structured DB-API diagnostics: ``sqlstate`` (or ``pgcode``) must be
    ``"23505"`` AND ``diag.constraint_name`` must match one of the recognized
    administrator uniqueness indexes (``ux_users_single_admin`` or
    ``ux_users_email_lower``). Broad string matching against raw exception
    messages is intentionally avoided so unrelated or unattributed database
    errors follow the generic sanitized failure path.
    """
    orig = exc.orig
    if orig is None:
        return False

    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if sqlstate != "23505":
        return False

    diag = getattr(orig, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None)
    return (
        isinstance(constraint_name, str)
        and constraint_name in _SINGLE_ADMIN_CONSTRAINTS
    )


def bootstrap_admin(
    session: Session,
    *,
    email: str,
    password: str,
    password_hasher: PasswordHashingService,
) -> BootstrapAdminResult:
    """Create the single private ViralFlow administrator in one atomic transaction.

    Enforces the single-administrator invariant via both a pre-check and the
    PostgreSQL ``ux_users_single_admin`` unique index so concurrent bootstrap
    attempts can never create a second administrator or overwrite an existing
    account. Persists only the Argon2id hash and records ``admin.bootstrapped``
    in ``audit_logs`` atomically.
    """
    normalized_email = normalize_and_validate_email(email)
    validate_password(password, email=normalized_email)
    password_hash = password_hasher.hash_password(password)

    try:
        existing_admin_id = session.execute(
            select(User.id).limit(1)
        ).scalar_one_or_none()
        if existing_admin_id is not None:
            session.rollback()
            raise AdminAlreadyExistsError(
                "An administrator account already exists."
            )

        admin = User(
            id=uuid.uuid4(),
            email=normalized_email,
            password_hash=password_hash,
            is_active=True,
        )
        session.add(admin)
        session.flush()

        audit_event = AuditLog(
            actor_id=admin.id,
            channel_id=None,
            action=AUDIT_ACTION_ADMIN_BOOTSTRAPPED,
            entity_type="user",
            entity_id=admin.id,
            details={"method": "cli"},
        )
        session.add(audit_event)
        session.commit()
    except AdminAlreadyExistsError:
        raise
    except IntegrityError as exc:
        session.rollback()
        if _is_single_admin_conflict(exc):
            raise AdminAlreadyExistsError(
                "An administrator account already exists."
            ) from None
        raise
    except Exception:
        session.rollback()
        raise

    return BootstrapAdminResult(user_id=admin.id, email=normalized_email)


def reset_admin_password(
    session: Session,
    *,
    new_password: str,
    password_hasher: PasswordHashingService,
) -> PasswordResetResult:
    """Reset the single administrator's password atomically via CLI recovery.

    Within a single database transaction:
    1. Locks the existing administrator row (``SELECT ... FOR UPDATE``).
    2. Validates the password against ViralFlow's policy and administrator email.
    3. Updates ``users.password_hash`` with a fresh Argon2id hash and sets
       ``updated_at = now()``.
    4. Revokes all active ``auth_sessions`` across all devices with
       ``revoke_reason = 'password_reset'``.
    5. Disables any abandoned ``pending`` ``auth_totp_credentials`` bound to
       outstanding unconsumed challenges while strictly preserving ``active``
       TOTP MFA credentials and ``auth_recovery_codes``.
    6. Revokes all outstanding unconsumed/unrevoked ``auth_challenges`` while
       preserving already consumed or previously revoked challenge history.
    7. Records a sanitized ``auth.password_reset_cli`` event in ``audit_logs``.
    """
    validate_password(new_password)

    try:
        admin = session.execute(
            select(User)
            .order_by(User.created_at.asc(), User.id.asc())
            .with_for_update()
            .limit(1)
        ).scalar_one_or_none()
        if admin is None:
            session.rollback()
            raise AdminNotFoundError(
                "No administrator account exists. Run 'bootstrap-admin' first."
            )

        validate_password(new_password, email=admin.email)
        new_hash = password_hasher.hash_password(new_password)

        session.execute(
            update(User)
            .where(User.id == admin.id)
            .values(
                password_hash=new_hash,
                updated_at=func.now(),
            )
            .execution_options(synchronize_session=False)
        )

        sessions_result = session.execute(
            update(AuthSession)
            .where(
                AuthSession.user_id == admin.id,
                AuthSession.revoked_at.is_(None),
            )
            .values(
                revoked_at=func.now(),
                revoke_reason=AuthSessionRevokeReason.PASSWORD_RESET.value,
            )
            .execution_options(synchronize_session=False)
        )
        revoked_sessions_count = max(int(sessions_result.rowcount or 0), 0)

        outstanding_challenge_ids = select(AuthChallenge.id).where(
            AuthChallenge.user_id == admin.id,
            AuthChallenge.consumed_at.is_(None),
            AuthChallenge.revoked_at.is_(None),
        )
        pending_totp_result = session.execute(
            update(AuthTotpCredential)
            .where(
                AuthTotpCredential.user_id == admin.id,
                AuthTotpCredential.status == TotpCredentialStatus.PENDING.value,
                AuthTotpCredential.enrollment_challenge_id.in_(
                    outstanding_challenge_ids
                ),
            )
            .values(
                status=TotpCredentialStatus.DISABLED.value,
                disabled_at=func.now(),
                enrollment_challenge_id=None,
                updated_at=func.now(),
            )
            .execution_options(synchronize_session=False)
        )
        disabled_pending_totp_count = max(int(pending_totp_result.rowcount or 0), 0)

        challenges_result = session.execute(
            update(AuthChallenge)
            .where(
                AuthChallenge.user_id == admin.id,
                AuthChallenge.consumed_at.is_(None),
                AuthChallenge.revoked_at.is_(None),
            )
            .values(revoked_at=func.now())
            .execution_options(synchronize_session=False)
        )
        revoked_challenges_count = max(int(challenges_result.rowcount or 0), 0)

        audit_event = AuditLog(
            actor_id=admin.id,
            channel_id=None,
            action=AUDIT_ACTION_PASSWORD_RESET_CLI,
            entity_type="user",
            entity_id=admin.id,
            details={
                "method": "cli",
                "revoked_sessions_count": revoked_sessions_count,
                "revoked_challenges_count": revoked_challenges_count,
                "disabled_pending_totp_count": disabled_pending_totp_count,
                "mfa_preserved": True,
            },
        )
        session.add(audit_event)
        session.commit()
    except Exception:
        session.rollback()
        raise

    return PasswordResetResult(
        user_id=admin.id,
        email=admin.email,
        revoked_sessions_count=revoked_sessions_count,
        revoked_challenges_count=revoked_challenges_count,
        disabled_pending_totp_count=disabled_pending_totp_count,
    )


def reset_admin_mfa(
    session: Session,
    *,
    session_service: SessionService | None = None,
    now: datetime | None = None,
) -> AdminMfaResetResult:
    """Atomically reset administrator MFA via CLI emergency recovery.

    Intentionally does NOT require TOTP encryption keys or recovery peppers so
    recovery succeeds even when encryption keys are lost or compromised.
    """
    resolved_sessions = session_service or SessionService()
    current_time = now.astimezone(UTC) if now is not None else datetime.now(UTC)

    try:
        admin = session.execute(
            select(User)
            .order_by(User.created_at.asc(), User.id.asc())
            .with_for_update()
            .limit(1)
        ).scalar_one_or_none()
        if admin is None:
            session.rollback()
            raise AdminNotFoundError(
                "No administrator account exists. Run 'bootstrap-admin' first."
            )

        disabled_result = session.execute(
            update(AuthTotpCredential)
            .where(
                AuthTotpCredential.user_id == admin.id,
                AuthTotpCredential.status.in_(
                    (
                        TotpCredentialStatus.ACTIVE.value,
                        TotpCredentialStatus.PENDING.value,
                    )
                ),
            )
            .values(
                status=TotpCredentialStatus.DISABLED.value,
                disabled_at=current_time,
                enrollment_challenge_id=None,
                updated_at=current_time,
            )
            .execution_options(synchronize_session=False)
        )
        disabled_totp_count = max(int(disabled_result.rowcount or 0), 0)

        revoked_codes_result = session.execute(
            update(AuthRecoveryCode)
            .where(
                AuthRecoveryCode.user_id == admin.id,
                AuthRecoveryCode.used_at.is_(None),
                AuthRecoveryCode.revoked_at.is_(None),
            )
            .values(revoked_at=current_time)
            .execution_options(synchronize_session=False)
        )
        revoked_recovery_codes_count = max(
            int(revoked_codes_result.rowcount or 0), 0
        )

        revoked_all = resolved_sessions.revoke_all_sessions(
            session,
            user_id=admin.id,
            reason=AuthSessionRevokeReason.MFA_RECOVERY,
            invalidate_challenges=True,
            record_audit=False,
            now=current_time,
        )

        session.add(
            AuditLog(
                id=uuid.uuid4(),
                actor_id=admin.id,
                channel_id=None,
                action=AUDIT_ACTION_MFA_RESET_CLI,
                entity_type="user",
                entity_id=admin.id,
                details={
                    "method": "cli",
                    "disabled_totp_count": disabled_totp_count,
                    "revoked_recovery_codes_count": revoked_recovery_codes_count,
                    "revoked_sessions_count": revoked_all.revoked_sessions_count,
                    "revoked_challenges_count": revoked_all.revoked_challenges_count,
                },
                created_at=current_time,
            )
        )
        session.commit()
    except Exception:
        session.rollback()
        raise

    return AdminMfaResetResult(
        user_id=admin.id,
        email=admin.email,
        disabled_totp_count=disabled_totp_count,
        revoked_recovery_codes_count=revoked_recovery_codes_count,
        revoked_sessions_count=revoked_all.revoked_sessions_count,
        revoked_challenges_count=revoked_all.revoked_challenges_count,
    )


def rotate_admin_totp_keys(
    session: Session,
    *,
    encryptor: TotpSecretEncryptor,
    target_key_version: str | None = None,
    now: datetime | None = None,
) -> AdminTotpKeyRotationResult:
    """Atomically re-encrypt active/pending TOTP secrets under ``target_key_version``."""
    chosen_version = (
        encryptor.active_key_version
        if target_key_version is None
        else target_key_version.strip()
    )
    if chosen_version not in encryptor.available_key_versions:
        raise MfaConfigurationError(
            f"Target TOTP key version '{chosen_version}' is not configured in keyring."
        )
    current_time = now.astimezone(UTC) if now is not None else datetime.now(UTC)

    try:
        admin = session.execute(
            select(User)
            .order_by(User.created_at.asc(), User.id.asc())
            .with_for_update()
            .limit(1)
        ).scalar_one_or_none()
        if admin is None:
            session.rollback()
            raise AdminNotFoundError(
                "No administrator account exists. Run 'bootstrap-admin' first."
            )

        credentials = (
            session.execute(
                select(AuthTotpCredential)
                .where(
                    AuthTotpCredential.user_id == admin.id,
                    AuthTotpCredential.status.in_(
                        (
                            TotpCredentialStatus.ACTIVE.value,
                            TotpCredentialStatus.PENDING.value,
                        )
                    ),
                    AuthTotpCredential.key_version != chosen_version,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            .scalars()
            .all()
        )

        rotated_count = 0
        for cred in credentials:
            reencrypted = encryptor.reencrypt_secret(
                cred.secret_ciphertext,
                user_id=cred.user_id,
                current_key_version=cred.key_version,
                target_key_version=chosen_version,
            )
            cred.secret_ciphertext = reencrypted.ciphertext
            cred.key_version = reencrypted.key_version
            cred.updated_at = current_time
            rotated_count += 1

        if rotated_count > 0:
            session.add(
                AuditLog(
                    id=uuid.uuid4(),
                    actor_id=admin.id,
                    channel_id=None,
                    action=AUDIT_ACTION_TOTP_KEY_ROTATED,
                    entity_type="auth_totp_credential",
                    entity_id=admin.id,
                    details={
                        "method": "cli",
                        "target_key_version": chosen_version,
                        "rotated_count": rotated_count,
                    },
                    created_at=current_time,
                )
            )
        session.commit()
    except Exception:
        session.rollback()
        raise

    return AdminTotpKeyRotationResult(
        user_id=admin.id,
        email=admin.email,
        target_key_version=chosen_version,
        rotated_count=rotated_count,
    )


def revoke_all_admin_sessions(
    session: Session,
    *,
    session_service: SessionService | None = None,
    now: datetime | None = None,
) -> AdminSessionRevokeAllResult:
    """Atomically revoke all active sessions and open MFA challenges via CLI."""
    resolved_sessions = session_service or SessionService()
    current_time = now.astimezone(UTC) if now is not None else datetime.now(UTC)

    try:
        admin = session.execute(
            select(User)
            .order_by(User.created_at.asc(), User.id.asc())
            .with_for_update()
            .limit(1)
        ).scalar_one_or_none()
        if admin is None:
            session.rollback()
            raise AdminNotFoundError(
                "No administrator account exists. Run 'bootstrap-admin' first."
            )

        revoked_all = resolved_sessions.revoke_all_sessions(
            session,
            user_id=admin.id,
            reason=AuthSessionRevokeReason.ADMIN_REVOKE_ALL,
            invalidate_challenges=True,
            audit_action=AUDIT_ACTION_SESSIONS_REVOKED_CLI,
            now=current_time,
        )
        session.commit()
    except Exception:
        session.rollback()
        raise

    return AdminSessionRevokeAllResult(
        user_id=admin.id,
        email=admin.email,
        revoked_sessions_count=revoked_all.revoked_sessions_count,
        revoked_challenges_count=revoked_all.revoked_challenges_count,
        disabled_pending_totp_count=revoked_all.disabled_pending_totp_count,
    )
