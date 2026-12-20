"""Offline email normalization and NIST SP 800-63B / OWASP password validation."""

from __future__ import annotations

import re
import secrets

PASSWORD_MIN_LENGTH = 14
PASSWORD_MAX_LENGTH = 128
EMAIL_MAX_LENGTH = 254
EMAIL_LOCAL_MAX_LENGTH = 64
EMAIL_DOMAIN_MAX_LENGTH = 253

_EMAIL_LOCAL_RE = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+$")
_EMAIL_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_EMAIL_TLD_RE = re.compile(r"^(?:[a-z]{2,}|xn--[a-z0-9-]{2,})$")
_SEPARATOR_RE = re.compile(r"[\s_\-.]+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_LEET_TABLE = str.maketrans(
    {
        "@": "a",
        "4": "a",
        "8": "b",
        "3": "e",
        "1": "i",
        "!": "i",
        "0": "o",
        "5": "s",
        "$": "s",
        "7": "t",
    }
)

# Curated offline denylist of common breached passwords, well-known passphrases,
# keyboard walks, and application-specific defaults (stored normalized without
# separators so variations like "correct horse battery staple" and
# "correct-horse-battery-staple" are both rejected without mutating user input).
_COMMON_WEAK_PASSWORDS: frozenset[str] = frozenset(
    {
        "12345678901234",
        "123456789012345",
        "1234567890123456",
        "1234567890qwerty",
        "1qaz2wsx3edc4rfv",
        "1q2w3e4r5t6y7u8i",
        "1q2w3e4r5t6y7u8i9o0p",
        "abcdefghijklmn",
        "abcdefghijklmno",
        "abcdefghijklmnop",
        "admin123456789",
        "admin1234567890",
        "adminadminadmin",
        "administrator1",
        "administrator123",
        "administrator1234",
        "administratorpassword",
        "asdfghjklqwerty",
        "asdfghjklzxcvbnm",
        "changeme123456",
        "changeme12345678",
        "correcthorsebatterystaple",
        "defaultpassword",
        "defaultpassword123",
        "iloveyou123456",
        "iloveyou12345678",
        "letmein1234567",
        "letmein12345678",
        "passphrase1234",
        "password123456",
        "password1234567",
        "password12345678",
        "password123456789",
        "password1234567890",
        "passwordpassword",
        "passwordpassword123",
        "qwerty12345678",
        "qwerty123456789",
        "qwertyuiop1234",
        "qwertyuiop123456",
        "qwertyuiopasdf",
        "qwertyuiopasdfgh",
        "qwertyuiopasdfghjkl",
        "supersecretpassword",
        "thisisapassword",
        "trustno1234567",
        "twistloop12345",
        "twistloopadmin",
        "twistlooppassword",
        "viralflow12345",
        "viralflowadmin",
        "viralflowpassword",
        "welcome1234567",
        "welcome12345678",
        "zxcvbnmasdfghjkl",
    }
)

# Common weak base roots that remain weak when padded solely with digits/symbols
# (for example, "Password1234567!" or "P@ssw0rd2026!!").
_COMMON_WEAK_ROOTS: frozenset[str] = frozenset(
    {
        "admin",
        "administrator",
        "changeme",
        "default",
        "dragon",
        "example",
        "football",
        "iloveyou",
        "letmein",
        "login",
        "master",
        "monkey",
        "passphrase",
        "password",
        "passwrd",
        "princess",
        "qwerty",
        "qwertyuiop",
        "root",
        "sample",
        "secret",
        "shadow",
        "sunshine",
        "superman",
        "test",
        "trustno",
        "twistloop",
        "viralflow",
        "welcome",
        "zxcvbnm",
    }
)

_KEYBOARD_SEQUENCES: tuple[str, ...] = (
    "01234567890123456789",
    "98765432109876543210",
    "abcdefghijklmnopqrstuvwxyz",
    "zyxwvutsrqponmlkjihgfedcba",
    "qwertyuiopasdfghjklzxcvbnm",
    "mnbvcxzlkjhgfdsapoiuytrewq",
    "1qaz2wsx3edc4rfv5tgb6yhn7ujm8ik9ol0p",
)


class AuthValidationError(ValueError):
    """Base validation error for authentication inputs (never exposes secrets)."""


class EmailValidationError(AuthValidationError):
    """Raised when an administrator email address is invalid."""


class PasswordValidationError(AuthValidationError):
    """Raised when a password violates ViralFlow's password policy."""


