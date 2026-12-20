"""RFC 6238 TOTP and single-use recovery code cryptographic primitives.

Design guarantees:
- Pure Python standard-library RFC 6238 TOTP implementation compatible with
  Google Authenticator, Authy, 1Password, and Apple Passwords (SHA1 default,
  6 digits, 30-second period, ±1 step documented clock-skew tolerance).
- Returns exact matched time-step integers to support monotonic
  ``last_used_step`` replay prevention under database row locks.
- Generates 80-bit CSPRNG single-use recovery codes (16 unambiguous Base32
  characters formatted ``XXXX-XXXX-XXXX-XXXX``) stored exclusively as keyed
  HMAC-SHA256 digests using ``AUTH_HASH_PEPPER``.
- Redacts all secrets, provisioning URIs, recovery codes, and digests from
  representations and error messages.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import hmac
import secrets
import struct
from urllib.parse import quote

from app.core.config import AUTH_HASH_PEPPER_MIN_BYTES, TOTP_DEFAULT_ISSUER
from app.models.auth_totp_credential import TotpAlgorithm

TOTP_DEFAULT_SECRET_BYTES = 20  # 160 bits (RFC 4226 / Google Authenticator standard)
TOTP_MIN_SECRET_BYTES = 16  # 128 bits minimum
TOTP_MAX_SECRET_BYTES = 64
TOTP_DEFAULT_DIGITS = 6
TOTP_ALLOWED_DIGITS: frozenset[int] = frozenset({6, 8})
TOTP_PERIOD_SECONDS = 30
TOTP_DEFAULT_VALID_WINDOW = 1  # ±1 step (±30s clock skew tolerance)
TOTP_MAX_VALID_WINDOW = 2

# Unambiguous 32-character alphabet (5 bits/char; excludes 0/O/1/I).
RECOVERY_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_RECOVERY_ALPHABET_SET: frozenset[str] = frozenset(RECOVERY_CODE_ALPHABET)
RECOVERY_CODE_GROUPS = 4
RECOVERY_CODE_GROUP_LEN = 4
RECOVERY_CODE_RAW_LENGTH = RECOVERY_CODE_GROUPS * RECOVERY_CODE_GROUP_LEN  # 16 chars = 80 bits
RECOVERY_CODE_DEFAULT_COUNT = 10
RECOVERY_CODE_MAX_INPUT_LENGTH = 64
_RECOVERY_DIGEST_DOMAIN = b"viralflow:recovery-code:v1:"

_HASH_DIGEST_BY_ALGORITHM = {
    TotpAlgorithm.SHA1: hashlib.sha1,
    TotpAlgorithm.SHA256: hashlib.sha256,
    TotpAlgorithm.SHA512: hashlib.sha512,
}


def generate_totp_secret(num_bytes: int = TOTP_DEFAULT_SECRET_BYTES) -> str:
    """Generate a CSPRNG Base32-encoded TOTP secret (default 160 bits, unpadded)."""
    if (
        isinstance(num_bytes, bool)
        or not isinstance(num_bytes, int)
        or not (TOTP_MIN_SECRET_BYTES <= num_bytes <= TOTP_MAX_SECRET_BYTES)
    ):
        raise ValueError(
            f"num_bytes must be an integer between {TOTP_MIN_SECRET_BYTES} and "
            f"{TOTP_MAX_SECRET_BYTES}."
        )
    raw = secrets.token_bytes(num_bytes)
    return base64.b32encode(raw).decode("ascii").rstrip("=")


def decode_totp_secret(secret_b32: str) -> bytes:
    """Decode and validate an uppercase/unpadded Base32 TOTP secret without echoing it."""
    if not isinstance(secret_b32, str):
        raise ValueError("TOTP secret must be a Base32 string.")
    compact = "".join(secret_b32.split()).upper()
    if not compact:
        raise ValueError("TOTP secret must not be empty.")
    remainder = len(compact) % 8
    if remainder in (1, 3, 6):
        raise ValueError("TOTP secret is not valid Base32.")
    padded = compact + ("=" * ((8 - remainder) % 8))
    try:
        raw = base64.b32decode(padded.encode("ascii"), casefold=False)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise ValueError("TOTP secret is not valid Base32.") from None
    if len(raw) < TOTP_MIN_SECRET_BYTES:
        raise ValueError(
            f"TOTP secret must contain at least {TOTP_MIN_SECRET_BYTES} bytes of entropy."
        )
    return raw


def _resolve_algorithm(algorithm: TotpAlgorithm | str) -> TotpAlgorithm:
    if isinstance(algorithm, TotpAlgorithm):
        return algorithm
    if isinstance(algorithm, str):
        try:
            return TotpAlgorithm(algorithm.strip().upper())
        except ValueError:
            pass
    raise ValueError("Unsupported TOTP algorithm.")


def _validate_totp_params(
    *,
    digits: int,
    period_seconds: int,
    algorithm: TotpAlgorithm | str,
) -> TotpAlgorithm:
    if isinstance(digits, bool) or digits not in TOTP_ALLOWED_DIGITS:
        raise ValueError("TOTP digits must be 6 or 8.")
    if isinstance(period_seconds, bool) or period_seconds != TOTP_PERIOD_SECONDS:
        raise ValueError(f"TOTP period_seconds must be {TOTP_PERIOD_SECONDS}.")
    return _resolve_algorithm(algorithm)


def totp_time_step(
    timestamp: datetime,
    *,
    period_seconds: int = TOTP_PERIOD_SECONDS,
) -> int:
    """Convert a timezone-aware UTC datetime into its RFC 6238 integer time step."""
    if (
        not isinstance(timestamp, datetime)
        or timestamp.tzinfo is None
        or timestamp.utcoffset() is None
    ):
        raise ValueError("Timestamp must be timezone-aware UTC.")
    if isinstance(period_seconds, bool) or period_seconds != TOTP_PERIOD_SECONDS:
        raise ValueError(f"TOTP period_seconds must be {TOTP_PERIOD_SECONDS}.")
    epoch_seconds = int(timestamp.astimezone(UTC).timestamp())
    if epoch_seconds < 0:
        raise ValueError("Timestamp must not precede Unix epoch.")
    return epoch_seconds // period_seconds


def generate_totp_code(
    secret_b32: str,
    *,
    step: int,
    digits: int = TOTP_DEFAULT_DIGITS,
    algorithm: TotpAlgorithm | str = TotpAlgorithm.SHA1,
) -> str:
    """Compute an RFC 6238 TOTP code for a specific integer time step."""
    if isinstance(step, bool) or not isinstance(step, int) or step < 0:
        raise ValueError("TOTP time step must be a non-negative integer.")
    resolved_algo = _validate_totp_params(
        digits=digits,
        period_seconds=TOTP_PERIOD_SECONDS,
        algorithm=algorithm,
    )
    key = decode_totp_secret(secret_b32)
    counter_bytes = struct.pack(">Q", step)
    digest = hmac.new(key, counter_bytes, _HASH_DIGEST_BY_ALGORITHM[resolved_algo]).digest()
    offset = digest[-1] & 0x0F
    truncated = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    otp = truncated % (10**digits)
    return f"{otp:0{digits}d}"


def normalize_totp_code(
    raw_code: str,
    *,
    digits: int = TOTP_DEFAULT_DIGITS,
) -> str | None:
    """Validate and normalize a submitted TOTP code; return None if malformed."""
    if isinstance(digits, bool) or digits not in TOTP_ALLOWED_DIGITS:
        raise ValueError("TOTP digits must be 6 or 8.")
    if not isinstance(raw_code, str) or len(raw_code) > 32:
        return None
    cleaned = raw_code.strip().replace(" ", "")
    if len(cleaned) != digits or not cleaned.isascii() or not cleaned.isdigit():
        return None
    return cleaned


def verify_totp_code(
    secret_b32: str,
    code: str,
    *,
    now: datetime,
    digits: int = TOTP_DEFAULT_DIGITS,
    period_seconds: int = TOTP_PERIOD_SECONDS,
    algorithm: TotpAlgorithm | str = TotpAlgorithm.SHA1,
    valid_window: int = TOTP_DEFAULT_VALID_WINDOW,
    last_used_step: int | None = None,
) -> int | None:
    """Verify an RFC 6238 TOTP code with ±valid_window skew and replay protection.

    Evaluates every candidate step in ``[current_step - valid_window ..
    current_step + valid_window]`` using constant-time comparison and rejects
    any match at or before ``last_used_step``. Returns the matched integer step
    on success, or ``None`` if invalid or replayed.
    """
    resolved_algo = _validate_totp_params(
        digits=digits,
        period_seconds=period_seconds,
        algorithm=algorithm,
    )
    if (
        isinstance(valid_window, bool)
        or not isinstance(valid_window, int)
        or not (0 <= valid_window <= TOTP_MAX_VALID_WINDOW)
    ):
        raise ValueError(
            f"valid_window must be an integer between 0 and {TOTP_MAX_VALID_WINDOW}."
        )
    if last_used_step is not None and (
        isinstance(last_used_step, bool)
        or not isinstance(last_used_step, int)
        or last_used_step < 0
    ):
        raise ValueError("last_used_step must be a non-negative integer or None.")

    normalized_code = normalize_totp_code(code, digits=digits)
    if normalized_code is None:
        return None

    current_step = totp_time_step(now, period_seconds=period_seconds)
    min_step = max(0, current_step - valid_window)
    max_step = current_step + valid_window

    matched_step: int | None = None
    for candidate_step in range(min_step, max_step + 1):
        expected = generate_totp_code(
            secret_b32,
            step=candidate_step,
            digits=digits,
            algorithm=resolved_algo,
        )
        if hmac.compare_digest(expected, normalized_code):
            matched_step = candidate_step

    if matched_step is None:
        return None
    if last_used_step is not None and matched_step <= last_used_step:
        return None
    return matched_step


def build_otpauth_uri(
    *,
    secret_b32: str,
    account_email: str,
    issuer: str = TOTP_DEFAULT_ISSUER,
    algorithm: TotpAlgorithm | str = TotpAlgorithm.SHA1,
    digits: int = TOTP_DEFAULT_DIGITS,
    period_seconds: int = TOTP_PERIOD_SECONDS,
) -> str:
    """Build a Google Authenticator compatible ``otpauth://totp/...`` URI."""
    resolved_algo = _validate_totp_params(
        digits=digits,
        period_seconds=period_seconds,
        algorithm=algorithm,
    )
    decode_totp_secret(secret_b32)
    clean_secret = "".join(secret_b32.split()).upper().rstrip("=")

    clean_issuer = issuer.strip() if isinstance(issuer, str) else ""
    if not clean_issuer or ":" in clean_issuer:
        raise ValueError("TOTP issuer must be non-empty and must not contain ':'.")

    clean_account = account_email.strip() if isinstance(account_email, str) else ""
    if not clean_account or any(ord(ch) < 32 or ord(ch) == 127 for ch in clean_account):
        raise ValueError("Account identifier for otpauth URI is invalid.")

    encoded_issuer = quote(clean_issuer, safe="")
    encoded_account = quote(clean_account, safe="")
    return (
        f"otpauth://totp/{encoded_issuer}:{encoded_account}"
        f"?secret={clean_secret}"
        f"&issuer={encoded_issuer}"
        f"&algorithm={resolved_algo.value}"
        f"&digits={digits}"
        f"&period={period_seconds}"
    )


