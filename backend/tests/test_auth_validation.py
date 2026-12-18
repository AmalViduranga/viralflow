"""Offline tests for password policy and email normalization/validation."""

from __future__ import annotations

import pytest

from app.auth.passwords import PasswordHashingService
from app.auth.validation import (
    PASSWORD_MAX_LENGTH,
    PASSWORD_MIN_LENGTH,
    EmailValidationError,
    PasswordValidationError,
    normalize_and_validate_email,
    validate_password,
    validate_password_confirmation,
)


def test_password_minimum_and_maximum_length_boundaries() -> None:
    """Passwords enforce exact 14..128 character inclusive length boundaries."""
    with pytest.raises(PasswordValidationError, match="at least 14"):
        validate_password("amber-fox-123")  # 13 chars

    exact_min = "amber-fox-1234"  # 14 chars
    assert len(exact_min) == PASSWORD_MIN_LENGTH
    validate_password(exact_min)

    exact_max = ("cobalt-meadow-79-" * 8)[:PASSWORD_MAX_LENGTH]
    assert len(exact_max) == PASSWORD_MAX_LENGTH
    validate_password(exact_max)

    over_max = exact_max + "z"
    assert len(over_max) == PASSWORD_MAX_LENGTH + 1
    with pytest.raises(PasswordValidationError, match="must not exceed 128"):
        validate_password(over_max)


@pytest.mark.parametrize(
    "blank_password",
    [
        "",
        " ",
        "              ",
        "\t\n\r              \t",
    ],
)
def test_empty_and_whitespace_only_passwords_are_rejected(blank_password: str) -> None:
    """Empty and whitespace-only passwords fail validation cleanly."""
    with pytest.raises(PasswordValidationError, match="empty or contain only whitespace"):
        validate_password(blank_password)


@pytest.mark.parametrize(
    "valid_passphrase",
    [
        "solar eclipse telescope harbor",  # lowercase + spaces, no digits/symbols
        "  leading and trailing spaces ok  ",  # surrounding spaces preserved
        "日本語のパスワードはとても安全です",  # full Unicode (17 chars)
        "café naïve résumé aurora 🌊✨",  # accented Unicode + emoji
        "日本語のパスワードabc123",  # mixed Unicode + short ASCII tail
    ],
)
def test_unicode_and_space_passphrases_are_accepted_without_composition_quotas(
    valid_passphrase: str,
) -> None:
    """NIST SP 800-63B passphrases with spaces or Unicode require no arbitrary character quotas."""
    validate_password(valid_passphrase, email="admin@example.invalid")


def test_password_is_never_silently_trimmed_or_transformed() -> None:
    """Leading/trailing whitespace and Unicode are preserved verbatim through hashing."""
    raw_password = "  velvet-monsoon-42-harbor  "
    validate_password(raw_password)

    hasher = PasswordHashingService()
    encoded = hasher.hash_password(raw_password)

    assert hasher.verify_password(raw_password, encoded) is True
    assert hasher.verify_password(raw_password.strip(), encoded) is False


@pytest.mark.parametrize(
    "weak_password",
    [
        "password123456",
        "Password12345678!",
        "P@ssw0rd2026!!",
        "correct horse battery staple",
        "Correct-Horse-Battery-Staple",
        "12345678901234",
        "98765432109876",
        "abcdefghijklmn",
        "qwertyuiopasdf",
        "1qaz2wsx3edc4rfv",
        "aaaaaaaaaaaaaa",
        "ababababababab",
        "abcabcabcabcab",
        "administrator123",
        "Administrator_2026!",
        "viralflowadmin",
        "ViralFlow-2026!!",
        "twistloop12345",
        "TwistLoop_2026!",
    ],
)
def test_common_and_weak_passwords_are_rejected_offline(weak_password: str) -> None:
    """Known weak passwords, keyboard walks, repetitions, and app defaults are rejected."""
    with pytest.raises(PasswordValidationError, match="too common or predictable"):
        validate_password(weak_password)


def test_password_reusing_administrator_email_is_rejected() -> None:
    """Passwords matching or containing the administrator email address are rejected."""
    admin_email = "operator.twistloop@example.invalid"

    with pytest.raises(PasswordValidationError, match="too common or predictable"):
        validate_password("operator.twistloop@example.invalid", email=admin_email)

    with pytest.raises(PasswordValidationError, match="too common or predictable"):
        validate_password("Operator.Twistloop", email=admin_email)


def test_password_confirmation_checks_exact_match() -> None:
    """Confirmation requires exact byte-for-byte match without trimming."""
    pw = "  velvet-monsoon-42-harbor  "
    validate_password_confirmation(pw, pw)

    with pytest.raises(PasswordValidationError, match="does not match"):
        validate_password_confirmation(pw, pw.strip())

    with pytest.raises(PasswordValidationError, match="does not match"):
        validate_password_confirmation(pw, "different-passphrase-14")


def test_validation_errors_never_expose_submitted_password() -> None:
    """Validation exceptions never include the plaintext password in their messages."""
    secret_short = "S3cr3tSh0rt!"
    with pytest.raises(PasswordValidationError) as short_exc:
        validate_password(secret_short)
    assert secret_short not in str(short_exc.value)

    secret_weak = "Password123456789!"
    with pytest.raises(PasswordValidationError) as weak_exc:
        validate_password(secret_weak)
    assert secret_weak not in str(weak_exc.value)

    secret_confirm_a = "AlphaSecretConfirm-111!"
    secret_confirm_b = "BravoSecretConfirm-222!"
    with pytest.raises(PasswordValidationError) as confirm_exc:
        validate_password_confirmation(secret_confirm_a, secret_confirm_b)
    assert secret_confirm_a not in str(confirm_exc.value)
    assert secret_confirm_b not in str(confirm_exc.value)


@pytest.mark.parametrize(
    ("raw_email", "expected"),
    [
        ("admin@example.invalid", "admin@example.invalid"),
        ("  Admin@Example.INVALID  ", "admin@example.invalid"),
        ("\tOperator.Name+ops@Sub.Example.Org\n", "operator.name+ops@sub.example.org"),
    ],
)
def test_email_normalization_strips_whitespace_and_lowercases(
    raw_email: str,
    expected: str,
) -> None:
    """Valid emails are stripped and lowercased to match ux_users_email_lower."""
    assert normalize_and_validate_email(raw_email) == expected


@pytest.mark.parametrize(
    "invalid_email",
    [
        "",
        "   ",
        "not-an-email",
        "@example.invalid",
        "admin@",
        "admin@localhost",
        "admin@.example.invalid",
        "admin@example.invalid.",
        "admin@example..invalid",
        ".admin@example.invalid",
        "admin.@example.invalid",
        "ad..min@example.invalid",
        "admin@exam ple.invalid",
        "ad min@example.invalid",
        "admin@example.c",
        "admin@one@example.invalid",
        "admin@-example.invalid",
        "admin@example-.invalid",
        "a" * 65 + "@example.invalid",
        "admin@" + "a" * 245 + ".invalid",
        "admin\n@example.invalid",
    ],
)
def test_invalid_emails_are_rejected(invalid_email: str) -> None:
    """Malformed, blank, and whitespace-containing email addresses are rejected."""
    with pytest.raises(EmailValidationError):
        normalize_and_validate_email(invalid_email)
