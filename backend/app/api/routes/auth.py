"""Versioned HTTP authentication & multi-device session endpoints (/api/v1/auth).

Implements VF-012B, VF-013B, and VF-014 endpoints matching
``docs/api/authentication-api.md``:
- ``GET    /api/v1/auth/csrf``
- ``POST   /api/v1/auth/login``
- ``POST   /api/v1/auth/mfa/enroll``
- ``POST   /api/v1/auth/mfa/enroll/confirm``
- ``POST   /api/v1/auth/mfa/verify``
- ``POST   /api/v1/auth/mfa/recovery``
- ``POST   /api/v1/auth/mfa/recovery-codes/regenerate``
- ``POST   /api/v1/auth/logout``
- ``POST   /api/v1/auth/logout-all``
- ``POST   /api/v1/auth/password/change``
- ``GET    /api/v1/auth/me``
- ``GET    /api/v1/auth/session``
- ``GET    /api/v1/auth/sessions``
- ``DELETE /api/v1/auth/sessions/{session_id}``

Security controls:
- VF-013 MFA runtime guards (active TOTP enforcement on authenticated sessions
  and fresh TOTP reauthentication) are wired directly to ``MfaService``.
- VF-014 pre-authentication and session-bound CSRF validation, Origin /
  ``Sec-Fetch-Site`` enforcement, trusted reverse-proxy IP resolution, and
  PostgreSQL progressive rate limiting (``RateLimitService`` backed by
  ``auth_rate_limits``) are active by default and fail closed (HTTP 503
  ``auth_unavailable``) when required secrets or database storage are
  unavailable.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import logging
from typing import Annotated, Literal
import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth.cookies import (
    AuthCookieConfig,
    clear_challenge_cookie,
    clear_pre_auth_csrf_cookie,
    clear_session_cookie,
    read_challenge_cookie,
    read_pre_auth_csrf_cookie,
    read_session_cookie,
    set_challenge_cookie,
    set_pre_auth_csrf_cookie,
    set_session_cookie,
)
from app.auth.exceptions import (
    AuthenticationError,
    AuthStorageUnavailableError,
    ChannelNotFoundError,
    CsrfConfigurationError,
    CsrfFailedError,
    InactiveAdministratorError,
    InvalidChallengeError,
    InvalidCredentialsError,
    InvalidMfaCodeError,
    InvalidSessionError,
    MfaAlreadyActiveError,
    MfaConfigurationError,
    MfaEncryptionError,
    OriginNotAllowedError,
    RateLimitConfigurationError,
    RateLimitedError,
    SessionExpiredError,
    SessionNotFoundError,
    SessionRevokedError,
    UnauthenticatedError,
)
from app.auth.login_service import (
    LoginChallengeStatus,
    TotpReauthVerifier,
    authenticate_password_and_create_challenge,
    change_administrator_password,
    get_administrator_profile,
)
from app.auth.mfa_service import MfaService
from app.auth.passwords import PasswordHashingService
from app.auth.rate_limit import RateLimitService
from app.auth.security import (
    CSRF_HEADER_NAME,
    issue_pre_auth_csrf_token,
    resolve_client_ip,
    validate_request_origin,
    verify_pre_auth_csrf_token,
    verify_session_csrf_header,
)
from app.auth.sessions import SessionService, ValidatedSession
from app.auth.validation import (
    EmailValidationError,
    PasswordValidationError,
    normalize_and_validate_email,
)
from app.core.logging import APP_LOGGER_NAME
from app.db.session import DatabaseNotConfiguredError, get_db_manager
from app.models.auth_rate_limit import AuthRateLimitScope
from app.models.auth_totp_credential import AuthTotpCredential, TotpCredentialStatus

AUTH_ROUTER_PREFIX = "/api/v1/auth"
BACKGROUND_POLL_HEADER = "X-ViralFlow-Background-Poll"
NO_STORE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}

logger = logging.getLogger(APP_LOGGER_NAME)
router = APIRouter(prefix=AUTH_ROUTER_PREFIX, tags=["auth"])


# ---------------------------------------------------------------------------
# Pydantic request / response schemas (secret-redacted, extra forbidden)
# ---------------------------------------------------------------------------


class CsrfTokenResponse(BaseModel):
    """Response payload for ``GET /api/v1/auth/csrf``."""

    csrf_token: str


class LoginRequest(BaseModel):
    """Primary credential payload for ``POST /api/v1/auth/login``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    email: str = Field(min_length=1, max_length=320)
    password: SecretStr = Field(min_length=1, max_length=256)


class LoginChallengeResponse(BaseModel):
    """Response payload for ``POST /api/v1/auth/login`` (never grants a session)."""

    status: LoginChallengeStatus
    challenge_expires_at: datetime


class AdminProfileResponse(BaseModel):
    """Sanitized administrator profile for ``GET /api/v1/auth/me``."""

    id: uuid.UUID
    email: str
    is_active: bool
    mfa_enabled: bool
    remaining_recovery_codes: int
    last_login_at: datetime | None


class CurrentSessionResponse(BaseModel):
    """Sanitized session metadata for ``GET /api/v1/auth/session``."""

    id: uuid.UUID
    device_label: str
    ip_prefix: str | None
    created_at: datetime
    last_activity_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime


class ActiveSessionItemResponse(BaseModel):
    """Sanitized device session item for ``GET /api/v1/auth/sessions``."""

    id: uuid.UUID
    device_label: str
    ip_prefix: str | None
    is_current: bool
    created_at: datetime
    last_activity_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime


class ActiveSessionListResponse(BaseModel):
    """Collection envelope for ``GET /api/v1/auth/sessions``."""

    sessions: list[ActiveSessionItemResponse]


class PasswordChangeRequest(BaseModel):
    """Authenticated reauth payload for ``POST /api/v1/auth/password/change``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    current_password: SecretStr = Field(min_length=1, max_length=256)
    new_password: SecretStr = Field(min_length=1, max_length=256)
    totp_code: SecretStr = Field(min_length=1, max_length=16)


class PasswordChangeResponse(BaseModel):
    """Response payload for ``POST /api/v1/auth/password/change``."""

    status: Literal["password_changed"] = "password_changed"
    other_sessions_revoked: bool = True


class MfaEnrollRequest(BaseModel):
    """Empty JSON object payload for ``POST /api/v1/auth/mfa/enroll``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class MfaEnrollResponse(BaseModel):
    """Provisioning payload for local QR rendering and mobile manual entry."""

    otpauth_uri: str
    manual_entry_key: str
    issuer: str
    digits: int
    period_seconds: int


