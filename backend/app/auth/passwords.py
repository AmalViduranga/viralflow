"""Resource-bounded Argon2id password hashing and verification service."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import math
import secrets
import threading
import time

from argon2 import Parameters, PasswordHasher, Type, extract_parameters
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
ARGON2_VERIFY_MIN_HASH_LEN = 16
ARGON2_VERIFY_MIN_SALT_LEN = 8
ARGON2_SUPPORTED_VERSION = 19
ARGON2_MAX_ENCODED_HASH_LENGTH = 512
ARGON2_DEFAULT_ACQUIRE_TIMEOUT_SECONDS = 5.0
ARGON2ID_HASH_PREFIX = "$argon2id$"
_DUMMY_VERIFICATION_INPUT = "viralflow-dummy-verification-probe"


class PasswordHashingError(RuntimeError):
    """Raised when Argon2id hashing fails unexpectedly (never includes secrets)."""


class PasswordHashingConcurrencyError(PasswordHashingError):
    """Raised when the bounded Argon2id concurrency or memory guard times out."""


def _require_exact_int(name: str, value: object) -> int:
    """Validate that a parameter is an int and not a bool."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer.")
    return value


class Argon2ResourceGuard:
    """Thread-safe coordinator bounding both Argon2id concurrency and aggregate RAM.

    Enforces two invariants simultaneously across all operations sharing a guard:
    1. At most ``max_concurrency`` Argon2id operations run concurrently.
    2. Sum of active Argon2id memory costs never exceeds ``max_total_memory_kib``
       (capped at ``ARGON2_MAX_CONCURRENT_MEMORY_KIB`` = 256 MiB), covering both
       new hashes and verifications of historical hashes with higher memory cost.
    """

    def __init__(
        self,
        *,
        max_concurrency: int = ARGON2_DEFAULT_MAX_CONCURRENCY,
        max_total_memory_kib: int = ARGON2_MAX_CONCURRENT_MEMORY_KIB,
    ) -> None:
        validated_concurrency = _require_exact_int("max_concurrency", max_concurrency)
        validated_memory = _require_exact_int(
            "max_total_memory_kib", max_total_memory_kib
        )

        if not (ARGON2_MIN_CONCURRENCY <= validated_concurrency <= ARGON2_MAX_CONCURRENCY):
            raise ValueError(
                f"max_concurrency must be between {ARGON2_MIN_CONCURRENCY} and "
                f"{ARGON2_MAX_CONCURRENCY}."
            )
        if not (
            ARGON2_MIN_MEMORY_COST_KIB
            <= validated_memory
            <= ARGON2_MAX_CONCURRENT_MEMORY_KIB
        ):
            raise ValueError(
                f"max_total_memory_kib must be between {ARGON2_MIN_MEMORY_COST_KIB} "
                f"and {ARGON2_MAX_CONCURRENT_MEMORY_KIB} KiB."
            )

        self._max_concurrency = validated_concurrency
        self._max_total_memory_kib = validated_memory
        self._condition = threading.Condition(threading.Lock())
        self._active_operations = 0
        self._active_memory_kib = 0

    @property
    def max_concurrency(self) -> int:
        """Return the maximum number of simultaneous Argon2id operations."""
        return self._max_concurrency

    @property
    def max_total_memory_kib(self) -> int:
        """Return the maximum aggregate Argon2id memory budget in KiB."""
        return self._max_total_memory_kib

    @property
    def active_operations(self) -> int:
        """Return the current count of in-flight Argon2id operations."""
        with self._condition:
            return self._active_operations

    @property
    def active_memory_kib(self) -> int:
        """Return the current aggregate reserved Argon2id memory in KiB."""
        with self._condition:
            return self._active_memory_kib

    @contextmanager
    def acquire(
        self,
        *,
        memory_cost_kib: int,
        timeout_seconds: float | None,
    ) -> Iterator[None]:
        """Reserve one concurrency slot and ``memory_cost_kib`` until context exit."""
        validated_cost = _require_exact_int("memory_cost_kib", memory_cost_kib)
        if validated_cost <= 0 or validated_cost > self._max_total_memory_kib:
            raise PasswordHashingError(
                "Requested Argon2id memory exceeds the process resource ceiling."
            )

        deadline = (
            None if timeout_seconds is None else time.monotonic() + timeout_seconds
        )
        with self._condition:
            while (
                self._active_operations >= self._max_concurrency
                or self._active_memory_kib + validated_cost
                > self._max_total_memory_kib
            ):
                if deadline is None:
                    self._condition.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise PasswordHashingConcurrencyError(
                            "Password hashing resource limit reached; try again shortly."
                        )
                    self._condition.wait(timeout=remaining)

            self._active_operations += 1
            self._active_memory_kib += validated_cost

        try:
            yield
        finally:
            with self._condition:
                self._active_operations -= 1
                self._active_memory_kib -= validated_cost
                self._condition.notify_all()

    def __repr__(self) -> str:
        """Return a safe diagnostic representation without sensitive data."""
        with self._condition:
            active_ops = self._active_operations
            active_mem = self._active_memory_kib
        return (
            f"<Argon2ResourceGuard max_concurrency={self._max_concurrency} "
            f"max_total_memory_kib={self._max_total_memory_kib} "
            f"active_operations={active_ops} active_memory_kib={active_mem}>"
        )