def _validate_pepper(pepper: bytes) -> bytes:
    if not isinstance(pepper, bytes) or len(pepper) < AUTH_HASH_PEPPER_MIN_BYTES:
        raise ValueError(
            f"Recovery code HMAC pepper must be at least {AUTH_HASH_PEPPER_MIN_BYTES} bytes."
        )
    return pepper


def normalize_recovery_code(raw_code: str) -> str | None:
    """Normalize a user-entered recovery code into canonical 16-char form, or None."""
    if not isinstance(raw_code, str) or len(raw_code) > RECOVERY_CODE_MAX_INPUT_LENGTH:
        return None
    compact = raw_code.strip().replace("-", "").replace(" ", "").upper()
    if len(compact) != RECOVERY_CODE_RAW_LENGTH:
        return None
    if not all(ch in _RECOVERY_ALPHABET_SET for ch in compact):
        return None
    return compact


def format_recovery_code(canonical_code: str) -> str:
    """Format a 16-character canonical recovery code as ``XXXX-XXXX-XXXX-XXXX``."""
    return "-".join(
        canonical_code[idx : idx + RECOVERY_CODE_GROUP_LEN]
        for idx in range(0, RECOVERY_CODE_RAW_LENGTH, RECOVERY_CODE_GROUP_LEN)
    )


