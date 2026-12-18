"""Offline unit tests for Argon2id password hashing service and concurrency bounds."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import math
import threading
import time
from unittest.mock import patch

from argon2 import PasswordHasher, Type, extract_parameters
from argon2.exceptions import HashingError
import pytest
from pydantic import ValidationError

from app.auth.passwords import (
    ARGON2_DEFAULT_HASH_LEN,
    ARGON2_DEFAULT_SALT_LEN,
    PasswordHasherConfig,
    PasswordHashingConcurrencyError,
    PasswordHashingError,
    PasswordHashingService,
)
from app.core.config import Settings

SYNTHETIC_PASSPHRASE = "copper-lantern-47-velvet-horizon"


def test_default_config_matches_approved_argon2id_baseline() -> None:
    """Default service and Settings parameters match the approved EC2-safe baseline."""
    settings = Settings(_env_file=None)
    assert settings.argon2_memory_cost_kib == 19456
    assert settings.argon2_time_cost == 2
    assert settings.argon2_parallelism == 1
    assert settings.argon2_max_concurrency == 2

    service = PasswordHashingService.from_settings(settings)
    assert service.config.memory_cost_kib == 19456
    assert service.config.time_cost == 2
    assert service.config.parallelism == 1
    assert service.config.hash_len == ARGON2_DEFAULT_HASH_LEN == 32
    assert service.config.salt_len == ARGON2_DEFAULT_SALT_LEN == 16
    assert service.config.max_concurrency == 2


def test_hash_and_verify_round_trip_uses_argon2id_parameters() -> None:
    """Hashing produces an Argon2id PHC string with configured parameters and verifies."""
    service = PasswordHashingService()
    encoded = service.hash_password(SYNTHETIC_PASSPHRASE)

    assert encoded.startswith("$argon2id$")
    assert SYNTHETIC_PASSPHRASE not in encoded

    params = extract_parameters(encoded)
    assert params.type is Type.ID
    assert params.memory_cost == 19456
    assert params.time_cost == 2
    assert params.parallelism == 1
    assert params.hash_len == 32
    assert params.salt_len == 16

    assert service.verify_password(SYNTHETIC_PASSPHRASE, encoded) is True
    assert service.needs_rehash(encoded) is False


def test_identical_passwords_produce_distinct_salts_and_hashes() -> None:
    """Each hash call generates a fresh random salt via argon2-cffi."""
    service = PasswordHashingService()
    hash_a = service.hash_password(SYNTHETIC_PASSPHRASE)
    hash_b = service.hash_password(SYNTHETIC_PASSPHRASE)

    assert hash_a != hash_b
    salt_a = hash_a.split("$")[4]
    salt_b = hash_b.split("$")[4]
    assert salt_a != salt_b
    assert service.verify_password(SYNTHETIC_PASSPHRASE, hash_a) is True
    assert service.verify_password(SYNTHETIC_PASSPHRASE, hash_b) is True


def test_incorrect_password_is_rejected() -> None:
    """Wrong passwords fail verification cleanly."""
    service = PasswordHashingService()
    encoded = service.hash_password(SYNTHETIC_PASSPHRASE)

    assert service.verify_password("wrong-passphrase-for-test-99", encoded) is False
    assert service.verify_password(SYNTHETIC_PASSPHRASE + " ", encoded) is False
    assert service.verify_password("", encoded) is False


@pytest.mark.parametrize(
    "bad_hash",
    [
        "",
        "not-a-valid-hash",
        "$argon2id$corrupted",
        "$argon2id$v=19$m=19456,t=2,p=1$short",
        "$2b$12$abcdefghijklmnopqrstuuABCDEFGHIJKLMNOPQRSTUVWXYZ01234",
        "$scrypt$ln=16,r=8,p=1$c2FsdA$aGFzaA",
    ],
)
def test_malformed_and_unsupported_hashes_are_handled_safely(bad_hash: str) -> None:
    """Malformed and non-Argon2id hashes return False without raising."""
    service = PasswordHashingService()
    assert service.verify_password(SYNTHETIC_PASSPHRASE, bad_hash) is False
    assert service.needs_rehash(bad_hash) is False


def test_over_budget_argon2id_hash_is_rejected_without_allocating() -> None:
    """Tampered Argon2id hashes exceeding memory limits are rejected safely."""
    service = PasswordHashingService()
    over_budget_hash = (
        "$argon2id$v=19$m=2097152,t=2,p=1$"
        "AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    )
    assert service.verify_password(SYNTHETIC_PASSPHRASE, over_budget_hash) is False


def test_non_argon2id_argon_variants_are_rejected() -> None:
    """Legacy Argon2i and Argon2d hashes are explicitly rejected (Argon2id only)."""
    service = PasswordHashingService()
    argon2i_hash = PasswordHasher(
        memory_cost=19456, time_cost=2, parallelism=1, type=Type.I
    ).hash(SYNTHETIC_PASSPHRASE)
    argon2d_hash = PasswordHasher(
        memory_cost=19456, time_cost=2, parallelism=1, type=Type.D
    ).hash(SYNTHETIC_PASSPHRASE)

    assert service.verify_password(SYNTHETIC_PASSPHRASE, argon2i_hash) is False
    assert service.verify_password(SYNTHETIC_PASSPHRASE, argon2d_hash) is False
    assert service.needs_rehash(argon2i_hash) is False
    assert service.needs_rehash(argon2d_hash) is False


def test_needs_rehash_detects_parameter_upgrades() -> None:
    """Rehash detection triggers when memory, time, parallelism, hash_len, or salt_len changes."""
    baseline = PasswordHashingService()
    encoded = baseline.hash_password(SYNTHETIC_PASSPHRASE)
    assert baseline.needs_rehash(encoded) is False

    upgraded_mem = PasswordHashingService(
        PasswordHasherConfig(memory_cost_kib=47104, time_cost=1, parallelism=1)
    )
    assert upgraded_mem.verify_password(SYNTHETIC_PASSPHRASE, encoded) is True
    assert upgraded_mem.needs_rehash(encoded) is True

    upgraded_time = PasswordHashingService(
        PasswordHasherConfig(memory_cost_kib=19456, time_cost=3, parallelism=1)
    )
    assert upgraded_time.needs_rehash(encoded) is True

    upgraded_parallelism = PasswordHashingService(
        PasswordHasherConfig(memory_cost_kib=19456, time_cost=2, parallelism=2)
    )
    assert upgraded_parallelism.needs_rehash(encoded) is True

    upgraded_hash_len = PasswordHashingService(
        PasswordHasherConfig(hash_len=48)
    )
    assert upgraded_hash_len.needs_rehash(encoded) is True


def test_verify_dummy_executes_genuine_argon2id_verification_and_returns_false() -> None:
    """Dummy verification runs Argon2id verify against a real matching hash and returns False."""
    service = PasswordHashingService()
    real_verify = PasswordHasher.verify

    with patch.object(
        PasswordHasher,
        "verify",
        autospec=True,
        side_effect=real_verify,
    ) as spy:
        assert service.verify_dummy(SYNTHETIC_PASSPHRASE) is False
        assert service.verify_dummy("") is False
        assert spy.call_count == 2

    assert service._dummy_hash is not None
    params = extract_parameters(service._dummy_hash)
    assert params.type is Type.ID
    assert params.memory_cost == 19456
    assert params.time_cost == 2
    assert params.parallelism == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"memory_cost_kib": 8192},  # below OWASP 19 MiB floor
        {"memory_cost_kib": 262144},  # above 128 MiB per-hash cap
        {"memory_cost_kib": 19456, "time_cost": 1},  # t=1 requires >= 46 MiB
        {"time_cost": 0},
        {"time_cost": 11},
        {"parallelism": 0},
        {"parallelism": 5},
        {"hash_len": 16},
        {"hash_len": 65},
        {"salt_len": 8},
        {"salt_len": 65},
        {"max_concurrency": 0},
        {"max_concurrency": 9},
        {"memory_cost_kib": 131072, "max_concurrency": 3},  # 384 MiB > 256 MiB total cap
        {"memory_cost_kib": True},  # bool rejected as int
        {"acquire_timeout_seconds": -0.1},
        {"acquire_timeout_seconds": math.nan},
        {"acquire_timeout_seconds": math.inf},
        {"acquire_timeout_seconds": True},
    ],
)
def test_password_hasher_config_rejects_unsafe_parameters(kwargs: dict[str, object]) -> None:
    """PasswordHasherConfig rejects weak cryptographic or OOM-unsafe settings."""
    with pytest.raises(ValueError):
        PasswordHasherConfig(**kwargs)  # type: ignore[arg-type]


def test_password_hasher_config_accepts_owasp_46mib_t1_tier() -> None:
    """OWASP 46 MiB t=1 tier documented in architecture is accepted."""
    cfg = PasswordHasherConfig(memory_cost_kib=47104, time_cost=1, parallelism=1)
    assert cfg.memory_cost_kib == 47104
    assert cfg.time_cost == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"argon2_memory_cost_kib": 4096},
        {"argon2_memory_cost_kib": 524288},
        {"argon2_memory_cost_kib": 19456, "argon2_time_cost": 1},
        {"argon2_time_cost": 0},
        {"argon2_parallelism": 8},
        {"argon2_max_concurrency": 0},
        {"argon2_memory_cost_kib": 131072, "argon2_max_concurrency": 4},
    ],
)
def test_settings_rejects_unsafe_argon2_overrides(overrides: dict[str, int]) -> None:
    """Centralized Settings rejects weak or memory-unsafe Argon2id configurations."""
    with pytest.raises(ValidationError):
        Settings(**overrides, _env_file=None)


def test_concurrency_guard_bounds_active_operations_and_times_out() -> None:
    """Shared concurrency guard enforces max_concurrency across hash and verify calls."""
    service = PasswordHashingService(
        PasswordHasherConfig(max_concurrency=2, acquire_timeout_seconds=0.05)
    )
    active = 0
    peak_active = 0
    lock = threading.Lock()
    two_entered = threading.Event()
    release_gate = threading.Event()

    def slow_hash(_self: PasswordHasher, _password: str) -> str:
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
            if active == 2:
                two_entered.set()
        release_gate.wait(timeout=2.0)
        with lock:
            active -= 1
        return "$argon2id$v=19$m=19456,t=2,p=1$AAAAAAAAAAAAAAAAAAAAAA$BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"

    with patch.object(PasswordHasher, "hash", autospec=True, side_effect=slow_hash):
        with ThreadPoolExecutor(max_workers=3) as executor:
            f1 = executor.submit(service.hash_password, SYNTHETIC_PASSPHRASE)
            f2 = executor.submit(service.hash_password, SYNTHETIC_PASSPHRASE)
            assert two_entered.wait(timeout=2.0)

            with pytest.raises(PasswordHashingConcurrencyError):
                service.hash_password(SYNTHETIC_PASSPHRASE)

            release_gate.set()
            assert f1.result(timeout=2.0).startswith("$argon2id$")
            assert f2.result(timeout=2.0).startswith("$argon2id$")

    assert peak_active == 2


def test_concurrency_permits_are_released_on_exceptions() -> None:
    """Permits are always released when underlying hash or verify raises."""
    service = PasswordHashingService(
        PasswordHasherConfig(max_concurrency=1, acquire_timeout_seconds=0.2)
    )
    encoded = service.hash_password(SYNTHETIC_PASSPHRASE)

    with patch.object(
        PasswordHasher, "hash", side_effect=HashingError("synthetic hash error")
    ):
        with pytest.raises(PasswordHashingError) as exc_info:
            service.hash_password(SYNTHETIC_PASSPHRASE)
        assert SYNTHETIC_PASSPHRASE not in str(exc_info.value)

    with patch.object(
        PasswordHasher, "verify", side_effect=RuntimeError("unexpected failure")
    ):
        with pytest.raises(RuntimeError, match="unexpected failure"):
            service.verify_password(SYNTHETIC_PASSPHRASE, encoded)

    # If permits leaked above, the single-permit service would now time out.
    assert service.verify_password(SYNTHETIC_PASSPHRASE, encoded) is True


def test_async_wrappers_offload_work_without_blocking_event_loop() -> None:
    """Async wrappers run Argon2id operations in worker threads without stalling ticks."""
    service = PasswordHashingService()

    async def scenario() -> tuple[bool, bool, bool, int]:
        ticks = 0
        done = False

        async def ticker() -> None:
            nonlocal ticks
            while not done:
                ticks += 1
                await asyncio.sleep(0.005)

        ticker_task = asyncio.create_task(ticker())
        try:
            encoded = await service.hash_password_async(SYNTHETIC_PASSPHRASE)
            valid = await service.verify_password_async(SYNTHETIC_PASSPHRASE, encoded)
            invalid = await service.verify_password_async("wrong-passphrase-14", encoded)
            dummy = await service.verify_dummy_async(SYNTHETIC_PASSPHRASE)
        finally:
            done = True
            await ticker_task
        return valid, invalid, dummy, ticks

    valid, invalid, dummy, ticks = asyncio.run(scenario())
    assert valid is True
    assert invalid is False
    assert dummy is False
    assert ticks >= 1


def test_service_repr_and_errors_never_leak_passwords_or_hashes() -> None:
    """Service repr omits dummy hashes and error paths never echo plaintext passwords."""
    service = PasswordHashingService()
    secret_pw = "UniqueSecretPassphrase-NeverLeak-999!"
    service.verify_dummy(secret_pw)

    rendered = repr(service)
    assert "memory_cost_kib=19456" in rendered
    assert "max_concurrency=2" in rendered
    assert "$argon2id$" not in rendered
    assert secret_pw not in rendered

    with pytest.raises(ValueError) as exc_info:
        service.hash_password("")
    assert "$argon2id$" not in str(exc_info.value)

    with pytest.raises(TypeError):
        service.verify_password(12345, "not-a-hash")  # type: ignore[arg-type]


def test_hash_latency_smoke_completes_cleanly() -> None:
    """Sanity check that default 19 MiB t=2 p=1 completes cleanly on local CPU."""
    service = PasswordHashingService()
    start = time.perf_counter()
    encoded = service.hash_password(SYNTHETIC_PASSPHRASE)
    elapsed = time.perf_counter() - start
    assert service.verify_password(SYNTHETIC_PASSPHRASE, encoded) is True
    assert elapsed < 10.0
