"""Offline behavioral and security tests for VF-013A MFA service foundation.

Covers:
- Environment-based TOTP keyring & pepper validation (Settings)
- AES-256-GCM authenticated encryption, AAD binding, tamper rejection, and rotation
- Official RFC 6238 Appendix B test vectors, Google Authenticator otpauth:// URIs,
  ±1 step clock skew tolerance, and monotonic last_used_step replay prevention
- Single-use 80-bit recovery code generation, keyed HMAC digests, consumption,
  reuse rejection, and strong-reauth regeneration
- Full transactional MfaService flows on isolated in-memory SQLite integrated
  with SessionService, rollback guarantees, and secret redaction
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
import logging
import sqlite3
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse
import uuid

from pydantic import ValidationError
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker

from app.auth.exceptions import (
    AuthStorageUnavailableError,
    InvalidChallengeError,
    InvalidCredentialsError,
    InvalidMfaCodeError,
    MfaAlreadyActiveError,
    MfaConfigurationError,
    MfaEncryptionError,
)
from app.auth.mfa_crypto import (
    TOTP_ENVELOPE_PREFIX,
    TotpSecretEncryptor,
    parse_totp_encryption_keys,
)
from app.auth.mfa_service import (
    AUDIT_ACTION_MFA_ENROLLED,
    AUDIT_ACTION_MFA_FAILED,
    AUDIT_ACTION_MFA_RESET_CLI,
    AUDIT_ACTION_RECOVERY_CODE_USED,
    AUDIT_ACTION_RECOVERY_CODES_REGENERATED,
    AUDIT_ACTION_TOTP_KEY_ROTATED,
    MfaService,
)
from app.auth.passwords import (
    Argon2ResourceGuard,
    PasswordHasherConfig,
    PasswordHashingService,
)
from app.auth.sessions import (
    AUDIT_ACTION_LOGIN_SUCCEEDED,
    SessionService,
)
from app.auth.tokens import generate_challenge_token
from app.auth.totp import (
    RECOVERY_CODE_DEFAULT_COUNT,
    build_otpauth_uri,
    digest_recovery_code,
    generate_recovery_codes,
    generate_totp_code,
    generate_totp_secret,
    normalize_recovery_code,
    totp_time_step,
    verify_totp_code,
)
from app.core.config import Settings
from app.models.audit_log import AuditLog
from app.models.auth_challenge import AuthChallenge, AuthChallengePurpose
from app.models.auth_recovery_code import AuthRecoveryCode
from app.models.auth_session import AuthSession, AuthSessionRevokeReason
from app.models.auth_totp_credential import (
    AuthTotpCredential,
    TotpAlgorithm,
    TotpCredentialStatus,
)
from app.models.user import User


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(_element: PG_UUID, _compiler: object, **_kw: object) -> str:
    return "CHAR(36)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_element: JSONB, _compiler: object, **_kw: object) -> str:
    return "JSON"


_BASE_NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
_SYNTHETIC_EMAIL = "admin@example.invalid"
_SYNTHETIC_PASSWORD = "Synthetic-MFA-Admin-Passphrase-9876!"
_KEY_V1_BYTES = b"\x11" * 32
_KEY_V2_BYTES = b"\x22" * 32
_KEY_V1_B64 = base64.b64encode(_KEY_V1_BYTES).decode("ascii")
_KEY_V2_B64 = base64.b64encode(_KEY_V2_BYTES).decode("ascii")
_PEPPER_STR = "synthetic-test-recovery-pepper-at-least-32-bytes-long!"
_PEPPER_BYTES = _PEPPER_STR.encode("utf-8")

_TEST_GUARD = Argon2ResourceGuard(max_concurrency=2, max_total_memory_kib=65536)
_TEST_HASHER = PasswordHashingService(
    config=PasswordHasherConfig(memory_cost_kib=19456, time_cost=2, parallelism=1),
    resource_guard=_TEST_GUARD,
)
_ADMIN_HASH = _TEST_HASHER.hash_password(_SYNTHETIC_PASSWORD)


@pytest.fixture()
def sqlite_db() -> Iterator[Session]:
    """Isolated in-memory SQLite session with auth tables and FK checks enabled."""
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_conn: sqlite3.Connection, _record: object) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: str(uuid.uuid4()))
        dbapi_conn.create_function(
            "now", 0, lambda: datetime.now(UTC).isoformat(sep=" ")
        )
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE users (
                id CHAR(36) PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                is_active BOOLEAN NOT NULL DEFAULT 1,
                last_login_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL
            )
            """
        )
        conn.exec_driver_sql("CREATE TABLE channels (id CHAR(36) PRIMARY KEY)")
        conn.exec_driver_sql(
            """
            CREATE TABLE auth_sessions (
                id CHAR(36) PRIMARY KEY,
                user_id CHAR(36) NOT NULL REFERENCES users(id),
                token_digest TEXT NOT NULL UNIQUE,
                csrf_token TEXT NOT NULL,
                device_label TEXT NOT NULL,
                ip_prefix TEXT,
                created_at TIMESTAMP NOT NULL,
                last_activity_at TIMESTAMP NOT NULL,
                idle_expires_at TIMESTAMP NOT NULL,
                absolute_expires_at TIMESTAMP NOT NULL,
                revoked_at TIMESTAMP,
                revoke_reason TEXT
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE auth_challenges (
                id CHAR(36) PRIMARY KEY,
                user_id CHAR(36) NOT NULL REFERENCES users(id),
                token_digest TEXT NOT NULL UNIQUE,
                purpose TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 5,
                device_label TEXT NOT NULL,
                ip_prefix TEXT,
                expires_at TIMESTAMP NOT NULL,
                consumed_at TIMESTAMP,
                revoked_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL,
                UNIQUE (user_id, id)
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE auth_totp_credentials (
                id CHAR(36) PRIMARY KEY,
                user_id CHAR(36) NOT NULL REFERENCES users(id),
                enrollment_challenge_id CHAR(36),
                secret_ciphertext TEXT NOT NULL,
                key_version TEXT NOT NULL,
                algorithm TEXT NOT NULL DEFAULT 'SHA1',
                digits INTEGER NOT NULL DEFAULT 6,
                period_seconds INTEGER NOT NULL DEFAULT 30,
                status TEXT NOT NULL DEFAULT 'pending',
                last_used_step BIGINT,
                confirmed_at TIMESTAMP,
                disabled_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                FOREIGN KEY (user_id, enrollment_challenge_id)
                    REFERENCES auth_challenges(user_id, id)
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE auth_recovery_codes (
                id CHAR(36) PRIMARY KEY,
                user_id CHAR(36) NOT NULL REFERENCES users(id),
                batch_id CHAR(36) NOT NULL,
                code_digest TEXT NOT NULL,
                used_at TIMESTAMP,
                revoked_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL,
                UNIQUE (user_id, code_digest)
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE audit_logs (
                id CHAR(36) PRIMARY KEY,
                actor_id CHAR(36) REFERENCES users(id),
                channel_id CHAR(36) REFERENCES channels(id),
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id CHAR(36),
                details JSON NOT NULL,
                created_at TIMESTAMP NOT NULL
            )
            """
        )

    factory = sessionmaker(
        bind=engine, class_=Session, autoflush=False, expire_on_commit=False
    )
    session = factory()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _make_mfa_service(*, include_v2: bool = False, active_version: str = "v1") -> MfaService:
    keys = {"v1": _KEY_V1_BYTES}
    if include_v2:
        keys["v2"] = _KEY_V2_BYTES
    encryptor = TotpSecretEncryptor(keys=keys, active_key_version=active_version)
    return MfaService(
        encryptor=encryptor,
        recovery_pepper=_PEPPER_BYTES,
        issuer="ViralFlow",
    )


