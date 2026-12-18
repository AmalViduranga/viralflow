"""Cryptographically secure opaque token generation and digest utilities.

Security invariants:
- Generates 256-bit CSPRNG URL-safe opaque tokens via Python's ``secrets`` module.
- Persists only 64-character lowercase SHA-256 hex digests for session and MFA
  challenge tokens (raw tokens are never written to PostgreSQL, logs, or repr).
- Strictly separates full session tokens, restricted MFA challenge tokens, and
  per-session synchronizer CSRF tokens.
- Validates token format and bounded length before digesting or comparing.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import hashlib
import hmac
import re
import secrets

from app.auth.exceptions import TokenFormatError

OPAQUE_TOKEN_ENTROPY_BYTES = 32  # 256 bits of CSPRNG entropy
OPAQUE_TOKEN_MIN_LENGTH = 43  # unpadded URL-safe Base64 of 32 bytes
OPAQUE_TOKEN_MAX_LENGTH = 128
SHA256_HEX_DIGEST_LENGTH = 64

_URLSAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class TokenKind(StrEnum):
    """Distinct lifecycle domains for ViralFlow authentication tokens."""

    SESSION = "session"
    CHALLENGE = "challenge"
    SESSION_CSRF = "session_csrf"


@dataclass(frozen=True, slots=True)
class IssuedToken:
    """Pair of raw opaque token (for cookie delivery) and its SHA-256 digest.

    ``raw_token`` must only be sent to the client via a secure ``HttpOnly``
    cookie and must never be stored in PostgreSQL or written to logs.
    """

    kind: TokenKind
    raw_token: str
    digest: str

    def __repr__(self) -> str:
        """Never disclose raw token values or digests in representations."""
        return f"<IssuedToken kind={self.kind.value!r} redacted=True>"

    def __str__(self) -> str:
        """Never disclose raw token values or digests in string conversion."""
        return self.__repr__()


def validate_opaque_token(raw_token: object) -> str:
    """Validate URL-safe opaque token type, character set, and length bounds.

    Rejects empty, whitespace-padded, non-ASCII, short (< 256-bit), and
    oversized inputs without echoing the rejected value.
    """
    if not isinstance(raw_token, str):
        raise TokenFormatError("Authentication token must be a string.")
    length = len(raw_token)
    if length < OPAQUE_TOKEN_MIN_LENGTH or length > OPAQUE_TOKEN_MAX_LENGTH:
        raise TokenFormatError("Authentication token length is invalid.")
    if not _URLSAFE_TOKEN_RE.fullmatch(raw_token):
        raise TokenFormatError("Authentication token format is invalid.")
    return raw_token


def is_valid_token_digest(digest: object) -> bool:
    """Return True if ``digest`` is a valid 64-character lowercase SHA-256 hex string."""
    return isinstance(digest, str) and bool(_SHA256_HEX_RE.fullmatch(digest))


def compute_token_digest(raw_token: str) -> str:
    """Validate an opaque token and return its 64-char lowercase SHA-256 hex digest."""
    validated = validate_opaque_token(raw_token)
    return hashlib.sha256(validated.encode("ascii")).hexdigest()


def constant_time_equals(left: str, right: str) -> bool:
    """Compare two strings in constant time using ``hmac.compare_digest``."""
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _generate_opaque_token() -> str:
    """Generate a 256-bit cryptographically random URL-safe token (43 chars)."""
    return secrets.token_urlsafe(OPAQUE_TOKEN_ENTROPY_BYTES)


def generate_session_token() -> IssuedToken:
    """Generate a brand-new 256-bit opaque full session token and SHA-256 digest."""
    raw = _generate_opaque_token()
    return IssuedToken(
        kind=TokenKind.SESSION,
        raw_token=raw,
        digest=compute_token_digest(raw),
    )


def digest_session_token(raw_token: str) -> str:
    """Validate a raw session token and compute its SHA-256 lookup digest."""
    return compute_token_digest(raw_token)


def generate_challenge_token() -> IssuedToken:
    """Generate a brand-new 256-bit opaque MFA challenge token and SHA-256 digest."""
    raw = _generate_opaque_token()
    return IssuedToken(
        kind=TokenKind.CHALLENGE,
        raw_token=raw,
        digest=compute_token_digest(raw),
    )


def digest_challenge_token(raw_token: str) -> str:
    """Validate a raw MFA challenge token and compute its SHA-256 lookup digest."""
    return compute_token_digest(raw_token)


def generate_session_csrf_token() -> str:
    """Generate a 256-bit CSPRNG per-session synchronizer CSRF token."""
    return _generate_opaque_token()


def validate_session_csrf_token(token: object) -> str:
    """Validate a session-bound synchronizer CSRF token format and bounds."""
    return validate_opaque_token(token)


def verify_session_csrf_token(provided_token: object, expected_token: str) -> bool:
    """Compare a provided CSRF token against a stored session token in constant time."""
    if not isinstance(provided_token, str) or not isinstance(expected_token, str):
        return False
    try:
        validated_provided = validate_session_csrf_token(provided_token)
        validated_expected = validate_session_csrf_token(expected_token)
    except TokenFormatError:
        return False
    return constant_time_equals(validated_provided, validated_expected)
