"""Controlled authentication and session domain exceptions for ViralFlow.

All exceptions carry static, client-safe error codes and messages designed to
map cleanly to the approved HTTP contract in ``docs/api/authentication-api.md``
without exposing raw tokens, hashes, SQL statements, or database diagnostics.
"""

from __future__ import annotations


class TokenFormatError(ValueError):
    """Raised when an authentication token is malformed, empty, or oversized."""


class AuthenticationError(RuntimeError):
    """Base domain exception for authentication and session lifecycle failures."""

    code: str = "authentication_error"
    default_message: str = "Authentication failed."

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message if message is not None else self.default_message)


class UnauthenticatedError(AuthenticationError):
    """Raised when no session credential is supplied."""

    code = "unauthenticated"
    default_message = "Authentication is required."


class InvalidSessionError(AuthenticationError):
    """Raised when a session token is malformed, unrecognized, or wrong type."""

    code = "invalid_session"
    default_message = "Invalid session."


class SessionExpiredError(AuthenticationError):
    """Raised when a session has reached its idle or absolute expiration."""

    code = "session_expired"
    default_message = "Session has expired."


class SessionRevokedError(AuthenticationError):
    """Raised when a session has been revoked."""

    code = "session_revoked"
    default_message = "Session has been revoked."


class InactiveAdministratorError(AuthenticationError):
    """Raised when the administrator account is missing or deactivated."""

    code = "inactive_administrator"
    default_message = "Administrator account is inactive."


class SessionNotFoundError(AuthenticationError):
    """Raised when a requested session cannot be found for the administrator."""

    code = "session_not_found"
    default_message = "Session not found."


class AuthStorageUnavailableError(AuthenticationError):
    """Raised fail-closed when PostgreSQL session storage is unreachable."""

    code = "auth_unavailable"
    default_message = "Authentication service is temporarily unavailable."


class InvalidCredentialsError(AuthenticationError):
    """Raised on failed email/password login or wrong current password."""

    code = "invalid_credentials"
    default_message = "Invalid email or password."


class InvalidMfaCodeError(AuthenticationError):
    """Raised when a TOTP or recovery code is invalid or replayed."""

    code = "invalid_mfa_code"
    default_message = "Invalid authentication code."


class InvalidChallengeError(AuthenticationError):
    """Raised when an MFA challenge is missing, expired, consumed, revoked, or locked."""

    code = "invalid_challenge"
    default_message = "Authentication challenge is invalid or expired."


class MfaAlreadyActiveError(AuthenticationError):
    """Raised when enrollment is attempted while an active TOTP credential exists."""

    code = "mfa_already_active"
    default_message = "MFA is already active for this administrator."


class MfaConfigurationError(AuthenticationError):
    """Raised fail-closed when required MFA encryption or pepper configuration is missing."""

    code = "auth_unavailable"
    default_message = "Authentication service is temporarily unavailable."


class MfaEncryptionError(AuthenticationError):
    """Raised when AEAD encryption or decryption of TOTP credentials fails."""

    code = "auth_unavailable"
    default_message = "Authentication service is temporarily unavailable."


class CsrfFailedError(AuthenticationError):
    """Raised when CSRF token validation fails."""

    code = "csrf_failed"
    default_message = "CSRF verification failed."


class OriginNotAllowedError(AuthenticationError):
    """Raised when Origin/Referer or Sec-Fetch-Site fails trusted-origin validation."""

    code = "origin_not_allowed"
    default_message = "Request origin is not allowed."


class CsrfConfigurationError(AuthenticationError):
    """Raised fail-closed when required CSRF signing secret is not configured."""

    code = "auth_unavailable"
    default_message = "Authentication service is temporarily unavailable."


class RateLimitConfigurationError(AuthenticationError):
    """Raised fail-closed when required rate-limit HMAC pepper is not configured."""

    code = "auth_unavailable"
    default_message = "Authentication service is temporarily unavailable."


class ChannelNotFoundError(AuthenticationError):
    """Raised when a channel does not exist or is not owned by the administrator."""

    code = "channel_not_found"
    default_message = "Channel not found."


class RateLimitedError(AuthenticationError):
    """Raised when rate limits or Argon2id concurrency limits reject a request."""

    code = "rate_limited"
    default_message = "Too many authentication requests. Try again later."

    def __init__(
        self,
        message: str | None = None,
        *,
        retry_after_seconds: int = 30,
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(1, int(retry_after_seconds))