def _seed_admin(db: Session, *, is_active: bool = True) -> User:
    admin = User(
        id=uuid.uuid4(),
        email=_SYNTHETIC_EMAIL,
        password_hash=_ADMIN_HASH,
        is_active=is_active,
        created_at=_BASE_NOW - timedelta(days=5),
        updated_at=_BASE_NOW - timedelta(days=5),
    )
    db.add(admin)
    db.commit()
    return admin


def _seed_challenge(
    db: Session,
    *,
    user_id: uuid.UUID,
    purpose: AuthChallengePurpose,
    now: datetime = _BASE_NOW,
    ttl_seconds: int = 300,
    max_attempts: int = 5,
    attempt_count: int = 0,
    revoked_at: datetime | None = None,
    consumed_at: datetime | None = None,
) -> tuple[AuthChallenge, str]:
    issued = generate_challenge_token()
    challenge = AuthChallenge(
        id=uuid.uuid4(),
        user_id=user_id,
        token_digest=issued.digest,
        purpose=purpose.value,
        attempt_count=attempt_count,
        max_attempts=max_attempts,
        device_label="Chrome on Windows",
        ip_prefix="203.0.113.0/24",
        expires_at=now + timedelta(seconds=ttl_seconds),
        consumed_at=consumed_at,
        revoked_at=revoked_at,
        created_at=now,
    )
    db.add(challenge)
    db.commit()
    return challenge, issued.raw_token


# ---------------------------------------------------------------------------
# 1. Settings & Keyring Configuration Tests
# ---------------------------------------------------------------------------


def test_settings_accept_comma_and_json_totp_keyrings_and_mask_secrets() -> None:
    s_comma = Settings(
        _env_file=None,
        TOTP_ENCRYPTION_KEYS=f"v1:{_KEY_V1_B64},v2:{_KEY_V2_B64}",
        TOTP_ACTIVE_KEY_VERSION="v2",
        AUTH_HASH_PEPPER=_PEPPER_STR,
    )
    svc = MfaService.from_settings(s_comma)
    assert svc.encryptor.active_key_version == "v2"
    assert svc.encryptor.available_key_versions == frozenset({"v1", "v2"})
    assert _KEY_V1_B64 not in repr(s_comma)
    assert _KEY_V2_B64 not in repr(s_comma)
    assert _PEPPER_STR not in repr(s_comma)
    assert _KEY_V1_B64 not in repr(svc)
    assert _PEPPER_STR not in repr(svc)

    s_json = Settings(
        _env_file=None,
        TOTP_ENCRYPTION_KEYS=f'{{"v1": "{_KEY_V1_B64}"}}',
        TOTP_ACTIVE_KEY_VERSION="v1",
        AUTH_HASH_PEPPER=_PEPPER_STR,
    )
    keys = parse_totp_encryption_keys(s_json.totp_encryption_keys.get_secret_value())  # type: ignore[union-attr]
    assert keys == {"v1": _KEY_V1_BYTES}


def test_settings_reject_invalid_mfa_keys_and_never_leak_secrets_in_errors() -> None:
    short_key = base64.b64encode(b"too-short-key").decode("ascii")
    short_pepper = "too-short-secret-pepper"

    # Short key rejected without echoing raw key.
    with pytest.raises(ValidationError) as exc_short:
        Settings(
            _env_file=None,
            TOTP_ENCRYPTION_KEYS=f"v1:{short_key}",
            TOTP_ACTIVE_KEY_VERSION="v1",
        )
    assert short_key not in str(exc_short.value)

    # Missing active key version rejected.
    with pytest.raises(ValidationError):
        Settings(_env_file=None, TOTP_ENCRYPTION_KEYS=f"v1:{_KEY_V1_B64}")

    # Active key version without keys rejected.
    with pytest.raises(ValidationError):
        Settings(_env_file=None, TOTP_ACTIVE_KEY_VERSION="v1")

    # Active key version absent from keyring rejected.
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            TOTP_ENCRYPTION_KEYS=f"v1:{_KEY_V1_B64}",
            TOTP_ACTIVE_KEY_VERSION="v9",
        )

    # Duplicate versions rejected.
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            TOTP_ENCRYPTION_KEYS=f"v1:{_KEY_V1_B64},v1:{_KEY_V2_B64}",
            TOTP_ACTIVE_KEY_VERSION="v1",
        )

    # Short pepper rejected without echoing raw pepper.
    with pytest.raises(ValidationError) as exc_pepper:
        Settings(_env_file=None, AUTH_HASH_PEPPER=short_pepper)
    assert short_pepper not in str(exc_pepper.value)

    # Colon in issuer rejected (breaks otpauth URI label parsing).
    with pytest.raises(ValidationError):
        Settings(_env_file=None, TOTP_ISSUER="Viral:Flow")


