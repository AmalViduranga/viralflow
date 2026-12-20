"""FastAPI/Starlette authentication cookie helpers following RFC 6265bis __Host- rules.

Matches ``docs/api/authentication-api.md`` Section 1:
- Production/HTTPS (``secure=True``):
  - Session cookie:   ``__Host-vf_session`` (HttpOnly, Secure, SameSite=lax, Path=/, no Domain)
  - Challenge cookie: ``__Host-vf_challenge`` (HttpOnly, Secure, SameSite=strict, Path=/, no Domain, Max-Age=300)
- Local HTTP development (``APP_ENV=development`` and ``auth_cookie_secure=False`` only):
  - Session cookie:   ``vf_session`` (HttpOnly, Secure=False, SameSite=lax, Path=/, no Domain)
  - Challenge cookie: ``vf_challenge`` (HttpOnly, Secure=False, SameSite=strict, Path=/, no Domain, Max-Age=300)

Challenge and session cookies are strictly separated; a challenge cookie is
never read or accepted by session cookie helpers.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from starlette.requests import Request
from starlette.responses import Response

from app.auth.tokens import validate_opaque_token
from app.core.config import (
    AUTH_CHALLENGE_DEFAULT_TTL_SECONDS,
    AUTH_CHALLENGE_MAX_TTL_SECONDS,
    AUTH_CHALLENGE_MIN_TTL_SECONDS,
    AUTH_PRE_AUTH_CSRF_DEFAULT_TTL_SECONDS,
    AUTH_PRE_AUTH_CSRF_MAX_TTL_SECONDS,
    AUTH_PRE_AUTH_CSRF_MIN_TTL_SECONDS,
    AppEnvironment,
    Settings,
)

PROD_SESSION_COOKIE_NAME = "__Host-vf_session"
DEV_SESSION_COOKIE_NAME = "vf_session"
PROD_CHALLENGE_COOKIE_NAME = "__Host-vf_challenge"
DEV_CHALLENGE_COOKIE_NAME = "vf_challenge"
PROD_PRE_AUTH_CSRF_COOKIE_NAME = "__Host-vf_csrf"
DEV_PRE_AUTH_CSRF_COOKIE_NAME = "vf_csrf"

COOKIE_PATH = "/"
SESSION_COOKIE_SAMESITE: Literal["lax"] = "lax"
CHALLENGE_COOKIE_SAMESITE: Literal["strict"] = "strict"
PRE_AUTH_CSRF_COOKIE_SAMESITE: Literal["lax"] = "lax"


@dataclass(frozen=True, slots=True)
class AuthCookieConfig:
    """Validated cookie naming and security attribute policy."""

    secure: bool = True
    challenge_max_age_seconds: int = AUTH_CHALLENGE_DEFAULT_TTL_SECONDS
    pre_auth_csrf_max_age_seconds: int = AUTH_PRE_AUTH_CSRF_DEFAULT_TTL_SECONDS
    app_env: AppEnvironment = AppEnvironment.PRODUCTION

    def __post_init__(self) -> None:
        if not isinstance(self.secure, bool):
            raise ValueError("secure must be a boolean.")
        if not isinstance(self.app_env, AppEnvironment):
            raise ValueError("app_env must be an AppEnvironment.")
        if not self.secure and self.app_env is not AppEnvironment.DEVELOPMENT:
            raise ValueError(
                "Non-secure cookies are permitted only in local HTTP development "
                "(APP_ENV=development)."
            )
        if isinstance(self.challenge_max_age_seconds, bool) or not isinstance(
            self.challenge_max_age_seconds, int
        ):
            raise ValueError("challenge_max_age_seconds must be an integer.")
        if not (
            AUTH_CHALLENGE_MIN_TTL_SECONDS
            <= self.challenge_max_age_seconds
            <= AUTH_CHALLENGE_MAX_TTL_SECONDS
        ):
            raise ValueError(
                "challenge_max_age_seconds must be between "
                f"{AUTH_CHALLENGE_MIN_TTL_SECONDS} and {AUTH_CHALLENGE_MAX_TTL_SECONDS}."
            )
        if isinstance(self.pre_auth_csrf_max_age_seconds, bool) or not isinstance(
            self.pre_auth_csrf_max_age_seconds, int
        ):
            raise ValueError("pre_auth_csrf_max_age_seconds must be an integer.")
        if not (
            AUTH_PRE_AUTH_CSRF_MIN_TTL_SECONDS
            <= self.pre_auth_csrf_max_age_seconds
            <= AUTH_PRE_AUTH_CSRF_MAX_TTL_SECONDS
        ):
            raise ValueError(
                "pre_auth_csrf_max_age_seconds must be between "
                f"{AUTH_PRE_AUTH_CSRF_MIN_TTL_SECONDS} and {AUTH_PRE_AUTH_CSRF_MAX_TTL_SECONDS}."
            )

    @classmethod
    def from_settings(cls, settings: Settings) -> AuthCookieConfig:
        """Build validated cookie policy from centralized Settings."""
        return cls(
            secure=settings.auth_cookie_secure,
            challenge_max_age_seconds=settings.auth_challenge_ttl_seconds,
            pre_auth_csrf_max_age_seconds=settings.auth_pre_auth_csrf_ttl_seconds,
            app_env=settings.app_env,
        )

    @property
    def session_cookie_name(self) -> str:
        """Return the environment-appropriate full session cookie name."""
        return PROD_SESSION_COOKIE_NAME if self.secure else DEV_SESSION_COOKIE_NAME

    @property
    def challenge_cookie_name(self) -> str:
        """Return the environment-appropriate MFA challenge cookie name."""
        return PROD_CHALLENGE_COOKIE_NAME if self.secure else DEV_CHALLENGE_COOKIE_NAME

    @property
    def pre_auth_csrf_cookie_name(self) -> str:
        """Return the environment-appropriate pre-authentication CSRF cookie name."""
        return (
            PROD_PRE_AUTH_CSRF_COOKIE_NAME
            if self.secure
            else DEV_PRE_AUTH_CSRF_COOKIE_NAME
        )

    @property
    def path(self) -> str:
        """Always ``/`` (mandatory for RFC 6265bis ``__Host-`` cookies)."""
        return COOKIE_PATH

    @property
    def domain(self) -> None:
        """Always ``None`` (omitting ``Domain`` is mandatory for ``__Host-`` cookies)."""
        return None


def _extract_cookie_mapping(
    source: Request | Mapping[str, str],
) -> Mapping[str, str]:
    """Resolve a cookie mapping from either a Starlette/FastAPI Request or dict."""
    if isinstance(source, Request):
        return source.cookies
    return source


def set_session_cookie(
    response: Response,
    raw_session_token: str,
    config: AuthCookieConfig,
) -> None:
    """Attach the full authenticated session cookie with approved security flags."""
    validated_token = validate_opaque_token(raw_session_token)
    response.set_cookie(
        key=config.session_cookie_name,
        value=validated_token,
        httponly=True,
        secure=config.secure,
        samesite=SESSION_COOKIE_SAMESITE,
        path=config.path,
        domain=config.domain,
    )


def clear_session_cookie(
    response: Response,
    config: AuthCookieConfig,
) -> None:
    """Expire the full session cookie using exact matching attributes (Max-Age=0)."""
    response.delete_cookie(
        key=config.session_cookie_name,
        path=config.path,
        domain=config.domain,
        secure=config.secure,
        httponly=True,
        samesite=SESSION_COOKIE_SAMESITE,
    )


def set_challenge_cookie(
    response: Response,
    raw_challenge_token: str,
    config: AuthCookieConfig,
    *,
    max_age_seconds: int | None = None,
) -> None:
    """Attach the restricted short-lived MFA challenge cookie (SameSite=Strict)."""
    validated_token = validate_opaque_token(raw_challenge_token)
    resolved_max_age = (
        config.challenge_max_age_seconds
        if max_age_seconds is None
        else max_age_seconds
    )
    if isinstance(resolved_max_age, bool) or not isinstance(resolved_max_age, int):
        raise ValueError("max_age_seconds must be an integer.")
    if resolved_max_age <= 0 or resolved_max_age > AUTH_CHALLENGE_MAX_TTL_SECONDS:
        raise ValueError(
            "max_age_seconds must be between 1 and "
            f"{AUTH_CHALLENGE_MAX_TTL_SECONDS}."
        )
    response.set_cookie(
        key=config.challenge_cookie_name,
        value=validated_token,
        max_age=resolved_max_age,
        httponly=True,
        secure=config.secure,
        samesite=CHALLENGE_COOKIE_SAMESITE,
        path=config.path,
        domain=config.domain,
    )


def clear_challenge_cookie(
    response: Response,
    config: AuthCookieConfig,
) -> None:
    """Expire the MFA challenge cookie using exact matching attributes (Max-Age=0)."""
    response.delete_cookie(
        key=config.challenge_cookie_name,
        path=config.path,
        domain=config.domain,
        secure=config.secure,
        httponly=True,
        samesite=CHALLENGE_COOKIE_SAMESITE,
    )


def read_session_cookie(
    source: Request | Mapping[str, str],
    config: AuthCookieConfig,
) -> str | None:
    """Read ONLY the configured full session cookie (never accepts challenge cookies)."""
    cookies = _extract_cookie_mapping(source)
    raw = cookies.get(config.session_cookie_name)
    if not isinstance(raw, str) or not raw:
        return None
    return raw


def read_challenge_cookie(
    source: Request | Mapping[str, str],
    config: AuthCookieConfig,
) -> str | None:
    """Read ONLY the configured MFA challenge cookie (never accepts session cookies)."""
    cookies = _extract_cookie_mapping(source)
    raw = cookies.get(config.challenge_cookie_name)
    if not isinstance(raw, str) or not raw:
        return None
    return raw


def set_pre_auth_csrf_cookie(
    response: Response,
    signed_csrf_token: str,
    config: AuthCookieConfig,
    *,
    max_age_seconds: int | None = None,
) -> None:
    """Attach the pre-auth CSRF cookie (HttpOnly=False, SameSite=Lax, Path=/, no Domain)."""
    if not isinstance(signed_csrf_token, str) or not signed_csrf_token.strip():
        raise ValueError("signed_csrf_token must be a non-empty string.")
    resolved_max_age = (
        config.pre_auth_csrf_max_age_seconds
        if max_age_seconds is None
        else max_age_seconds
    )
    if isinstance(resolved_max_age, bool) or not isinstance(resolved_max_age, int):
        raise ValueError("max_age_seconds must be an integer.")
    if resolved_max_age <= 0 or resolved_max_age > AUTH_PRE_AUTH_CSRF_MAX_TTL_SECONDS:
        raise ValueError(
            "max_age_seconds must be between 1 and "
            f"{AUTH_PRE_AUTH_CSRF_MAX_TTL_SECONDS}."
        )
    response.set_cookie(
        key=config.pre_auth_csrf_cookie_name,
        value=signed_csrf_token,
        max_age=resolved_max_age,
        httponly=False,
        secure=config.secure,
        samesite=PRE_AUTH_CSRF_COOKIE_SAMESITE,
        path=config.path,
        domain=config.domain,
    )


def clear_pre_auth_csrf_cookie(
    response: Response,
    config: AuthCookieConfig,
) -> None:
    """Expire the pre-auth CSRF cookie with exact matching attributes (Max-Age=0)."""
    response.delete_cookie(
        key=config.pre_auth_csrf_cookie_name,
        path=config.path,
        domain=config.domain,
        secure=config.secure,
        httponly=False,
        samesite=PRE_AUTH_CSRF_COOKIE_SAMESITE,
    )


def read_pre_auth_csrf_cookie(
    source: Request | Mapping[str, str],
    config: AuthCookieConfig,
) -> str | None:
    """Read ONLY the configured pre-authentication CSRF cookie."""
    cookies = _extract_cookie_mapping(source)
    raw = cookies.get(config.pre_auth_csrf_cookie_name)
    if not isinstance(raw, str) or not raw:
        return None
    return raw