_process_guard_lock = threading.Lock()
_process_guard: Argon2ResourceGuard | None = None


def get_process_argon2_guard(
    *,
    max_concurrency: int = ARGON2_DEFAULT_MAX_CONCURRENCY,
    max_total_memory_kib: int = ARGON2_MAX_CONCURRENT_MEMORY_KIB,
) -> Argon2ResourceGuard:
    """Return the single shared process-wide Argon2 resource guard.

    Initializes the guard on first use and enforces consistent limits across the
    process: conflicting limits raise ``ValueError`` rather than silently
    creating independent resource budgets.
    """
    global _process_guard
    validated_concurrency = _require_exact_int("max_concurrency", max_concurrency)
    validated_memory = _require_exact_int(
        "max_total_memory_kib", max_total_memory_kib
    )

    with _process_guard_lock:
        if _process_guard is None:
            _process_guard = Argon2ResourceGuard(
                max_concurrency=validated_concurrency,
                max_total_memory_kib=validated_memory,
            )
            return _process_guard

        if (
            _process_guard.max_concurrency != validated_concurrency
            or _process_guard.max_total_memory_kib != validated_memory
        ):
            raise ValueError(
                "Process-wide Argon2 resource guard is already configured with "
                f"max_concurrency={_process_guard.max_concurrency}, "
                f"max_total_memory_kib={_process_guard.max_total_memory_kib}; "
                f"cannot reconfigure with conflicting limits "
                f"(max_concurrency={validated_concurrency}, "
                f"max_total_memory_kib={validated_memory})."
            )
        return _process_guard