def test_mfa_service_from_settings_fails_closed_when_unconfigured() -> None:
    empty_settings = Settings(_env_file=None)
    with pytest.raises(MfaConfigurationError):
        TotpSecretEncryptor.from_settings(empty_settings)
    with pytest.raises(MfaConfigurationError):
        MfaService.from_settings(empty_settings)

    # Keyring set but pepper missing still fails closed.
    no_pepper = Settings(
        _env_file=None,
        TOTP_ENCRYPTION_KEYS=f"v1:{_KEY_V1_B64}",
        TOTP_ACTIVE_KEY_VERSION="v1",
    )
    with pytest.raises(MfaConfigurationError):
        MfaService.from_settings(no_pepper)


# ---------------------------------------------------------------------------
# 2. AES-256-GCM Encryption & Key Rotation Tests
# ---------------------------------------------------------------------------


def test_totp_aead_encryption_random_nonces_aad_binding_and_tamper_rejection() -> None:
    encryptor = TotpSecretEncryptor(
        keys={"v1": _KEY_V1_BYTES, "v2": _KEY_V2_BYTES},
        active_key_version="v1",
    )
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    secret = generate_totp_secret()

    enc_1 = encryptor.encrypt_secret(secret, user_id=user_a)
    enc_2 = encryptor.encrypt_secret(secret, user_id=user_a)
    assert enc_1.ciphertext.startswith(TOTP_ENVELOPE_PREFIX)
    assert enc_1.ciphertext != enc_2.ciphertext  # Fresh random 96-bit nonce per encryption
    assert secret not in enc_1.ciphertext
    assert secret not in repr(enc_1)
    assert enc_1.ciphertext not in repr(enc_1)

    assert encryptor.decrypt_secret(enc_1.ciphertext, user_id=user_a, key_version="v1") == secret

    # Wrong user_id AAD fails authentication.
    with pytest.raises(MfaEncryptionError):
        encryptor.decrypt_secret(enc_1.ciphertext, user_id=user_b, key_version="v1")

    # Wrong key_version fails authentication.
    with pytest.raises(MfaEncryptionError):
        encryptor.decrypt_secret(enc_1.ciphertext, user_id=user_a, key_version="v2")

    # Unknown key_version fails closed.
    with pytest.raises(MfaEncryptionError):
        encryptor.decrypt_secret(enc_1.ciphertext, user_id=user_a, key_version="v99")

    # Tampered ciphertext fails GCM tag verification without leaking secret.
    payload = bytearray(
        base64.urlsafe_b64decode(enc_1.ciphertext[len(TOTP_ENVELOPE_PREFIX) :])
    )
    payload[-1] ^= 0xFF
    tampered = TOTP_ENVELOPE_PREFIX + base64.urlsafe_b64encode(bytes(payload)).decode("ascii")
    with pytest.raises(MfaEncryptionError) as exc_tamper:
        encryptor.decrypt_secret(tampered, user_id=user_a, key_version="v1")
    assert secret not in str(exc_tamper.value)

    # Re-encrypt from v1 to v2 works and decrypts with v2-only encryptor.
    rotated = encryptor.reencrypt_secret(
        enc_1.ciphertext,
        user_id=user_a,
        current_key_version="v1",
        target_key_version="v2",
    )
    assert rotated.key_version == "v2"
    v2_only = TotpSecretEncryptor(keys={"v2": _KEY_V2_BYTES}, active_key_version="v2")
    assert v2_only.decrypt_secret(rotated.ciphertext, user_id=user_a, key_version="v2") == secret


# ---------------------------------------------------------------------------
# 3. RFC 6238 Test Vectors, Clock Skew, Replay & otpauth URI Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("timestamp_sec", "algorithm", "raw_seed", "expected_8digit"),
    [
        # Official RFC 6238 Appendix B test vectors (T0=0, X=30)
        (59, TotpAlgorithm.SHA1, b"12345678901234567890", "94287082"),
        (1111111109, TotpAlgorithm.SHA1, b"12345678901234567890", "07081804"),
        (1234567890, TotpAlgorithm.SHA1, b"12345678901234567890", "89005924"),
        (2000000000, TotpAlgorithm.SHA1, b"12345678901234567890", "69279037"),
        (
            59,
            TotpAlgorithm.SHA256,
            b"12345678901234567890123456789012",
            "46119246",
        ),
        (
            1234567890,
            TotpAlgorithm.SHA256,
            b"12345678901234567890123456789012",
            "91819424",
        ),
        (
            59,
            TotpAlgorithm.SHA512,
            b"1234567890123456789012345678901234567890123456789012345678901234",
            "90693936",
        ),
        (
            1234567890,
            TotpAlgorithm.SHA512,
            b"1234567890123456789012345678901234567890123456789012345678901234",
            "93441116",
        ),
    ],
)
def test_rfc6238_official_appendix_b_test_vectors(
    timestamp_sec: int,
    algorithm: TotpAlgorithm,
    raw_seed: bytes,
    expected_8digit: str,
) -> None:
    secret_b32 = base64.b32encode(raw_seed).decode("ascii").rstrip("=")
    ts = datetime.fromtimestamp(timestamp_sec, tz=UTC)
    step = totp_time_step(ts)
    assert (
        generate_totp_code(secret_b32, step=step, digits=8, algorithm=algorithm)
        == expected_8digit
    )


