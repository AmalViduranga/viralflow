"""Transactional login challenge, password change, and admin profile services.

Design guarantees:
- ``authenticate_password_and_create_challenge()`` NEVER creates an
  ``auth_sessions`` row; successful password verification issues ONLY a
  5-minute opaque ``auth_challenges`` row (digest stored) with purpose
  ``mfa_verify`` or ``mfa_enroll``.
- Unknown emails, invalid emails, and inactive accounts execute a genuine
  dummy Argon2id verification to reduce timing differences and return identical
  generic ``InvalidCredentialsError``.
- Re-checks administrator active status and verified password hash under
  ``SELECT ... FOR UPDATE`` before issuing a challenge or updating a password.
- Callers own ``db.commit()`` and ``db.rollback()`` so transactions commit
  strictly before any authentication cookie is attached to an HTTP response.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
import uuid

from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth.exceptions import (
    AuthStorageUnavailableError,
    InactiveAdministratorError,
    InvalidCredentialsError,
    RateLimitedError,
)
from app.auth.passwords import (
    PasswordHashingConcurrencyError,
    PasswordHashingError,
    PasswordHashingService,
)
from app.auth.sessions import (
    RotatedSession,
    SessionService,
    _as_utc,
    _resolve_now,
    _validate_explicit_now,
    minimize_ip_prefix,
    sanitize_device_label,
)
from app.auth.tokens import (
    constant_time_equals,
    digest_challenge_token,
    generate_challenge_token,
)
from app.auth.validation import (
    EmailValidationError,
    normalize_and_validate_email,
    validate_password,
)
from app.models.audit_log import AuditLog
from app.models.auth_challenge import AuthChallenge, AuthChallengePurpose
from app.models.auth_recovery_code import AuthRecoveryCode
from app.models.auth_session import AuthSessionRevokeReason
from app.models.auth_totp_credential import AuthTotpCredential, TotpCredentialStatus
from app.models.user import User

AUDIT_ACTION_LOGIN_FAILED = "auth.login_failed"
AUDIT_ACTION_LOGIN_CHALLENGE_CREATED = "auth.login_challenge_created"
AUDIT_ACTION_PASSWORD_CHANGED = "auth.password_changed"

DEFAULT_CHALLENGE_MAX_ATTEMPTS = 5
LoginChallengeStatus = Literal["mfa_required", "mfa_enrollment_required"]
TotpReauthVerifier = Callable[[Session, uuid.UUID, str, datetime], None]


@dataclass(frozen=True, slots=True)
class LoginChallengeResult:
    """Issued MFA challenge bundle returned by password login (redacts token)."""

    status: LoginChallengeStatus
    challenge_id: uuid.UUID
    raw_challenge_token: str
    challenge_expires_at: datetime

    def __repr__(self) -> str:
        return (
            f"<LoginChallengeResult status={self.status!r} "
            f"challenge_id={self.challenge_id!r} redacted=True>"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True, slots=True)
class AdministratorProfile:
    """Sanitized profile projection returned by ``GET /api/v1/auth/me``."""

    id: uuid.UUID
    email: str
    is_active: bool
    mfa_enabled: bool
    remaining_recovery_codes: int
    last_login_at: datetime | None


@dataclass(frozen=True, slots=True)
class PasswordChangeResult:
    """Outcome of authenticated web password change with atomic session rotation."""

    rotated_session: RotatedSession
    other_sessions_revoked: bool = True

    def __repr__(self) -> str:
        return (
            f"<PasswordChangeResult previous_session_id="
            f"{self.rotated_session.previous_session_id!r} redacted=True>"
        )

    def __str__(self) -> str:
        return self.__repr__()


def _record_login_failure_audit(
    db: Session,
    *,
    actor_id: uuid.UUID | None,
    current_time: datetime,
) -> None:
    """Stage a sanitized ``auth.login_failed`` audit entry without leaking inputs."""
    db.add(
        AuditLog(
            id=uuid.uuid4(),
            actor_id=actor_id,
            channel_id=None,
            action=AUDIT_ACTION_LOGIN_FAILED,
            entity_type="user",
            entity_id=actor_id,
            details={"reason": "invalid_credentials"},
            created_at=current_time,
        )
    )
    db.flush()


def _revoke_stale_incoming_challenge(
    db: Session,
    *,
    existing_challenge_token: str | None,
    current_time: datetime,
) -> None:
    """Revoke any unconsumed challenge referenced by an incoming challenge cookie."""
    if not existing_challenge_token:
        return
    try:
        stale_digest = digest_challenge_token(existing_challenge_token)
    except Exception:
        return

    stale_ids = select(AuthChallenge.id).where(
        AuthChallenge.token_digest == stale_digest,
        AuthChallenge.consumed_at.is_(None),
        AuthChallenge.revoked_at.is_(None),
    )
    db.execute(
        update(AuthTotpCredential)
        .where(
            AuthTotpCredential.status == TotpCredentialStatus.PENDING.value,
            AuthTotpCredential.enrollment_challenge_id.in_(stale_ids),
        )
        .values(
            status=TotpCredentialStatus.DISABLED.value,
            disabled_at=current_time,
            enrollment_challenge_id=None,
            updated_at=current_time,
        )
        .execution_options(synchronize_session=False)
    )
    db.execute(
        update(AuthChallenge)
        .where(
            AuthChallenge.token_digest == stale_digest,
            AuthChallenge.consumed_at.is_(None),
            AuthChallenge.revoked_at.is_(None),
        )
        .values(revoked_at=current_time)
        .execution_options(synchronize_session=False)
    )


def authenticate_password_and_create_challenge(
    db: Session,
    *,
    email: str,
    password: str,
    password_hasher: PasswordHashingService,
    challenge_ttl_seconds: int,
    existing_challenge_token: str | None = None,
    user_agent: str | None = None,
    client_ip: str | None = None,
    now: datetime | None = None,
) -> LoginChallengeResult:
    """Verify email/password and issue ONLY a short-lived opaque MFA challenge.

    Never creates an ``auth_sessions`` row. Performs genuine dummy Argon2id
    verification on unknown/invalid/inactive accounts, rechecks administrator
    active state and password hash under ``SELECT ... FOR UPDATE`` before
    creating the challenge, and leaves ``commit()`` ownership to the caller.
    """
    explicit_now = _validate_explicit_now(now)

    normalized_email: str | None
    try:
        normalized_email = normalize_and_validate_email(email)
    except EmailValidationError:
        normalized_email = None

    user_row: tuple[uuid.UUID, str, bool] | None = None
    if normalized_email is not None:
        try:
            fetched = db.execute(
                select(User.id, User.password_hash, User.is_active).where(
                    func.lower(User.email) == normalized_email
                )
            ).one_or_none()
            if fetched is not None:
                user_row = (fetched[0], fetched[1], bool(fetched[2]))
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

    # Unknown email, invalid email, or inactive account: run equivalent dummy Argon2id check.
    if user_row is None or not user_row[2]:
        try:
            password_hasher.verify_dummy(password)
        except PasswordHashingConcurrencyError:
            raise RateLimitedError() from None
        except PasswordHashingError:
            raise AuthStorageUnavailableError() from None

        try:
            _record_login_failure_audit(
                db,
                actor_id=user_row[0] if user_row is not None else None,
                current_time=_resolve_now(explicit_now),
            )
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None
        raise InvalidCredentialsError()

    candidate_user_id, verified_hash, _ = user_row

    try:
        password_valid = password_hasher.verify_password(password, verified_hash)
    except PasswordHashingConcurrencyError:
        raise RateLimitedError() from None
    except PasswordHashingError:
        raise AuthStorageUnavailableError() from None

    if not password_valid:
        try:
            _record_login_failure_audit(
                db,
                actor_id=candidate_user_id,
                current_time=_resolve_now(explicit_now),
            )
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None
        raise InvalidCredentialsError()

    # Pre-compute transparent rehash outside DB row lock if Argon2id parameters upgraded.
    rehashed_password: str | None = None
    if password_hasher.needs_rehash(verified_hash):
        try:
            rehashed_password = password_hasher.hash_password(password)
        except PasswordHashingConcurrencyError:
            rehashed_password = None
        except PasswordHashingError:
            rehashed_password = None

    sanitized_label = sanitize_device_label(user_agent=user_agent)
    ip_prefix = minimize_ip_prefix(client_ip)

    try:
        # Recheck administrator active state and password hash under FOR UPDATE lock.
        locked_row = db.execute(
            select(User.id, User.password_hash, User.is_active)
            .where(User.id == candidate_user_id)
            .with_for_update()
        ).one_or_none()
        current_time = _resolve_now(explicit_now)

        if (
            locked_row is None
            or not bool(locked_row[2])
            or not constant_time_equals(locked_row[1], verified_hash)
        ):
            _record_login_failure_audit(
                db,
                actor_id=candidate_user_id if locked_row is not None else None,
                current_time=current_time,
            )
            raise InvalidCredentialsError()

        locked_user_id = locked_row[0]

        if rehashed_password is not None:
            db.execute(
                update(User)
                .where(User.id == locked_user_id)
                .values(
                    password_hash=rehashed_password,
                    updated_at=current_time,
                )
                .execution_options(synchronize_session=False)
            )

        _revoke_stale_incoming_challenge(
            db,
            existing_challenge_token=existing_challenge_token,
            current_time=current_time,
        )

        active_totp_id = db.execute(
            select(AuthTotpCredential.id)
            .where(
                AuthTotpCredential.user_id == locked_user_id,
                AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
            )
            .limit(1)
        ).scalar_one_or_none()

        if active_totp_id is not None:
            purpose = AuthChallengePurpose.MFA_VERIFY
            response_status: LoginChallengeStatus = "mfa_required"
        else:
            purpose = AuthChallengePurpose.MFA_ENROLL
            response_status = "mfa_enrollment_required"

        issued_challenge = generate_challenge_token()
        expires_at = current_time + timedelta(seconds=challenge_ttl_seconds)
        challenge = AuthChallenge(
            id=uuid.uuid4(),
            user_id=locked_user_id,
            token_digest=issued_challenge.digest,
            purpose=purpose.value,
            attempt_count=0,
            max_attempts=DEFAULT_CHALLENGE_MAX_ATTEMPTS,
            device_label=sanitized_label,
            ip_prefix=ip_prefix,
            expires_at=expires_at,
            created_at=current_time,
        )
        db.add(challenge)
        db.add(
            AuditLog(
                id=uuid.uuid4(),
                actor_id=locked_user_id,
                channel_id=None,
                action=AUDIT_ACTION_LOGIN_CHALLENGE_CREATED,
                entity_type="auth_challenge",
                entity_id=challenge.id,
                details={
                    "purpose": purpose.value,
                    "device_label": sanitized_label,
                },
                created_at=current_time,
            )
        )
        db.flush()
    except InvalidCredentialsError:
        raise
    except SQLAlchemyError:
        raise AuthStorageUnavailableError() from None

    return LoginChallengeResult(
        status=response_status,
        challenge_id=challenge.id,
        raw_challenge_token=issued_challenge.raw_token,
        challenge_expires_at=expires_at,
    )


def get_administrator_profile(
    db: Session,
    *,
    user_id: uuid.UUID,
) -> AdministratorProfile:
    """Load the sanitized administrator profile, active MFA flag, and recovery count."""
    try:
        user_row = db.execute(
            select(User.id, User.email, User.is_active, User.last_login_at).where(
                User.id == user_id
            )
        ).one_or_none()
        if user_row is None or not bool(user_row[2]):
            raise InactiveAdministratorError()

        active_totp_id = db.execute(
            select(AuthTotpCredential.id)
            .where(
                AuthTotpCredential.user_id == user_id,
                AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
            )
            .limit(1)
        ).scalar_one_or_none()

        remaining_recovery_codes = db.execute(
            select(func.count(AuthRecoveryCode.id)).where(
                AuthRecoveryCode.user_id == user_id,
                AuthRecoveryCode.used_at.is_(None),
                AuthRecoveryCode.revoked_at.is_(None),
            )
        ).scalar_one()
    except InactiveAdministratorError:
        raise
    except SQLAlchemyError:
        raise AuthStorageUnavailableError() from None

    last_login_at = _as_utc(user_row[3]) if user_row[3] is not None else None
    return AdministratorProfile(
        id=user_row[0],
        email=user_row[1],
        is_active=bool(user_row[2]),
        mfa_enabled=active_totp_id is not None,
        remaining_recovery_codes=int(remaining_recovery_codes or 0),
        last_login_at=last_login_at,
    )


def change_administrator_password(
    db: Session,
    *,
    user_id: uuid.UUID,
    current_session_id: uuid.UUID,
    current_password: str,
    new_password: str,
    totp_code: str,
    password_hasher: PasswordHashingService,
    session_service: SessionService,
    totp_verifier: TotpReauthVerifier,
    now: datetime | None = None,
) -> PasswordChangeResult:
    """Atomically change administrator password, rotate session, revoke peers & challenges.

    Requires verified current password, valid policy-compliant new password,
    and fresh TOTP reauthentication via ``totp_verifier``. Leaves ``commit()``
    ownership to the caller so rollback reverts all state on any error.
    """
    explicit_now = _validate_explicit_now(now)
    validate_password(new_password)

    try:
        user_row = db.execute(
            select(User.id, User.email, User.password_hash, User.is_active).where(
                User.id == user_id
            )
        ).one_or_none()
    except SQLAlchemyError:
        raise AuthStorageUnavailableError() from None

    if user_row is None or not bool(user_row[3]):
        raise InactiveAdministratorError()

    _, user_email, verified_old_hash, _ = user_row
    validate_password(new_password, email=user_email)

    try:
        current_valid = password_hasher.verify_password(
            current_password, verified_old_hash
        )
    except PasswordHashingConcurrencyError:
        raise RateLimitedError() from None
    except PasswordHashingError:
        raise AuthStorageUnavailableError() from None

    if not current_valid:
        raise InvalidCredentialsError()

    try:
        new_hash = password_hasher.hash_password(new_password)
    except PasswordHashingConcurrencyError:
        raise RateLimitedError() from None
    except PasswordHashingError:
        raise AuthStorageUnavailableError() from None

    try:
        locked_row = db.execute(
            select(User.id, User.password_hash, User.is_active)
            .where(User.id == user_id)
            .with_for_update()
        ).one_or_none()
        current_time = _resolve_now(explicit_now)

        if locked_row is None or not bool(locked_row[2]):
            raise InactiveAdministratorError()
        if not constant_time_equals(locked_row[1], verified_old_hash):
            raise InvalidCredentialsError()

        # Verify fresh TOTP inside the locked transaction (fail-closed until VF-013).
        totp_verifier(db, user_id, totp_code, current_time)

        db.execute(
            update(User)
            .where(User.id == user_id)
            .values(
                password_hash=new_hash,
                updated_at=current_time,
            )
            .execution_options(synchronize_session=False)
        )

        rotated = session_service.rotate_session(
            db,
            user_id=user_id,
            current_session_id=current_session_id,
            revoke_other_sessions=True,
            invalidate_challenges=True,
            other_sessions_reason=AuthSessionRevokeReason.PASSWORD_CHANGE,
            record_audit=False,
            now=current_time,
        )

        db.add(
            AuditLog(
                id=uuid.uuid4(),
                actor_id=user_id,
                channel_id=None,
                action=AUDIT_ACTION_PASSWORD_CHANGED,
                entity_type="user",
                entity_id=user_id,
                details={
                    "method": "web",
                    "previous_session_id": str(current_session_id),
                    "new_session_id": str(rotated.created.session.id),
                    "revoked_other_sessions_count": rotated.revoked_other_sessions_count,
                    "revoked_challenges_count": rotated.revoked_challenges_count,
                    "disabled_pending_totp_count": rotated.disabled_pending_totp_count,
                    "mfa_preserved": True,
                },
                created_at=current_time,
            )
        )
        db.flush()
    except (
        InactiveAdministratorError,
        InvalidCredentialsError,
    ):
        raise
    except SQLAlchemyError:
        raise AuthStorageUnavailableError() from None

    return PasswordChangeResult(
        rotated_session=rotated,
        other_sessions_revoked=True,
    )
