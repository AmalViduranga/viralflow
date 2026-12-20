"""Authenticated encryption (AES-256-GCM) and versioned keyring for TOTP secrets.

Design guarantees:
- Uses ``cryptography.hazmat.primitives.ciphers.aead.AESGCM`` (256-bit keys,
  96-bit CSPRNG nonces per encryption, 128-bit authentication tags).
- Binds both ``user_id`` and ``key_version`` as Associated Authenticated Data
  (AAD) so ciphertexts cannot be transplanted across users or key versions.
- Keys are loaded strictly from runtime environment configuration
  (``TOTP_ENCRYPTION_KEYS`` / ``TOTP_ACTIVE_KEY_VERSION``); no keys are ever
  hardcoded, auto-generated, or persisted to disk.
- All exceptions, representations, and validation errors redact key material,
  plaintext TOTP secrets, and ciphertexts.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass
import json
import re
import secrets
from typing import TYPE_CHECKING
import uuid

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.auth.exceptions import MfaConfigurationError, MfaEncryptionError

if TYPE_CHECKING:
    from app.core.config import Settings

TOTP_AES_KEY_BYTES = 32
TOTP_GCM_NONCE_BYTES = 12
TOTP_GCM_TAG_BYTES = 16
TOTP_ENVELOPE_PREFIX = "aes256gcm:v1:"
_KEY_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")


def validate_key_version(key_version: str) -> str:
    """Validate and normalize a TOTP encryption key version identifier."""
    if not isinstance(key_version, str):
        raise ValueError("TOTP key version must be a string.")
    cleaned = key_version.strip()
    if not cleaned or not _KEY_VERSION_RE.fullmatch(cleaned):
        raise ValueError(
            "TOTP key version must be 1-32 characters matching [A-Za-z0-9._-] "
            "and starting with an alphanumeric character."
        )
    return cleaned


def decode_aes256_key(encoded_key: str) -> bytes:
    """Decode a base64 or base64url 32-byte AES-256 key without leaking input."""
    if not isinstance(encoded_key, str):
        raise ValueError("TOTP encryption key must be a base64-encoded string.")
    candidate = encoded_key.strip()
    if not candidate:
        raise ValueError("TOTP encryption key must not be blank.")

    # Normalize standard or URL-safe base64 and restore omitted padding safely.
    normalized = candidate.replace("-", "+").replace("_", "/")
    remainder = len(normalized) % 4
    if remainder == 1:
        raise ValueError("TOTP encryption key is not valid base64.")
    if remainder:
        normalized += "=" * (4 - remainder)

    try:
        raw = base64.b64decode(normalized.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise ValueError("TOTP encryption key is not valid base64.") from None

    if len(raw) != TOTP_AES_KEY_BYTES:
        raise ValueError(
            f"Each TOTP encryption key must decode to exactly {TOTP_AES_KEY_BYTES} bytes (256 bits)."
        )
    return raw


def parse_totp_encryption_keys(raw_keyring: str) -> dict[str, bytes]:
    """Parse ``TOTP_ENCRYPTION_KEYS`` from ``v1:<b64>,v2:<b64>`` or JSON object.

    Validation errors deliberately omit raw key material so secrets are never
    leaked via startup logs or Pydantic validation errors.
    """
    if not isinstance(raw_keyring, str) or not raw_keyring.strip():
        raise ValueError("TOTP_ENCRYPTION_KEYS must not be empty.")

    stripped = raw_keyring.strip()
    parsed: dict[str, bytes] = {}

    if stripped.startswith("{"):
        try:
            loaded = json.loads(stripped)
        except json.JSONDecodeError:
            raise ValueError(
                "TOTP_ENCRYPTION_KEYS JSON format is invalid."
            ) from None
        if not isinstance(loaded, dict) or not loaded:
            raise ValueError(
                "TOTP_ENCRYPTION_KEYS JSON must be a non-empty object mapping "
                "key_version to a base64-encoded 32-byte key."
            )
        for raw_ver, raw_key in loaded.items():
            if not isinstance(raw_ver, str) or not isinstance(raw_key, str):
                raise ValueError(
                    "TOTP_ENCRYPTION_KEYS JSON entries must map string versions to string keys."
                )
            version = validate_key_version(raw_ver)
            if version in parsed:
                raise ValueError(
                    f"Duplicate TOTP encryption key version '{version}'."
                )
            parsed[version] = decode_aes256_key(raw_key)
        return parsed

    entries = [part.strip() for part in stripped.split(",") if part.strip()]
    if not entries:
        raise ValueError("TOTP_ENCRYPTION_KEYS must define at least one versioned key.")

    for entry in entries:
        if ":" not in entry:
            raise ValueError(
                "Each TOTP_ENCRYPTION_KEYS entry must use 'version:base64_key' format."
            )
        raw_ver, raw_key = entry.split(":", 1)
        version = validate_key_version(raw_ver)
        if version in parsed:
            raise ValueError(f"Duplicate TOTP encryption key version '{version}'.")
        parsed[version] = decode_aes256_key(raw_key)

    return parsed


def _build_aad(*, user_id: uuid.UUID, key_version: str) -> bytes:
    """Build deterministic AAD binding ciphertext to user identity and key version."""
    return f"viralflow:totp:v1:{user_id}:{key_version}".encode("utf-8")


@dataclass(frozen=True, slots=True)
class EncryptedTotpSecret:
    """Versioned AEAD ciphertext envelope for ``auth_totp_credentials``."""

    ciphertext: str
    key_version: str

    def __repr__(self) -> str:
        return f"<EncryptedTotpSecret key_version={self.key_version!r} redacted=True>"

    def __str__(self) -> str:
        return self.__repr__()


class TotpSecretEncryptor:
    """Versioned AES-256-GCM encryptor/decryptor for TOTP shared secrets."""

    def __init__(
        self,
        *,
        keys: Mapping[str, bytes],
        active_key_version: str,
    ) -> None:
        if not keys:
            raise MfaConfigurationError("At least one TOTP encryption key is required.")

        validated_keys: dict[str, bytes] = {}
        for raw_version, raw_key in keys.items():
            try:
                version = validate_key_version(raw_version)
            except ValueError as exc:
                raise MfaConfigurationError(str(exc)) from None
            if not isinstance(raw_key, bytes) or len(raw_key) != TOTP_AES_KEY_BYTES:
                raise MfaConfigurationError(
                    f"TOTP encryption key '{version}' must be exactly "
                    f"{TOTP_AES_KEY_BYTES} raw bytes."
                )
            validated_keys[version] = raw_key

        try:
            active_version = validate_key_version(active_key_version)
        except ValueError as exc:
            raise MfaConfigurationError(str(exc)) from None

        if active_version not in validated_keys:
            raise MfaConfigurationError(
                f"Active TOTP key version '{active_version}' is not present in keyring."
            )

        self._ciphers: dict[str, AESGCM] = {
            version: AESGCM(key_bytes) for version, key_bytes in validated_keys.items()
        }
        self._active_key_version = active_version

    @classmethod
    def from_settings(cls, settings: Settings) -> TotpSecretEncryptor:
        """Build encryptor from centralized ``Settings``, failing closed if unconfigured."""
        if (
            settings.totp_encryption_keys is None
            or settings.totp_active_key_version is None
        ):
            raise MfaConfigurationError(
                "TOTP encryption keyring is not configured in environment settings."
            )
        try:
            keys = parse_totp_encryption_keys(
                settings.totp_encryption_keys.get_secret_value()
            )
        except ValueError as exc:
            raise MfaConfigurationError(str(exc)) from None
        return cls(
            keys=keys,
            active_key_version=settings.totp_active_key_version,
        )

    @property
    def active_key_version(self) -> str:
        """Return the currently active key version used for new encryptions."""
        return self._active_key_version

    @property
    def available_key_versions(self) -> frozenset[str]:
        """Return the non-secret set of configured key version identifiers."""
        return frozenset(self._ciphers.keys())

    def encrypt_secret(
        self,
        plaintext_secret: str,
        *,
        user_id: uuid.UUID,
        key_version: str | None = None,
    ) -> EncryptedTotpSecret:
        """Encrypt a Base32 TOTP secret using AES-256-GCM bound to ``user_id``."""
        if not isinstance(plaintext_secret, str) or not plaintext_secret.strip():
            raise MfaEncryptionError("Cannot encrypt an empty TOTP secret.")
        if not isinstance(user_id, uuid.UUID):
            raise MfaEncryptionError("A valid administrator UUID is required for AAD.")

        chosen_version = (
            self._active_key_version
            if key_version is None
            else key_version.strip()
        )
        cipher = self._ciphers.get(chosen_version)
        if cipher is None:
            raise MfaEncryptionError("Requested TOTP encryption key version is unavailable.")

        nonce = secrets.token_bytes(TOTP_GCM_NONCE_BYTES)
        aad = _build_aad(user_id=user_id, key_version=chosen_version)
        try:
            ct_with_tag = cipher.encrypt(nonce, plaintext_secret.encode("utf-8"), aad)
        except Exception:
            raise MfaEncryptionError("Failed to encrypt TOTP secret.") from None

        encoded = base64.urlsafe_b64encode(nonce + ct_with_tag).decode("ascii")
        return EncryptedTotpSecret(
            ciphertext=f"{TOTP_ENVELOPE_PREFIX}{encoded}",
            key_version=chosen_version,
        )

    def decrypt_secret(
        self,
        ciphertext: str,
        *,
        user_id: uuid.UUID,
        key_version: str,
    ) -> str:
        """Authenticate and decrypt a stored TOTP ciphertext bound to ``user_id``."""
        if (
            not isinstance(ciphertext, str)
            or not ciphertext.startswith(TOTP_ENVELOPE_PREFIX)
            or not isinstance(user_id, uuid.UUID)
            or not isinstance(key_version, str)
        ):
            raise MfaEncryptionError("Stored TOTP credential could not be decrypted.")

        cipher = self._ciphers.get(key_version.strip())
        if cipher is None:
            raise MfaEncryptionError("Stored TOTP encryption key version is unavailable.")

        payload_b64 = ciphertext[len(TOTP_ENVELOPE_PREFIX) :]
        if not payload_b64:
            raise MfaEncryptionError("Stored TOTP credential could not be decrypted.")

        try:
            raw_payload = base64.urlsafe_b64decode(payload_b64.encode("ascii"))
        except (UnicodeEncodeError, binascii.Error, ValueError):
            raise MfaEncryptionError("Stored TOTP credential could not be decrypted.") from None

        min_len = TOTP_GCM_NONCE_BYTES + TOTP_GCM_TAG_BYTES + 1
        if len(raw_payload) < min_len:
            raise MfaEncryptionError("Stored TOTP credential could not be decrypted.")

        nonce = raw_payload[:TOTP_GCM_NONCE_BYTES]
        ct_with_tag = raw_payload[TOTP_GCM_NONCE_BYTES:]
        aad = _build_aad(user_id=user_id, key_version=key_version.strip())

        try:
            plaintext_bytes = cipher.decrypt(nonce, ct_with_tag, aad)
            plaintext = plaintext_bytes.decode("utf-8")
        except (InvalidTag, UnicodeDecodeError, ValueError):
            raise MfaEncryptionError("Stored TOTP credential could not be decrypted.") from None

        if not plaintext.strip():
            raise MfaEncryptionError("Stored TOTP credential could not be decrypted.")
        return plaintext

    def reencrypt_secret(
        self,
        ciphertext: str,
        *,
        user_id: uuid.UUID,
        current_key_version: str,
        target_key_version: str | None = None,
    ) -> EncryptedTotpSecret:
        """Decrypt under ``current_key_version`` and re-encrypt under target key version."""
        plaintext = self.decrypt_secret(
            ciphertext,
            user_id=user_id,
            key_version=current_key_version,
        )
        return self.encrypt_secret(
            plaintext,
            user_id=user_id,
            key_version=target_key_version,
        )

    def __repr__(self) -> str:
        return (
            f"<TotpSecretEncryptor active_key_version={self._active_key_version!r} "
            f"key_count={len(self._ciphers)} redacted=True>"
        )

    def __str__(self) -> str:
        return self.__repr__()