def test_totp_skew_window_replay_prevention_and_otpauth_uri() -> None:
    secret = generate_totp_secret()
    assert len(secret) == 32  # 20 bytes = 160 bits Base32 unpadded
    assert secret != generate_totp_secret()

    uri = build_otpauth_uri(
        secret_b32=secret,
        account_email=_SYNTHETIC_EMAIL,
        issuer="ViralFlow",
    )
    parsed = urlparse(uri)
    assert parsed.scheme == "otpauth"
    assert parsed.netloc == "totp"
    assert parsed.path == "/ViralFlow:admin%40example.invalid"
    params = parse_qs(parsed.query)
    assert params == {
        "secret": [secret],
        "issuer": ["ViralFlow"],
        "algorithm": ["SHA1"],
        "digits": ["6"],
        "period": ["30"],
    }

    current_step = totp_time_step(_BASE_NOW)
    code_prev2 = generate_totp_code(secret, step=current_step - 2)
    code_prev1 = generate_totp_code(secret, step=current_step - 1)
    code_curr = generate_totp_code(secret, step=current_step)
    code_next1 = generate_totp_code(secret, step=current_step + 1)
    code_next2 = generate_totp_code(secret, step=current_step + 2)

    # ±1 step accepted; ±2 rejected.
    assert verify_totp_code(secret, code_prev1, now=_BASE_NOW) == current_step - 1
    assert verify_totp_code(secret, code_curr, now=_BASE_NOW) == current_step
    assert verify_totp_code(secret, code_next1, now=_BASE_NOW) == current_step + 1
    assert verify_totp_code(secret, code_prev2, now=_BASE_NOW) is None
    assert verify_totp_code(secret, code_next2, now=_BASE_NOW) is None

    # Replay prevention: same or older step rejected when last_used_step == current_step.
    assert (
        verify_totp_code(secret, code_prev1, now=_BASE_NOW, last_used_step=current_step)
        is None
    )
    assert (
        verify_totp_code(secret, code_curr, now=_BASE_NOW, last_used_step=current_step)
        is None
    )
    assert (
        verify_totp_code(secret, code_next1, now=_BASE_NOW, last_used_step=current_step)
        == current_step + 1
    )

    # Malformed codes rejected safely.
    for bad in ("", "12345", "1234567", "abcdef", "12345a", "x" * 100):
        assert verify_totp_code(secret, bad, now=_BASE_NOW) is None


def test_recovery_code_generation_normalization_keyed_digest_and_redaction() -> None:
    codes = generate_recovery_codes(pepper=_PEPPER_BYTES)
    assert len(codes) == RECOVERY_CODE_DEFAULT_COUNT
    plaintexts = {c.plaintext_code for c in codes}
    digests = {c.code_digest for c in codes}
    assert len(plaintexts) == RECOVERY_CODE_DEFAULT_COUNT
    assert len(digests) == RECOVERY_CODE_DEFAULT_COUNT

    sample = codes[0]
    assert len(sample.code_digest) == 64
    assert sample.plaintext_code not in repr(sample)
    assert sample.code_digest not in repr(sample)

    # Normalization accepts lowercase and missing hyphens/spaces.
    compact = sample.plaintext_code.replace("-", "").lower()
    assert normalize_recovery_code(f"  {compact}  ") == compact.upper()
    assert digest_recovery_code(compact, pepper=_PEPPER_BYTES) == sample.code_digest

    # Different pepper produces distinct digest.
    other_pepper = b"different-synthetic-pepper-at-least-32-bytes-long!"
    assert digest_recovery_code(sample.plaintext_code, pepper=other_pepper) != sample.code_digest

    # Invalid/ambiguous characters rejected (0/O/1/I excluded from alphabet).
    for invalid in ("", "short", "0000-0000-0000-0000", "IIII-1111-OOOO-0000", "A" * 80):
        assert digest_recovery_code(invalid, pepper=_PEPPER_BYTES) is None


# ---------------------------------------------------------------------------
# 4. Transactional MfaService Flows (Enrollment, Verify, Replay, Recovery)
# ---------------------------------------------------------------------------