def digest_recovery_code(raw_code: str, *, pepper: bytes) -> str | None:
    """Compute a keyed HMAC-SHA256 hex digest for a recovery code, or None if malformed."""
    validated_pepper = _validate_pepper(pepper)
    canonical = normalize_recovery_code(raw_code)
    if canonical is None:
        return None
    return hmac.new(
        validated_pepper,
        _RECOVERY_DIGEST_DOMAIN + canonical.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class GeneratedRecoveryCode:
    """One newly generated recovery code paired with its keyed HMAC-SHA256 digest."""

    plaintext_code: str
    code_digest: str

    def __repr__(self) -> str:
        return "<GeneratedRecoveryCode redacted=True>"

    def __str__(self) -> str:
        return self.__repr__()


def generate_recovery_codes(
    *,
    pepper: bytes,
    count: int = RECOVERY_CODE_DEFAULT_COUNT,
) -> list[GeneratedRecoveryCode]:
    """Generate ``count`` unique 80-bit CSPRNG single-use recovery codes and digests."""
    validated_pepper = _validate_pepper(pepper)
    if isinstance(count, bool) or not isinstance(count, int) or not (1 <= count <= 20):
        raise ValueError("Recovery code count must be an integer between 1 and 20.")

    generated: list[GeneratedRecoveryCode] = []
    seen_digests: set[str] = set()
    while len(generated) < count:
        canonical = "".join(
            secrets.choice(RECOVERY_CODE_ALPHABET)
            for _ in range(RECOVERY_CODE_RAW_LENGTH)
        )
        formatted = format_recovery_code(canonical)
        digest = digest_recovery_code(formatted, pepper=validated_pepper)
        assert digest is not None
        if digest in seen_digests:
            continue
        seen_digests.add(digest)
        generated.append(
            GeneratedRecoveryCode(plaintext_code=formatted, code_digest=digest)
        )
    return generated