def reset_process_argon2_guard() -> None:
    """Reset the shared process-wide guard reference (for isolated test fixtures)."""
    global _process_guard
    with _process_guard_lock:
        _process_guard = None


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
    """Thread-safe, resource-bounded Argon2id password hashing service.

    By default, all ``PasswordHashingService`` instances in a Python process
    share a single process-wide ``Argon2ResourceGuard`` bounding both concurrent
    operations and aggregate memory across hashing, verification, and dummy
    verification. Isolated tests may inject an explicit ``resource_guard``.
    """

    def __init__(
        self,
        config: PasswordHasherConfig | None = None,
        *,
        resource_guard: Argon2ResourceGuard | None = None,
    ) -> None:
        self._config = config if config is not None else PasswordHasherConfig()
        if resource_guard is not None:
            if not isinstance(resource_guard, Argon2ResourceGuard):
                raise TypeError("resource_guard must be an Argon2ResourceGuard.")
            if self._config.memory_cost_kib > resource_guard.max_total_memory_kib:
                raise ValueError(
                    "Configured memory_cost_kib exceeds resource_guard.max_total_memory_kib."
                )
            self._guard = resource_guard
        else:
            self._guard = get_process_argon2_guard(
                max_concurrency=self._config.max_concurrency,
                max_total_memory_kib=ARGON2_MAX_CONCURRENT_MEMORY_KIB,
            )
        self._hasher = PasswordHasher(
            time_cost=self._config.time_cost,
            memory_cost=self._config.memory_cost_kib,
            parallelism=self._config.parallelism,
            hash_len=self._config.hash_len,
            salt_len=self._config.salt_len,
            type=Type.ID,
        )
        self._dummy_lock = threading.Lock()
        self._dummy_hash: str | None = None

    @classmethod
    def from_settings(
        cls,
        settings: Settings | None = None,
        *,
        acquire_timeout_seconds: float | None = ARGON2_DEFAULT_ACQUIRE_TIMEOUT_SECONDS,
        resource_guard: Argon2ResourceGuard | None = None,
    ) -> PasswordHashingService:
        """Create a service configured from centralized application Settings."""
        resolved = settings if settings is not None else get_settings()
        return cls(
            PasswordHasherConfig.from_settings(
                resolved,
                acquire_timeout_seconds=acquire_timeout_seconds,
            ),
            resource_guard=resource_guard,
        )

    @property
    def config(self) -> PasswordHasherConfig:
        """Return the immutable validated Argon2id configuration."""
        return self._config

    @property
    def resource_guard(self) -> Argon2ResourceGuard:
        """Return the shared or injected Argon2ResourceGuard."""
        return self._guard

    @contextmanager
    def _acquire_resources(self, memory_cost_kib: int) -> Iterator[None]:
        """Reserve a concurrency slot and memory budget for one Argon2id operation."""
        with self._guard.acquire(
            memory_cost_kib=memory_cost_kib,
            timeout_seconds=self._config.acquire_timeout_seconds,
        ):
            yield

    def _parse_safe_argon2id_parameters(
        self,
        encoded_hash: str,
    ) -> Parameters | None:
        """Validate PHC header and enforce safe resource limits before native verify."""
        if (
            not isinstance(encoded_hash, str)
            or not encoded_hash.startswith(ARGON2ID_HASH_PREFIX)
            or len(encoded_hash) > ARGON2_MAX_ENCODED_HASH_LENGTH
        ):
            return None

        try:
            params = extract_parameters(encoded_hash)
        except InvalidHashError:
            return None

        max_allowed_memory_kib = min(
            ARGON2_MAX_MEMORY_COST_KIB,
            self._guard.max_total_memory_kib,
        )
        if (
            params.type is not Type.ID
            or params.version != ARGON2_SUPPORTED_VERSION
            or not (ARGON2_MIN_TIME_COST <= params.time_cost <= ARGON2_MAX_TIME_COST)
            or not (ARGON2_MIN_PARALLELISM <= params.parallelism <= ARGON2_MAX_PARALLELISM)
            or params.memory_cost < 8 * params.parallelism
            or params.memory_cost > max_allowed_memory_kib
            or not (ARGON2_VERIFY_MIN_HASH_LEN <= params.hash_len <= ARGON2_MAX_HASH_LEN)
            or not (ARGON2_VERIFY_MIN_SALT_LEN <= params.salt_len <= ARGON2_MAX_SALT_LEN)
        ):
            return None
        return params

    def _get_or_create_dummy_hash(self) -> str:
        """Lazily generate a valid Argon2id dummy hash matching current parameters."""
        if self._dummy_hash is None:
            with self._dummy_lock:
                if self._dummy_hash is None:
                    # Use high-entropy random input that cannot match a real password.
                    dummy_secret = secrets.token_urlsafe(32)
                    with self._acquire_resources(self._config.memory_cost_kib):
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
        with self._acquire_resources(self._config.memory_cost_kib):
            try:
                return self._hasher.hash(password)
            except HashingError:
                raise PasswordHashingError("Password hashing failed.") from None

    def verify_password(self, password: str, encoded_hash: str) -> bool:
        """Verify a password against an Argon2id PHC hash string safely.

        Inspects encoded hash parameters and reserves the encoded hash's actual
        memory cost from the shared resource guard before invoking native
        Argon2id verification. Rejects malformed, unsupported, and out-of-budget
        hashes without raising raw exceptions or leaking secrets.
        """
        if not isinstance(password, str):
            raise TypeError("Password must be a string.")
        if not password:
            return False

        params = self._parse_safe_argon2id_parameters(encoded_hash)
        if params is None:
            return False

        with self._acquire_resources(params.memory_cost):
            try:
                return bool(self._hasher.verify(encoded_hash, password))
            except (VerifyMismatchError, InvalidHashError, VerificationError):
                return False

    def needs_rehash(self, encoded_hash: str) -> bool:
        """Return True if a valid, verifiable Argon2id hash differs from active config.

        Returns False safely for malformed, non-Argon2id, or unreasonable hashes
        rather than raising raw exceptions.
        """
        if self._parse_safe_argon2id_parameters(encoded_hash) is None:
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
        with self._acquire_resources(self._config.memory_cost_kib):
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