def normalize_and_validate_email(raw_email: str) -> str:
    """Strip surrounding whitespace, lowercase, and validate an email address.

    Matches ViralFlow's database design (``ux_users_email_lower`` on
    ``lower(email)``) so stored and lookup values stay canonical.
    """
    if not isinstance(raw_email, str):
        raise EmailValidationError("Email address must be a valid string.")

    normalized = raw_email.strip().lower()
    if not normalized or len(normalized) > EMAIL_MAX_LENGTH:
        raise EmailValidationError("Enter a valid email address.")

    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in normalized):
        raise EmailValidationError("Enter a valid email address.")

    if normalized.count("@") != 1:
        raise EmailValidationError("Enter a valid email address.")

    local_part, domain = normalized.split("@", 1)
    if (
        not local_part
        or len(local_part) > EMAIL_LOCAL_MAX_LENGTH
        or local_part.startswith(".")
        or local_part.endswith(".")
        or ".." in local_part
        or not _EMAIL_LOCAL_RE.fullmatch(local_part)
    ):
        raise EmailValidationError("Enter a valid email address.")

    if (
        not domain
        or len(domain) > EMAIL_DOMAIN_MAX_LENGTH
        or "." not in domain
        or domain.startswith(".")
        or domain.endswith(".")
        or ".." in domain
    ):
        raise EmailValidationError("Enter a valid email address.")

    labels = domain.split(".")
    if any(not _EMAIL_LABEL_RE.fullmatch(label) for label in labels):
        raise EmailValidationError("Enter a valid email address.")

    if not _EMAIL_TLD_RE.fullmatch(labels[-1]):
        raise EmailValidationError("Enter a valid email address.")

    return normalized


def _is_short_repeated_pattern(folded: str) -> bool:
    """Return True if the password consists of a 1-4 character repeating cycle."""
    length = len(folded)
    for period in range(1, 5):
        pattern = folded[:period]
        if (pattern * ((length // period) + 1))[:length] == folded:
            return True
    return False


def _is_known_weak_password(password: str, normalized_email: str | None = None) -> bool:
    """Evaluate offline weak-password heuristics without modifying the password."""
    folded = password.casefold()
    stripped_folded = folded.strip()

    if len(set(stripped_folded)) < 4:
        return True

    if _is_short_repeated_pattern(stripped_folded):
        return True

    compact = _SEPARATOR_RE.sub("", stripped_folded)
    if compact in _COMMON_WEAK_PASSWORDS:
        return True

    if stripped_folded.isascii():
        alnum_only = _NON_ALNUM_RE.sub("", stripped_folded)
        if alnum_only in _COMMON_WEAK_PASSWORDS:
            return True

        if len(alnum_only) >= PASSWORD_MIN_LENGTH and any(
            alnum_only in seq for seq in _KEYBOARD_SEQUENCES
        ):
            return True

        # Detect single weak root words padded only with digits/symbols or basic leet.
        letters_only = re.sub(r"[^a-z]+", "", stripped_folded)
        if letters_only and letters_only in _COMMON_WEAK_ROOTS:
            return True

        leet_source = re.sub(r"^[\d\W_]+|[\d\W_]+$", "", stripped_folded)
        leet_letters = re.sub(r"[^a-z]+", "", leet_source.translate(_LEET_TABLE))
        if leet_letters and leet_letters in _COMMON_WEAK_ROOTS:
            return True
    else:
        letters_only = ""

    if normalized_email:
        email_folded = normalized_email.casefold()
        if email_folded in stripped_folded:
            return True
        local_part = email_folded.split("@", 1)[0]
        if len(local_part) >= 4 and stripped_folded == local_part:
            return True
        if stripped_folded.isascii():
            email_local_letters = re.sub(r"[^a-z]+", "", local_part)
            if (
                len(email_local_letters) >= 4
                and letters_only
                and letters_only == email_local_letters
            ):
                return True

    return False


def validate_password(password: str, *, email: str | None = None) -> None:
    """Validate a password against ViralFlow's approved administrator password policy.

    Aligned with NIST SP 800-63B-4 principles (full Unicode/space support, no
    arbitrary composition rules, no silent truncation/trimming, offline
    breached/context-word rejection) while applying ViralFlow's stricter
    project-specific 14–128 character length range (NIST SP 800-63B-4 requires
    at least 8 characters for MFA-protected accounts and 15 for single-factor
    accounts, with a maximum of at least 64 characters).

    Raises ``PasswordValidationError`` with a sanitized message that never
    contains the submitted password.
    """
    if not isinstance(password, str):
        raise PasswordValidationError("Password must be a valid string.")

    if not password or not password.strip():
        raise PasswordValidationError(
            "Password cannot be empty or contain only whitespace."
        )

    length = len(password)
    if length < PASSWORD_MIN_LENGTH:
        raise PasswordValidationError(
            f"Password must be at least {PASSWORD_MIN_LENGTH} characters long."
        )
    if length > PASSWORD_MAX_LENGTH:
        raise PasswordValidationError(
            f"Password must not exceed {PASSWORD_MAX_LENGTH} characters."
        )

    normalized_email = email.strip().lower() if isinstance(email, str) and email.strip() else None
    if _is_known_weak_password(password, normalized_email=normalized_email):
        raise PasswordValidationError(
            "Password is too common or predictable. Choose a stronger passphrase."
        )


def validate_password_confirmation(password: str, confirmation: str) -> None:
    """Verify password confirmation matches verbatim using constant-time comparison."""
    if not isinstance(password, str) or not isinstance(confirmation, str):
        raise PasswordValidationError("Password confirmation does not match.")
    if not secrets.compare_digest(
        password.encode("utf-8"),
        confirmation.encode("utf-8"),
    ):
        raise PasswordValidationError("Password confirmation does not match.")
