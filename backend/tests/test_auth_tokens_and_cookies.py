"""Offline tests for opaque tokens, session configuration, and auth cookies."""

from __future__ import annotations

import hashlib
from http.cookies import SimpleCookie
import re

import pytest
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import Response

from app.auth.cookies import (
    DEV_CHALLENGE_COOKIE_NAME,
    DEV_SESSION_COOKIE_NAME,
    PROD_CHALLENGE_COOKIE_NAME,
    PROD_SESSION_COOKIE_NAME,
    AuthCookieConfig,
    clear_challenge_cookie,
    clear_session_cookie,
    read_challenge_cookie,
    read_session_cookie,
    set_challenge_cookie,
    set_session_cookie,
)
from app.auth.exceptions import TokenFormatError
from app.auth.sessions import SessionConfig
from app.auth.tokens import (
    OPAQUE_TOKEN_MAX_LENGTH,
    OPAQUE_TOKEN_MIN_LENGTH,
    SHA256_HEX_DIGEST_LENGTH,
    TokenKind,
    compute_token_digest,
    constant_time_equals,
    digest_challenge_token,
    digest_session_token,
    generate_challenge_token,
    generate_session_csrf_token,
    generate_session_token,
    is_valid_token_digest,
    validate_opaque_token,
    verify_session_csrf_token,
)
from app.core.config import AppEnvironment, Settings

_URLSAFE_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _parse_set_cookie_headers(response: Response) -> list[SimpleCookie]:
    """Parse raw Set-Cookie headers from a Starlette Response."""
    parsed: list[SimpleCookie] = []
    for name, value in response.raw_headers:
        if name.lower() == b"set-cookie":
            cookie = SimpleCookie()
            cookie.load(value.decode("latin-1"))
            parsed.append(cookie)
    return parsed


def _make_request_with_cookies(cookie_header: str) -> Request:
    """Create a minimal Starlette Request carrying a Cookie header (no HTTP server)."""
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(b"cookie", cookie_header.encode("latin-1"))],
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# Token utilities
# ---------------------------------------------------------------------------


def test_session_and_challenge_tokens_have_256bit_entropy_unique_values_and_sha256_digests() -> None:
    """Generated session and challenge tokens are unique, URL-safe, and SHA-256 digested."""
    session_tokens = [generate_session_token() for _ in range(16)]
    challenge_tokens = [generate_challenge_token() for _ in range(16)]

    raw_values = [t.raw_token for t in session_tokens + challenge_tokens]
    digests = [t.digest for t in session_tokens + challenge_tokens]
    assert len(set(raw_values)) == 32
    assert len(set(digests)) == 32

    for tok in session_tokens:
        assert tok.kind is TokenKind.SESSION
        assert len(tok.raw_token) == OPAQUE_TOKEN_MIN_LENGTH == 43
        assert _URLSAFE_RE.fullmatch(tok.raw_token)
        expected_digest = hashlib.sha256(tok.raw_token.encode("ascii")).hexdigest()
        assert tok.digest == expected_digest
        assert digest_session_token(tok.raw_token) == expected_digest
        assert len(tok.digest) == SHA256_HEX_DIGEST_LENGTH == 64
        assert is_valid_token_digest(tok.digest) is True

    for tok in challenge_tokens:
        assert tok.kind is TokenKind.CHALLENGE
        assert len(tok.raw_token) == 43
        assert _URLSAFE_RE.fullmatch(tok.raw_token)
        assert digest_challenge_token(tok.raw_token) == tok.digest


def test_session_csrf_token_generation_and_constant_time_verification() -> None:
    """Session CSRF tokens carry 256-bit entropy and verify in constant time."""
    csrf_a = generate_session_csrf_token()
    csrf_b = generate_session_csrf_token()

    assert csrf_a != csrf_b
    assert len(csrf_a) == 43
    assert _URLSAFE_RE.fullmatch(csrf_a)
    assert verify_session_csrf_token(csrf_a, csrf_a) is True
    assert verify_session_csrf_token(csrf_a, csrf_b) is False
    assert verify_session_csrf_token("short-bad-token", csrf_a) is False
    assert verify_session_csrf_token(None, csrf_a) is False
    assert constant_time_equals("alpha", "alpha") is True
    assert constant_time_equals("alpha", "beta") is False


@pytest.mark.parametrize(
    "invalid_token",
    [
        "",
        "   ",
        "too-short-token-12345",
        "A" * (OPAQUE_TOKEN_MIN_LENGTH - 1),
        "A" * (OPAQUE_TOKEN_MAX_LENGTH + 1),
        "A" * 42 + " ",
        "A" * 42 + "+",
        "A" * 42 + "/",
        "A" * 42 + "=",
        "A" * 42 + "\n",
        "é" * 43,
        12345,
        None,
    ],
)
def test_invalid_tokens_are_rejected_without_echoing_input(
    invalid_token: object,
) -> None:
    """Malformed, empty, short, and oversized tokens raise TokenFormatError safely."""
    with pytest.raises(TokenFormatError) as exc_info:
        validate_opaque_token(invalid_token)

    if isinstance(invalid_token, str) and len(invalid_token.strip()) >= 4:
        assert invalid_token not in str(exc_info.value)

    with pytest.raises(TokenFormatError):
        compute_token_digest(invalid_token)  # type: ignore[arg-type]


