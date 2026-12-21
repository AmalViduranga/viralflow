"""Linux ARM64 runtime compatibility verifier for GitHub Actions CI (VF-016A).

Verifies on a real GitHub-hosted ``ubuntu-24.04-arm`` runner (zero paid runners,
zero live database connections, zero real secrets) that:
1. The execution host is genuinely Linux ARM64 (``aarch64`` / ``arm64``) on
   Python 3.13.
2. The FastAPI application initializes cleanly and serves ``GET /health``.
3. Native / binary-backed authentication and database stacks work properly on
   ARM64: Argon2id (``argon2-cffi`` + native bindings), AES-256-GCM
   (``cryptography``), RFC 6238 TOTP, SQLAlchemy 2.x PostgreSQL DDL compilation,
   and Psycopg 3 (including native binary/C libpq bindings).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
import platform
import sys
import time
import uuid

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient
import psycopg
import sqlalchemy
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.auth.exceptions import MfaEncryptionError
from app.auth.mfa_crypto import TotpSecretEncryptor
from app.auth.passwords import (
    Argon2ResourceGuard,
    PasswordHasherConfig,
    PasswordHashingService,
)
from app.auth.totp import (
    build_otpauth_uri,
    generate_totp_code,
    generate_totp_secret,
    totp_time_step,
    verify_totp_code,
)
from app.core.config import Settings
from app.db.base import Base
import app.db.models  # noqa: F401 — ensure all ORM models are registered
from app.main import create_app
from scripts.verify_ci_migrations import EXPECTED_HEAD_APP_TABLES

EXPECTED_ARM64_MACHINES: frozenset[str] = frozenset({"aarch64", "arm64"})


class Arm64VerificationError(RuntimeError):
    """Raised when host architecture or runtime compatibility checks fail."""


def verify_linux_arm64_host(
    *,
    system: str | None = None,
    machine: str | None = None,
    version_info: tuple[int, int] | None = None,
) -> tuple[str, str, str]:
    """Assert the current process runs on Linux ARM64 with Python 3.13+."""
    detected_system = platform.system() if system is None else system
    detected_machine = (platform.machine() if machine is None else machine).lower()
    detected_version = (
        (sys.version_info.major, sys.version_info.minor)
        if version_info is None
        else version_info
    )

    if detected_system != "Linux":
        raise Arm64VerificationError(
            f"Expected Linux host for ARM64 verification, got {detected_system!r}."
        )
    if detected_machine not in EXPECTED_ARM64_MACHINES:
        raise Arm64VerificationError(
            f"Expected ARM64 machine architecture ({sorted(EXPECTED_ARM64_MACHINES)}), "
            f"got {detected_machine!r}."
        )
    if detected_version < (3, 13):
        raise Arm64VerificationError(
            f"Expected Python 3.13+, got {detected_version[0]}.{detected_version[1]}."
        )
    return detected_system, detected_machine, f"{detected_version[0]}.{detected_version[1]}"


def verify_runtime_components() -> dict[str, str]:
    """Exercise FastAPI, Argon2id, AES-GCM, TOTP, SQLAlchemy, and Psycopg offline."""
    # 1. FastAPI application initialization & /health contract (no DB required).
    settings = Settings(_env_file=None, APP_ENV="testing")
    app = create_app(settings)
    with TestClient(app) as client:
        resp = client.get("/health")
        if resp.status_code != 200 or resp.json().get("status") != "healthy":
            raise Arm64VerificationError(
                f"FastAPI /health smoke check failed: status={resp.status_code}."
            )

    # 2. Argon2id native bindings (argon2-cffi + argon2-cffi-bindings) at production defaults.
    hasher = PasswordHashingService(
        config=PasswordHasherConfig(memory_cost_kib=19456, time_cost=2, parallelism=1),
        resource_guard=Argon2ResourceGuard(max_concurrency=2, max_total_memory_kib=65536),
    )
    synthetic_pw = "Synthetic-ARM64-Runtime-Passphrase-1!"
    t0 = time.perf_counter()
    pw_hash = hasher.hash_password(synthetic_pw)
    hash_ms = (time.perf_counter() - t0) * 1000.0
    if not pw_hash.startswith("$argon2id$"):
        raise Arm64VerificationError("Argon2id hash did not use $argon2id$ PHC prefix.")
    if not hasher.verify_password(synthetic_pw, pw_hash):
        raise Arm64VerificationError("Argon2id verification failed for matching password.")
    if hasher.verify_password("Wrong-Synthetic-Passphrase-9!", pw_hash):
        raise Arm64VerificationError("Argon2id verification accepted an incorrect password.")

    # 3. cryptography AES-256-GCM authenticated encryption + AAD tamper rejection.
    encryptor = TotpSecretEncryptor(keys={"v1": b"\x3c" * 32}, active_key_version="v1")
    synthetic_uid = uuid.uuid4()
    totp_secret = generate_totp_secret()
    encrypted = encryptor.encrypt_secret(totp_secret, user_id=synthetic_uid)
    decrypted = encryptor.decrypt_secret(
        encrypted.ciphertext,
        user_id=synthetic_uid,
        key_version=encrypted.key_version,
    )
    if decrypted != totp_secret:
        raise Arm64VerificationError("AES-256-GCM round-trip mismatch.")
    try:
        encryptor.decrypt_secret(
            encrypted.ciphertext,
            user_id=uuid.uuid4(),  # mismatched AAD user_id must fail closed
            key_version=encrypted.key_version,
        )
    except MfaEncryptionError:
        pass
    else:
        raise Arm64VerificationError("AES-256-GCM failed to reject mismatched AAD.")

    # 4. RFC 6238 TOTP provisioning URI, code verification, and replay rejection.
    fixed_now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    uri = build_otpauth_uri(
        secret_b32=totp_secret,
        account_email="arm64-check@example.invalid",
        issuer="ViralFlow",
    )
    if not uri.startswith("otpauth://totp/"):
        raise Arm64VerificationError("Invalid otpauth:// provisioning URI.")
    step = totp_time_step(fixed_now)
    code = generate_totp_code(totp_secret, step=step)
    matched = verify_totp_code(totp_secret, code, now=fixed_now, last_used_step=None)
    if matched != step:
        raise Arm64VerificationError("TOTP verification failed for valid code.")
    replayed = verify_totp_code(totp_secret, code, now=fixed_now, last_used_step=step)
    if replayed is not None:
        raise Arm64VerificationError("TOTP replay rejection failed.")

    # 5. SQLAlchemy 2.x PostgreSQL DDL compilation across all registered ORM tables + Psycopg 3 driver.
    registered_tables = set(Base.metadata.tables.keys())
    expected_tables = set(EXPECTED_HEAD_APP_TABLES)
    if registered_tables != expected_tables:
        raise Arm64VerificationError(
            f"Registered ORM tables mismatch: expected {sorted(expected_tables)}, "
            f"found {sorted(registered_tables)}."
        )
    table_count = len(registered_tables)
    pg_dialect = postgresql.dialect()
    for table in Base.metadata.sorted_tables:
        ddl = str(CreateTable(table).compile(dialect=pg_dialect))
        if f"CREATE TABLE {table.name}" not in ddl:
            raise Arm64VerificationError(f"Failed to compile PostgreSQL DDL for {table.name}.")

    pq_impl = getattr(psycopg.pq, "__impl__", "unknown")
    if pq_impl not in {"c", "binary"}:
        raise Arm64VerificationError(
            f"Expected native Psycopg 3 libpq implementation ('c' or 'binary'), got {pq_impl!r}."
        )

    return {
        "fastapi": "ok (/health 200)",
        "argon2id": f"ok ({hash_ms:.1f} ms per default hash)",
        "cryptography_aes_gcm": "ok (round-trip + AAD tamper rejection)",
        "totp": "ok (otpauth + RFC 6238 + replay check)",
        "sqlalchemy": f"ok ({sqlalchemy.__version__}, {table_count} PG tables compiled)",
        "psycopg": f"ok ({psycopg.__version__}, pq_impl={pq_impl})",
    }


def main() -> int:
    """Verify Linux ARM64 host architecture and offline runtime stack compatibility."""
    system, machine, py_ver = verify_linux_arm64_host()
    print(f"OK: Verified host architecture: {system} {machine} (Python {py_ver}).")
    results = verify_runtime_components()
    for component, status in results.items():
        print(f"OK: [{component}] {status}")
    print("ALL LINUX ARM64 RUNTIME COMPATIBILITY CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