def test_enrollment_initiation_confirmation_and_session_promotion(
    sqlite_db: Session,
) -> None:
    admin = _seed_admin(sqlite_db)
    challenge, raw_challenge = _seed_challenge(
        sqlite_db, user_id=admin.id, purpose=AuthChallengePurpose.MFA_ENROLL
    )
    mfa_service = _make_mfa_service()
    session_service = SessionService()

    # Re-provisioning replaces prior pending row cleanly without unique conflicts.
    first_prov = mfa_service.start_enrollment(
        sqlite_db, raw_challenge_token=raw_challenge, now=_BASE_NOW
    )
    sqlite_db.commit()

    second_prov = mfa_service.start_enrollment(
        sqlite_db, raw_challenge_token=raw_challenge, now=_BASE_NOW + timedelta(seconds=5)
    )
    sqlite_db.commit()
    assert second_prov.credential_id != first_prov.credential_id
    assert second_prov.manual_entry_key != first_prov.manual_entry_key
    assert second_prov.manual_entry_key not in repr(second_prov)
    assert second_prov.otpauth_uri not in repr(second_prov)

    # Prior pending credential disabled; new pending credential bound to challenge.id; plaintext never in DB.
    first_row = sqlite_db.get(AuthTotpCredential, first_prov.credential_id)
    second_row = sqlite_db.get(AuthTotpCredential, second_prov.credential_id)
    assert first_row is not None and first_row.status == TotpCredentialStatus.DISABLED.value
    assert first_row.enrollment_challenge_id is None
    assert second_row is not None and second_row.status == TotpCredentialStatus.PENDING.value
    assert second_row.enrollment_challenge_id == challenge.id
    assert second_prov.manual_entry_key not in second_row.secret_ciphertext

    # Unrelated mfa_enroll challenge MUST NOT confirm pending enrollment (Threat T07).
    _, unrelated_raw = _seed_challenge(
        sqlite_db, user_id=admin.id, purpose=AuthChallengePurpose.MFA_ENROLL
    )
    valid_step = totp_time_step(_BASE_NOW + timedelta(seconds=10))
    valid_code = generate_totp_code(second_prov.manual_entry_key, step=valid_step)
    with pytest.raises(InvalidChallengeError):
        mfa_service.confirm_enrollment(
            sqlite_db,
            raw_challenge_token=unrelated_raw,
            totp_code=valid_code,
            session_service=session_service,
            now=_BASE_NOW + timedelta(seconds=10),
        )

    # Invalid code fails, increments attempt_count, logs auth.mfa_failed, leaves pending.
    with pytest.raises(InvalidMfaCodeError):
        mfa_service.confirm_enrollment(
            sqlite_db,
            raw_challenge_token=raw_challenge,
            totp_code="000000" if valid_code != "000000" else "999999",
            session_service=session_service,
            now=_BASE_NOW + timedelta(seconds=10),
        )
    sqlite_db.commit()
    sqlite_db.expire_all()
    assert sqlite_db.get(AuthChallenge, challenge.id).attempt_count == 1  # type: ignore[union-attr]
    assert sqlite_db.execute(select(AuthSession)).scalars().all() == []

    # Valid code activates TOTP, stores 10 hashed recovery codes, consumes challenge, creates full session.
    confirmed = mfa_service.confirm_enrollment(
        sqlite_db,
        raw_challenge_token=raw_challenge,
        totp_code=valid_code,
        session_service=session_service,
        client_ip="203.0.113.55",
        now=_BASE_NOW + timedelta(seconds=10),
    )
    sqlite_db.commit()

    assert confirmed.mfa_enabled is True
    assert len(confirmed.recovery_codes) == 10
    assert confirmed.recovery_codes[0] not in repr(confirmed)

    sqlite_db.expire_all()
    active_cred = sqlite_db.get(AuthTotpCredential, second_prov.credential_id)
    assert active_cred is not None
    assert active_cred.status == TotpCredentialStatus.ACTIVE.value
    assert active_cred.confirmed_at is not None
    assert active_cred.last_used_step == valid_step
    assert active_cred.enrollment_challenge_id is None

    consumed_challenge = sqlite_db.get(AuthChallenge, challenge.id)
    assert consumed_challenge is not None and consumed_challenge.consumed_at is not None

    stored_codes = sqlite_db.execute(select(AuthRecoveryCode)).scalars().all()
    assert len(stored_codes) == 10
    for stored in stored_codes:
        assert stored.code_digest not in confirmed.recovery_codes

    # Session created & valid.
    validated = session_service.validate_session(
        sqlite_db,
        raw_token=confirmed.created_session.raw_session_token,
        now=_BASE_NOW + timedelta(seconds=15),
    )
    assert validated.user_id == admin.id

    # Audit trail records mfa_failed, login_succeeded, and mfa_enrolled with zero secrets.
    audits = sqlite_db.execute(select(AuditLog)).scalars().all()
    actions = {a.action for a in audits}
    assert {
        AUDIT_ACTION_MFA_FAILED,
        AUDIT_ACTION_LOGIN_SUCCEEDED,
        AUDIT_ACTION_MFA_ENROLLED,
    }.issubset(actions)
    for audit in audits:
        serialized = str(audit.details)
        assert second_prov.manual_entry_key not in serialized
        for rc in confirmed.recovery_codes:
            assert rc not in serialized

    # Reusing the consumed challenge fails; starting enrollment again when active raises MfaAlreadyActiveError.
    with pytest.raises(InvalidChallengeError):
        mfa_service.confirm_enrollment(
            sqlite_db,
            raw_challenge_token=raw_challenge,
            totp_code=valid_code,
            session_service=session_service,
            now=_BASE_NOW + timedelta(seconds=15),
        )
    _, new_enroll_raw = _seed_challenge(
        sqlite_db, user_id=admin.id, purpose=AuthChallengePurpose.MFA_ENROLL
    )
    with pytest.raises(MfaAlreadyActiveError):
        mfa_service.start_enrollment(
            sqlite_db, raw_challenge_token=new_enroll_raw, now=_BASE_NOW + timedelta(seconds=20)
        )


