"""Resource-bounded Argon2id password hashing and verification service."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import math
import secrets
import threading

from argon2 import PasswordHasher, Type, extract_parameters
from argon2.exceptions import (
    HashingError,
    InvalidHashError,
    VerificationError,
    VerifyMismatchError,
)

from app.core.config import (
    ARGON2_DEFAULT_MAX_CONCURRENCY,
    ARGON2_DEFAULT_MEMORY_COST_KIB,
    ARGON2_DEFAULT_PARALLELISM,
    ARGON2_DEFAULT_TIME_COST,
    ARGON2_MAX_CONCURRENCY,
    ARGON2_MAX_CONCURRENT_MEMORY_KIB,
    ARGON2_MAX_MEMORY_COST_KIB,
    ARGON2_MAX_PARALLELISM,
    ARGON2_MAX_TIME_COST,
    ARGON2_MIN_CONCURRENCY,
    ARGON2_MIN_MEMORY_COST_KIB,
    ARGON2_MIN_PARALLELISM,
    ARGON2_MIN_TIME_COST,
    ARGON2_OWASP_T1_MIN_MEMORY_COST_KIB,
    Settings,
    get_settings,
)

ARGON2_DEFAULT_HASH_LEN = 32
ARGON2_DEFAULT_SALT_LEN = 16
ARGON2_MIN_HASH_LEN = 32
ARGON2_MAX_HASH_LEN = 64
ARGON2_MIN_SALT_LEN = 16
ARGON2_MAX_SALT_LEN = 64
ARGON2_DEFAULT_ACQUIRE_TIMEOUT_SECONDS = 5.0
ARGON2ID_HASH_PREFIX = "$argon2id$"
_DUMMY_VERIFICATION_INPUT = "viralflow-dummy-verification-probe"


class PasswordHashingError(RuntimeError):
    """Raised when Argon2id hashing fails unexpectedly (never includes secrets)."""


class PasswordHashingConcurrencyError(PasswordHashingError):
    """Raised when the bounded Argon2id concurrency guard times out."""


def _require_exact_int(name: str, value: object) -> int:
    """Validate that a parameter is an int and not a bool."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer.")
    return value