class MfaCodeRequest(BaseModel):
    """6/8-digit TOTP code payload for ``/mfa/enroll/confirm`` and ``/mfa/verify``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    code: SecretStr = Field(min_length=1, max_length=16)


class MfaRecoveryRequest(BaseModel):
    """Single-use recovery code payload for ``POST /api/v1/auth/mfa/recovery``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    recovery_code: SecretStr = Field(min_length=1, max_length=64)


class PromotedSessionSummaryResponse(BaseModel):
    """Sanitized newly promoted session metadata returned on MFA completion."""

    id: uuid.UUID
    device_label: str
    idle_expires_at: datetime
    absolute_expires_at: datetime


class MfaEnrollConfirmResponse(BaseModel):
    """Response for ``POST /api/v1/auth/mfa/enroll/confirm`` (recovery codes shown once)."""

    status: Literal["authenticated"] = "authenticated"
    mfa_enabled: bool = True
    recovery_codes: list[str]
    session: PromotedSessionSummaryResponse


class MfaVerifyResponse(BaseModel):
    """Response for ``POST /api/v1/auth/mfa/verify``."""

    status: Literal["authenticated"] = "authenticated"
    session: PromotedSessionSummaryResponse


class MfaRecoveryResponse(BaseModel):
    """Response for ``POST /api/v1/auth/mfa/recovery``."""

    status: Literal["authenticated"] = "authenticated"
    remaining_recovery_codes: int
    session: PromotedSessionSummaryResponse


class RecoveryCodeRegenerateRequest(BaseModel):
    """Strong-reauth payload for ``POST /api/v1/auth/mfa/recovery-codes/regenerate``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    current_password: SecretStr = Field(min_length=1, max_length=256)
    totp_code: SecretStr = Field(min_length=1, max_length=16)


class RecoveryCodeRegenerateResponse(BaseModel):
    """Response for ``POST /api/v1/auth/mfa/recovery-codes/regenerate`` (shown once)."""

    recovery_codes: list[str]


# ---------------------------------------------------------------------------
# Sanitized HTTP error mapping & response header helpers
# ---------------------------------------------------------------------------


def _apply_no_store_headers(response: Response) -> None:
    """Attach mandatory ``Cache-Control: no-store`` and ``Pragma: no-cache``."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _auth_http_error(
    status_code: int,
    *,
    code: str,
    message: str,
    extra_headers: dict[str, str] | None = None,
) -> HTTPException:
    """Build an ``HTTPException`` matching the approved error envelope & headers."""
    headers = dict(NO_STORE_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message},
        headers=headers,
    )


def _raise_for_auth_exception(exc: AuthenticationError) -> None:
    """Translate controlled domain exceptions into exact API contract HTTP errors."""
    if isinstance(exc, SessionExpiredError):
        raise _auth_http_error(
            status.HTTP_401_UNAUTHORIZED,
            code="session_expired",
            message="Session has expired.",
        ) from None
    if isinstance(exc, InvalidCredentialsError):
        raise _auth_http_error(
            status.HTTP_401_UNAUTHORIZED,
            code="invalid_credentials",
            message="Invalid email or password.",
        ) from None
    if isinstance(exc, InvalidMfaCodeError):
        raise _auth_http_error(
            status.HTTP_401_UNAUTHORIZED,
            code="invalid_mfa_code",
            message="Invalid authentication code.",
        ) from None
    if isinstance(exc, InvalidChallengeError):
        raise _auth_http_error(
            status.HTTP_401_UNAUTHORIZED,
            code="invalid_challenge",
            message="Authentication challenge is invalid or expired.",
        ) from None
    if isinstance(exc, MfaAlreadyActiveError):
        raise _auth_http_error(
            status.HTTP_409_CONFLICT,
            code="mfa_already_active",
            message="MFA is already active for this administrator.",
        ) from None
    if isinstance(
        exc,
        (
            UnauthenticatedError,
            InvalidSessionError,
            SessionRevokedError,
            InactiveAdministratorError,
        ),
    ):
        raise _auth_http_error(
            status.HTTP_401_UNAUTHORIZED,
            code="unauthenticated",
            message="Authentication is required.",
        ) from None
    if isinstance(exc, CsrfFailedError):
        raise _auth_http_error(
            status.HTTP_403_FORBIDDEN,
            code="csrf_failed",
            message="CSRF verification failed.",
        ) from None
    if isinstance(exc, OriginNotAllowedError):
        raise _auth_http_error(
            status.HTTP_403_FORBIDDEN,
            code="origin_not_allowed",
            message="Request origin is not allowed.",
        ) from None
    if isinstance(exc, SessionNotFoundError):
        raise _auth_http_error(
            status.HTTP_404_NOT_FOUND,
            code="session_not_found",
            message="Session not found.",
        ) from None
    if isinstance(exc, ChannelNotFoundError):
        raise _auth_http_error(
            status.HTTP_404_NOT_FOUND,
            code="channel_not_found",
            message="Channel not found.",
        ) from None
    if isinstance(exc, RateLimitedError):
        raise _auth_http_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            code="rate_limited",
            message="Too many authentication requests. Try again later.",
            extra_headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from None
    if isinstance(
        exc,
        (
            AuthStorageUnavailableError,
            CsrfConfigurationError,
            MfaConfigurationError,
            MfaEncryptionError,
            RateLimitConfigurationError,
        ),
    ):
        raise _auth_http_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            code="auth_unavailable",
            message="Authentication service is temporarily unavailable.",
        ) from None
    raise _auth_http_error(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        code="auth_unavailable",
        message="Authentication service is temporarily unavailable.",
    ) from None


def _commit_or_fail_closed(db: Session) -> None:
    """Commit the active DB transaction before setting cookies, failing closed on error."""
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise _auth_http_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            code="auth_unavailable",
            message="Authentication service is temporarily unavailable.",
        ) from None


# ---------------------------------------------------------------------------
# Injectable service dependencies & fail-closed VF-013 / VF-014 seams
# ---------------------------------------------------------------------------


