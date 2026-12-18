"""Server-side multi-device session persistence, lifecycle, and cleanup services.

Design guarantees:
- Uses PostgreSQL-backed opaque session tokens stored strictly as SHA-256 hex
  digests in ``auth_sessions.token_digest`` (never raw tokens).
- Full session creation requires explicit ``MfaVerificationProof`` so a full
  authenticated session can never be issued from email/password alone.
- Reusable write methods never call ``session.commit()`` so higher-level flows
  (MFA verification, challenge consumption, password change, audit logging) can
  commit or roll back all mutations atomically in a single transaction.
- Enforces the 10-session multi-device cap using row-level ``FOR UPDATE`` locks
  on ``users`` and active ``auth_sessions`` with deterministic oldest-session
  eviction ordered by ``(last_activity_at ASC, created_at ASC, id ASC)``.
- Enforces 30-minute idle timeout, 24-hour absolute lifetime, throttled atomic
  activity extension (at most once every 60s), and server-controlled
  non-extending polling routes.
- Fails closed (``AuthStorageUnavailableError``) on any database failure without
  exposing raw SQLAlchemy/driver exceptions or credentials.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
import ipaddress
import re
import uuid

from sqlalchemy import case, delete, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth.exceptions import (
    AuthStorageUnavailableError,
    InactiveAdministratorError,
    InvalidSessionError,
    SessionExpiredError,
    SessionNotFoundError,
    SessionRevokedError,
    TokenFormatError,
    UnauthenticatedError,
)
from app.auth.tokens import (
    digest_session_token,
    generate_session_csrf_token,
    generate_session_token,
)
from app.core.config import (
    AUTH_CHALLENGE_DEFAULT_TTL_SECONDS,
    AUTH_CHALLENGE_MAX_TTL_SECONDS,
    AUTH_CHALLENGE_MIN_TTL_SECONDS,
    AUTH_SESSION_DEFAULT_ABSOLUTE_LIFETIME_SECONDS,
    AUTH_SESSION_DEFAULT_ACTIVITY_UPDATE_INTERVAL_SECONDS,
    AUTH_SESSION_DEFAULT_IDLE_TIMEOUT_SECONDS,
    AUTH_SESSION_DEFAULT_MAX_ACTIVE,
    AUTH_SESSION_DEFAULT_RETENTION_DAYS,
    AUTH_SESSION_MAX_ABSOLUTE_LIFETIME_SECONDS,
    AUTH_SESSION_MAX_ACTIVE_CAP,
    AUTH_SESSION_MAX_ACTIVITY_UPDATE_INTERVAL_SECONDS,
    AUTH_SESSION_MAX_IDLE_TIMEOUT_SECONDS,
    AUTH_SESSION_MAX_RETENTION_DAYS,
    AUTH_SESSION_MIN_ABSOLUTE_LIFETIME_SECONDS,
    AUTH_SESSION_MIN_ACTIVITY_UPDATE_INTERVAL_SECONDS,
    AUTH_SESSION_MIN_IDLE_TIMEOUT_SECONDS,
    AUTH_SESSION_MIN_MAX_ACTIVE,
    AUTH_SESSION_MIN_RETENTION_DAYS,
    Settings,
)
from app.models.audit_log import AuditLog
from app.models.auth_challenge import AuthChallenge
from app.models.auth_session import AuthSession, AuthSessionRevokeReason
from app.models.auth_totp_credential import AuthTotpCredential, TotpCredentialStatus
from app.models.user import User

AUDIT_ACTION_LOGIN_SUCCEEDED = "auth.login_succeeded"
AUDIT_ACTION_LOGOUT = "auth.logout"
AUDIT_ACTION_LOGOUT_ALL = "auth.logout_all"
AUDIT_ACTION_SESSION_REVOKED = "auth.session_revoked"
AUDIT_ACTION_SESSION_ROTATED = "auth.session_rotated"

DEVICE_LABEL_MAX_LENGTH = 64
DEFAULT_DEVICE_LABEL = "Unknown device"
DEFAULT_CLEANUP_BATCH_SIZE = 100
MAX_CLEANUP_BATCH_SIZE = 1000

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")


def _require_exact_int(name: str, value: object) -> int:
    """Validate that a parameter is an int and not a bool."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer.")
    return value


def _resolve_now(now: datetime | None) -> datetime:
    """Return a timezone-aware UTC instant, rejecting naive caller timestamps."""
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Timestamp must be timezone-aware UTC.")
    return now.astimezone(UTC)


