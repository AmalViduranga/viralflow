"""Versioned HTTP authentication & multi-device session endpoints (/api/v1/auth).

Implements VF-012B endpoints matching ``docs/api/authentication-api.md``:
- ``POST   /api/v1/auth/login``
- ``POST   /api/v1/auth/logout``
- ``POST   /api/v1/auth/logout-all``
- ``POST   /api/v1/auth/password/change``
- ``GET    /api/v1/auth/me``
- ``GET    /api/v1/auth/session``
- ``GET    /api/v1/auth/sessions``
- ``DELETE /api/v1/auth/sessions/{session_id}``

Production-readiness gate:
Pending VF-013 MFA runtime guards and VF-014 CSRF/rate-limit dependencies fail
closed (HTTP 503 ``auth_unavailable``) by default until those milestones are
implemented. Offline tests may override these explicit FastAPI dependencies via
``app.dependency_overrides``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import logging
from typing import Annotated, Literal
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth.cookies import (
    AuthCookieConfig,
    clear_session_cookie,
    read_challenge_cookie,
    read_session_cookie,
    set_challenge_cookie,
    set_session_cookie,
)
from app.auth.exceptions import (
    AuthenticationError,
    AuthStorageUnavailableError,
    CsrfFailedError,
    InactiveAdministratorError,
    InvalidCredentialsError,
    InvalidMfaCodeError,
    InvalidSessionError,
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
from app.auth.passwords import PasswordHashingService
from app.auth.sessions import SessionService, ValidatedSession
from app.auth.validation import PasswordValidationError
from app.core.logging import APP_LOGGER_NAME
from app.db.session import DatabaseNotConfiguredError, get_db_manager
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
    if isinstance(exc, SessionNotFoundError):
        raise _auth_http_error(
            status.HTTP_404_NOT_FOUND,
            code="session_not_found",
            message="Session not found.",
        ) from None
    if isinstance(exc, RateLimitedError):
        raise _auth_http_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            code="rate_limited",
            message="Too many authentication requests. Try again later.",
            extra_headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from None
    if isinstance(exc, AuthStorageUnavailableError):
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


def get_auth_clock() -> Callable[[], datetime | None]:
    """Return clock provider (``None`` uses authoritative wall-clock UTC)."""
    return lambda: None


def verify_pre_auth_csrf(request: Request) -> None:
    """Fail-closed placeholder for VF-014 pre-authentication Origin + CSRF checks."""
    del request
    raise _auth_http_error(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        code="auth_unavailable",
        message="Pre-authentication CSRF protection is not yet configured.",
    )


def verify_session_csrf(request: Request) -> None:
    """Fail-closed placeholder for VF-014 session-bound Origin + CSRF checks."""
    del request
    raise _auth_http_error(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        code="auth_unavailable",
        message="Authenticated CSRF protection is not yet configured.",
    )


def enforce_login_rate_limit(request: Request) -> None:
    """Fail-closed placeholder for VF-014 PostgreSQL progressive rate limiting."""
    del request
    raise _auth_http_error(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        code="auth_unavailable",
        message="Authentication rate limiting is not yet configured.",
    )


def verify_mfa_session_enrolled(
    db: Session,
    validated_session: ValidatedSession,
) -> None:
    """Fail-closed placeholder for VF-013 mandatory active-MFA session guard.

    Production requests fail closed (503) until VF-013 enables TOTP runtime
    enforcement. Tests overriding this seam may delegate to
    ``check_active_totp_enrolled()`` to exercise the real database check.
    """
    del db, validated_session
    raise _auth_http_error(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        code="auth_unavailable",
        message="Mandatory MFA session enforcement is not yet configured.",
    )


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
    """Return the active MFA session guard (fail-closed by default until VF-013)."""
    return verify_mfa_session_enrolled


def _fail_closed_reauth_totp(
    db: Session,
    user_id: uuid.UUID,
    totp_code: str,
    current_time: datetime,
) -> None:
    """Fail-closed placeholder for VF-013 fresh TOTP reauthentication."""
    del db, user_id, totp_code, current_time
    raise _auth_http_error(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        code="auth_unavailable",
        message="MFA reauthentication is not yet configured.",
    )


def get_reauth_totp_verifier() -> TotpReauthVerifier:
    """Return the fresh TOTP reauth verifier (fail-closed by default until VF-013)."""
    return _fail_closed_reauth_totp


def _extract_client_ip(request: Request) -> str | None:
    """Return direct peer IP (trusted-proxy header parsing is deferred to VF-014)."""
    if request.client is None:
        return None
    return request.client.host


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
    _rate_limit: Annotated[None, Depends(enforce_login_rate_limit)],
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
            client_ip=_extract_client_ip(request),
            now=clock(),
        )
    except InvalidCredentialsError as exc:
        # Commit staged sanitized login_failed audit entry without leaking secrets.
        try:
            db.commit()
        except SQLAlchemyError:
            db.rollback()
            raise _auth_http_error(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                code="auth_unavailable",
                message="Authentication service is temporarily unavailable.",
            ) from None
        _raise_for_auth_exception(exc)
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
    _session_csrf: Annotated[None, Depends(verify_session_csrf)],
    validated: Annotated[ValidatedSession, Depends(require_authenticated_admin)],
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
    _session_csrf: Annotated[None, Depends(verify_session_csrf)],
    validated: Annotated[
        ValidatedSession, Depends(require_authenticated_admin_non_extending)
    ],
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
    _session_csrf: Annotated[None, Depends(verify_session_csrf)],
    validated: Annotated[
        ValidatedSession, Depends(require_authenticated_admin_non_extending)
    ],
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
    response: Response,
    _rate_limit: Annotated[None, Depends(enforce_login_rate_limit)],
    _session_csrf: Annotated[None, Depends(verify_session_csrf)],
    validated: Annotated[
        ValidatedSession, Depends(require_authenticated_admin_non_extending)
    ],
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

    # Fail fast before Argon2id work when default fail-closed VF-013 TOTP verifier is active.
    if totp_verifier is _fail_closed_reauth_totp:
        raise _auth_http_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            code="auth_unavailable",
            message="MFA reauthentication is not yet configured.",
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
            now=clock(),
        )
    except PasswordValidationError as exc:
        db.rollback()
        raise _auth_http_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="weak_password",
            message=str(exc),
        ) from None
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