@dataclass(frozen=True, slots=True)
class PasswordHasherConfig:
    """Validated Argon2id configuration tuned for resource-constrained hosts."""

    memory_cost_kib: int = ARGON2_DEFAULT_MEMORY_COST_KIB
    time_cost: int = ARGON2_DEFAULT_TIME_COST
    parallelism: int = ARGON2_DEFAULT_PARALLELISM
    hash_len: int = ARGON2_DEFAULT_HASH_LEN
    salt_len: int = ARGON2_DEFAULT_SALT_LEN
    max_concurrency: int = ARGON2_DEFAULT_MAX_CONCURRENCY
    acquire_timeout_seconds: float | None = ARGON2_DEFAULT_ACQUIRE_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        memory_cost_kib = _require_exact_int("memory_cost_kib", self.memory_cost_kib)
        time_cost = _require_exact_int("time_cost", self.time_cost)
        parallelism = _require_exact_int("parallelism", self.parallelism)
        hash_len = _require_exact_int("hash_len", self.hash_len)
        salt_len = _require_exact_int("salt_len", self.salt_len)
        max_concurrency = _require_exact_int("max_concurrency", self.max_concurrency)

        if not (
            ARGON2_MIN_MEMORY_COST_KIB <= memory_cost_kib <= ARGON2_MAX_MEMORY_COST_KIB
        ):
            raise ValueError(
                f"memory_cost_kib must be between {ARGON2_MIN_MEMORY_COST_KIB} and "
                f"{ARGON2_MAX_MEMORY_COST_KIB} KiB."
            )
        if not (ARGON2_MIN_TIME_COST <= time_cost <= ARGON2_MAX_TIME_COST):
            raise ValueError(
                f"time_cost must be between {ARGON2_MIN_TIME_COST} and "
                f"{ARGON2_MAX_TIME_COST}."
            )
        if not (ARGON2_MIN_PARALLELISM <= parallelism <= ARGON2_MAX_PARALLELISM):
            raise ValueError(
                f"parallelism must be between {ARGON2_MIN_PARALLELISM} and "
                f"{ARGON2_MAX_PARALLELISM}."
            )
        if not (ARGON2_MIN_HASH_LEN <= hash_len <= ARGON2_MAX_HASH_LEN):
            raise ValueError(
                f"hash_len must be between {ARGON2_MIN_HASH_LEN} and "
                f"{ARGON2_MAX_HASH_LEN} bytes."
            )
        if not (ARGON2_MIN_SALT_LEN <= salt_len <= ARGON2_MAX_SALT_LEN):
            raise ValueError(
                f"salt_len must be between {ARGON2_MIN_SALT_LEN} and "
                f"{ARGON2_MAX_SALT_LEN} bytes."
            )
        if not (ARGON2_MIN_CONCURRENCY <= max_concurrency <= ARGON2_MAX_CONCURRENCY):
            raise ValueError(
                f"max_concurrency must be between {ARGON2_MIN_CONCURRENCY} and "
                f"{ARGON2_MAX_CONCURRENCY}."
            )
        if time_cost == 1 and memory_cost_kib < ARGON2_OWASP_T1_MIN_MEMORY_COST_KIB:
            raise ValueError(
                "time_cost=1 requires memory_cost_kib >= "
                f"{ARGON2_OWASP_T1_MIN_MEMORY_COST_KIB} KiB (46 MiB) per OWASP guidance."
            )
        if memory_cost_kib < 8 * parallelism:
            raise ValueError("memory_cost_kib must be at least 8 * parallelism.")
        if memory_cost_kib * max_concurrency > ARGON2_MAX_CONCURRENT_MEMORY_KIB:
            raise ValueError(
                "Total concurrent Argon2id memory (memory_cost_kib * max_concurrency) "
                f"must not exceed {ARGON2_MAX_CONCURRENT_MEMORY_KIB} KiB (256 MiB)."
            )
        if self.acquire_timeout_seconds is not None:
            if isinstance(self.acquire_timeout_seconds, bool) or not isinstance(
                self.acquire_timeout_seconds, (int, float)
            ):
                raise ValueError(
                    "acquire_timeout_seconds must be a non-negative number or None."
                )
            if (
                not math.isfinite(self.acquire_timeout_seconds)
                or self.acquire_timeout_seconds < 0
            ):
                raise ValueError(
                    "acquire_timeout_seconds must be finite and non-negative."
                )

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        acquire_timeout_seconds: float | None = ARGON2_DEFAULT_ACQUIRE_TIMEOUT_SECONDS,
    ) -> PasswordHasherConfig:
        """Build a validated Argon2id configuration from centralized Settings."""
        return cls(
            memory_cost_kib=settings.argon2_memory_cost_kib,
            time_cost=settings.argon2_time_cost,
            parallelism=settings.argon2_parallelism,
            hash_len=ARGON2_DEFAULT_HASH_LEN,
            salt_len=ARGON2_DEFAULT_SALT_LEN,
            max_concurrency=settings.argon2_max_concurrency,
            acquire_timeout_seconds=acquire_timeout_seconds,
        )