def test_issued_token_repr_and_str_redact_raw_token_and_digest() -> None:
    """IssuedToken never leaks raw tokens or SHA-256 digests in repr or str."""
    issued = generate_session_token()
    for rendered in (repr(issued), str(issued)):
        assert issued.raw_token not in rendered
        assert issued.digest not in rendered
        assert "session" in rendered
        assert "redacted=True" in rendered


# ---------------------------------------------------------------------------
# Session & cookie configuration validation
# ---------------------------------------------------------------------------


def test_session_settings_defaults_match_approved_architecture() -> None:
    """Centralized Settings and SessionConfig match approved session defaults."""
    settings = Settings(_env_file=None)
    assert settings.auth_session_idle_timeout_seconds == 1800
    assert settings.auth_session_absolute_lifetime_seconds == 86400
    assert settings.auth_session_activity_update_interval_seconds == 60
    assert settings.auth_session_max_active == 10
    assert settings.auth_challenge_ttl_seconds == 300
    assert settings.auth_session_retention_days == 7
    assert settings.auth_cookie_secure is True

    cfg = SessionConfig.from_settings(settings)
    assert cfg.idle_timeout_seconds == 1800
    assert cfg.absolute_lifetime_seconds == 86400
    assert cfg.activity_update_interval_seconds == 60
    assert cfg.max_active_sessions == 10
    assert cfg.challenge_ttl_seconds == 300
    assert cfg.retention_days == 7


@pytest.mark.parametrize(
    "overrides",
    [
        {"auth_session_idle_timeout_seconds": 0},
        {"auth_session_idle_timeout_seconds": -10},
        {"auth_session_absolute_lifetime_seconds": 0},
        {"auth_session_activity_update_interval_seconds": 0},
        {"auth_session_max_active": 0},
        {"auth_session_max_active": -1},
        {"auth_challenge_ttl_seconds": 10},
        {"auth_session_retention_days": 0},
        # Idle timeout exceeds absolute lifetime.
        {
            "auth_session_idle_timeout_seconds": 3600,
            "auth_session_absolute_lifetime_seconds": 1800,
        },
        # Activity interval too large relative to idle timeout (> idle // 2).
        {
            "auth_session_idle_timeout_seconds": 120,
            "auth_session_activity_update_interval_seconds": 61,
        },
        # Non-secure cookies strictly forbidden in production and testing.
        {
            "app_env": AppEnvironment.PRODUCTION,
            "auth_cookie_secure": False,
        },
        {
            "app_env": AppEnvironment.TESTING,
            "auth_cookie_secure": False,
        },
    ],
)
def test_invalid_session_and_cookie_settings_are_rejected(
    overrides: dict[str, object],
) -> None:
    """Invalid lifetimes, relationships, and unsafe cookie configs raise ValidationError."""
    with pytest.raises(ValidationError):
        Settings(**overrides, _env_file=None)  # type: ignore[arg-type]


def test_non_secure_cookies_permitted_only_in_local_development() -> None:
    """Local HTTP development explicitly opts in to non-secure unprefixed cookies."""
    dev_settings = Settings(
        app_env=AppEnvironment.DEVELOPMENT,
        auth_cookie_secure=False,
        _env_file=None,
    )
    cookie_cfg = AuthCookieConfig.from_settings(dev_settings)
    assert cookie_cfg.secure is False
    assert cookie_cfg.session_cookie_name == DEV_SESSION_COOKIE_NAME == "vf_session"
    assert cookie_cfg.challenge_cookie_name == DEV_CHALLENGE_COOKIE_NAME == "vf_challenge"

    with pytest.raises(ValueError, match="local HTTP development"):
        AuthCookieConfig(secure=False, app_env=AppEnvironment.PRODUCTION)


# ---------------------------------------------------------------------------
# Authentication cookie helpers
# ---------------------------------------------------------------------------