def test_totp_verification_skew_replay_prevention_and_challenge_guards(
    sqlite_db: Session,
) -> None:
    admin = _seed_admin(sqlite_db)
    mfa_service = _make_mfa_service()
    session_service = SessionService()

    # Enroll active TOTP first.
    _, enroll_raw = _seed_challenge(
        sqlite_db, user_id=admin.id, purpose=AuthChallengePurpose.MFA_ENROLL
    )
    prov = mfa_service.start_enrollment(
        sqlite_db, raw_challenge_token=enroll_raw, now=_BASE_NOW
    )
    enroll_step = totp_time_step(_BASE_NOW)
    mfa_service.confirm_enrollment(
        sqlite_db,
        raw_challenge_token=enroll_raw,
        totp_code=generate_totp_code(prov.manual_entry_key, step=enroll_step),
        session_service=session_service,
        now=_BASE_NOW,
    )
    sqlite_db.commit()

    # Replay of the enrollment step on a new mfa_verify challenge in the same 30s window is REJECTED!
    verify_ch1, verify_raw1 = _seed_challenge(
        sqlite_db,
        user_id=admin.id,
        purpose=AuthChallengePurpose.MFA_VERIFY,
        now=_BASE_NOW + timedelta(seconds=5),
    )
    with pytest.raises(InvalidMfaCodeError):
        mfa_service.verify_totp_challenge(
            sqlite_db,
            raw_challenge_token=verify_raw1,
            totp_code=generate_totp_code(prov.manual_entry_key, step=enroll_step),
            session_service=session_service,
            now=_BASE_NOW + timedelta(seconds=5),
        )
    sqlite_db.commit()
    sqlite_db.expire_all()
    assert sqlite_db.get(AuthChallenge, verify_ch1.id).attempt_count == 1  # type: ignore[union-attr]

    # Next 30s step (+1 clock skew tolerance) succeeds and advances last_used_step!
    next_code = generate_totp_code(prov.manual_entry_key, step=enroll_step + 1)
    verified = mfa_service.verify_totp_challenge(
        sqlite_db,
        raw_challenge_token=verify_raw1,
        totp_code=next_code,
        session_service=session_service,
        now=_BASE_NOW + timedelta(seconds=10),
    )
    sqlite_db.commit()
    assert verified.matched_step == enroll_step + 1
    assert sqlite_db.get(AuthChallenge, verify_ch1.id).consumed_at is not None  # type: ignore[union-attr]

    # Replaying that exact +1 code on a fresh challenge fails!
    _, verify_raw2 = _seed_challenge(
        sqlite_db,
        user_id=admin.id,
        purpose=AuthChallengePurpose.MFA_VERIFY,
        now=_BASE_NOW + timedelta(seconds=35),
    )
    with pytest.raises(InvalidMfaCodeError):
        mfa_service.verify_totp_challenge(
            sqlite_db,
            raw_challenge_token=verify_raw2,
            totp_code=next_code,
            session_service=session_service,
            now=_BASE_NOW + timedelta(seconds=35),
        )
    sqlite_db.rollback()

    # Challenge guards: expired, revoked, maxed attempts, wrong purpose, and inactive admin.
    _, expired_raw = _seed_challenge(
        sqlite_db,
        user_id=admin.id,
        purpose=AuthChallengePurpose.MFA_VERIFY,
        now=_BASE_NOW,
        ttl_seconds=60,
    )
    with pytest.raises(InvalidChallengeError):
        mfa_service.verify_totp_challenge(
            sqlite_db,
            raw_challenge_token=expired_raw,
            totp_code=generate_totp_code(prov.manual_entry_key, step=enroll_step + 3),
            session_service=session_service,
            now=_BASE_NOW + timedelta(seconds=60),  # Exact expiry boundary
        )

    _, revoked_raw = _seed_challenge(
        sqlite_db,
        user_id=admin.id,
        purpose=AuthChallengePurpose.MFA_VERIFY,
        now=_BASE_NOW,
        revoked_at=_BASE_NOW + timedelta(seconds=1),
    )
    with pytest.raises(InvalidChallengeError):
        mfa_service.verify_totp_challenge(
            sqlite_db,
            raw_challenge_token=revoked_raw,
            totp_code=generate_totp_code(prov.manual_entry_key, step=enroll_step + 3),
            session_service=session_service,
            now=_BASE_NOW + timedelta(seconds=5),
        )

    _, locked_raw = _seed_challenge(
        sqlite_db,
        user_id=admin.id,
        purpose=AuthChallengePurpose.MFA_VERIFY,
        now=_BASE_NOW,
        attempt_count=5,
        max_attempts=5,
    )
    with pytest.raises(InvalidChallengeError):
        mfa_service.verify_totp_challenge(
            sqlite_db,
            raw_challenge_token=locked_raw,
            totp_code=generate_totp_code(prov.manual_entry_key, step=enroll_step + 3),
            session_service=session_service,
            now=_BASE_NOW + timedelta(seconds=5),
        )

    _, wrong_purpose_raw = _seed_challenge(
        sqlite_db,
        user_id=admin.id,
        purpose=AuthChallengePurpose.MFA_ENROLL,
        now=_BASE_NOW,
    )
    with pytest.raises(InvalidChallengeError):
        mfa_service.verify_totp_challenge(
            sqlite_db,
            raw_challenge_token=wrong_purpose_raw,
            totp_code=generate_totp_code(prov.manual_entry_key, step=enroll_step + 3),
            session_service=session_service,
            now=_BASE_NOW + timedelta(seconds=5),
        )


