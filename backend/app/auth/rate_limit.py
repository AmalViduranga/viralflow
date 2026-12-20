"""PostgreSQL-backed progressive authentication rate-limiting service.

Reuses the existing ``auth_rate_limits`` table (no Redis or extra brokers) to
protect login, MFA verification, recovery code redemption, password changes,
and recovery-code regeneration against brute-force and resource exhaustion.

Design guarantees:
- Bucket identifiers are strictly keyed HMAC-SHA256 digests using runtime
  ``AUTH_HASH_PEPPER``; plaintext emails and IP addresses are never stored.
- Missing client IPs map deterministically to a dedicated sentinel bucket so
  IP-scoped protection never crashes or fails open.
- Uses atomic ``INSERT ... ON CONFLICT (scope, bucket_key) DO UPDATE`` SQL
  expressions to prevent concurrent increment races and always updates
  ``updated_at``.
- Documented progressive cooldown schedule (15-minute window, 5 free failures,
  then 30s -> 60s -> 300s -> 900s max cooldown) ensures automatic recovery and
  prevents permanent administrator lockout.
- Fails closed (``RateLimitConfigurationError`` / ``AuthStorageUnavailableError``)
  when ``AUTH_HASH_PEPPER`` is unset or PostgreSQL is unreachable.
- Provides bounded expired-record cleanup preserving active/blocked buckets.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import hmac
import math
from typing import TYPE_CHECKING
import uuid

from sqlalchemy import and_, case, delete, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth.exceptions import (
    AuthStorageUnavailableError,
    RateLimitConfigurationError,
    RateLimitedError,
)
from app.auth.sessions import _as_utc, _resolve_now
from app.core.config import AUTH_HASH_PEPPER_MIN_BYTES
from app.models.audit_log import AuditLog
from app.models.auth_rate_limit import AuthRateLimit, AuthRateLimitScope

if TYPE_CHECKING:
    from app.core.config import Settings

AUDIT_ACTION_RATE_LIMITED = "auth.rate_limited"

RATE_LIMIT_DEFAULT_WINDOW_SECONDS = 900  # 15 minutes
RATE_LIMIT_DEFAULT_FREE_FAILURES = 5
RATE_LIMIT_DEFAULT_COOLDOWN_STEPS_SECONDS: tuple[int, ...] = (30, 60, 300, 900)
RATE_LIMIT_DEFAULT_CLEANUP_RETENTION_HOURS = 24
RATE_LIMIT_MIN_CLEANUP_RETENTION_HOURS = 1
RATE_LIMIT_MAX_CLEANUP_RETENTION_HOURS = 168
RATE_LIMIT_DEFAULT_CLEANUP_BATCH_SIZE = 100
RATE_LIMIT_MAX_CLEANUP_BATCH_SIZE = 1000

_RATE_LIMIT_HMAC_DOMAIN = b"viralflow:rate-limit:v1:"
_MISSING_CLIENT_IP_SENTINEL = "unknown-client-ip"
_MISSING_ACCOUNT_SENTINEL = "invalid-account-input"


@dataclass(frozen=True, slots=True)
class RateLimitConfig:
    """Validated progressive throttling window and cooldown schedule."""

    window_seconds: int = RATE_LIMIT_DEFAULT_WINDOW_SECONDS
    free_failures: int = RATE_LIMIT_DEFAULT_FREE_FAILURES
    cooldown_steps_seconds: tuple[int, ...] = RATE_LIMIT_DEFAULT_COOLDOWN_STEPS_SECONDS

    def __post_init__(self) -> None:
        if (
            isinstance(self.window_seconds, bool)
            or not isinstance(self.window_seconds, int)
            or not (60 <= self.window_seconds <= 86400)
        ):
            raise ValueError("window_seconds must be an integer between 60 and 86400.")
        if (
            isinstance(self.free_failures, bool)
            or not isinstance(self.free_failures, int)
            or not (1 <= self.free_failures <= 20)
        ):
            raise ValueError("free_failures must be an integer between 1 and 20.")
        if not self.cooldown_steps_seconds:
            raise ValueError("cooldown_steps_seconds must contain at least one cooldown.")
        prev = 0
        for step in self.cooldown_steps_seconds:
            if isinstance(step, bool) or not isinstance(step, int) or step < 1 or step > 3600:
                raise ValueError(
                    "Each cooldown step must be an integer between 1 and 3600 seconds."
                )
            if step < prev:
                raise ValueError("cooldown_steps_seconds must be non-decreasing.")
            prev = step

    def cooldown_for_failure_count(self, failure_count: int) -> int | None:
        """Return cooldown seconds for a given failure count, or None if within free tier."""
        if failure_count <= self.free_failures:
            return None
        step_idx = min(
            failure_count - self.free_failures - 1,
            len(self.cooldown_steps_seconds) - 1,
        )
        return self.cooldown_steps_seconds[step_idx]


@dataclass(frozen=True, slots=True)
class RateLimitStatus:
    """Sanitized status of a single rate-limit bucket (never exposes bucket_key)."""

    scope: AuthRateLimitScope
    failure_count: int
    blocked_until: datetime | None
    retry_after_seconds: int = 0


@dataclass(frozen=True, slots=True)
class RateLimitCleanupResult:
    """Summary of bounded expired rate-limit cleanup."""

    deleted_count: int
    cutoff: datetime


def compute_rate_limit_bucket_key(
    *,
    scope: AuthRateLimitScope,
    subject: str | None,
    pepper: bytes,
) -> str:
    """Compute a privacy-preserving keyed HMAC-SHA256 bucket key for ``auth_rate_limits``."""
    if not isinstance(pepper, bytes) or len(pepper) < AUTH_HASH_PEPPER_MIN_BYTES:
        raise RateLimitConfigurationError(
            "AUTH_HASH_PEPPER is required for rate-limit bucket hashing."
        )
    if isinstance(subject, str) and subject.strip():
        normalized = subject.strip().lower()
    elif scope is AuthRateLimitScope.LOGIN_ACCOUNT:
        normalized = _MISSING_ACCOUNT_SENTINEL
    else:
        normalized = _MISSING_CLIENT_IP_SENTINEL

    payload = (
        _RATE_LIMIT_HMAC_DOMAIN
        + f"{scope.value}:{normalized}".encode("utf-8")
    )
    return hmac.new(pepper, payload, hashlib.sha256).hexdigest()


class RateLimitService:
    """PostgreSQL progressive rate-limiting service backed by ``auth_rate_limits``."""

    def __init__(
        self,
        *,
        pepper: bytes,
        config: RateLimitConfig | None = None,
    ) -> None:
        if not isinstance(pepper, bytes) or len(pepper) < AUTH_HASH_PEPPER_MIN_BYTES:
            raise RateLimitConfigurationError(
                f"AUTH_HASH_PEPPER must be at least {AUTH_HASH_PEPPER_MIN_BYTES} bytes."
            )
        self._pepper = pepper
        self._config = config or RateLimitConfig()

    @classmethod
    def from_settings(cls, settings: Settings) -> RateLimitService:
        """Construct from centralized ``Settings``, failing closed if pepper is unset."""
        if settings.auth_hash_pepper is None:
            raise RateLimitConfigurationError(
                "AUTH_HASH_PEPPER is not configured in environment settings."
            )
        return cls(
            pepper=settings.auth_hash_pepper.get_secret_value().encode("utf-8"),
        )

    @property
    def config(self) -> RateLimitConfig:
        """Return active progressive throttling configuration."""
        return self._config

    def bucket_key(
        self,
        *,
        scope: AuthRateLimitScope,
        subject: str | None,
    ) -> str:
        """Derive a keyed HMAC-SHA256 digest for ``(scope, subject)``."""
        return compute_rate_limit_bucket_key(
            scope=scope,
            subject=subject,
            pepper=self._pepper,
        )

    def check_allowed(
        self,
        db: Session,
        *,
        scope: AuthRateLimitScope,
        subject: str | None,
        now: datetime | None = None,
        record_audit_on_block: bool = True,
    ) -> None:
        """Verify bucket is not in an active cooldown; raise ``RateLimitedError`` if blocked."""
        current_time = _resolve_now(now)
        key = self.bucket_key(scope=scope, subject=subject)

        try:
            blocked_until = db.execute(
                select(AuthRateLimit.blocked_until).where(
                    AuthRateLimit.scope == scope.value,
                    AuthRateLimit.bucket_key == key,
                )
            ).scalar_one_or_none()
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        if blocked_until is None:
            return

        blocked_utc = _as_utc(blocked_until)
        if current_time < blocked_utc:
            retry_after = max(1, math.ceil((blocked_utc - current_time).total_seconds()))
            if record_audit_on_block:
                try:
                    db.add(
                        AuditLog(
                            id=uuid.uuid4(),
                            actor_id=None,
                            channel_id=None,
                            action=AUDIT_ACTION_RATE_LIMITED,
                            entity_type="auth_rate_limit",
                            entity_id=None,
                            details={
                                "scope": scope.value,
                                "retry_after_seconds": retry_after,
                            },
                            created_at=current_time,
                        )
                    )
                    db.flush()
                except SQLAlchemyError:
                    raise AuthStorageUnavailableError() from None
            raise RateLimitedError(retry_after_seconds=retry_after)

    def build_failure_upsert_statement(
        self,
        *,
        dialect_name: str,
        scope: AuthRateLimitScope,
        bucket_key: str,
        current_time: datetime,
    ):
        """Build an atomic ``INSERT ... ON CONFLICT DO UPDATE`` statement for a failure."""
        table = AuthRateLimit.__table__
        window_cutoff = current_time - timedelta(seconds=self._config.window_seconds)

        # Window resets once window_seconds have elapsed and no active cooldown remains.
        window_expired = and_(
            table.c.window_started_at <= window_cutoff,
            or_(
                table.c.blocked_until.is_(None),
                table.c.blocked_until <= current_time,
            ),
        )
        # Keep timestamps monotonic under concurrent lock-wait skew so PostgreSQL
        # CHECK constraints (last_attempt_at >= window_started_at and
        # blocked_until >= last_attempt_at) can never fail when an earlier-timestamped
        # request commits after a newer concurrent failure or reset_bucket() call.
        next_last_attempt_at = case(
            (table.c.last_attempt_at > current_time, table.c.last_attempt_at),
            else_=current_time,
        )
        next_failure_count = case(
            (window_expired, 1),
            else_=table.c.failure_count + 1,
        )
        next_window_started_at = case(
            (window_expired, next_last_attempt_at),
            else_=table.c.window_started_at,
        )

        def _monotonic_blocked_until(candidate_dt: datetime):
            at_least_last_attempt = case(
                (table.c.last_attempt_at > candidate_dt, table.c.last_attempt_at),
                else_=candidate_dt,
            )
            return case(
                (
                    and_(
                        ~window_expired,
                        table.c.blocked_until.is_not(None),
                        table.c.blocked_until > at_least_last_attempt,
                    ),
                    table.c.blocked_until,
                ),
                else_=at_least_last_attempt,
            )

        # Build deterministic progressive cooldown CASE expression using bind timestamps.
        cooldown_whens = []
        free = self._config.free_failures
        steps = self._config.cooldown_steps_seconds
        cooldown_whens.append((next_failure_count <= free, None))
        for idx, seconds in enumerate(steps[:-1]):
            threshold = free + 1 + idx
            cooldown_whens.append(
                (
                    next_failure_count == threshold,
                    _monotonic_blocked_until(current_time + timedelta(seconds=seconds)),
                )
            )
        max_cooldown_until = _monotonic_blocked_until(
            current_time + timedelta(seconds=steps[-1])
        )
        next_blocked_until = case(*cooldown_whens, else_=max_cooldown_until)

        initial_cooldown_sec = self._config.cooldown_for_failure_count(1)
        initial_blocked_until = (
            None
            if initial_cooldown_sec is None
            else current_time + timedelta(seconds=initial_cooldown_sec)
        )

        insert_fn = (
            sqlite.insert if dialect_name == "sqlite" else postgresql.insert
        )
        stmt = insert_fn(AuthRateLimit).values(
            id=uuid.uuid4(),
            scope=scope.value,
            bucket_key=bucket_key,
            failure_count=1,
            window_started_at=current_time,
            blocked_until=initial_blocked_until,
            last_attempt_at=current_time,
            created_at=current_time,
            updated_at=current_time,
        )
        return stmt.on_conflict_do_update(
            index_elements=["scope", "bucket_key"],
            set_={
                "failure_count": next_failure_count,
                "window_started_at": next_window_started_at,
                "blocked_until": next_blocked_until,
                "last_attempt_at": next_last_attempt_at,
                "updated_at": next_last_attempt_at,
            },
        )

    def record_failure(
        self,
        db: Session,
        *,
        scope: AuthRateLimitScope,
        subject: str | None,
        now: datetime | None = None,
    ) -> RateLimitStatus:
        """Atomically record an authentication failure and update progressive cooldown."""
        current_time = _resolve_now(now)
        key = self.bucket_key(scope=scope, subject=subject)
        dialect_name = db.bind.dialect.name if db.bind is not None else "postgresql"

        stmt = self.build_failure_upsert_statement(
            dialect_name=dialect_name,
            scope=scope,
            bucket_key=key,
            current_time=current_time,
        )
        try:
            db.execute(stmt)
            row = db.execute(
                select(AuthRateLimit.failure_count, AuthRateLimit.blocked_until).where(
                    AuthRateLimit.scope == scope.value,
                    AuthRateLimit.bucket_key == key,
                )
            ).one()
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        blocked_utc = _as_utc(row[1]) if row[1] is not None else None
        retry_after = (
            max(1, math.ceil((blocked_utc - current_time).total_seconds()))
            if blocked_utc is not None and current_time < blocked_utc
            else 0
        )
        return RateLimitStatus(
            scope=scope,
            failure_count=int(row[0]),
            blocked_until=blocked_utc,
            retry_after_seconds=retry_after,
        )

    def reset_bucket(
        self,
        db: Session,
        *,
        scope: AuthRateLimitScope,
        subject: str | None,
        now: datetime | None = None,
    ) -> None:
        """Reset failure count and cooldown for a bucket after successful auth."""
        current_time = _resolve_now(now)
        key = self.bucket_key(scope=scope, subject=subject)
        effective_time = case(
            (AuthRateLimit.last_attempt_at > current_time, AuthRateLimit.last_attempt_at),
            else_=current_time,
        )
        try:
            db.execute(
                update(AuthRateLimit)
                .where(
                    AuthRateLimit.scope == scope.value,
                    AuthRateLimit.bucket_key == key,
                )
                .values(
                    failure_count=0,
                    window_started_at=effective_time,
                    blocked_until=None,
                    last_attempt_at=effective_time,
                    updated_at=effective_time,
                )
                .execution_options(synchronize_session=False)
            )
            db.flush()
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

    def purge_expired_rate_limits(
        self,
        db: Session,
        *,
        retention_hours: int = RATE_LIMIT_DEFAULT_CLEANUP_RETENTION_HOURS,
        batch_size: int = RATE_LIMIT_DEFAULT_CLEANUP_BATCH_SIZE,
        now: datetime | None = None,
    ) -> RateLimitCleanupResult:
        """Delete stale, unblocked ``auth_rate_limits`` rows in bounded batches.

        Never deletes buckets with active cooldowns (``blocked_until >= now``)
        or attempts newer than ``now - retention_hours``.
        """
        if (
            isinstance(retention_hours, bool)
            or not isinstance(retention_hours, int)
            or not (
                RATE_LIMIT_MIN_CLEANUP_RETENTION_HOURS
                <= retention_hours
                <= RATE_LIMIT_MAX_CLEANUP_RETENTION_HOURS
            )
        ):
            raise ValueError(
                f"retention_hours must be between {RATE_LIMIT_MIN_CLEANUP_RETENTION_HOURS} "
                f"and {RATE_LIMIT_MAX_CLEANUP_RETENTION_HOURS}."
            )
        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or not (1 <= batch_size <= RATE_LIMIT_MAX_CLEANUP_BATCH_SIZE)
        ):
            raise ValueError(
                f"batch_size must be between 1 and {RATE_LIMIT_MAX_CLEANUP_BATCH_SIZE}."
            )

        current_time = _resolve_now(now)
        cutoff = current_time - timedelta(hours=retention_hours)

        try:
            candidate_ids = (
                db.execute(
                    select(AuthRateLimit.id)
                    .where(
                        AuthRateLimit.last_attempt_at < cutoff,
                        or_(
                            AuthRateLimit.blocked_until.is_(None),
                            AuthRateLimit.blocked_until < current_time,
                        ),
                    )
                    .order_by(AuthRateLimit.last_attempt_at.asc(), AuthRateLimit.id.asc())
                    .limit(batch_size)
                )
                .scalars()
                .all()
            )
            if not candidate_ids:
                return RateLimitCleanupResult(deleted_count=0, cutoff=cutoff)

            result = db.execute(
                delete(AuthRateLimit)
                .where(
                    AuthRateLimit.id.in_(candidate_ids),
                    AuthRateLimit.last_attempt_at < cutoff,
                    or_(
                        AuthRateLimit.blocked_until.is_(None),
                        AuthRateLimit.blocked_until < current_time,
                    ),
                )
                .execution_options(synchronize_session=False)
            )
            db.flush()
            deleted_count = max(int(result.rowcount or 0), 0)
        except SQLAlchemyError:
            raise AuthStorageUnavailableError() from None

        return RateLimitCleanupResult(deleted_count=deleted_count, cutoff=cutoff)

    def __repr__(self) -> str:
        return (
            f"<RateLimitService window_seconds={self._config.window_seconds} "
            f"free_failures={self._config.free_failures} redacted=True>"
        )

    def __str__(self) -> str:
        return self.__repr__()