def test_production_session_and_challenge_cookie_attributes() -> None:
    """Production cookies strictly obey RFC 6265bis __Host- and API contract flags."""
    prod_settings = Settings(app_env=AppEnvironment.PRODUCTION, _env_file=None)
    cfg = AuthCookieConfig.from_settings(prod_settings)
    assert cfg.session_cookie_name == PROD_SESSION_COOKIE_NAME == "__Host-vf_session"
    assert cfg.challenge_cookie_name == PROD_CHALLENGE_COOKIE_NAME == "__Host-vf_challenge"

    session_tok = generate_session_token()
    challenge_tok = generate_challenge_token()

    response = Response()
    set_session_cookie(response, session_tok.raw_token, cfg)
    set_challenge_cookie(response, challenge_tok.raw_token, cfg)

    headers = _parse_set_cookie_headers(response)
    assert len(headers) == 2

    session_morsel = headers[0][PROD_SESSION_COOKIE_NAME]
    assert session_morsel.value == session_tok.raw_token
    assert session_morsel["httponly"] is True
    assert session_morsel["secure"] is True
    assert session_morsel["samesite"].lower() == "lax"
    assert session_morsel["path"] == "/"
    assert session_morsel["domain"] == ""
    assert session_morsel["max-age"] == ""

    challenge_morsel = headers[1][PROD_CHALLENGE_COOKIE_NAME]
    assert challenge_morsel.value == challenge_tok.raw_token
    assert challenge_morsel["httponly"] is True
    assert challenge_morsel["secure"] is True
    assert challenge_morsel["samesite"].lower() == "strict"
    assert challenge_morsel["path"] == "/"
    assert challenge_morsel["domain"] == ""
    assert challenge_morsel["max-age"] == "300"


def test_local_development_cookie_attributes_use_unprefixed_names() -> None:
    """Local HTTP dev cookies use vf_session/vf_challenge with Secure omitted."""
    dev_settings = Settings(
        app_env=AppEnvironment.DEVELOPMENT,
        auth_cookie_secure=False,
        _env_file=None,
    )
    cfg = AuthCookieConfig.from_settings(dev_settings)
    session_tok = generate_session_token()
    challenge_tok = generate_challenge_token()

    response = Response()
    set_session_cookie(response, session_tok.raw_token, cfg)
    set_challenge_cookie(response, challenge_tok.raw_token, cfg)

    headers = _parse_set_cookie_headers(response)
    session_morsel = headers[0][DEV_SESSION_COOKIE_NAME]
    assert session_morsel["httponly"] is True
    assert session_morsel["secure"] == ""
    assert session_morsel["samesite"].lower() == "lax"
    assert session_morsel["path"] == "/"
    assert session_morsel["domain"] == ""

    challenge_morsel = headers[1][DEV_CHALLENGE_COOKIE_NAME]
    assert challenge_morsel["httponly"] is True
    assert challenge_morsel["secure"] == ""
    assert challenge_morsel["samesite"].lower() == "strict"
    assert challenge_morsel["path"] == "/"
    assert challenge_morsel["domain"] == ""
    assert challenge_morsel["max-age"] == "300"


def test_cookie_clearing_emits_matching_attributes_and_zero_max_age() -> None:
    """Clearing session and challenge cookies matches exact Name, Path, Domain, and flags."""
    prod_cfg = AuthCookieConfig(secure=True, app_env=AppEnvironment.PRODUCTION)
    response = Response()
    clear_session_cookie(response, prod_cfg)
    clear_challenge_cookie(response, prod_cfg)

    headers = _parse_set_cookie_headers(response)
    assert len(headers) == 2

    cleared_session = headers[0][PROD_SESSION_COOKIE_NAME]
    assert cleared_session.value == ""
    assert cleared_session["max-age"] == "0"
    assert cleared_session["path"] == "/"
    assert cleared_session["domain"] == ""
    assert cleared_session["httponly"] is True
    assert cleared_session["secure"] is True
    assert cleared_session["samesite"].lower() == "lax"

    cleared_challenge = headers[1][PROD_CHALLENGE_COOKIE_NAME]
    assert cleared_challenge.value == ""
    assert cleared_challenge["max-age"] == "0"
    assert cleared_challenge["path"] == "/"
    assert cleared_challenge["domain"] == ""
    assert cleared_challenge["httponly"] is True
    assert cleared_challenge["secure"] is True
    assert cleared_challenge["samesite"].lower() == "strict"


def test_session_and_challenge_cookie_readers_are_strictly_isolated() -> None:
    """A challenge cookie is never accepted as a session cookie (and vice versa)."""
    prod_cfg = AuthCookieConfig(secure=True, app_env=AppEnvironment.PRODUCTION)
    session_tok = generate_session_token().raw_token
    challenge_tok = generate_challenge_token().raw_token

    # Challenge-only request must never return a session token.
    challenge_only_req = _make_request_with_cookies(
        f"{PROD_CHALLENGE_COOKIE_NAME}={challenge_tok}"
    )
    assert read_session_cookie(challenge_only_req, prod_cfg) is None
    assert read_challenge_cookie(challenge_only_req, prod_cfg) == challenge_tok

    # Session-only request must never return a challenge token.
    session_only_req = _make_request_with_cookies(
        f"{PROD_SESSION_COOKIE_NAME}={session_tok}"
    )
    assert read_session_cookie(session_only_req, prod_cfg) == session_tok
    assert read_challenge_cookie(session_only_req, prod_cfg) is None

    # Production HTTPS config refuses unprefixed dev cookie names.
    dev_cookie_only = {DEV_SESSION_COOKIE_NAME: session_tok, DEV_CHALLENGE_COOKIE_NAME: challenge_tok}
    assert read_session_cookie(dev_cookie_only, prod_cfg) is None
    assert read_challenge_cookie(dev_cookie_only, prod_cfg) is None
