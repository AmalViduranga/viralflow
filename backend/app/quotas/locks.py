"""Deterministic, date-independent PostgreSQL advisory locks for quota coordination (VF-049/VF-049A).

Lock-ordering invariants (Deadlock-Free by Construction):
- Uses ``pg_advisory_xact_lock`` exclusively (never session-scoped locks).
- Keys are derived deterministically via SHA-256 (never Python's randomized ``hash()``).
- Scope locks are strictly **date- and timestamp-independent**:
  - Rolling windows use ``lock_bucket = "rolling"``.
  - Calendar windows use ``lock_bucket = "calendar"`` (never keyed by ``bucket_start``
    date string), completely eliminating midnight-rollover lock-order inversions
    (SQLSTATE ``40P01``) when concurrent workers straddle Pacific/UTC midnight!
- Physical attempt identity and request_key locks serialize concurrent rekeying
  attempts in the exact same single-pass sorted lock set.
- All lock targets are deduplicated and sorted strictly by ascending signed
  64-bit integer key and acquired in ONE pass BEFORE any ``FOR UPDATE`` row lock.
- Enforces a bounded transaction-local ``lock_timeout`` ceiling (<= 5000ms) on
  PostgreSQL without loosening any stricter caller-configured timeout.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import hashlib
import uuid

from sqlalchemy import text
from sqlalchemy.orm import Session

_LOCK_DOMAIN_PREFIX = b"viralflow:quota_lock_v2:"
DEFAULT_QUOTA_LOCK_TIMEOUT_MS = 5_000


@dataclass(frozen=True, slots=True)
class QuotaLockTarget:
    """Logical scope identity for one PostgreSQL advisory lock."""

    provider: str
    model_id: str
    quota_scope: str
    metric: str
    lock_bucket: str

    def canonical_label(self) -> str:
        return (
            f"{self.provider}\x00{self.model_id}\x00{self.quota_scope}"
            f"\x00{self.metric}\x00{self.lock_bucket}"
        )

    def to_int64_key(self) -> int:
        """Compute deterministic signed 64-bit PostgreSQL advisory lock key."""
        digest = hashlib.sha256(
            _LOCK_DOMAIN_PREFIX + self.canonical_label().encode("utf-8")
        ).digest()
        return int.from_bytes(digest[:8], byteorder="big", signed=True)


def rolling_lock_target(
    *,
    provider: str,
    model_id: str,
    quota_scope: str,
    metric: str,
) -> QuotaLockTarget:
    """Stable lock target for overlapping rolling-window reservations."""
    return QuotaLockTarget(
        provider=provider,
        model_id=model_id,
        quota_scope=quota_scope,
        metric=metric,
        lock_bucket="rolling",
    )


def calendar_lock_target(
    *,
    provider: str,
    model_id: str,
    quota_scope: str,
    metric: str,
) -> QuotaLockTarget:
    """Stable date-independent lock target for calendar-day quota buckets.

    Intentionally excludes ``bucket_start`` so concurrent workers straddling
    midnight or DST transitions always acquire the exact same lock set in
    identical order (eliminating midnight rollover SQLSTATE ``40P01`` deadlocks).
    """
    return QuotaLockTarget(
        provider=provider,
        model_id=model_id,
        quota_scope=quota_scope,
        metric=metric,
        lock_bucket="calendar",
    )


def cooldown_lock_target(
    *,
    provider: str,
    model_id: str,
    quota_scope: str,
) -> QuotaLockTarget:
    """Lock target for provider/model durable cooldown and HTTP 402 block state."""
    return QuotaLockTarget(
        provider=provider,
        model_id=model_id,
        quota_scope=quota_scope,
        metric="__cooldown__",
        lock_bucket="state",
    )


def physical_attempt_lock_target(
    *,
    provider: str,
    quota_scope: str,
    physical_attempt_id: uuid.UUID,
) -> QuotaLockTarget:
    """Lock target serializing concurrent rekeying of the same ``physical_attempt_id``."""
    return QuotaLockTarget(
        provider=provider,
        model_id="",
        quota_scope=quota_scope,
        metric="__physical_attempt__",
        lock_bucket=str(physical_attempt_id),
    )


def request_key_lock_target(
    *,
    provider: str,
    quota_scope: str,
    request_key: str,
) -> QuotaLockTarget:
    """Lock target serializing concurrent requests sharing the same ``request_key``."""
    return QuotaLockTarget(
        provider=provider,
        model_id="",
        quota_scope=quota_scope,
        metric="__request_key__",
        lock_bucket=request_key,
    )


def sorted_unique_lock_keys(targets: Iterable[QuotaLockTarget]) -> tuple[int, ...]:
    """Deduplicate and sort signed 64-bit advisory lock keys in ascending order."""
    return tuple(sorted({target.to_int64_key() for target in targets}))


def _clamp_pg_lock_timeout(db: Session, *, max_timeout_ms: int = DEFAULT_QUOTA_LOCK_TIMEOUT_MS) -> None:
    """Apply bounded transaction-local ``lock_timeout`` without loosening stricter caller values."""
    current_raw = db.execute(
        text("SELECT setting::bigint FROM pg_catalog.pg_settings WHERE name = 'lock_timeout'")
    ).scalar_one_or_none()
    current_ms = int(current_raw) if current_raw is not None else 0
    if current_ms == 0 or current_ms > max_timeout_ms:
        db.execute(
            text("SELECT pg_catalog.set_config('lock_timeout', :val, true)"),
            {"val": f"{max_timeout_ms}ms"},
        )


def acquire_quota_advisory_locks(
    db: Session,
    targets: Iterable[QuotaLockTarget],
    *,
    lock_timeout_ms: int = DEFAULT_QUOTA_LOCK_TIMEOUT_MS,
) -> tuple[int, ...]:
    """Acquire all required ``pg_advisory_xact_lock`` keys in one ascending pass.

    Returns the acquired key tuple. On non-PostgreSQL backends (offline SQLite
    unit tests), returns the deterministic sorted keys without issuing
    PostgreSQL-specific SQL.
    """
    keys = sorted_unique_lock_keys(targets)
    if not keys:
        return ()
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        _clamp_pg_lock_timeout(db, max_timeout_ms=lock_timeout_ms)
        for key in keys:
            db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    return keys