def _as_utc(value: datetime) -> datetime:
    """Normalize a datetime returned from SQLAlchemy into timezone-aware UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def sanitize_device_label(
    *,
    explicit_label: str | None = None,
    user_agent: str | None = None,
) -> str:
    """Derive a concise, sanitized device summary without storing raw User-Agents.

    Uses lightweight local heuristics only (zero external services) and bounds
    output to ``DEVICE_LABEL_MAX_LENGTH`` printable characters.
    """
    if isinstance(explicit_label, str):
        cleaned = _CONTROL_CHAR_RE.sub(" ", explicit_label)
        cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
        if cleaned:
            return cleaned[:DEVICE_LABEL_MAX_LENGTH]

    if not isinstance(user_agent, str) or not user_agent.strip():
        return DEFAULT_DEVICE_LABEL

    ua = _CONTROL_CHAR_RE.sub(" ", user_agent).strip()
    lower = ua.lower()

    if "edg/" in lower or "edga/" in lower or "edgios/" in lower:
        browser = "Edge"
    elif "firefox/" in lower or "fxios/" in lower:
        browser = "Firefox"
    elif "opr/" in lower or "opera" in lower:
        browser = "Opera"
    elif "crios/" in lower or "chrome/" in lower:
        browser = "Chrome"
    elif "safari/" in lower:
        browser = "Safari"
    else:
        browser = "Browser"

    if "iphone" in lower or "ipad" in lower or "ipod" in lower or "ios" in lower:
        platform = "iOS"
    elif "android" in lower:
        platform = "Android"
    elif "windows" in lower:
        platform = "Windows"
    elif "mac os x" in lower or "macintosh" in lower:
        platform = "macOS"
    elif "linux" in lower:
        platform = "Linux"
    elif "mobile" in lower:
        platform = "Mobile"
    else:
        platform = None

    if platform is None:
        return DEFAULT_DEVICE_LABEL if browser == "Browser" else f"{browser} device"
    return f"{browser} on {platform}"[:DEVICE_LABEL_MAX_LENGTH]


def minimize_ip_prefix(raw_ip: str | None) -> str | None:
    """Convert an IP address to a privacy-minimized network hint (/24 IPv4, /48 IPv6).

    Stored strictly as an informational session-list hint and never used to bind
    or reject roaming mobile sessions.
    """
    if not isinstance(raw_ip, str) or not raw_ip.strip():
        return None
    try:
        address = ipaddress.ip_address(raw_ip.strip())
    except ValueError:
        return None

    prefix_len = 24 if address.version == 4 else 48
    network = ipaddress.ip_network(f"{address}/{prefix_len}", strict=False)
    return str(network)


class MfaCompletionMethod(StrEnum):
    """Approved authentication proofs eligible to issue a full ``auth_sessions`` row."""

    MFA_TOTP = "mfa_totp"
    MFA_ENROLLMENT = "mfa_enrollment"
    MFA_RECOVERY = "mfa_recovery"
    SESSION_ROTATION = "session_rotation"


@dataclass(frozen=True, slots=True)
class MfaVerificationProof:
    """Explicit internal proof that MFA or active-session reauth succeeded.

    Password-only verification is intentionally excluded so a full session can
    never be created without completed MFA.
    """

    method: MfaCompletionMethod
    challenge_id: uuid.UUID | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.method, MfaCompletionMethod):
            raise ValueError("method must be a valid MfaCompletionMethod.")
        if self.method is not MfaCompletionMethod.SESSION_ROTATION:
            if not isinstance(self.challenge_id, uuid.UUID):
                raise ValueError(
                    "challenge_id is required when issuing a session from MFA completion."
                )


@dataclass(frozen=True, slots=True)
class SessionConfig:
    """Validated server-side session lifetime, throttling, and capacity policy."""

    idle_timeout_seconds: int = AUTH_SESSION_DEFAULT_IDLE_TIMEOUT_SECONDS
    absolute_lifetime_seconds: int = AUTH_SESSION_DEFAULT_ABSOLUTE_LIFETIME_SECONDS
    activity_update_interval_seconds: int = (
        AUTH_SESSION_DEFAULT_ACTIVITY_UPDATE_INTERVAL_SECONDS
    )
    max_active_sessions: int = AUTH_SESSION_DEFAULT_MAX_ACTIVE
    challenge_ttl_seconds: int = AUTH_CHALLENGE_DEFAULT_TTL_SECONDS
    retention_days: int = AUTH_SESSION_DEFAULT_RETENTION_DAYS

    def __post_init__(self) -> None:
        idle = _require_exact_int("idle_timeout_seconds", self.idle_timeout_seconds)
        absolute = _require_exact_int(
            "absolute_lifetime_seconds", self.absolute_lifetime_seconds
        )
        interval = _require_exact_int(
            "activity_update_interval_seconds", self.activity_update_interval_seconds
        )
        max_active = _require_exact_int("max_active_sessions", self.max_active_sessions)
        challenge_ttl = _require_exact_int(
            "challenge_ttl_seconds", self.challenge_ttl_seconds
        )
        retention_days = _require_exact_int("retention_days", self.retention_days)

        if not (
            AUTH_SESSION_MIN_IDLE_TIMEOUT_SECONDS
            <= idle
            <= AUTH_SESSION_MAX_IDLE_TIMEOUT_SECONDS
        ):
            raise ValueError(
                "idle_timeout_seconds must be between "
                f"{AUTH_SESSION_MIN_IDLE_TIMEOUT_SECONDS} and "
                f"{AUTH_SESSION_MAX_IDLE_TIMEOUT_SECONDS}."
            )
        if not (
            AUTH_SESSION_MIN_ABSOLUTE_LIFETIME_SECONDS
            <= absolute
            <= AUTH_SESSION_MAX_ABSOLUTE_LIFETIME_SECONDS
        ):
            raise ValueError(
                "absolute_lifetime_seconds must be between "
                f"{AUTH_SESSION_MIN_ABSOLUTE_LIFETIME_SECONDS} and "
                f"{AUTH_SESSION_MAX_ABSOLUTE_LIFETIME_SECONDS}."
            )
        if not (
            AUTH_SESSION_MIN_ACTIVITY_UPDATE_INTERVAL_SECONDS
            <= interval
            <= AUTH_SESSION_MAX_ACTIVITY_UPDATE_INTERVAL_SECONDS
        ):
            raise ValueError(
                "activity_update_interval_seconds must be between "
                f"{AUTH_SESSION_MIN_ACTIVITY_UPDATE_INTERVAL_SECONDS} and "
                f"{AUTH_SESSION_MAX_ACTIVITY_UPDATE_INTERVAL_SECONDS}."
            )
        if not (AUTH_SESSION_MIN_MAX_ACTIVE <= max_active <= AUTH_SESSION_MAX_ACTIVE_CAP):
            raise ValueError(
                "max_active_sessions must be between "
                f"{AUTH_SESSION_MIN_MAX_ACTIVE} and {AUTH_SESSION_MAX_ACTIVE_CAP}."
            )
        if not (
            AUTH_CHALLENGE_MIN_TTL_SECONDS
            <= challenge_ttl
            <= AUTH_CHALLENGE_MAX_TTL_SECONDS
        ):
            raise ValueError(
                "challenge_ttl_seconds must be between "
                f"{AUTH_CHALLENGE_MIN_TTL_SECONDS} and {AUTH_CHALLENGE_MAX_TTL_SECONDS}."
            )
        if not (
            AUTH_SESSION_MIN_RETENTION_DAYS
            <= retention_days
            <= AUTH_SESSION_MAX_RETENTION_DAYS
        ):
            raise ValueError(
                "retention_days must be between "
                f"{AUTH_SESSION_MIN_RETENTION_DAYS} and {AUTH_SESSION_MAX_RETENTION_DAYS}."
            )
        if idle > absolute:
            raise ValueError(
                "idle_timeout_seconds must not exceed absolute_lifetime_seconds."
            )
        if interval > idle // 2:
            raise ValueError(
                "activity_update_interval_seconds must not exceed half of "
                "idle_timeout_seconds."
            )

    @classmethod
    def from_settings(cls, settings: Settings) -> SessionConfig:
        """Build validated session settings from centralized application Settings."""
        return cls(
            idle_timeout_seconds=settings.auth_session_idle_timeout_seconds,
            absolute_lifetime_seconds=settings.auth_session_absolute_lifetime_seconds,
            activity_update_interval_seconds=(
                settings.auth_session_activity_update_interval_seconds
            ),
            max_active_sessions=settings.auth_session_max_active,
            challenge_ttl_seconds=settings.auth_challenge_ttl_seconds,
            retention_days=settings.auth_session_retention_days,
        )


@dataclass(frozen=True, slots=True)
class SessionSummary:
    """Safe, non-secret projection of an active session for API responses."""

    id: uuid.UUID
    user_id: uuid.UUID
    device_label: str
    ip_prefix: str | None
    created_at: datetime
    last_activity_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime
    is_current: bool = False


@dataclass(frozen=True, slots=True)
class CreatedSession:
    """Issued session bundle returned to auth completion handlers (redacts secrets)."""

    session: SessionSummary
    raw_session_token: str
    csrf_token: str
    evicted_session_ids: tuple[uuid.UUID, ...] = ()

    def __repr__(self) -> str:
        return (
            f"<CreatedSession session_id={self.session.id!r} "
            f"user_id={self.session.user_id!r} "
            f"evicted={len(self.evicted_session_ids)} redacted=True>"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True, slots=True)
class ValidatedSession:
    """Validated active session context returned to protected handlers."""

    session: SessionSummary
    user_id: uuid.UUID
    user_email: str
    csrf_token: str
    activity_extended: bool = False

    def __repr__(self) -> str:
        return (
            f"<ValidatedSession session_id={self.session.id!r} "
            f"user_id={self.user_id!r} activity_extended={self.activity_extended!r} "
            "redacted=True>"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True, slots=True)
class RevokedSessionResult:
    """Outcome of revoking a single device session."""

    session_id: uuid.UUID
    revoked: bool
    already_revoked: bool
    reason: AuthSessionRevokeReason


@dataclass(frozen=True, slots=True)
class RevokeAllSessionsResult:
    """Outcome of revoking all administrator sessions and open challenges."""

    user_id: uuid.UUID
    revoked_sessions_count: int
    revoked_challenges_count: int
    disabled_pending_totp_count: int


@dataclass(frozen=True, slots=True)
class RotatedSession:
    """Outcome of rotating an active session to a fresh token and CSRF secret."""

    previous_session_id: uuid.UUID
    created: CreatedSession
    revoked_other_sessions_count: int = 0
    revoked_challenges_count: int = 0
    disabled_pending_totp_count: int = 0

    def __repr__(self) -> str:
        return (
            f"<RotatedSession previous_session_id={self.previous_session_id!r} "
            f"new_session_id={self.created.session.id!r} redacted=True>"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True, slots=True)
class SessionCleanupResult:
    """Bounded cleanup batch summary for expired and revoked ``auth_sessions``."""

    cutoff: datetime
    deleted_sessions_count: int
    batch_size: int
    has_more: bool


def _to_summary(
    row: AuthSession,
    *,
    is_current: bool = False,
    last_activity_at: datetime | None = None,
    idle_expires_at: datetime | None = None,
) -> SessionSummary:
    """Convert an ``AuthSession`` ORM row into a secret-free ``SessionSummary``."""
    return SessionSummary(
        id=row.id,
        user_id=row.user_id,
        device_label=row.device_label,
        ip_prefix=row.ip_prefix,
        created_at=_as_utc(row.created_at),
        last_activity_at=_as_utc(
            row.last_activity_at if last_activity_at is None else last_activity_at
        ),
        idle_expires_at=_as_utc(
            row.idle_expires_at if idle_expires_at is None else idle_expires_at
        ),
        absolute_expires_at=_as_utc(row.absolute_expires_at),
        is_current=is_current,
    )


class SessionService:
    """PostgreSQL-backed multi-device session lifecycle service.

    Transaction contract: callers own ``commit()`` and ``rollback()`` so
    session creation, MFA consumption, password changes, and audit events
    execute in one atomic transaction with zero hidden intermediate commits.
    """

    def __init__(self, config: SessionConfig | None = None) -> None:
        self._config = config if config is not None else SessionConfig()

    @classmethod
    def from_settings(cls, settings: Settings) -> SessionService:
        """Create a ``SessionService`` configured from centralized Settings."""
        return cls(SessionConfig.from_settings(settings))

    @property
    def config(self) -> SessionConfig:
        """Return the immutable validated session policy configuration."""
        return self._config

    def _lock_active_user(self, db: Session, user_id: uuid.UUID) -> User:
        """Lock the administrator row (FOR UPDATE) and verify active status."""
        user = db.execute(
            select(User).where(User.id == user_id).with_for_update()
        ).scalar_one_or_none()
        if user is None or not user.is_active:
            raise InactiveAdministratorError()
        return user

    def _evict_excess_active_sessions(
        self,
        db: Session,
        *,
        user_id: uuid.UUID,
        current_time: datetime,
    ) -> tuple[uuid.UUID, ...]:
        """Evict oldest active sessions deterministically when at capacity cap."""
        active_sessions = list(
            db.execute(
                select(AuthSession)
                .where(
                    AuthSession.user_id == user_id,
                    AuthSession.revoked_at.is_(None),
                    AuthSession.idle_expires_at > current_time,
                    AuthSession.absolute_expires_at > current_time,
                )
                .order_by(
                    AuthSession.last_activity_at.asc(),
                    AuthSession.created_at.asc(),
                    AuthSession.id.asc(),
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalars()
        )
        max_active = self._config.max_active_sessions
        if len(active_sessions) < max_active:
            return ()

        evict_count = len(active_sessions) - max_active + 1
        to_evict = active_sessions[:evict_count]
        evict_ids = [row.id for row in to_evict]

        db.execute(
            update(AuthSession)
            .where(
                AuthSession.id.in_(evict_ids),
                AuthSession.user_id == user_id,
                AuthSession.revoked_at.is_(None),
            )
            .values(
                revoked_at=current_time,
                revoke_reason=AuthSessionRevokeReason.SESSION_LIMIT_EXCEEDED.value,
            )
            .execution_options(synchronize_session=False)
        )

        for evicted in to_evict:
            db.add(
                AuditLog(
                    id=uuid.uuid4(),
                    actor_id=user_id,
                    channel_id=None,
                    action=AUDIT_ACTION_SESSION_REVOKED,
                    entity_type="auth_session",
                    entity_id=evicted.id,
                    details={
                        "reason": AuthSessionRevokeReason.SESSION_LIMIT_EXCEEDED.value,
                        "device_label": evicted.device_label,
                    },
                    created_at=current_time,
                )
            )
        return tuple(evict_ids)

    def _invalidate_outstanding_challenges(
        self,
        db: Session,
        *,
        user_id: uuid.UUID,
        current_time: datetime,
    ) -> tuple[int, int]:
        """Disable abandoned pending TOTP rows and revoke open challenges."""
        outstanding_challenge_ids = select(AuthChallenge.id).where(
            AuthChallenge.user_id == user_id,
            AuthChallenge.consumed_at.is_(None),
            AuthChallenge.revoked_at.is_(None),
        )
        pending_totp_result = db.execute(
            update(AuthTotpCredential)
            .where(
                AuthTotpCredential.user_id == user_id,
                AuthTotpCredential.status == TotpCredentialStatus.PENDING.value,
                AuthTotpCredential.enrollment_challenge_id.in_(
                    outstanding_challenge_ids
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
        disabled_pending_totp_count = max(int(pending_totp_result.rowcount or 0), 0)

        challenges_result = db.execute(
            update(AuthChallenge)
            .where(
                AuthChallenge.user_id == user_id,
                AuthChallenge.consumed_at.is_(None),
                AuthChallenge.revoked_at.is_(None),
            )
            .values(revoked_at=current_time)
            .execution_options(synchronize_session=False)
        )
        revoked_challenges_count = max(int(challenges_result.rowcount or 0), 0)
        return revoked_challenges_count, disabled_pending_totp_count

    def _insert_session_row(
        self,
        db: Session,
        *,
        user_id: uuid.UUID,
        device_label: str,
        ip_prefix: str | None,
        current_time: datetime,
    ) -> tuple[AuthSession, str, str]:
        """Generate fresh opaque token + CSRF secret and stage ``AuthSession``."""
        issued_token = generate_session_token()
        csrf_token = generate_session_csrf_token()
        absolute_expires_at = current_time + timedelta(
            seconds=self._config.absolute_lifetime_seconds
        )
        idle_expires_at = min(
            current_time + timedelta(seconds=self._config.idle_timeout_seconds),
            absolute_expires_at,
        )
        auth_session = AuthSession(
            id=uuid.uuid4(),
            user_id=user_id,
            token_digest=issued_token.digest,
            csrf_token=csrf_token,
            device_label=device_label,
            ip_prefix=ip_prefix,
            created_at=current_time,
            last_activity_at=current_time,
            idle_expires_at=idle_expires_at,
            absolute_expires_at=absolute_expires_at,
        )
        db.add(auth_session)
        return auth_session, issued_token.raw_token, csrf_token

    def create_session_after_mfa(
        self,
        db: Session,
        *,
        user_id: uuid.UUID,
        mfa_proof: MfaVerificationProof,
        device_label: str | None = None,
        user_agent: str | None = None,
        client_ip: str | None = None,
        record_audit: bool = True,
        now: datetime | None = None,
    ) -> CreatedSession:
        """Create a full multi-device session strictly after completed MFA.

        Locks the administrator row, enforces the maximum active session cap
        with deterministic oldest-session eviction, persists only the SHA-256
        token digest, updates ``users.last_login_at``, and stages an audit log
        event in the caller's active transaction (without calling ``commit()``).
        """
        if not isinstance(mfa_proof, MfaVerificationProof):
            raise ValueError(
                "Full session creation requires an explicit MfaVerificationProof."
            )
        current_time = _resolve_now(now)
        sanitized_label = sanitize_device_label(
            explicit_label=device_label,
            user_agent=user_agent,
        )
        ip_prefix = minimize_ip_prefix(client_ip)

        try:
            user = self._lock_active_user(db, user_id)
            evicted_ids = self._evict_excess_active_sessions(
                db,
                user_id=user.id,
                current_time=current_time,
            )
            auth_session, raw_token, csrf_token = self._insert_session_row(
                db,
                user_id=user.id,
                device_label=sanitized_label,
                ip_prefix=ip_prefix,
                current_time=current_time,
            )

            if mfa_proof.method is not MfaCompletionMethod.SESSION_ROTATION:
                db.execute(
                    update(User)
                    .where(User.id == user.id)
                    .values(
                        last_login_at=current_time,
                        updated_at=current_time,
                    )
                    .execution_options(synchronize_session=False)
                )

            if record_audit:
                action = (
                    AUDIT_ACTION_SESSION_ROTATED
                    if mfa_proof.method is MfaCompletionMethod.SESSION_ROTATION
                    else AUDIT_ACTION_LOGIN_SUCCEEDED
                )
                details: dict[str, object] = {
                    "auth_method": mfa_proof.method.value,
                    "device_label": sanitized_label,
                    "evicted_sessions_count": len(evicted_ids),
                }
                if mfa_proof.challenge_id is not None:
                    details["challenge_id"] = str(mfa_proof.challenge_id)
                db.add(
                    AuditLog(
                        id=uuid.uuid4(),
                        actor_id=user.id,
                        channel_id=None,
                        action=action,
                        entity_type="auth_session",
                        entity_id=auth_session.id,
                        details=details,
                        created_at=current_time,
                    )
                )

            db.flush()
        except InactiveAdministratorError:
            raise
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        return CreatedSession(
            session=_to_summary(auth_session, is_current=True),
            raw_session_token=raw_token,
            csrf_token=csrf_token,
            evicted_session_ids=evicted_ids,
        )

    def lookup_session_by_token(
        self,
        db: Session,
        raw_token: str,
    ) -> AuthSession | None:
        """Look up a persisted ``AuthSession`` strictly by SHA-256 token digest.

        Returns ``None`` for malformed tokens or unknown digests; raises
        ``AuthStorageUnavailableError`` fail-closed on database errors.
        """
        try:
            token_digest = digest_session_token(raw_token)
        except TokenFormatError:
            return None

        try:
            return db.execute(
                select(AuthSession)
                .where(AuthSession.token_digest == token_digest)
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

    def validate_session(
        self,
        db: Session,
        *,
        raw_token: str | None,
        allow_idle_extension: bool = True,
        background_poll_opt_out: bool = False,
        now: datetime | None = None,
    ) -> ValidatedSession:
        """Validate a session token and optionally apply a throttled idle update.

        Idle extension policy:
        - ``allow_idle_extension=False`` (authoritative server route policy, e.g.
          ``GET /api/v1/auth/session`` or designated polling routes) ALWAYS
          disables idle extension regardless of client headers.
        - ``background_poll_opt_out=True`` allows read-only requests to opt out
          of idle extension, but can never force extension when
          ``allow_idle_extension=False``.
        - Expiration boundaries are exact: ``now >= idle_expires_at`` or
          ``now >= absolute_expires_at`` raises ``SessionExpiredError``.
        """
        if raw_token is None:
            raise UnauthenticatedError()

        try:
            token_digest = digest_session_token(raw_token)
        except TokenFormatError:
            raise InvalidSessionError() from None

        current_time = _resolve_now(now)

        try:
            row = db.execute(
                select(AuthSession, User)
                .join(User, AuthSession.user_id == User.id)
                .where(AuthSession.token_digest == token_digest)
                .execution_options(populate_existing=True)
            ).one_or_none()
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        if row is None:
            raise InvalidSessionError()

        auth_session, user = row

        if auth_session.revoked_at is not None:
            raise SessionRevokedError()

        idle_expires_at = _as_utc(auth_session.idle_expires_at)
        absolute_expires_at = _as_utc(auth_session.absolute_expires_at)
        if current_time >= absolute_expires_at or current_time >= idle_expires_at:
            raise SessionExpiredError()

        if not user.is_active:
            raise InactiveAdministratorError()

        last_activity_at = _as_utc(auth_session.last_activity_at)
        activity_extended = False

        should_extend = allow_idle_extension and not background_poll_opt_out
        if should_extend:
            throttle_cutoff = current_time - timedelta(
                seconds=self._config.activity_update_interval_seconds
            )
            if last_activity_at <= throttle_cutoff and current_time > last_activity_at:
                candidate_idle = current_time + timedelta(
                    seconds=self._config.idle_timeout_seconds
                )
                bounded_idle = min(candidate_idle, absolute_expires_at)
                try:
                    touch_result = db.execute(
                        update(AuthSession)
                        .where(
                            AuthSession.id == auth_session.id,
                            AuthSession.user_id == user.id,
                            AuthSession.revoked_at.is_(None),
                            AuthSession.idle_expires_at > current_time,
                            AuthSession.absolute_expires_at > current_time,
                            AuthSession.last_activity_at <= throttle_cutoff,
                            AuthSession.last_activity_at < current_time,
                        )
                        .values(
                            last_activity_at=current_time,
                            idle_expires_at=case(
                                (
                                    AuthSession.absolute_expires_at > candidate_idle,
                                    candidate_idle,
                                ),
                                else_=AuthSession.absolute_expires_at,
                            ),
                        )
                        .execution_options(synchronize_session=False)
                    )
                except SQLAlchemyError:
                    raise AuthStorageUnavailableError() from None

                if (touch_result.rowcount or 0) == 1:
                    last_activity_at = current_time
                    idle_expires_at = bounded_idle
                    activity_extended = True

        return ValidatedSession(
            session=_to_summary(
                auth_session,
                is_current=True,
                last_activity_at=last_activity_at,
                idle_expires_at=idle_expires_at,
            ),
            user_id=user.id,
            user_email=user.email,
            csrf_token=auth_session.csrf_token,
            activity_extended=activity_extended,
        )

    def get_current_session_info(
        self,
        db: Session,
        *,
        raw_token: str | None,
        now: datetime | None = None,
    ) -> SessionSummary:
        """Retrieve current session metadata WITHOUT extending idle expiration."""
        validated = self.validate_session(
            db,
            raw_token=raw_token,
            allow_idle_extension=False,
            now=now,
        )
        return validated.session

    def list_active_sessions(
        self,
        db: Session,
        *,
        user_id: uuid.UUID,
        current_session_id: uuid.UUID | None = None,
        now: datetime | None = None,
    ) -> list[SessionSummary]:
        """List currently valid active sessions for an administrator (secret-free)."""
        current_time = _resolve_now(now)
        try:
            rows = list(
                db.execute(
                    select(AuthSession)
                    .where(
                        AuthSession.user_id == user_id,
                        AuthSession.revoked_at.is_(None),
                        AuthSession.idle_expires_at > current_time,
                        AuthSession.absolute_expires_at > current_time,
                    )
                    .order_by(
                        AuthSession.last_activity_at.desc(),
                        AuthSession.created_at.desc(),
                        AuthSession.id.desc(),
                    )
                    .execution_options(populate_existing=True)
                ).scalars()
            )
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        return [
            _to_summary(row, is_current=(row.id == current_session_id))
            for row in rows
        ]

    def revoke_session(
        self,
        db: Session,
        *,
        user_id: uuid.UUID,
        session_id: uuid.UUID,
        reason: AuthSessionRevokeReason = AuthSessionRevokeReason.REMOTE_REVOKE,
        audit_action: str | None = None,
        now: datetime | None = None,
    ) -> RevokedSessionResult:
        """Revoke one specific administrator session without affecting other devices."""
        current_time = _resolve_now(now)
        resolved_action = (
            audit_action
            if audit_action is not None
            else (
                AUDIT_ACTION_LOGOUT
                if reason is AuthSessionRevokeReason.LOGOUT
                else AUDIT_ACTION_SESSION_REVOKED
            )
        )

        try:
            existing = db.execute(
                select(AuthSession)
                .where(
                    AuthSession.id == session_id,
                    AuthSession.user_id == user_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            if existing is None:
                raise SessionNotFoundError()

            if existing.revoked_at is not None:
                return RevokedSessionResult(
                    session_id=session_id,
                    revoked=False,
                    already_revoked=True,
                    reason=reason,
                )

            db.execute(
                update(AuthSession)
                .where(
                    AuthSession.id == session_id,
                    AuthSession.user_id == user_id,
                    AuthSession.revoked_at.is_(None),
                )
                .values(
                    revoked_at=current_time,
                    revoke_reason=reason.value,
                )
                .execution_options(synchronize_session=False)
            )
            db.add(
                AuditLog(
                    id=uuid.uuid4(),
                    actor_id=user_id,
                    channel_id=None,
                    action=resolved_action,
                    entity_type="auth_session",
                    entity_id=session_id,
                    details={
                        "reason": reason.value,
                        "device_label": existing.device_label,
                    },
                    created_at=current_time,
                )
            )
            db.flush()
        except SessionNotFoundError:
            raise
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        return RevokedSessionResult(
            session_id=session_id,
            revoked=True,
            already_revoked=False,
            reason=reason,
        )

    def revoke_current_session(
        self,
        db: Session,
        *,
        user_id: uuid.UUID,
        current_session_id: uuid.UUID,
        now: datetime | None = None,
    ) -> RevokedSessionResult:
        """Log out only the current device session, leaving other devices active."""
        return self.revoke_session(
            db,
            user_id=user_id,
            session_id=current_session_id,
            reason=AuthSessionRevokeReason.LOGOUT,
            audit_action=AUDIT_ACTION_LOGOUT,
            now=now,
        )

    def revoke_all_sessions(
        self,
        db: Session,
        *,
        user_id: uuid.UUID,
        reason: AuthSessionRevokeReason = AuthSessionRevokeReason.LOGOUT_ALL,
        invalidate_challenges: bool = True,
        audit_action: str = AUDIT_ACTION_LOGOUT_ALL,
        now: datetime | None = None,
    ) -> RevokeAllSessionsResult:
        """Revoke all active administrator sessions and invalidate open challenges."""
        current_time = _resolve_now(now)

        try:
            user = db.execute(
                select(User).where(User.id == user_id).with_for_update()
            ).scalar_one_or_none()
            if user is None:
                raise InactiveAdministratorError()

            sessions_result = db.execute(
                update(AuthSession)
                .where(
                    AuthSession.user_id == user.id,
                    AuthSession.revoked_at.is_(None),
                )
                .values(
                    revoked_at=current_time,
                    revoke_reason=reason.value,
                )
                .execution_options(synchronize_session=False)
            )
            revoked_sessions_count = max(int(sessions_result.rowcount or 0), 0)

            revoked_challenges_count = 0
            disabled_pending_totp_count = 0
            if invalidate_challenges:
                (
                    revoked_challenges_count,
                    disabled_pending_totp_count,
                ) = self._invalidate_outstanding_challenges(
                    db,
                    user_id=user.id,
                    current_time=current_time,
                )

            db.add(
                AuditLog(
                    id=uuid.uuid4(),
                    actor_id=user.id,
                    channel_id=None,
                    action=audit_action,
                    entity_type="user",
                    entity_id=user.id,
                    details={
                        "reason": reason.value,
                        "revoked_sessions_count": revoked_sessions_count,
                        "revoked_challenges_count": revoked_challenges_count,
                        "disabled_pending_totp_count": disabled_pending_totp_count,
                    },
                    created_at=current_time,
                )
            )
            db.flush()
        except InactiveAdministratorError:
            raise
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        return RevokeAllSessionsResult(
            user_id=user.id,
            revoked_sessions_count=revoked_sessions_count,
            revoked_challenges_count=revoked_challenges_count,
            disabled_pending_totp_count=disabled_pending_totp_count,
        )

    def rotate_session(
        self,
        db: Session,
        *,
        user_id: uuid.UUID,
        current_session_id: uuid.UUID,
        revoke_other_sessions: bool = False,
        invalidate_challenges: bool = False,
        other_sessions_reason: AuthSessionRevokeReason = (
            AuthSessionRevokeReason.PASSWORD_CHANGE
        ),
        device_label: str | None = None,
        user_agent: str | None = None,
        client_ip: str | None = None,
        record_audit: bool = True,
        now: datetime | None = None,
    ) -> RotatedSession:
        """Atomically revoke the current session and issue a fresh rotated session.

        Used after reauthentication or password change to prevent session
        fixation and immediately invalidate the prior session token.
        """
        current_time = _resolve_now(now)

        try:
            user = self._lock_active_user(db, user_id)
            current_row = db.execute(
                select(AuthSession)
                .where(
                    AuthSession.id == current_session_id,
                    AuthSession.user_id == user.id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            if current_row is None:
                raise SessionNotFoundError()
            if current_row.revoked_at is not None:
                raise SessionRevokedError()
            if current_time >= _as_utc(
                current_row.absolute_expires_at
            ) or current_time >= _as_utc(current_row.idle_expires_at):
                raise SessionExpiredError()

            db.execute(
                update(AuthSession)
                .where(
                    AuthSession.id == current_row.id,
                    AuthSession.user_id == user.id,
                    AuthSession.revoked_at.is_(None),
                )
                .values(
                    revoked_at=current_time,
                    revoke_reason=AuthSessionRevokeReason.SESSION_ROTATED.value,
                )
                .execution_options(synchronize_session=False)
            )

            revoked_other_sessions_count = 0
            if revoke_other_sessions:
                other_result = db.execute(
                    update(AuthSession)
                    .where(
                        AuthSession.user_id == user.id,
                        AuthSession.id != current_row.id,
                        AuthSession.revoked_at.is_(None),
                    )
                    .values(
                        revoked_at=current_time,
                        revoke_reason=other_sessions_reason.value,
                    )
                    .execution_options(synchronize_session=False)
                )
                revoked_other_sessions_count = max(int(other_result.rowcount or 0), 0)

            revoked_challenges_count = 0
            disabled_pending_totp_count = 0
            if invalidate_challenges:
                (
                    revoked_challenges_count,
                    disabled_pending_totp_count,
                ) = self._invalidate_outstanding_challenges(
                    db,
                    user_id=user.id,
                    current_time=current_time,
                )

            evicted_ids = self._evict_excess_active_sessions(
                db,
                user_id=user.id,
                current_time=current_time,
            )

            resolved_label = (
                sanitize_device_label(
                    explicit_label=device_label,
                    user_agent=user_agent,
                )
                if (device_label is not None or user_agent is not None)
                else current_row.device_label
            )
            resolved_ip_prefix = (
                minimize_ip_prefix(client_ip)
                if client_ip is not None
                else current_row.ip_prefix
            )

            new_session, raw_token, csrf_token = self._insert_session_row(
                db,
                user_id=user.id,
                device_label=resolved_label,
                ip_prefix=resolved_ip_prefix,
                current_time=current_time,
            )

            if record_audit:
                db.add(
                    AuditLog(
                        id=uuid.uuid4(),
                        actor_id=user.id,
                        channel_id=None,
                        action=AUDIT_ACTION_SESSION_ROTATED,
                        entity_type="auth_session",
                        entity_id=new_session.id,
                        details={
                            "previous_session_id": str(current_row.id),
                            "device_label": resolved_label,
                            "revoked_other_sessions_count": revoked_other_sessions_count,
                            "revoked_challenges_count": revoked_challenges_count,
                        },
                        created_at=current_time,
                    )
                )

            db.flush()
        except (
            InactiveAdministratorError,
            SessionNotFoundError,
            SessionRevokedError,
            SessionExpiredError,
        ):
            raise
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        created = CreatedSession(
            session=_to_summary(new_session, is_current=True),
            raw_session_token=raw_token,
            csrf_token=csrf_token,
            evicted_session_ids=evicted_ids,
        )
        return RotatedSession(
            previous_session_id=current_row.id,
            created=created,
            revoked_other_sessions_count=revoked_other_sessions_count,
            revoked_challenges_count=revoked_challenges_count,
            disabled_pending_totp_count=disabled_pending_totp_count,
        )

    def find_cleanup_candidate_session_ids(
        self,
        db: Session,
        *,
        batch_size: int = DEFAULT_CLEANUP_BATCH_SIZE,
        retention_days: int | None = None,
        now: datetime | None = None,
    ) -> list[uuid.UUID]:
        """Identify a bounded batch of expired/revoked ``auth_sessions`` past retention.

        Follows ``authentication-design.md`` Section 12: retains expired and
        revoked rows for ``retention_days`` (default 7 days) before purging,
        never selects active sessions, and never touches ``audit_logs``.
        """
        validated_batch = _require_exact_int("batch_size", batch_size)
        if not (1 <= validated_batch <= MAX_CLEANUP_BATCH_SIZE):
            raise ValueError(
                f"batch_size must be between 1 and {MAX_CLEANUP_BATCH_SIZE}."
            )
        resolved_retention = (
            self._config.retention_days
            if retention_days is None
            else _require_exact_int("retention_days", retention_days)
        )
        if not (
            AUTH_SESSION_MIN_RETENTION_DAYS
            <= resolved_retention
            <= AUTH_SESSION_MAX_RETENTION_DAYS
        ):
            raise ValueError(
                "retention_days must be between "
                f"{AUTH_SESSION_MIN_RETENTION_DAYS} and {AUTH_SESSION_MAX_RETENTION_DAYS}."
            )

        current_time = _resolve_now(now)
        cutoff = current_time - timedelta(days=resolved_retention)

        try:
            return list(
                db.execute(
                    select(AuthSession.id)
                    .where(
                        or_(
                            AuthSession.absolute_expires_at < cutoff,
                            (
                                AuthSession.revoked_at.is_not(None)
                                & (AuthSession.revoked_at < cutoff)
                            ),
                        ),
                        # Defense-in-depth: never select an unrevoked unexpired session.
                        or_(
                            AuthSession.revoked_at.is_not(None),
                            AuthSession.absolute_expires_at <= current_time,
                        ),
                    )
                    .order_by(AuthSession.created_at.asc(), AuthSession.id.asc())
                    .limit(validated_batch)
                ).scalars()
            )
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

    def purge_expired_and_revoked_sessions(
        self,
        db: Session,
        *,
        batch_size: int = DEFAULT_CLEANUP_BATCH_SIZE,
        retention_days: int | None = None,
        now: datetime | None = None,
    ) -> SessionCleanupResult:
        """Delete one bounded batch of past-retention expired/revoked sessions.

        Never deletes valid active sessions or ``audit_logs``, never spawns a
        background daemon, and leaves transaction commit ownership to the caller.
        """
        validated_batch = _require_exact_int("batch_size", batch_size)
        if not (1 <= validated_batch <= MAX_CLEANUP_BATCH_SIZE):
            raise ValueError(
                f"batch_size must be between 1 and {MAX_CLEANUP_BATCH_SIZE}."
            )
        resolved_retention = (
            self._config.retention_days
            if retention_days is None
            else _require_exact_int("retention_days", retention_days)
        )
        current_time = _resolve_now(now)
        cutoff = current_time - timedelta(days=resolved_retention)

        # Fetch batch_size + 1 (capped within safe query) to report ``has_more`` cleanly.
        candidate_ids = self.find_cleanup_candidate_session_ids(
            db,
            batch_size=validated_batch,
            retention_days=resolved_retention,
            now=current_time,
        )
        if not candidate_ids:
            return SessionCleanupResult(
                cutoff=cutoff,
                deleted_sessions_count=0,
                batch_size=validated_batch,
                has_more=False,
            )

        try:
            delete_result = db.execute(
                delete(AuthSession)
                .where(
                    AuthSession.id.in_(candidate_ids),
                    or_(
                        AuthSession.revoked_at.is_not(None),
                        AuthSession.absolute_expires_at <= current_time,
                    ),
                )
                .execution_options(synchronize_session=False)
            )
            deleted_count = max(int(delete_result.rowcount or 0), 0)
            has_more = (
                len(
                    self.find_cleanup_candidate_session_ids(
                        db,
                        batch_size=1,
                        retention_days=resolved_retention,
                        now=current_time,
                    )
                )
                > 0
                if len(candidate_ids) == validated_batch
                else False
            )
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        return SessionCleanupResult(
            cutoff=cutoff,
            deleted_sessions_count=deleted_count,
            batch_size=validated_batch,
            has_more=has_more,
        )