def test_recovery_code_consumption_reuse_rejection_and_regeneration(
    sqlite_db: Session,
) -> None:
    admin = _seed_admin(sqlite_db)
    mfa_service = _make_mfa_service()
    session_service = SessionService()

    # Enroll to get initial 10 recovery codes.
    _, enroll_raw = _seed_challenge(
        sqlite_db, user_id=admin.id, purpose=AuthChallengePurpose.MFA_ENROLL
    )
    prov = mfa_service.start_enrollment(
        sqlite_db, raw_challenge_token=enroll_raw, now=_BASE_NOW
    )
    enroll_step = totp_time_step(_BASE_NOW)
    enrolled = mfa_service.confirm_enrollment(
        sqlite_db,
        raw_challenge_token=enroll_raw,
        totp_code=generate_totp_code(prov.manual_entry_key, step=enroll_step),
        session_service=session_service,
        now=_BASE_NOW,
    )
    sqlite_db.commit()

    code_0 = enrolled.recovery_codes[0]
    code_1 = enrolled.recovery_codes[1]

    # Redeem code_0 (with lowercase & stripped hyphens) -> succeeds, 9 remaining.
    ch1, raw_ch1 = _seed_challenge(
        sqlite_db,
        user_id=admin.id,
        purpose=AuthChallengePurpose.MFA_VERIFY,
        now=_BASE_NOW + timedelta(minutes=1),
    )
    redeemed = mfa_service.verify_recovery_code_challenge(
        sqlite_db,
        raw_challenge_token=raw_ch1,
        recovery_code=code_0.replace("-", "").lower(),
        session_service=session_service,
        now=_BASE_NOW + timedelta(minutes=1),
    )
    sqlite_db.commit()
    assert redeemed.remaining_recovery_codes == 9
    assert sqlite_db.get(AuthChallenge, ch1.id).consumed_at is not None  # type: ignore[union-attr]

    # Reusing code_0 on a fresh challenge fails atomically!
    _, raw_ch2 = _seed_challenge(
        sqlite_db,
        user_id=admin.id,
        purpose=AuthChallengePurpose.MFA_VERIFY,
        now=_BASE_NOW + timedelta(minutes=2),
    )
    with pytest.raises(InvalidMfaCodeError):
        mfa_service.verify_recovery_code_challenge(
            sqlite_db,
            raw_challenge_token=raw_ch2,
            recovery_code=code_0,
            session_service=session_service,
            now=_BASE_NOW + timedelta(minutes=2),
        )
    sqlite_db.rollback()

    # Regenerate recovery codes: wrong password rejected; wrong TOTP rejected; valid reauth replaces all unused codes!
    regen_time = _BASE_NOW + timedelta(minutes=3)
    regen_step = totp_time_step(regen_time)
    fresh_totp = generate_totp_code(prov.manual_entry_key, step=regen_step)

    with pytest.raises(InvalidCredentialsError):
        mfa_service.regenerate_recovery_codes(
            sqlite_db,
            user_id=admin.id,
            current_session_id=enrolled.created_session.session.id,
            current_password="Wrong-Password-12345!",
            totp_code=fresh_totp,
            password_hasher=_TEST_HASHER,
            now=regen_time,
        )

    with pytest.raises(InvalidMfaCodeError):
        mfa_service.regenerate_recovery_codes(
            sqlite_db,
            user_id=admin.id,
            current_session_id=enrolled.created_session.session.id,
            current_password=_SYNTHETIC_PASSWORD,
            totp_code="000000" if fresh_totp != "000000" else "999999",
            password_hasher=_TEST_HASHER,
            now=regen_time,
        )

    regenerated = mfa_service.regenerate_recovery_codes(
        sqlite_db,
        user_id=admin.id,
        current_session_id=enrolled.created_session.session.id,
        current_password=_SYNTHETIC_PASSWORD,
        totp_code=fresh_totp,
        password_hasher=_TEST_HASHER,
        now=regen_time,
    )
    sqlite_db.commit()
    assert regenerated.revoked_previous_count == 9
    assert len(regenerated.recovery_codes) == 10
    assert regenerated.recovery_codes[0] not in repr(regenerated)

    # Replaying the TOTP used for regeneration is now blocked!
    with pytest.raises(InvalidMfaCodeError):
        mfa_service.verify_reauth_totp(
            sqlite_db, user_id=admin.id, totp_code=fresh_totp, now=regen_time
        )

    # Prior unused code_1 is now revoked and rejected; new code works!
    _, raw_ch3 = _seed_challenge(
        sqlite_db,
        user_id=admin.id,
        purpose=AuthChallengePurpose.MFA_VERIFY,
        now=regen_time + timedelta(seconds=10),
    )
    with pytest.raises(InvalidMfaCodeError):
        mfa_service.verify_recovery_code_challenge(
            sqlite_db,
            raw_challenge_token=raw_ch3,
            recovery_code=code_1,
            session_service=session_service,
            now=regen_time + timedelta(seconds=10),
        )
    sqlite_db.rollback()

    _, raw_ch4 = _seed_challenge(
        sqlite_db,
        user_id=admin.id,
        purpose=AuthChallengePurpose.MFA_VERIFY,
        now=regen_time + timedelta(seconds=20),
    )
    redeemed_new = mfa_service.verify_recovery_code_challenge(
        sqlite_db,
        raw_challenge_token=raw_ch4,
        recovery_code=regenerated.recovery_codes[0],
        session_service=session_service,
        now=regen_time + timedelta(seconds=20),
    )
    sqlite_db.commit()
    assert redeemed_new.remaining_recovery_codes == 9

    actions = {a.action for a in sqlite_db.execute(select(AuditLog)).scalars().all()}
    assert AUDIT_ACTION_RECOVERY_CODE_USED in actions
    assert AUDIT_ACTION_RECOVERY_CODES_REGENERATED in actions


