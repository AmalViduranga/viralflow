"""Transactional MFA (TOTP + single-use recovery codes) service layer.

Design guarantees:
- Reuses existing ``AuthChallenge``, ``AuthTotpCredential``, ``AuthRecoveryCode``,
  ``User``, ``AuditLog``, and ``SessionService`` contracts without modifying
  ORM schemas or database migrations.
- Acquires row locks in canonical order (``users`` -> ``auth_challenges`` ->
  ``auth_totp_credentials`` -> ``auth_sessions``) to prevent deadlocks with
  login, password-change, and session-management transactions.
- Never commits transactions internally: callers own ``db.commit()`` and
  ``db.rollback()`` so challenge consumption, TOTP/recovery state transitions,
  session creation, and audit logging are strictly atomic.
- Validates challenge ownership, purpose, expiry, revocation, consumption,
  attempt bounds, and pending-enrollment binding (``enrollment_challenge_id``).
- Enforces monotonic ``last_used_step`` OTP replay prevention and atomic
  single-use recovery code redemption.
- Redacts plaintext secrets, provisioning URIs, and recovery codes from all
  exceptions, representations, and audit log payloads.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import uuid

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth.exceptions import (
    AuthStorageUnavailableError,
    InactiveAdministratorError,
    InvalidChallengeError,
    InvalidCredentialsError,
    InvalidMfaCodeError,
    InvalidSessionError,
    MfaAlreadyActiveError,
    MfaConfigurationError,
    MfaEncryptionError,
    RateLimitedError,
    SessionExpiredError,
    SessionRevokedError,
    TokenFormatError,
)
from app.auth.mfa_crypto import TotpSecretEncryptor
from app.auth.passwords import (
    PasswordHashingConcurrencyError,
    PasswordHashingError,
    PasswordHashingService,
)
from app.auth.sessions import (
    CreatedSession,
    MfaCompletionMethod,
    MfaVerificationProof,
    SessionService,
    _as_utc,
    _resolve_now,
    _validate_explicit_now,
)
from app.auth.tokens import constant_time_equals, digest_challenge_token
from app.auth.totp import (
    RECOVERY_CODE_DEFAULT_COUNT,
    TOTP_DEFAULT_DIGITS,
    TOTP_DEFAULT_VALID_WINDOW,
    TOTP_PERIOD_SECONDS,
    build_otpauth_uri,
    digest_recovery_code,
    generate_recovery_codes,
    generate_totp_secret,
    verify_totp_code,
)
from app.core.config import (
    AUTH_HASH_PEPPER_MIN_BYTES,
    TOTP_DEFAULT_ISSUER,
    Settings,
)
from app.models.audit_log import AuditLog
from app.models.auth_challenge import AuthChallenge, AuthChallengePurpose
from app.models.auth_recovery_code import AuthRecoveryCode
from app.models.auth_session import AuthSession, AuthSessionRevokeReason
from app.models.auth_totp_credential import (
    AuthTotpCredential,
    TotpAlgorithm,
    TotpCredentialStatus,
)
from app.models.user import User

AUDIT_ACTION_MFA_ENROLLED = "auth.mfa_enrolled"
AUDIT_ACTION_MFA_FAILED = "auth.mfa_failed"
AUDIT_ACTION_RECOVERY_CODE_USED = "auth.recovery_code_used"
AUDIT_ACTION_RECOVERY_CODES_REGENERATED = "auth.recovery_codes_regenerated"
AUDIT_ACTION_MFA_RESET_CLI = "auth.mfa_reset_cli"
AUDIT_ACTION_TOTP_KEY_ROTATED = "auth.totp_key_rotated"


@dataclass(frozen=True, slots=True)
class MfaEnrollmentProvisioning:
    """Provisioning details for pending TOTP enrollment (redacts secrets)."""

    credential_id: uuid.UUID
    challenge_id: uuid.UUID
    otpauth_uri: str
    manual_entry_key: str
    issuer: str
    algorithm: TotpAlgorithm
    digits: int
    period_seconds: int

    def __repr__(self) -> str:
        return (
            f"<MfaEnrollmentProvisioning credential_id={self.credential_id!r} "
            f"challenge_id={self.challenge_id!r} issuer={self.issuer!r} redacted=True>"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True, slots=True)
class MfaEnrollmentConfirmationResult:
    """Atomic enrollment confirmation bundle (recovery codes returned once only)."""

    created_session: CreatedSession
    recovery_codes: tuple[str, ...]
    batch_id: uuid.UUID
    mfa_enabled: bool = True

    def __repr__(self) -> str:
        return (
            f"<MfaEnrollmentConfirmationResult session_id="
            f"{self.created_session.session.id!r} "
            f"recovery_code_count={len(self.recovery_codes)} redacted=True>"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True, slots=True)
class MfaVerificationResult:
    """Outcome of TOTP MFA verification and atomic session promotion."""

    created_session: CreatedSession
    matched_step: int

    def __repr__(self) -> str:
        return (
            f"<MfaVerificationResult session_id={self.created_session.session.id!r} "
            f"redacted=True>"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True, slots=True)
class RecoveryVerificationResult:
    """Outcome of single-use recovery code redemption and atomic session promotion."""

    created_session: CreatedSession
    remaining_recovery_codes: int

    def __repr__(self) -> str:
        return (
            f"<RecoveryVerificationResult session_id={self.created_session.session.id!r} "
            f"remaining_recovery_codes={self.remaining_recovery_codes} redacted=True>"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True, slots=True)
class RecoveryCodeRegenerationResult:
    """Outcome of strong-reauth recovery code regeneration (shown once only)."""

    batch_id: uuid.UUID
    recovery_codes: tuple[str, ...]
    revoked_previous_count: int

    def __repr__(self) -> str:
        return (
            f"<RecoveryCodeRegenerationResult batch_id={self.batch_id!r} "
            f"issued={len(self.recovery_codes)} "
            f"revoked_previous={self.revoked_previous_count} redacted=True>"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True, slots=True)
class TotpKeyRotationResult:
    """Summary of TOTP ciphertext re-encryption under a target key version."""

    target_key_version: str
    rotated_count: int


@dataclass(frozen=True, slots=True)
class MfaResetResult:
    """Summary of atomic emergency MFA reset (for CLI recovery)."""

    disabled_totp_count: int
    revoked_recovery_codes_count: int
    revoked_sessions_count: int
    revoked_challenges_count: int


class MfaService:
    """Transactional TOTP MFA, recovery-code, and key-rotation service."""

    def __init__(
        self,
        *,
        encryptor: TotpSecretEncryptor,
        recovery_pepper: bytes,
        issuer: str = TOTP_DEFAULT_ISSUER,
        valid_window: int = TOTP_DEFAULT_VALID_WINDOW,
        recovery_code_count: int = RECOVERY_CODE_DEFAULT_COUNT,
    ) -> None:
        if not isinstance(encryptor, TotpSecretEncryptor):
            raise MfaConfigurationError("A valid TotpSecretEncryptor is required.")
        if (
            not isinstance(recovery_pepper, bytes)
            or len(recovery_pepper) < AUTH_HASH_PEPPER_MIN_BYTES
        ):
            raise MfaConfigurationError(
                f"AUTH_HASH_PEPPER must be at least {AUTH_HASH_PEPPER_MIN_BYTES} bytes."
            )
        clean_issuer = issuer.strip() if isinstance(issuer, str) else ""
        if not clean_issuer or ":" in clean_issuer:
            raise MfaConfigurationError("TOTP issuer configuration is invalid.")
        if (
            isinstance(valid_window, bool)
            or not isinstance(valid_window, int)
            or not (0 <= valid_window <= 2)
        ):
            raise MfaConfigurationError("valid_window must be between 0 and 2.")
        if (
            isinstance(recovery_code_count, bool)
            or not isinstance(recovery_code_count, int)
            or not (1 <= recovery_code_count <= 20)
        ):
            raise MfaConfigurationError("recovery_code_count must be between 1 and 20.")

        self._encryptor = encryptor
        self._recovery_pepper = recovery_pepper
        self._issuer = clean_issuer
        self._valid_window = valid_window
        self._recovery_code_count = recovery_code_count

    @classmethod
    def from_settings(cls, settings: Settings) -> MfaService:
        """Build ``MfaService`` from centralized ``Settings``, failing closed if incomplete."""
        encryptor = TotpSecretEncryptor.from_settings(settings)
        if settings.auth_hash_pepper is None:
            raise MfaConfigurationError(
                "AUTH_HASH_PEPPER is not configured in environment settings."
            )
        pepper_bytes = settings.auth_hash_pepper.get_secret_value().encode("utf-8")
        return cls(
            encryptor=encryptor,
            recovery_pepper=pepper_bytes,
            issuer=settings.totp_issuer,
        )

    @property
    def issuer(self) -> str:
        """Return configured Google Authenticator issuer label."""
        return self._issuer

    @property
    def encryptor(self) -> TotpSecretEncryptor:
        """Return the configured versioned AEAD encryptor."""
        return self._encryptor

    def _lock_user_and_challenge(
        self,
        db: Session,
        *,
        raw_challenge_token: str | None,
        expected_purpose: AuthChallengePurpose,
        explicit_now: datetime | None,
    ) -> tuple[uuid.UUID, str, AuthChallenge, datetime]:
        """Validate challenge token and lock ``users`` then ``auth_challenges``."""
        if not raw_challenge_token:
            raise InvalidChallengeError()
        try:
            token_digest = digest_challenge_token(raw_challenge_token)
        except TokenFormatError:
            raise InvalidChallengeError() from None

        try:
            lookup = db.execute(
                select(AuthChallenge.id, AuthChallenge.user_id).where(
                    AuthChallenge.token_digest == token_digest
                )
            ).one_or_none()
            if lookup is None:
                raise InvalidChallengeError()

            challenge_id, candidate_user_id = lookup

            # Canonical lock order: users -> auth_challenges -> auth_totp_credentials.
            user_row = db.execute(
                select(User.id, User.email, User.is_active)
                .where(User.id == candidate_user_id)
                .with_for_update()
            ).one_or_none()
            if user_row is None or not bool(user_row[2]):
                raise InvalidChallengeError()

            challenge = db.execute(
                select(AuthChallenge)
                .where(
                    AuthChallenge.id == challenge_id,
                    AuthChallenge.user_id == candidate_user_id,
                    AuthChallenge.token_digest == token_digest,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
        except InvalidChallengeError:
            raise
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        current_time = _resolve_now(explicit_now)
        if challenge is None:
            raise InvalidChallengeError()
        if challenge.purpose != expected_purpose.value:
            raise InvalidChallengeError()
        if challenge.consumed_at is not None or challenge.revoked_at is not None:
            raise InvalidChallengeError()
        if current_time >= _as_utc(challenge.expires_at):
            raise InvalidChallengeError()
        if challenge.attempt_count >= challenge.max_attempts:
            raise InvalidChallengeError()

        return user_row[0], user_row[1], challenge, current_time

    def _record_challenge_attempt_failure(
        self,
        db: Session,
        *,
        challenge: AuthChallenge,
        user_id: uuid.UUID,
        reason: str,
        current_time: datetime,
    ) -> None:
        """Increment challenge attempt_count safely and stage a sanitized audit entry."""
        try:
            db.execute(
                update(AuthChallenge)
                .where(
                    AuthChallenge.id == challenge.id,
                    AuthChallenge.user_id == user_id,
                    AuthChallenge.consumed_at.is_(None),
                    AuthChallenge.revoked_at.is_(None),
                    AuthChallenge.attempt_count < AuthChallenge.max_attempts,
                )
                .values(attempt_count=AuthChallenge.attempt_count + 1)
                .execution_options(synchronize_session=False)
            )
            db.add(
                AuditLog(
                    id=uuid.uuid4(),
                    actor_id=user_id,
                    channel_id=None,
                    action=AUDIT_ACTION_MFA_FAILED,
                    entity_type="auth_challenge",
                    entity_id=challenge.id,
                    details={"reason": reason, "purpose": challenge.purpose},
                    created_at=current_time,
                )
            )
            db.flush()
            db.expire(challenge)
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

    def _consume_challenge_atomically(
        self,
        db: Session,
        *,
        challenge: AuthChallenge,
        user_id: uuid.UUID,
        expected_purpose: AuthChallengePurpose,
        current_time: datetime,
    ) -> None:
        """Atomically mark the challenge consumed; fail if already used/revoked/expired."""
        result = db.execute(
            update(AuthChallenge)
            .where(
                AuthChallenge.id == challenge.id,
                AuthChallenge.user_id == user_id,
                AuthChallenge.purpose == expected_purpose.value,
                AuthChallenge.consumed_at.is_(None),
                AuthChallenge.revoked_at.is_(None),
                AuthChallenge.expires_at > current_time,
                AuthChallenge.attempt_count < AuthChallenge.max_attempts,
            )
            .values(consumed_at=current_time)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            raise InvalidChallengeError()
        db.expire(challenge)

    def _insert_recovery_code_batch(
        self,
        db: Session,
        *,
        user_id: uuid.UUID,
        current_time: datetime,
    ) -> tuple[uuid.UUID, tuple[str, ...]]:
        """Generate a fresh batch of single-use recovery codes and stage digest rows."""
        batch_id = uuid.uuid4()
        generated = generate_recovery_codes(
            pepper=self._recovery_pepper,
            count=self._recovery_code_count,
        )
        for item in generated:
            db.add(
                AuthRecoveryCode(
                    id=uuid.uuid4(),
                    user_id=user_id,
                    batch_id=batch_id,
                    code_digest=item.code_digest,
                    created_at=current_time,
                )
            )
        return batch_id, tuple(item.plaintext_code for item in generated)

    def start_enrollment(
        self,
        db: Session,
        *,
        raw_challenge_token: str | None,
        now: datetime | None = None,
    ) -> MfaEnrollmentProvisioning:
        """Provision a pending encrypted TOTP credential bound to an ``mfa_enroll`` challenge."""
        explicit_now = _validate_explicit_now(now)
        user_id, user_email, challenge, current_time = self._lock_user_and_challenge(
            db,
            raw_challenge_token=raw_challenge_token,
            expected_purpose=AuthChallengePurpose.MFA_ENROLL,
            explicit_now=explicit_now,
        )

        try:
            active_id = db.execute(
                select(AuthTotpCredential.id)
                .where(
                    AuthTotpCredential.user_id == user_id,
                    AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
                )
                .with_for_update()
                .limit(1)
            ).scalar_one_or_none()
            if active_id is not None:
                raise MfaAlreadyActiveError()

            # Disable any prior unconfirmed pending enrollment before inserting a new one
            # so partial unique indexes ux_auth_totp_credentials_user_pending and
            # ux_auth_totp_credentials_enrollment_challenge are preserved cleanly.
            db.execute(
                update(AuthTotpCredential)
                .where(
                    AuthTotpCredential.user_id == user_id,
                    AuthTotpCredential.status == TotpCredentialStatus.PENDING.value,
                )
                .values(
                    status=TotpCredentialStatus.DISABLED.value,
                    disabled_at=current_time,
                    enrollment_challenge_id=None,
                    updated_at=current_time,
                )
                .execution_options(synchronize_session=False)
            )
            db.flush()

            secret_b32 = generate_totp_secret()
            encrypted = self._encryptor.encrypt_secret(secret_b32, user_id=user_id)
            otpauth_uri = build_otpauth_uri(
                secret_b32=secret_b32,
                account_email=user_email,
                issuer=self._issuer,
                algorithm=TotpAlgorithm.SHA1,
                digits=TOTP_DEFAULT_DIGITS,
                period_seconds=TOTP_PERIOD_SECONDS,
            )

            credential = AuthTotpCredential(
                id=uuid.uuid4(),
                user_id=user_id,
                enrollment_challenge_id=challenge.id,
                secret_ciphertext=encrypted.ciphertext,
                key_version=encrypted.key_version,
                algorithm=TotpAlgorithm.SHA1.value,
                digits=TOTP_DEFAULT_DIGITS,
                period_seconds=TOTP_PERIOD_SECONDS,
                status=TotpCredentialStatus.PENDING.value,
                created_at=current_time,
                updated_at=current_time,
            )
            db.add(credential)
            db.flush()
        except (MfaAlreadyActiveError, MfaEncryptionError, MfaConfigurationError):
            raise
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        return MfaEnrollmentProvisioning(
            credential_id=credential.id,
            challenge_id=challenge.id,
            otpauth_uri=otpauth_uri,
            manual_entry_key=secret_b32,
            issuer=self._issuer,
            algorithm=TotpAlgorithm.SHA1,
            digits=TOTP_DEFAULT_DIGITS,
            period_seconds=TOTP_PERIOD_SECONDS,
        )

    def confirm_enrollment(
        self,
        db: Session,
        *,
        raw_challenge_token: str | None,
        totp_code: str,
        session_service: SessionService,
        device_label: str | None = None,
        user_agent: str | None = None,
        client_ip: str | None = None,
        now: datetime | None = None,
    ) -> MfaEnrollmentConfirmationResult:
        """Confirm a pending TOTP enrollment, issue recovery codes, and promote to full session."""
        explicit_now = _validate_explicit_now(now)
        user_id, _, challenge, current_time = self._lock_user_and_challenge(
            db,
            raw_challenge_token=raw_challenge_token,
            expected_purpose=AuthChallengePurpose.MFA_ENROLL,
            explicit_now=explicit_now,
        )

        try:
            active_id = db.execute(
                select(AuthTotpCredential.id)
                .where(
                    AuthTotpCredential.user_id == user_id,
                    AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
                )
                .with_for_update()
                .limit(1)
            ).scalar_one_or_none()
            if active_id is not None:
                raise MfaAlreadyActiveError()

            pending = db.execute(
                select(AuthTotpCredential)
                .where(
                    AuthTotpCredential.user_id == user_id,
                    AuthTotpCredential.status == TotpCredentialStatus.PENDING.value,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
        except MfaAlreadyActiveError:
            raise
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        # Threat T07: an unrelated or absent pending enrollment can never be confirmed.
        if pending is None or pending.enrollment_challenge_id != challenge.id:
            raise InvalidChallengeError()

        secret_b32 = self._encryptor.decrypt_secret(
            pending.secret_ciphertext,
            user_id=user_id,
            key_version=pending.key_version,
        )
        matched_step = verify_totp_code(
            secret_b32,
            totp_code,
            now=current_time,
            digits=pending.digits,
            period_seconds=pending.period_seconds,
            algorithm=pending.algorithm,
            valid_window=self._valid_window,
            last_used_step=None,
        )
        if matched_step is None:
            self._record_challenge_attempt_failure(
                db,
                challenge=challenge,
                user_id=user_id,
                reason="enrollment_invalid_code",
                current_time=current_time,
            )
            raise InvalidMfaCodeError()

        challenge_id = challenge.id
        challenge_device_label = challenge.device_label
        pending_id = pending.id
        try:
            self._consume_challenge_atomically(
                db,
                challenge=challenge,
                user_id=user_id,
                expected_purpose=AuthChallengePurpose.MFA_ENROLL,
                current_time=current_time,
            )

            activate_result = db.execute(
                update(AuthTotpCredential)
                .where(
                    AuthTotpCredential.id == pending_id,
                    AuthTotpCredential.user_id == user_id,
                    AuthTotpCredential.status == TotpCredentialStatus.PENDING.value,
                    AuthTotpCredential.enrollment_challenge_id == challenge_id,
                )
                .values(
                    status=TotpCredentialStatus.ACTIVE.value,
                    confirmed_at=current_time,
                    last_used_step=matched_step,
                    enrollment_challenge_id=None,
                    updated_at=current_time,
                )
                .execution_options(synchronize_session=False)
            )
            if activate_result.rowcount != 1:
                raise InvalidChallengeError()
            db.expire(pending)

            # Defensively revoke any leftover unused recovery codes before issuing new batch.
            db.execute(
                update(AuthRecoveryCode)
                .where(
                    AuthRecoveryCode.user_id == user_id,
                    AuthRecoveryCode.used_at.is_(None),
                    AuthRecoveryCode.revoked_at.is_(None),
                )
                .values(revoked_at=current_time)
                .execution_options(synchronize_session=False)
            )
            batch_id, plaintext_codes = self._insert_recovery_code_batch(
                db,
                user_id=user_id,
                current_time=current_time,
            )

            created_session = session_service.create_session_after_mfa(
                db,
                user_id=user_id,
                mfa_proof=MfaVerificationProof(
                    method=MfaCompletionMethod.MFA_ENROLLMENT,
                    challenge_id=challenge_id,
                ),
                device_label=device_label or challenge_device_label,
                user_agent=user_agent,
                client_ip=client_ip,
                now=current_time,
            )

            db.add(
                AuditLog(
                    id=uuid.uuid4(),
                    actor_id=user_id,
                    channel_id=None,
                    action=AUDIT_ACTION_MFA_ENROLLED,
                    entity_type="auth_totp_credential",
                    entity_id=pending_id,
                    details={
                        "challenge_id": str(challenge_id),
                        "recovery_batch_id": str(batch_id),
                        "recovery_codes_issued": len(plaintext_codes),
                    },
                    created_at=current_time,
                )
            )
            db.flush()
        except (InvalidChallengeError, AuthStorageUnavailableError):
            raise
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        return MfaEnrollmentConfirmationResult(
            created_session=created_session,
            recovery_codes=plaintext_codes,
            batch_id=batch_id,
            mfa_enabled=True,
        )

    def verify_totp_challenge(
        self,
        db: Session,
        *,
        raw_challenge_token: str | None,
        totp_code: str,
        session_service: SessionService,
        device_label: str | None = None,
        user_agent: str | None = None,
        client_ip: str | None = None,
        now: datetime | None = None,
    ) -> MfaVerificationResult:
        """Verify TOTP against an ``mfa_verify`` challenge with replay prevention."""
        explicit_now = _validate_explicit_now(now)
        user_id, _, challenge, current_time = self._lock_user_and_challenge(
            db,
            raw_challenge_token=raw_challenge_token,
            expected_purpose=AuthChallengePurpose.MFA_VERIFY,
            explicit_now=explicit_now,
        )

        try:
            active_totp = db.execute(
                select(AuthTotpCredential)
                .where(
                    AuthTotpCredential.user_id == user_id,
                    AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        if active_totp is None:
            raise InvalidChallengeError()

        secret_b32 = self._encryptor.decrypt_secret(
            active_totp.secret_ciphertext,
            user_id=user_id,
            key_version=active_totp.key_version,
        )
        matched_step = verify_totp_code(
            secret_b32,
            totp_code,
            now=current_time,
            digits=active_totp.digits,
            period_seconds=active_totp.period_seconds,
            algorithm=active_totp.algorithm,
            valid_window=self._valid_window,
            last_used_step=active_totp.last_used_step,
        )
        if matched_step is None:
            self._record_challenge_attempt_failure(
                db,
                challenge=challenge,
                user_id=user_id,
                reason="invalid_or_replayed_totp",
                current_time=current_time,
            )
            raise InvalidMfaCodeError()

        challenge_id = challenge.id
        challenge_device_label = challenge.device_label
        try:
            # Guarded monotonic step update prevents same-step replay atomically.
            step_result = db.execute(
                update(AuthTotpCredential)
                .where(
                    AuthTotpCredential.id == active_totp.id,
                    AuthTotpCredential.user_id == user_id,
                    AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
                    or_(
                        AuthTotpCredential.last_used_step.is_(None),
                        AuthTotpCredential.last_used_step < matched_step,
                    ),
                )
                .values(
                    last_used_step=matched_step,
                    updated_at=current_time,
                )
                .execution_options(synchronize_session=False)
            )
            if step_result.rowcount != 1:
                raise InvalidMfaCodeError()
            db.expire(active_totp)

            self._consume_challenge_atomically(
                db,
                challenge=challenge,
                user_id=user_id,
                expected_purpose=AuthChallengePurpose.MFA_VERIFY,
                current_time=current_time,
            )

            created_session = session_service.create_session_after_mfa(
                db,
                user_id=user_id,
                mfa_proof=MfaVerificationProof(
                    method=MfaCompletionMethod.MFA_TOTP,
                    challenge_id=challenge_id,
                ),
                device_label=device_label or challenge_device_label,
                user_agent=user_agent,
                client_ip=client_ip,
                now=current_time,
            )
            db.flush()
        except (InvalidMfaCodeError, InvalidChallengeError, AuthStorageUnavailableError):
            raise
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        return MfaVerificationResult(
            created_session=created_session,
            matched_step=matched_step,
        )

    def verify_recovery_code_challenge(
        self,
        db: Session,
        *,
        raw_challenge_token: str | None,
        recovery_code: str,
        session_service: SessionService,
        device_label: str | None = None,
        user_agent: str | None = None,
        client_ip: str | None = None,
        now: datetime | None = None,
    ) -> RecoveryVerificationResult:
        """Atomically redeem a single-use recovery code and promote an ``mfa_verify`` challenge."""
        explicit_now = _validate_explicit_now(now)
        user_id, _, challenge, current_time = self._lock_user_and_challenge(
            db,
            raw_challenge_token=raw_challenge_token,
            expected_purpose=AuthChallengePurpose.MFA_VERIFY,
            explicit_now=explicit_now,
        )

        try:
            active_totp_id = db.execute(
                select(AuthTotpCredential.id)
                .where(
                    AuthTotpCredential.user_id == user_id,
                    AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
                )
                .limit(1)
            ).scalar_one_or_none()
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        if active_totp_id is None:
            raise InvalidChallengeError()

        code_digest = digest_recovery_code(recovery_code, pepper=self._recovery_pepper)
        if code_digest is None:
            self._record_challenge_attempt_failure(
                db,
                challenge=challenge,
                user_id=user_id,
                reason="malformed_recovery_code",
                current_time=current_time,
            )
            raise InvalidMfaCodeError()

        try:
            redeem_result = db.execute(
                update(AuthRecoveryCode)
                .where(
                    AuthRecoveryCode.user_id == user_id,
                    AuthRecoveryCode.code_digest == code_digest,
                    AuthRecoveryCode.used_at.is_(None),
                    AuthRecoveryCode.revoked_at.is_(None),
                )
                .values(used_at=current_time)
                .execution_options(synchronize_session=False)
            )
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        if redeem_result.rowcount != 1:
            self._record_challenge_attempt_failure(
                db,
                challenge=challenge,
                user_id=user_id,
                reason="invalid_or_used_recovery_code",
                current_time=current_time,
            )
            raise InvalidMfaCodeError()

        challenge_id = challenge.id
        challenge_device_label = challenge.device_label
        try:
            self._consume_challenge_atomically(
                db,
                challenge=challenge,
                user_id=user_id,
                expected_purpose=AuthChallengePurpose.MFA_VERIFY,
                current_time=current_time,
            )

            remaining = int(
                db.execute(
                    select(func.count(AuthRecoveryCode.id)).where(
                        AuthRecoveryCode.user_id == user_id,
                        AuthRecoveryCode.used_at.is_(None),
                        AuthRecoveryCode.revoked_at.is_(None),
                    )
                ).scalar_one()
                or 0
            )

            created_session = session_service.create_session_after_mfa(
                db,
                user_id=user_id,
                mfa_proof=MfaVerificationProof(
                    method=MfaCompletionMethod.MFA_RECOVERY,
                    challenge_id=challenge_id,
                ),
                device_label=device_label or challenge_device_label,
                user_agent=user_agent,
                client_ip=client_ip,
                now=current_time,
            )

            db.add(
                AuditLog(
                    id=uuid.uuid4(),
                    actor_id=user_id,
                    channel_id=None,
                    action=AUDIT_ACTION_RECOVERY_CODE_USED,
                    entity_type="auth_recovery_code",
                    entity_id=challenge_id,
                    details={
                        "challenge_id": str(challenge_id),
                        "remaining_recovery_codes": remaining,
                    },
                    created_at=current_time,
                )
            )
            db.flush()
        except (InvalidChallengeError, AuthStorageUnavailableError):
            raise
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        return RecoveryVerificationResult(
            created_session=created_session,
            remaining_recovery_codes=remaining,
        )

    def verify_reauth_totp(
        self,
        db: Session,
        *,
        user_id: uuid.UUID,
        totp_code: str,
        now: datetime | None = None,
    ) -> int:
        """Verify a fresh TOTP code for strong reauthentication (advancing ``last_used_step``).

        Suitable for password change and recovery code regeneration inside an
        already-locked administrator transaction.
        """
        current_time = _resolve_now(now)
        try:
            active_totp = db.execute(
                select(AuthTotpCredential)
                .where(
                    AuthTotpCredential.user_id == user_id,
                    AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        if active_totp is None:
            raise InvalidMfaCodeError()

        secret_b32 = self._encryptor.decrypt_secret(
            active_totp.secret_ciphertext,
            user_id=user_id,
            key_version=active_totp.key_version,
        )
        matched_step = verify_totp_code(
            secret_b32,
            totp_code,
            now=current_time,
            digits=active_totp.digits,
            period_seconds=active_totp.period_seconds,
            algorithm=active_totp.algorithm,
            valid_window=self._valid_window,
            last_used_step=active_totp.last_used_step,
        )
        if matched_step is None:
            raise InvalidMfaCodeError()

        try:
            step_result = db.execute(
                update(AuthTotpCredential)
                .where(
                    AuthTotpCredential.id == active_totp.id,
                    AuthTotpCredential.user_id == user_id,
                    AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
                    or_(
                        AuthTotpCredential.last_used_step.is_(None),
                        AuthTotpCredential.last_used_step < matched_step,
                    ),
                )
                .values(
                    last_used_step=matched_step,
                    updated_at=current_time,
                )
                .execution_options(synchronize_session=False)
            )
            if step_result.rowcount != 1:
                raise InvalidMfaCodeError()
            db.expire(active_totp)
            db.flush()
        except InvalidMfaCodeError:
            raise
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        return matched_step

    def as_reauth_totp_verifier(self):
        """Return a callable matching ``login_service.TotpReauthVerifier``."""

        def _verifier(
            db: Session,
            user_id: uuid.UUID,
            totp_code: str,
            current_time: datetime,
        ) -> None:
            self.verify_reauth_totp(
                db,
                user_id=user_id,
                totp_code=totp_code,
                now=current_time,
            )

        return _verifier

    def regenerate_recovery_codes(
        self,
        db: Session,
        *,
        user_id: uuid.UUID,
        current_session_id: uuid.UUID,
        current_password: str,
        totp_code: str,
        password_hasher: PasswordHashingService,
        now: datetime | None = None,
    ) -> RecoveryCodeRegenerationResult:
        """Replace unused recovery codes atomically after password + fresh TOTP reauth.

        Revalidates current session ownership, revocation, and expiration under
        a ``SELECT ... FOR UPDATE`` lock inside the transaction after Argon2id
        password verification so a concurrently revoked or expired session can
        never regenerate recovery codes or advance TOTP ``last_used_step``.
        """
        explicit_now = _validate_explicit_now(now)
        try:
            user_row = db.execute(
                select(User.id, User.password_hash, User.is_active).where(
                    User.id == user_id
                )
            ).one_or_none()
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        if user_row is None or not bool(user_row[2]):
            raise InactiveAdministratorError()

        verified_hash = user_row[1]
        try:
            password_ok = password_hasher.verify_password(
                current_password, verified_hash
            )
        except PasswordHashingConcurrencyError:
            raise RateLimitedError() from None
        except PasswordHashingError:
            raise AuthStorageUnavailableError() from None

        if not password_ok:
            raise InvalidCredentialsError()

        try:
            locked_user = db.execute(
                select(User.id, User.password_hash, User.is_active)
                .where(User.id == user_id)
                .with_for_update()
            ).one_or_none()

            locked_session = db.execute(
                select(AuthSession)
                .where(AuthSession.id == current_session_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            current_time = _resolve_now(explicit_now)

            if locked_user is None or not bool(locked_user[2]):
                raise InactiveAdministratorError()
            if not constant_time_equals(locked_user[1], verified_hash):
                raise InvalidCredentialsError()

            if locked_session is None or locked_session.user_id != user_id:
                raise InvalidSessionError()
            if locked_session.revoked_at is not None:
                raise SessionRevokedError()
            if (
                current_time >= _as_utc(locked_session.idle_expires_at)
                or current_time >= _as_utc(locked_session.absolute_expires_at)
            ):
                raise SessionExpiredError()

            self.verify_reauth_totp(
                db,
                user_id=user_id,
                totp_code=totp_code,
                now=current_time,
            )

            revoke_result = db.execute(
                update(AuthRecoveryCode)
                .where(
                    AuthRecoveryCode.user_id == user_id,
                    AuthRecoveryCode.used_at.is_(None),
                    AuthRecoveryCode.revoked_at.is_(None),
                )
                .values(revoked_at=current_time)
                .execution_options(synchronize_session=False)
            )
            revoked_count = max(0, int(revoke_result.rowcount or 0))

            batch_id, plaintext_codes = self._insert_recovery_code_batch(
                db,
                user_id=user_id,
                current_time=current_time,
            )

            db.add(
                AuditLog(
                    id=uuid.uuid4(),
                    actor_id=user_id,
                    channel_id=None,
                    action=AUDIT_ACTION_RECOVERY_CODES_REGENERATED,
                    entity_type="user",
                    entity_id=user_id,
                    details={
                        "batch_id": str(batch_id),
                        "session_id": str(current_session_id),
                        "revoked_previous_count": revoked_count,
                        "issued_count": len(plaintext_codes),
                    },
                    created_at=current_time,
                )
            )
            db.flush()
        except (
            InactiveAdministratorError,
            InvalidCredentialsError,
            InvalidMfaCodeError,
            InvalidSessionError,
            SessionExpiredError,
            SessionRevokedError,
            MfaEncryptionError,
            AuthStorageUnavailableError,
        ):
            raise
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        return RecoveryCodeRegenerationResult(
            batch_id=batch_id,
            recovery_codes=plaintext_codes,
            revoked_previous_count=revoked_count,
        )

    def rotate_totp_encryption_keys(
        self,
        db: Session,
        *,
        user_id: uuid.UUID | None = None,
        target_key_version: str | None = None,
        include_pending: bool = True,
        now: datetime | None = None,
    ) -> TotpKeyRotationResult:
        """Re-encrypt stored TOTP secrets to ``target_key_version`` atomically."""
        explicit_now = _validate_explicit_now(now)
        chosen_version = (
            self._encryptor.active_key_version
            if target_key_version is None
            else target_key_version.strip()
        )
        if chosen_version not in self._encryptor.available_key_versions:
            raise MfaConfigurationError(
                f"Target TOTP key version '{chosen_version}' is not configured in keyring."
            )

        statuses = [TotpCredentialStatus.ACTIVE.value]
        if include_pending:
            statuses.append(TotpCredentialStatus.PENDING.value)

        try:
            stmt = (
                select(AuthTotpCredential)
                .where(
                    AuthTotpCredential.status.in_(statuses),
                    AuthTotpCredential.key_version != chosen_version,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if user_id is not None:
                stmt = stmt.where(AuthTotpCredential.user_id == user_id)

            credentials = db.execute(stmt).scalars().all()
            current_time = _resolve_now(explicit_now)

            rotated_count = 0
            for cred in credentials:
                reencrypted = self._encryptor.reencrypt_secret(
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
                db.add(
                    AuditLog(
                        id=uuid.uuid4(),
                        actor_id=user_id,
                        channel_id=None,
                        action=AUDIT_ACTION_TOTP_KEY_ROTATED,
                        entity_type="auth_totp_credential",
                        entity_id=user_id,
                        details={
                            "target_key_version": chosen_version,
                            "rotated_count": rotated_count,
                        },
                        created_at=current_time,
                    )
                )
            db.flush()
        except (MfaEncryptionError, MfaConfigurationError):
            raise
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        return TotpKeyRotationResult(
            target_key_version=chosen_version,
            rotated_count=rotated_count,
        )

    def reset_administrator_mfa(
        self,
        db: Session,
        *,
        user_id: uuid.UUID,
        session_service: SessionService,
        now: datetime | None = None,
    ) -> MfaResetResult:
        """Atomically disable MFA credentials, revoke recovery codes, sessions, and challenges.

        Intended exclusively for controlled server-side CLI emergency recovery
        (``VF-013B``), forcing fresh TOTP enrollment on the next login.
        """
        explicit_now = _validate_explicit_now(now)
        try:
            locked_user = db.execute(
                select(User.id).where(User.id == user_id).with_for_update()
            ).scalar_one_or_none()
            current_time = _resolve_now(explicit_now)
            if locked_user is None:
                raise InactiveAdministratorError()

            disabled_result = db.execute(
                update(AuthTotpCredential)
                .where(
                    AuthTotpCredential.user_id == user_id,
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
            disabled_totp_count = max(0, int(disabled_result.rowcount or 0))

            revoked_codes_result = db.execute(
                update(AuthRecoveryCode)
                .where(
                    AuthRecoveryCode.user_id == user_id,
                    AuthRecoveryCode.used_at.is_(None),
                    AuthRecoveryCode.revoked_at.is_(None),
                )
                .values(revoked_at=current_time)
                .execution_options(synchronize_session=False)
            )
            revoked_recovery_codes_count = max(
                0, int(revoked_codes_result.rowcount or 0)
            )

            revoked_all = session_service.revoke_all_sessions(
                db,
                user_id=user_id,
                reason=AuthSessionRevokeReason.MFA_RECOVERY,
                invalidate_challenges=True,
                record_audit=False,
                now=current_time,
            )

            db.add(
                AuditLog(
                    id=uuid.uuid4(),
                    actor_id=user_id,
                    channel_id=None,
                    action=AUDIT_ACTION_MFA_RESET_CLI,
                    entity_type="user",
                    entity_id=user_id,
                    details={
                        "disabled_totp_count": disabled_totp_count,
                        "revoked_recovery_codes_count": revoked_recovery_codes_count,
                        "revoked_sessions_count": revoked_all.revoked_sessions_count,
                        "revoked_challenges_count": revoked_all.revoked_challenges_count,
                    },
                    created_at=current_time,
                )
            )
            db.flush()
        except (InactiveAdministratorError, AuthStorageUnavailableError):
            raise
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        return MfaResetResult(
            disabled_totp_count=disabled_totp_count,
            revoked_recovery_codes_count=revoked_recovery_codes_count,
            revoked_sessions_count=revoked_all.revoked_sessions_count,
            revoked_challenges_count=revoked_all.revoked_challenges_count,
        )

    def __repr__(self) -> str:
        return (
            f"<MfaService issuer={self._issuer!r} "
            f"active_key_version={self._encryptor.active_key_version!r} redacted=True>"
        )

    def __str__(self) -> str:
        return self.__repr__()