def get_auth_db(request: Request):
    """Yield a request-scoped DB session, failing closed (503) if unconfigured."""
    db_manager = get_db_manager(request)
    try:
        with db_manager.session_scope() as session:
            yield session
    except DatabaseNotConfiguredError:
        raise _auth_http_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            code="auth_unavailable",
            message="Authentication service is temporarily unavailable.",
        ) from None


def get_session_service(request: Request) -> SessionService:
    """Return the application-scoped ``SessionService``."""
    service: SessionService = request.app.state.session_service
    return service


def get_cookie_config(request: Request) -> AuthCookieConfig:
    """Return the application-scoped ``AuthCookieConfig``."""
    config: AuthCookieConfig = request.app.state.auth_cookie_config
    return config


def get_password_hashing_service(request: Request) -> PasswordHashingService:
    """Lazily initialize and return the application's ``PasswordHashingService``."""
    existing: PasswordHashingService | None = getattr(
        request.app.state, "password_hashing_service", None
    )
    if existing is None:
        existing = PasswordHashingService.from_settings(request.app.state.settings)
        request.app.state.password_hashing_service = existing
    return existing


def get_mfa_service(request: Request) -> MfaService:
    """Lazily initialize ``MfaService`` from settings, failing closed (503) if unconfigured."""
    existing: MfaService | None = getattr(request.app.state, "mfa_service", None)
    if existing is None:
        try:
            existing = MfaService.from_settings(request.app.state.settings)
        except MfaConfigurationError:
            raise _auth_http_error(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                code="auth_unavailable",
                message="Authentication service is temporarily unavailable.",
            ) from None
        request.app.state.mfa_service = existing
    return existing


def get_auth_clock() -> Callable[[], datetime | None]:
    """Return clock provider (``None`` uses authoritative wall-clock UTC)."""
    return lambda: None


def _get_pre_auth_csrf_secret_bytes(request: Request) -> bytes:
    """Resolve runtime ``AUTH_CSRF_SECRET`` bytes, failing closed (503) if unset."""
    secret = request.app.state.settings.auth_csrf_secret
    if secret is None:
        raise _auth_http_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            code="auth_unavailable",
            message="Pre-authentication CSRF protection is not configured.",
        )
    return secret.get_secret_value().encode("utf-8")