class PasswordHashingService:
    """Thread-safe, concurrency-bounded Argon2id password hashing service.

    Concurrency note: the ``BoundedSemaphore`` bounds simultaneous Argon2id
    hashing and verification operations within a single Python process. Multi-
    worker deployments must account for ``workers * max_concurrency`` in their
    host memory budget.
    """

    def __init__(self, config: PasswordHasherConfig | None = None) -> None:
        self._config = config if config is not None else PasswordHasherConfig()
        self._hasher = PasswordHasher(
            time_cost=self._config.time_cost,
            memory_cost=self._config.memory_cost_kib,
            parallelism=self._config.parallelism,
            hash_len=self._config.hash_len,
            salt_len=self._config.salt_len,
            type=Type.ID,
        )
        self._semaphore = threading.BoundedSemaphore(self._config.max_concurrency)
        self._dummy_lock = threading.Lock()
        self._dummy_hash: str | None = None

    @classmethod
    def from_settings(
        cls,
        settings: Settings | None = None,
        *,
        acquire_timeout_seconds: float | None = ARGON2_DEFAULT_ACQUIRE_TIMEOUT_SECONDS,
    ) -> PasswordHashingService:
        """Create a service configured from centralized application Settings."""
        resolved = settings if settings is not None else get_settings()
        return cls(
            PasswordHasherConfig.from_settings(
                resolved,
                acquire_timeout_seconds=acquire_timeout_seconds,
            )
        )

    @property
    def config(self) -> PasswordHasherConfig:
        """Return the immutable validated Argon2id configuration."""
        return self._config

    @contextmanager
    def _acquire_permit(self) -> Iterator[None]:
        """Acquire a concurrency permit and always release it on exit or error."""
        timeout = self._config.acquire_timeout_seconds
        acquired = (
            self._semaphore.acquire()
            if timeout is None
            else self._semaphore.acquire(timeout=timeout)
        )
        if not acquired:
            raise PasswordHashingConcurrencyError(
                "Password hashing concurrency limit reached; try again shortly."
            )
        try:
            yield
        finally:
            self._semaphore.release()

    def _get_or_create_dummy_hash(self) -> str:
        """Lazily generate a valid Argon2id dummy hash matching current parameters."""
        if self._dummy_hash is None:
            with self._dummy_lock:
                if self._dummy_hash is None:
                    # Use high-entropy random input that cannot match a real password.
                    dummy_secret = secrets.token_urlsafe(32)
                    with self._acquire_permit():
                        try:
                            self._dummy_hash = self._hasher.hash(dummy_secret)
                        except HashingError:
                            raise PasswordHashingError(
                                "Unable to initialize dummy password hash."
                            ) from None
        return self._dummy_hash

    def hash_password(self, password: str) -> str:
        """Hash a plaintext password using Argon2id with a fresh random salt."""
        if not isinstance(password, str) or not password:
            raise ValueError("Password must be a non-empty string.")
        with self._acquire_permit():
            try:
                return self._hasher.hash(password)
            except HashingError:
                raise PasswordHashingError("Password hashing failed.") from None

    def verify_password(self, password: str, encoded_hash: str) -> bool:
        """Verify a password against an Argon2id PHC hash string safely.

        Rejects malformed or non-Argon2id hashes without raising raw exceptions
        or leaking passwords/hashes.
        """
        if not isinstance(password, str):
            raise TypeError("Password must be a string.")
        if (
            not password
            or not isinstance(encoded_hash, str)
            or not encoded_hash.startswith(ARGON2ID_HASH_PREFIX)
        ):
            return False

        try:
            params = extract_parameters(encoded_hash)
        except InvalidHashError:
            return False

        if (
            params.type is not Type.ID
            or params.memory_cost > ARGON2_MAX_MEMORY_COST_KIB
            or params.time_cost > ARGON2_MAX_TIME_COST
            or params.parallelism > ARGON2_MAX_PARALLELISM
        ):
            return False

        with self._acquire_permit():
            try:
                return bool(self._hasher.verify(encoded_hash, password))
            except (VerifyMismatchError, InvalidHashError, VerificationError):
                return False

    def needs_rehash(self, encoded_hash: str) -> bool:
        """Return True if a valid Argon2id hash does not match current parameters.

        Returns False safely for malformed or non-Argon2id inputs rather than
        raising raw exceptions.
        """
        if (
            not isinstance(encoded_hash, str)
            or not encoded_hash.startswith(ARGON2ID_HASH_PREFIX)
        ):
            return False
        try:
            return bool(self._hasher.check_needs_rehash(encoded_hash))
        except InvalidHashError:
            return False

    def verify_dummy(self, password: str = _DUMMY_VERIFICATION_INPUT) -> bool:
        """Execute a genuine Argon2id verification against a dummy hash.

        Always returns False. Used on unknown-account login paths to reduce
        timing differences between nonexistent and existing accounts.
        """
        if not isinstance(password, str):
            raise TypeError("Password must be a string.")
        probe = password if password else _DUMMY_VERIFICATION_INPUT
        dummy_hash = self._get_or_create_dummy_hash()
        with self._acquire_permit():
            try:
                self._hasher.verify(dummy_hash, probe)
            except (VerifyMismatchError, InvalidHashError, VerificationError):
                pass
        return False

    async def hash_password_async(self, password: str) -> str:
        """Hash a password off the asyncio event loop using a worker thread."""
        return await asyncio.to_thread(self.hash_password, password)

    async def verify_password_async(self, password: str, encoded_hash: str) -> bool:
        """Verify a password off the asyncio event loop using a worker thread."""
        return await asyncio.to_thread(self.verify_password, password, encoded_hash)

    async def verify_dummy_async(
        self,
        password: str = _DUMMY_VERIFICATION_INPUT,
    ) -> bool:
        """Execute dummy Argon2id verification off the asyncio event loop."""
        return await asyncio.to_thread(self.verify_dummy, password)

    def __repr__(self) -> str:
        """Return a safe representation containing only non-sensitive settings."""
        cfg = self._config
        return (
            f"<PasswordHashingService memory_cost_kib={cfg.memory_cost_kib} "
            f"time_cost={cfg.time_cost} parallelism={cfg.parallelism} "
            f"hash_len={cfg.hash_len} salt_len={cfg.salt_len} "
            f"max_concurrency={cfg.max_concurrency}>"
        )
