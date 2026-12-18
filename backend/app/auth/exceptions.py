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