def verify_pre_auth_csrf(
    request: Request,
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> None:
    """Enforce trusted Origin/Sec-Fetch-Site and signed pre-auth double-submit CSRF."""
    trusted_origins = getattr(request.app.state, "trusted_origins", ())
    try:
        validate_request_origin(request, trusted_origins=trusted_origins)
        secret_bytes = _get_pre_auth_csrf_secret_bytes(request)
        cookie_token = read_pre_auth_csrf_cookie(request, cookie_config)
        header_token = request.headers.get(CSRF_HEADER_NAME)
        verify_pre_auth_csrf_token(
            cookie_token=cookie_token,
            header_token=header_token,
            secret=secret_bytes,
            ttl_seconds=cookie_config.pre_auth_csrf_max_age_seconds,
            now=clock(),
        )
    except AuthenticationError as exc:
        logger.warning(
            "Rejected pre-auth request (%s) on %s %s",
            exc.code,
            request.method,
            request.url.path,
        )
        _raise_for_auth_exception(exc)


def verify_session_csrf(request: Request) -> None:
    """Enforce trusted Origin/Sec-Fetch-Site and session-bound synchronizer CSRF.

    Pre-authentication CSRF cookies are ignored; ``X-CSRF-Token`` must match
    the validated session's server-side ``auth_sessions.csrf_token`` in
    constant time.
    """
    trusted_origins = getattr(request.app.state, "trusted_origins", ())
    validated: ValidatedSession | None = getattr(
        request.state, "validated_session", None
    )
    try:
        validate_request_origin(request, trusted_origins=trusted_origins)
        if validated is None:
            raise CsrfFailedError()
        verify_session_csrf_header(
            header_token=request.headers.get(CSRF_HEADER_NAME),
            expected_session_csrf_token=validated.csrf_token,
        )
    except AuthenticationError as exc:
        logger.warning(
            "Rejected authenticated mutation (%s) on %s %s",
            exc.code,
            request.method,
            request.url.path,
        )
        _raise_for_auth_exception(exc)


def get_rate_limit_service(request: Request) -> RateLimitService:
    """Lazily initialize ``RateLimitService`` from settings, failing closed (503) if unset."""
    existing: RateLimitService | None = getattr(
        request.app.state, "rate_limit_service", None
    )
    if existing is None:
        try:
            existing = RateLimitService.from_settings(request.app.state.settings)
        except RateLimitConfigurationError:
            raise _auth_http_error(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                code="auth_unavailable",
                message="Authentication rate limiting is not configured.",
            ) from None
        request.app.state.rate_limit_service = existing
    return existing


def _check_rate_limit_or_raise(
    db: Session,
    rate_limiter: RateLimitService,
    *,
    scope: AuthRateLimitScope,
    subject: str | None,
    now: datetime | None,
) -> None:
    """Check one rate-limit bucket, committing sanitized audit log on block."""
    try:
        rate_limiter.check_allowed(db, scope=scope, subject=subject, now=now)
    except RateLimitedError as exc:
        _commit_or_fail_closed(db)
        _raise_for_auth_exception(exc)
    except AuthenticationError as exc:
        db.rollback()
        _raise_for_auth_exception(exc)


def _record_rate_limit_failures_and_commit(
    db: Session,
    rate_limiter: RateLimitService | None,
    *,
    buckets: tuple[tuple[AuthRateLimitScope, str | None], ...],
    now: datetime | None,
    rollback_first: bool = False,
) -> None:
    """Persist rate-limit failure counters safely without committing partial auth state."""
    if rollback_first:
        db.rollback()
    if rate_limiter is not None:
        try:
            for scope, subject in buckets:
                rate_limiter.record_failure(db, scope=scope, subject=subject, now=now)
        except AuthenticationError as exc:
            db.rollback()
            _raise_for_auth_exception(exc)
    _commit_or_fail_closed(db)


def _normalize_account_bucket_subject(raw_email: str) -> str | None:
    """Return normalized email for account rate-limit hashing, or None for sentinel."""
    try:
        return normalize_and_validate_email(raw_email)
    except EmailValidationError:
        return None


def enforce_login_rate_limit(
    request: Request,
    db: Annotated[Session, Depends(get_auth_db)],
    rate_limiter: Annotated[RateLimitService, Depends(get_rate_limit_service)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> RateLimitService:
    """Enforce PostgreSQL ``login_ip`` progressive throttling and return service."""
    _check_rate_limit_or_raise(
        db,
        rate_limiter,
        scope=AuthRateLimitScope.LOGIN_IP,
        subject=_extract_client_ip(request),
        now=clock(),
    )
    return rate_limiter


def enforce_mfa_rate_limit(
    request: Request,
    db: Annotated[Session, Depends(get_auth_db)],
    rate_limiter: Annotated[RateLimitService, Depends(get_rate_limit_service)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> RateLimitService:
    """Enforce PostgreSQL ``mfa_verify`` progressive throttling and return service."""
    _check_rate_limit_or_raise(
        db,
        rate_limiter,
        scope=AuthRateLimitScope.MFA_VERIFY,
        subject=_extract_client_ip(request),
        now=clock(),
    )
    return rate_limiter


def enforce_recovery_rate_limit(
    request: Request,
    db: Annotated[Session, Depends(get_auth_db)],
    rate_limiter: Annotated[RateLimitService, Depends(get_rate_limit_service)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> RateLimitService:
    """Enforce PostgreSQL ``recovery_verify`` progressive throttling and return service."""
    _check_rate_limit_or_raise(
        db,
        rate_limiter,
        scope=AuthRateLimitScope.RECOVERY_VERIFY,
        subject=_extract_client_ip(request),
        now=clock(),
    )
    return rate_limiter


def check_active_totp_enrolled(
    db: Session,
    validated_session: ValidatedSession,
) -> None:
    """Database check enforcing an active TOTP credential for authenticated sessions."""
    try:
        active_totp_id = db.execute(
            select(AuthTotpCredential.id)
            .where(
                AuthTotpCredential.user_id == validated_session.user_id,
                AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
            )
            .limit(1)
        ).scalar_one_or_none()
    except SQLAlchemyError:
        raise _auth_http_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            code="auth_unavailable",
            message="Authentication service is temporarily unavailable.",
        ) from None

    if active_totp_id is None:
        raise _auth_http_error(
            status.HTTP_401_UNAUTHORIZED,
            code="unauthenticated",
            message="Active MFA enrollment is required.",
        )


def get_mfa_session_guard() -> Callable[[Session, ValidatedSession], None]:
    """Return the active-MFA database session guard wired in VF-013B."""
    return check_active_totp_enrolled


def get_reauth_totp_verifier(
    mfa_service: Annotated[MfaService, Depends(get_mfa_service)],
) -> TotpReauthVerifier:
    """Return the real fresh-TOTP reauthentication verifier wired in VF-013B."""
    return mfa_service.as_reauth_totp_verifier()


def _extract_client_ip(request: Request) -> str | None:
    """Resolve client IP using configured TRUSTED_PROXIES (ignores untrusted XFF)."""
    trusted_proxies = getattr(request.app.state, "trusted_proxies", ())
    return resolve_client_ip(request, trusted_proxies=trusted_proxies)


def _authenticate_session_request(
    request: Request,
    db: Session,
    session_service: SessionService,
    cookie_config: AuthCookieConfig,
    mfa_guard: Callable[[Session, ValidatedSession], None],
    clock: Callable[[], datetime | None],
    *,
    allow_idle_extension: bool,
) -> ValidatedSession:
    """Validate session cookie (ignoring challenge cookies) and enforce MFA guard."""
    raw_token = read_session_cookie(request, cookie_config)
    background_poll_opt_out = (
        request.method.upper() == "GET"
        and request.headers.get(BACKGROUND_POLL_HEADER) == "1"
    )
    try:
        validated = session_service.validate_session(
            db,
            raw_token=raw_token,
            allow_idle_extension=allow_idle_extension,
            background_poll_opt_out=background_poll_opt_out,
            now=clock(),
        )
    except AuthenticationError as exc:
        _raise_for_auth_exception(exc)

    try:
        mfa_guard(db, validated)
    except Exception:
        db.rollback()
        raise

    if validated.activity_extended:
        _commit_or_fail_closed(db)

    request.state.validated_session = validated
    return validated


def require_authenticated_admin(
    request: Request,
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ValidatedSession:
    """Authenticate an interactive administrator session (respects poll opt-out)."""
    return _authenticate_session_request(
        request,
        db,
        session_service,
        cookie_config,
        mfa_guard,
        clock,
        allow_idle_extension=True,
    )


def require_authenticated_admin_non_extending(
    request: Request,
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ValidatedSession:
    """Authenticate an administrator session WITHOUT ever extending idle expiry."""
    return _authenticate_session_request(
        request,
        db,
        session_service,
        cookie_config,
        mfa_guard,
        clock,
        allow_idle_extension=False,
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get(
    "/csrf",
    response_model=CsrfTokenResponse,
    status_code=status.HTTP_200_OK,
    summary="Issue signed pre-auth CSRF token or return active session CSRF token",
)
def get_csrf_token(
    request: Request,
    response: Response,
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> CsrfTokenResponse:
    """Return session-bound CSRF token when authenticated, else issue pre-auth cookie."""
    _apply_no_store_headers(response)
    raw_session_token = read_session_cookie(request, cookie_config)

    if raw_session_token is not None:
        # Resolve DB session via overridable get_auth_db dependency or db_manager.
        db_override = request.app.dependency_overrides.get(get_auth_db)
        db_gen = db_override() if db_override is not None else get_auth_db(request)
        try:
            db = next(db_gen)
            try:
                validated = session_service.validate_session(
                    db,
                    raw_token=raw_session_token,
                    allow_idle_extension=False,
                    now=clock(),
                )
                mfa_guard(db, validated)
                return CsrfTokenResponse(csrf_token=validated.csrf_token)
            except HTTPException as http_exc:
                # Propagate storage failures (503) fail-closed; fall through on 401.
                if http_exc.status_code >= 500:
                    raise
            except AuthStorageUnavailableError as exc:
                _raise_for_auth_exception(exc)
            except AuthenticationError:
                # Expired/revoked/invalid session falls back to fresh pre-auth CSRF token
                # so the browser can re-authenticate cleanly.
                pass
        finally:
            try:
                next(db_gen)
            except StopIteration:
                pass

    secret_bytes = _get_pre_auth_csrf_secret_bytes(request)
    signed_token = issue_pre_auth_csrf_token(secret=secret_bytes, now=clock())
    set_pre_auth_csrf_cookie(response, signed_token, cookie_config)
    return CsrfTokenResponse(csrf_token=signed_token)


@router.post(
    "/login",
    response_model=LoginChallengeResponse,
    status_code=status.HTTP_200_OK,
    summary="Verify primary credentials and initiate MFA challenge",
)
def post_login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    rate_limiter: Annotated[
        RateLimitService | None, Depends(enforce_login_rate_limit)
    ],
    _pre_auth_csrf: Annotated[None, Depends(verify_pre_auth_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    password_hasher: Annotated[
        PasswordHashingService, Depends(get_password_hashing_service)
    ],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> LoginChallengeResponse:
    """Verify email/password and issue ONLY a 5-minute MFA challenge cookie."""
    _apply_no_store_headers(response)
    client_ip = _extract_client_ip(request)
    account_subject = _normalize_account_bucket_subject(payload.email)
    now_value = clock()

    if rate_limiter is not None:
        _check_rate_limit_or_raise(
            db,
            rate_limiter,
            scope=AuthRateLimitScope.LOGIN_ACCOUNT,
            subject=account_subject,
            now=now_value,
        )

    existing_challenge_token = read_challenge_cookie(request, cookie_config)

    try:
        result = authenticate_password_and_create_challenge(
            db,
            email=payload.email,
            password=payload.password.get_secret_value(),
            password_hasher=password_hasher,
            challenge_ttl_seconds=session_service.config.challenge_ttl_seconds,
            existing_challenge_token=existing_challenge_token,
            user_agent=request.headers.get("User-Agent"),
            client_ip=client_ip,
            now=now_value,
        )
    except InvalidCredentialsError as exc:
        # Commit staged login_failed audit + progressive rate-limit failure counters.
        _record_rate_limit_failures_and_commit(
            db,
            rate_limiter,
            buckets=(
                (AuthRateLimitScope.LOGIN_ACCOUNT, account_subject),
                (AuthRateLimitScope.LOGIN_IP, client_ip),
            ),
            now=now_value,
            rollback_first=False,
        )
        _raise_for_auth_exception(exc)
    except AuthenticationError as exc:
        db.rollback()
        _raise_for_auth_exception(exc)

    if rate_limiter is not None:
        try:
            rate_limiter.reset_bucket(
                db,
                scope=AuthRateLimitScope.LOGIN_ACCOUNT,
                subject=account_subject,
                now=now_value,
            )
            rate_limiter.reset_bucket(
                db,
                scope=AuthRateLimitScope.LOGIN_IP,
                subject=client_ip,
                now=now_value,
            )
        except AuthenticationError as exc:
            db.rollback()
            _raise_for_auth_exception(exc)

    # Commit transaction BEFORE attaching the challenge cookie.
    _commit_or_fail_closed(db)
    set_challenge_cookie(
        response,
        result.raw_challenge_token,
        cookie_config,
        max_age_seconds=session_service.config.challenge_ttl_seconds,
    )
    return LoginChallengeResponse(
        status=result.status,
        challenge_expires_at=result.challenge_expires_at,
    )


@router.get(
    "/me",
    response_model=AdminProfileResponse,
    status_code=status.HTTP_200_OK,
    summary="Return current administrator profile and MFA status",
)
def get_me(
    response: Response,
    validated: Annotated[ValidatedSession, Depends(require_authenticated_admin)],
    db: Annotated[Session, Depends(get_auth_db)],
) -> AdminProfileResponse:
    """Return sanitized administrator profile metadata for the active session."""
    _apply_no_store_headers(response)
    try:
        profile = get_administrator_profile(db, user_id=validated.user_id)
    except AuthenticationError as exc:
        _raise_for_auth_exception(exc)

    return AdminProfileResponse(
        id=profile.id,
        email=profile.email,
        is_active=profile.is_active,
        mfa_enabled=profile.mfa_enabled,
        remaining_recovery_codes=profile.remaining_recovery_codes,
        last_login_at=profile.last_login_at,
    )


@router.get(
    "/session",
    response_model=CurrentSessionResponse,
    status_code=status.HTTP_200_OK,
    summary="Return current session expiry metadata without extending idle timeout",
)
def get_current_session(
    response: Response,
    validated: Annotated[
        ValidatedSession, Depends(require_authenticated_admin_non_extending)
    ],
) -> CurrentSessionResponse:
    """Server-classified non-extending route returning current session timings."""
    _apply_no_store_headers(response)
    summary = validated.session
    return CurrentSessionResponse(
        id=summary.id,
        device_label=summary.device_label,
        ip_prefix=summary.ip_prefix,
        created_at=summary.created_at,
        last_activity_at=summary.last_activity_at,
        idle_expires_at=summary.idle_expires_at,
        absolute_expires_at=summary.absolute_expires_at,
    )


@router.get(
    "/sessions",
    response_model=ActiveSessionListResponse,
    status_code=status.HTTP_200_OK,
    summary="List all active device sessions for the administrator",
)
def get_active_sessions(
    response: Response,
    validated: Annotated[ValidatedSession, Depends(require_authenticated_admin)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ActiveSessionListResponse:
    """Return active multi-device sessions without token digests or CSRF secrets."""
    _apply_no_store_headers(response)
    try:
        sessions = session_service.list_active_sessions(
            db,
            user_id=validated.user_id,
            current_session_id=validated.session.id,
            now=clock(),
        )
    except AuthenticationError as exc:
        _raise_for_auth_exception(exc)

    return ActiveSessionListResponse(
        sessions=[
            ActiveSessionItemResponse(
                id=item.id,
                device_label=item.device_label,
                ip_prefix=item.ip_prefix,
                is_current=item.is_current,
                created_at=item.created_at,
                last_activity_at=item.last_activity_at,
                idle_expires_at=item.idle_expires_at,
                absolute_expires_at=item.absolute_expires_at,
            )
            for item in sessions
        ]
    )


@router.delete(
    "/sessions/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke a specific administrator device session remotely",
)
def delete_session(
    session_id: uuid.UUID,
    validated: Annotated[
        ValidatedSession, Depends(require_authenticated_admin_non_extending)
    ],
    _session_csrf: Annotated[None, Depends(verify_session_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> Response:
    """Revoke one device session scoped to the authenticated administrator."""
    try:
        session_service.revoke_session(
            db,
            user_id=validated.user_id,
            session_id=session_id,
            now=clock(),
        )
    except AuthenticationError as exc:
        db.rollback()
        _raise_for_auth_exception(exc)

    _commit_or_fail_closed(db)
    resp = Response(status_code=status.HTTP_204_NO_CONTENT, headers=NO_STORE_HEADERS)
    if session_id == validated.session.id:
        clear_session_cookie(resp, cookie_config)
    return resp


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke current device session only",
)
def post_logout(
    validated: Annotated[
        ValidatedSession, Depends(require_authenticated_admin_non_extending)
    ],
    _session_csrf: Annotated[None, Depends(verify_session_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> Response:
    """Revoke only the current device session, leaving other devices active."""
    try:
        session_service.revoke_current_session(
            db,
            user_id=validated.user_id,
            current_session_id=validated.session.id,
            now=clock(),
        )
    except AuthenticationError as exc:
        db.rollback()
        _raise_for_auth_exception(exc)

    _commit_or_fail_closed(db)
    resp = Response(status_code=status.HTTP_204_NO_CONTENT, headers=NO_STORE_HEADERS)
    clear_session_cookie(resp, cookie_config)
    return resp


@router.post(
    "/logout-all",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke all active sessions and open MFA challenges across all devices",
)
def post_logout_all(
    validated: Annotated[
        ValidatedSession, Depends(require_authenticated_admin_non_extending)
    ],
    _session_csrf: Annotated[None, Depends(verify_session_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> Response:
    """Atomically revoke all sessions and invalidate open MFA challenges."""
    try:
        session_service.revoke_all_sessions(
            db,
            user_id=validated.user_id,
            now=clock(),
        )
    except AuthenticationError as exc:
        db.rollback()
        _raise_for_auth_exception(exc)

    _commit_or_fail_closed(db)
    resp = Response(status_code=status.HTTP_204_NO_CONTENT, headers=NO_STORE_HEADERS)
    clear_session_cookie(resp, cookie_config)
    return resp


@router.post(
    "/password/change",
    response_model=PasswordChangeResponse,
    status_code=status.HTTP_200_OK,
    summary="Change administrator password with strong reauthentication",
)
def post_password_change(
    payload: PasswordChangeRequest,
    request: Request,
    response: Response,
    rate_limiter: Annotated[
        RateLimitService | None, Depends(enforce_login_rate_limit)
    ],
    validated: Annotated[
        ValidatedSession, Depends(require_authenticated_admin_non_extending)
    ],
    _session_csrf: Annotated[None, Depends(verify_session_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    password_hasher: Annotated[
        PasswordHashingService, Depends(get_password_hashing_service)
    ],
    totp_verifier: Annotated[TotpReauthVerifier, Depends(get_reauth_totp_verifier)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> PasswordChangeResponse:
    """Change password atomically, rotating current session and revoking all others."""
    _apply_no_store_headers(response)
    client_ip = _extract_client_ip(request)
    now_value = clock()

    if rate_limiter is not None:
        _check_rate_limit_or_raise(
            db,
            rate_limiter,
            scope=AuthRateLimitScope.LOGIN_ACCOUNT,
            subject=validated.user_email,
            now=now_value,
        )

    try:
        result = change_administrator_password(
            db,
            user_id=validated.user_id,
            current_session_id=validated.session.id,
            current_password=payload.current_password.get_secret_value(),
            new_password=payload.new_password.get_secret_value(),
            totp_code=payload.totp_code.get_secret_value(),
            password_hasher=password_hasher,
            session_service=session_service,
            totp_verifier=totp_verifier,
            now=now_value,
        )
    except PasswordValidationError as exc:
        db.rollback()
        raise _auth_http_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="weak_password",
            message=str(exc),
        ) from None
    except (InvalidCredentialsError, InvalidMfaCodeError) as exc:
        _record_rate_limit_failures_and_commit(
            db,
            rate_limiter,
            buckets=(
                (AuthRateLimitScope.LOGIN_ACCOUNT, validated.user_email),
                (AuthRateLimitScope.LOGIN_IP, client_ip),
            ),
            now=now_value,
            rollback_first=True,
        )
        _raise_for_auth_exception(exc)
    except AuthenticationError as exc:
        db.rollback()
        _raise_for_auth_exception(exc)

    if rate_limiter is not None:
        try:
            rate_limiter.reset_bucket(
                db,
                scope=AuthRateLimitScope.LOGIN_ACCOUNT,
                subject=validated.user_email,
                now=now_value,
            )
        except AuthenticationError as exc:
            db.rollback()
            _raise_for_auth_exception(exc)

    # Commit password update + session rotation + revocations BEFORE issuing rotated cookie.
    _commit_or_fail_closed(db)
    set_session_cookie(
        response,
        result.rotated_session.created.raw_session_token,
        cookie_config,
    )
    return PasswordChangeResponse(
        status="password_changed",
        other_sessions_revoked=result.other_sessions_revoked,
    )


# ---------------------------------------------------------------------------
# VF-013B MFA Enrollment, Verification & Recovery Endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/mfa/enroll",
    response_model=MfaEnrollResponse,
    status_code=status.HTTP_200_OK,
    summary="Provision pending Google Authenticator TOTP secret bound to mfa_enroll challenge",
)
def post_mfa_enroll(
    request: Request,
    response: Response,
    rate_limiter: Annotated[
        RateLimitService | None, Depends(enforce_mfa_rate_limit)
    ],
    _pre_auth_csrf: Annotated[None, Depends(verify_pre_auth_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
    mfa_service: Annotated[MfaService, Depends(get_mfa_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
    payload: Annotated[MfaEnrollRequest | None, Body()] = None,
) -> MfaEnrollResponse:
    """Provision encrypted pending TOTP secret and local QR otpauth:// URI."""
    del payload
    _apply_no_store_headers(response)
    client_ip = _extract_client_ip(request)
    now_value = clock()
    raw_challenge = read_challenge_cookie(request, cookie_config)

    try:
        provisioning = mfa_service.start_enrollment(
            db,
            raw_challenge_token=raw_challenge,
            now=now_value,
        )
    except InvalidChallengeError as exc:
        _record_rate_limit_failures_and_commit(
            db,
            rate_limiter,
            buckets=((AuthRateLimitScope.MFA_VERIFY, client_ip),),
            now=now_value,
            rollback_first=True,
        )
        _raise_for_auth_exception(exc)
    except AuthenticationError as exc:
        db.rollback()
        _raise_for_auth_exception(exc)

    _commit_or_fail_closed(db)
    return MfaEnrollResponse(
        otpauth_uri=provisioning.otpauth_uri,
        manual_entry_key=provisioning.manual_entry_key,
        issuer=provisioning.issuer,
        digits=provisioning.digits,
        period_seconds=provisioning.period_seconds,
    )


@router.post(
    "/mfa/enroll/confirm",
    response_model=MfaEnrollConfirmResponse,
    status_code=status.HTTP_200_OK,
    summary="Confirm TOTP enrollment, return recovery codes once, and issue full session",
)
def post_mfa_enroll_confirm(
    payload: MfaCodeRequest,
    request: Request,
    response: Response,
    rate_limiter: Annotated[
        RateLimitService | None, Depends(enforce_mfa_rate_limit)
    ],
    _pre_auth_csrf: Annotated[None, Depends(verify_pre_auth_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
    mfa_service: Annotated[MfaService, Depends(get_mfa_service)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> MfaEnrollConfirmResponse:
    """Atomically activate TOTP, store recovery digests, consume challenge, and promote session."""
    _apply_no_store_headers(response)
    client_ip = _extract_client_ip(request)
    now_value = clock()
    raw_challenge = read_challenge_cookie(request, cookie_config)

    try:
        confirmed = mfa_service.confirm_enrollment(
            db,
            raw_challenge_token=raw_challenge,
            totp_code=payload.code.get_secret_value(),
            session_service=session_service,
            user_agent=request.headers.get("User-Agent"),
            client_ip=client_ip,
            now=now_value,
        )
    except InvalidMfaCodeError as exc:
        # Persist ONLY incremented attempt_count, sanitized auth.mfa_failed audit & rate-limit counter.
        _record_rate_limit_failures_and_commit(
            db,
            rate_limiter,
            buckets=((AuthRateLimitScope.MFA_VERIFY, client_ip),),
            now=now_value,
            rollback_first=False,
        )
        _raise_for_auth_exception(exc)
    except InvalidChallengeError as exc:
        _record_rate_limit_failures_and_commit(
            db,
            rate_limiter,
            buckets=((AuthRateLimitScope.MFA_VERIFY, client_ip),),
            now=now_value,
            rollback_first=True,
        )
        _raise_for_auth_exception(exc)
    except AuthenticationError as exc:
        db.rollback()
        _raise_for_auth_exception(exc)

    if rate_limiter is not None:
        try:
            rate_limiter.reset_bucket(
                db,
                scope=AuthRateLimitScope.MFA_VERIFY,
                subject=client_ip,
                now=now_value,
            )
        except AuthenticationError as exc:
            db.rollback()
            _raise_for_auth_exception(exc)

    # Commit transaction BEFORE clearing challenge/pre-auth cookies and issuing session cookie.
    _commit_or_fail_closed(db)
    clear_challenge_cookie(response, cookie_config)
    clear_pre_auth_csrf_cookie(response, cookie_config)
    set_session_cookie(
        response,
        confirmed.created_session.raw_session_token,
        cookie_config,
    )
    summary = confirmed.created_session.session
    return MfaEnrollConfirmResponse(
        status="authenticated",
        mfa_enabled=confirmed.mfa_enabled,
        recovery_codes=list(confirmed.recovery_codes),
        session=PromotedSessionSummaryResponse(
            id=summary.id,
            device_label=summary.device_label,
            idle_expires_at=summary.idle_expires_at,
            absolute_expires_at=summary.absolute_expires_at,
        ),
    )


@router.post(
    "/mfa/verify",
    response_model=MfaVerifyResponse,
    status_code=status.HTTP_200_OK,
    summary="Verify TOTP code against mfa_verify challenge and promote to full session",
)
def post_mfa_verify(
    payload: MfaCodeRequest,
    request: Request,
    response: Response,
    rate_limiter: Annotated[
        RateLimitService | None, Depends(enforce_mfa_rate_limit)
    ],
    _pre_auth_csrf: Annotated[None, Depends(verify_pre_auth_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
    mfa_service: Annotated[MfaService, Depends(get_mfa_service)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> MfaVerifyResponse:
    """Verify TOTP with replay prevention, consume challenge, and issue session cookie."""
    _apply_no_store_headers(response)
    client_ip = _extract_client_ip(request)
    now_value = clock()
    raw_challenge = read_challenge_cookie(request, cookie_config)

    try:
        verified = mfa_service.verify_totp_challenge(
            db,
            raw_challenge_token=raw_challenge,
            totp_code=payload.code.get_secret_value(),
            session_service=session_service,
            user_agent=request.headers.get("User-Agent"),
            client_ip=client_ip,
            now=now_value,
        )
    except InvalidMfaCodeError as exc:
        _record_rate_limit_failures_and_commit(
            db,
            rate_limiter,
            buckets=((AuthRateLimitScope.MFA_VERIFY, client_ip),),
            now=now_value,
            rollback_first=False,
        )
        _raise_for_auth_exception(exc)
    except InvalidChallengeError as exc:
        _record_rate_limit_failures_and_commit(
            db,
            rate_limiter,
            buckets=((AuthRateLimitScope.MFA_VERIFY, client_ip),),
            now=now_value,
            rollback_first=True,
        )
        _raise_for_auth_exception(exc)
    except AuthenticationError as exc:
        db.rollback()
        _raise_for_auth_exception(exc)

    if rate_limiter is not None:
        try:
            rate_limiter.reset_bucket(
                db,
                scope=AuthRateLimitScope.MFA_VERIFY,
                subject=client_ip,
                now=now_value,
            )
        except AuthenticationError as exc:
            db.rollback()
            _raise_for_auth_exception(exc)

    _commit_or_fail_closed(db)
    clear_challenge_cookie(response, cookie_config)
    clear_pre_auth_csrf_cookie(response, cookie_config)
    set_session_cookie(
        response,
        verified.created_session.raw_session_token,
        cookie_config,
    )
    summary = verified.created_session.session
    return MfaVerifyResponse(
        status="authenticated",
        session=PromotedSessionSummaryResponse(
            id=summary.id,
            device_label=summary.device_label,
            idle_expires_at=summary.idle_expires_at,
            absolute_expires_at=summary.absolute_expires_at,
        ),
    )


@router.post(
    "/mfa/recovery",
    response_model=MfaRecoveryResponse,
    status_code=status.HTTP_200_OK,
    summary="Redeem a single-use recovery code and promote to full session",
)
def post_mfa_recovery(
    payload: MfaRecoveryRequest,
    request: Request,
    response: Response,
    rate_limiter: Annotated[
        RateLimitService | None, Depends(enforce_recovery_rate_limit)
    ],
    _pre_auth_csrf: Annotated[None, Depends(verify_pre_auth_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
    mfa_service: Annotated[MfaService, Depends(get_mfa_service)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> MfaRecoveryResponse:
    """Atomically redeem one recovery code, consume challenge, and issue session cookie."""
    _apply_no_store_headers(response)
    client_ip = _extract_client_ip(request)
    now_value = clock()
    raw_challenge = read_challenge_cookie(request, cookie_config)

    try:
        redeemed = mfa_service.verify_recovery_code_challenge(
            db,
            raw_challenge_token=raw_challenge,
            recovery_code=payload.recovery_code.get_secret_value(),
            session_service=session_service,
            user_agent=request.headers.get("User-Agent"),
            client_ip=client_ip,
            now=now_value,
        )
    except InvalidMfaCodeError as exc:
        _record_rate_limit_failures_and_commit(
            db,
            rate_limiter,
            buckets=((AuthRateLimitScope.RECOVERY_VERIFY, client_ip),),
            now=now_value,
            rollback_first=False,
        )
        _raise_for_auth_exception(exc)
    except InvalidChallengeError as exc:
        _record_rate_limit_failures_and_commit(
            db,
            rate_limiter,
            buckets=((AuthRateLimitScope.RECOVERY_VERIFY, client_ip),),
            now=now_value,
            rollback_first=True,
        )
        _raise_for_auth_exception(exc)
    except AuthenticationError as exc:
        db.rollback()
        _raise_for_auth_exception(exc)

    if rate_limiter is not None:
        try:
            rate_limiter.reset_bucket(
                db,
                scope=AuthRateLimitScope.RECOVERY_VERIFY,
                subject=client_ip,
                now=now_value,
            )
        except AuthenticationError as exc:
            db.rollback()
            _raise_for_auth_exception(exc)

    _commit_or_fail_closed(db)
    clear_challenge_cookie(response, cookie_config)
    clear_pre_auth_csrf_cookie(response, cookie_config)
    set_session_cookie(
        response,
        redeemed.created_session.raw_session_token,
        cookie_config,
    )
    summary = redeemed.created_session.session
    return MfaRecoveryResponse(
        status="authenticated",
        remaining_recovery_codes=redeemed.remaining_recovery_codes,
        session=PromotedSessionSummaryResponse(
            id=summary.id,
            device_label=summary.device_label,
            idle_expires_at=summary.idle_expires_at,
            absolute_expires_at=summary.absolute_expires_at,
        ),
    )


@router.post(
    "/mfa/recovery-codes/regenerate",
    response_model=RecoveryCodeRegenerateResponse,
    status_code=status.HTTP_200_OK,
    summary="Replace single-use recovery codes after strong reauthentication",
)
def post_mfa_recovery_codes_regenerate(
    payload: RecoveryCodeRegenerateRequest,
    request: Request,
    response: Response,
    rate_limiter: Annotated[
        RateLimitService | None, Depends(enforce_mfa_rate_limit)
    ],
    validated: Annotated[
        ValidatedSession, Depends(require_authenticated_admin_non_extending)
    ],
    _session_csrf: Annotated[None, Depends(verify_session_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
    mfa_service: Annotated[MfaService, Depends(get_mfa_service)],
    password_hasher: Annotated[
        PasswordHashingService, Depends(get_password_hashing_service)
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> RecoveryCodeRegenerateResponse:
    """Require full session + current password + fresh TOTP to replace recovery codes."""
    _apply_no_store_headers(response)
    client_ip = _extract_client_ip(request)
    now_value = clock()

    if rate_limiter is not None:
        _check_rate_limit_or_raise(
            db,
            rate_limiter,
            scope=AuthRateLimitScope.MFA_VERIFY,
            subject=validated.user_email,
            now=now_value,
        )

    try:
        regenerated = mfa_service.regenerate_recovery_codes(
            db,
            user_id=validated.user_id,
            current_session_id=validated.session.id,
            current_password=payload.current_password.get_secret_value(),
            totp_code=payload.totp_code.get_secret_value(),
            password_hasher=password_hasher,
            now=now_value,
        )
    except (InvalidCredentialsError, InvalidMfaCodeError) as exc:
        _record_rate_limit_failures_and_commit(
            db,
            rate_limiter,
            buckets=(
                (AuthRateLimitScope.MFA_VERIFY, validated.user_email),
                (AuthRateLimitScope.MFA_VERIFY, client_ip),
            ),
            now=now_value,
            rollback_first=True,
        )
        _raise_for_auth_exception(exc)
    except AuthenticationError as exc:
        db.rollback()
        _raise_for_auth_exception(exc)

    if rate_limiter is not None:
        try:
            rate_limiter.reset_bucket(
                db,
                scope=AuthRateLimitScope.MFA_VERIFY,
                subject=validated.user_email,
                now=now_value,
            )
            rate_limiter.reset_bucket(
                db,
                scope=AuthRateLimitScope.MFA_VERIFY,
                subject=client_ip,
                now=now_value,
            )
        except AuthenticationError as exc:
            db.rollback()
            _raise_for_auth_exception(exc)

    _commit_or_fail_closed(db)
    return RecoveryCodeRegenerateResponse(
        recovery_codes=list(regenerated.recovery_codes),
    )