def test_key_rotation_emergency_reset_encryption_failure_and_rollback(
    sqlite_db: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    admin = _seed_admin(sqlite_db)
    mfa_v1 = _make_mfa_service(include_v2=False, active_version="v1")
    session_service = SessionService()

    with caplog.at_level(logging.DEBUG):
        _, enroll_raw = _seed_challenge(
            sqlite_db, user_id=admin.id, purpose=AuthChallengePurpose.MFA_ENROLL
        )
        prov = mfa_service_prov = mfa_v1.start_enrollment(
            sqlite_db, raw_challenge_token=enroll_raw, now=_BASE_NOW
        )
        enroll_step = totp_time_step(_BASE_NOW)
        enrolled = mfa_v1.confirm_enrollment(
            sqlite_db,
            raw_challenge_token=enroll_raw,
            totp_code=generate_totp_code(prov.manual_entry_key, step=enroll_step),
            session_service=session_service,
            now=_BASE_NOW,
        )
        sqlite_db.commit()

        # Rotate encryption key v1 -> v2 and verify TOTP still validates under v2-only encryptor!
        mfa_dual = _make_mfa_service(include_v2=True, active_version="v2")
        rot = mfa_dual.rotate_totp_encryption_keys(
            sqlite_db, user_id=admin.id, now=_BASE_NOW + timedelta(minutes=1)
        )
        sqlite_db.commit()
        assert rot.target_key_version == "v2"
        assert rot.rotated_count == 1

        v2_only_mfa = MfaService(
            encryptor=TotpSecretEncryptor(keys={"v2": _KEY_V2_BYTES}, active_key_version="v2"),
            recovery_pepper=_PEPPER_BYTES,
        )
        step_after = totp_time_step(_BASE_NOW + timedelta(minutes=2))
        matched = v2_only_mfa.verify_reauth_totp(
            sqlite_db,
            user_id=admin.id,
            totp_code=generate_totp_code(prov.manual_entry_key, step=step_after),
            now=_BASE_NOW + timedelta(minutes=2),
        )
        sqlite_db.commit()
        assert matched == step_after

        # Wrong-key encryptor fails closed with MfaEncryptionError (zero session issued).
        _, ch_enc_raw = _seed_challenge(
            sqlite_db,
            user_id=admin.id,
            purpose=AuthChallengePurpose.MFA_VERIFY,
            now=_BASE_NOW + timedelta(minutes=3),
        )
        with pytest.raises(MfaEncryptionError):
            mfa_v1.verify_totp_challenge(
                sqlite_db,
                raw_challenge_token=ch_enc_raw,
                totp_code=generate_totp_code(prov.manual_entry_key, step=step_after + 2),
                session_service=session_service,
                now=_BASE_NOW + timedelta(minutes=3),
            )
        sqlite_db.rollback()

        # Transaction rollback test: simulated failure during session creation rolls back
        # recovery code redemption AND challenge consumption completely!
        ch_rb, raw_ch_rb = _seed_challenge(
            sqlite_db,
            user_id=admin.id,
            purpose=AuthChallengePurpose.MFA_VERIFY,
            now=_BASE_NOW + timedelta(minutes=4),
        )
        failing_sessions = MagicMock(spec=SessionService)
        failing_sessions.create_session_after_mfa.side_effect = AuthStorageUnavailableError()
        with pytest.raises(AuthStorageUnavailableError):
            v2_only_mfa.verify_recovery_code_challenge(
                sqlite_db,
                raw_challenge_token=raw_ch_rb,
                recovery_code=enrolled.recovery_codes[0],
                session_service=failing_sessions,
                now=_BASE_NOW + timedelta(minutes=4),
            )
        sqlite_db.rollback()
        sqlite_db.expire_all()
        assert sqlite_db.get(AuthChallenge, ch_rb.id).consumed_at is None  # type: ignore[union-attr]
        unused_count = len(
            sqlite_db.execute(
                select(AuthRecoveryCode).where(
                    AuthRecoveryCode.user_id == admin.id,
                    AuthRecoveryCode.used_at.is_(None),
                    AuthRecoveryCode.revoked_at.is_(None),
                )
            )
            .scalars()
            .all()
        )
        assert unused_count == 10

        # Emergency CLI MFA reset disables active TOTP, revokes recovery codes, sessions & open challenges.
        reset_res = v2_only_mfa.reset_administrator_mfa(
            sqlite_db,
            user_id=admin.id,
            session_service=session_service,
            now=_BASE_NOW + timedelta(minutes=5),
        )
        sqlite_db.commit()
        assert reset_res.disabled_totp_count == 1
        assert reset_res.revoked_recovery_codes_count == 10
        assert reset_res.revoked_sessions_count == 1
        assert reset_res.revoked_challenges_count >= 1

        sqlite_db.expire_all()
        sess = sqlite_db.get(AuthSession, enrolled.created_session.session.id)
        assert sess is not None and sess.revoke_reason == AuthSessionRevokeReason.MFA_RECOVERY.value

        actions = {a.action for a in sqlite_db.execute(select(AuditLog)).scalars().all()}
        assert AUDIT_ACTION_TOTP_KEY_ROTATED in actions
        assert AUDIT_ACTION_MFA_RESET_CLI in actions

    # Secret redaction check across captured logs and DB audit records.
    combined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    audit_dump = "\n".join(
        str(a.details) for a in sqlite_db.execute(select(AuditLog)).scalars().all()
    )
    for sensitive in (
        mfa_service_prov.manual_entry_key,
        mfa_service_prov.otpauth_uri,
        _KEY_V1_B64,
        _KEY_V2_B64,
        _PEPPER_STR,
        *enrolled.recovery_codes,
    ):
        assert sensitive not in combined_logs
        assert sensitive not in audit_dump


def test_db_operational_error_fails_closed_as_auth_storage_unavailable() -> None:
    mfa_service = _make_mfa_service()
    broken_db = MagicMock(spec=Session)
    broken_db.execute.side_effect = OperationalError("SELECT", {}, Exception("pg down"))
    token = generate_challenge_token().raw_token
    with pytest.raises(AuthStorageUnavailableError):
        mfa_service.start_enrollment(broken_db, raw_challenge_token=token, now=_BASE_NOW)


def test_reauth_totp_verifier_adapter_integrates_with_password_change_service(
    sqlite_db: Session,
) -> None:
    from app.auth.login_service import change_administrator_password

    admin = _seed_admin(sqlite_db)
    mfa_service = _make_mfa_service()
    session_service = SessionService()

    _, enroll_raw = _seed_challenge(
        sqlite_db, user_id=admin.id, purpose=AuthChallengePurpose.MFA_ENROLL
    )
    prov = mfa_service.start_enrollment(
        sqlite_db, raw_challenge_token=enroll_raw, now=_BASE_NOW
    )
    enroll_step = totp_time_step(_BASE_NOW)
    enrolled = mfa_service.confirm_enrollment(
        sqlite_db,
        raw_challenge_token=enroll_raw,
        totp_code=generate_totp_code(prov.manual_entry_key, step=enroll_step),
        session_service=session_service,
        now=_BASE_NOW,
    )
    sqlite_db.commit()

    # Change password using real MfaService.as_reauth_totp_verifier() on next step.
    change_time = _BASE_NOW + timedelta(seconds=35)
    change_step = totp_time_step(change_time)
    fresh_code = generate_totp_code(prov.manual_entry_key, step=change_step)
    res = change_administrator_password(
        sqlite_db,
        user_id=admin.id,
        current_session_id=enrolled.created_session.session.id,
        current_password=_SYNTHETIC_PASSWORD,
        new_password="Brand-New-Unique-Passphrase-5555!",
        totp_code=fresh_code,
        password_hasher=_TEST_HASHER,
        session_service=session_service,
        totp_verifier=mfa_service.as_reauth_totp_verifier(),
        now=change_time,
    )
    sqlite_db.commit()
    assert res.other_sessions_revoked is True

    # Replaying that same TOTP code immediately after password change fails.
    with pytest.raises(InvalidMfaCodeError):
        mfa_service.verify_reauth_totp(
            sqlite_db, user_id=admin.id, totp_code=fresh_code, now=change_time
        )
