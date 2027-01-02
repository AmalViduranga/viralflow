"""Timezone-aware calendar windows, rolling windows, Retry-After, and backoff helpers (VF-049/VF-049A)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
import math
import random
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.quotas.errors import QuotaConfigurationError, QuotaValidationError

JitterFn = Callable[[float, float], float]

# Maximum UTC timestamp representable across Python datetime, ISO-8601 JSON,
# SQLite, and PostgreSQL timestamptz. Used strictly as the conservative ceiling
# for unrepresentable provider Retry-After values (never to shorten valid waits).
MAX_REPRESENTABLE_COOLDOWN_UTC = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)
MAX_REPRESENTABLE_WAIT_SECONDS = int(
    (MAX_REPRESENTABLE_COOLDOWN_UTC - datetime(1970, 1, 1, tzinfo=UTC)).total_seconds()
)
# Local fallback cooldown ceiling (never applied to valid provider Retry-After deadlines).
MAX_LOCAL_COOLDOWN_SECONDS = 30 * 86_400
DEFAULT_MAX_RETRY_AFTER_SECONDS: int | None = None

_ASCII_NUMERIC_RE = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$")
_UNREPRESENTABLE_HTTP_DATE_YEAR_RE = re.compile(
    r"^[A-Za-z]{3},\s+\d{1,2}\s+[A-Za-z]{3}\s+(\d{5,})\s+\d{2}:\d{2}:\d{2}\s+(?:GMT|UTC|[+-]\d{4})$"
)
_MAX_RAW_NUMERIC_HEADER_CHARS = 65_536


@dataclass(frozen=True, slots=True)
class WindowBounds:
    """Half-open UTC window boundaries ``[bucket_start, bucket_end)``."""

    bucket_start: datetime
    bucket_end: datetime

    def __post_init__(self) -> None:
        start = ensure_utc(self.bucket_start, field_name="bucket_start")
        end = ensure_utc(self.bucket_end, field_name="bucket_end")
        if end <= start:
            raise QuotaValidationError("bucket_end must be strictly greater than bucket_start.")
        object.__setattr__(self, "bucket_start", start)
        object.__setattr__(self, "bucket_end", end)


@dataclass(frozen=True, slots=True)
class ParsedRetryAfter:
    """Structured result of parsing an HTTP ``Retry-After`` header."""

    valid: bool
    wait_seconds: int | None
    retry_at: datetime | None
    was_clamped: bool
    was_past_date: bool
    source: str  # "delta_seconds" | "http_date" | "missing" | "invalid"
    is_unrepresentable: bool = False


@dataclass(frozen=True, slots=True)
class RetryDecision:
    """Bounded exponential backoff and provider Retry-After decision."""

    should_retry: bool
    should_defer: bool
    delay_seconds: int | None
    retry_at: datetime | None
    retry_after_parsed: ParsedRetryAfter
    reason: str


def ensure_utc(value: datetime, *, field_name: str) -> datetime:
    """Require a timezone-aware datetime and normalize it to UTC."""
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise QuotaValidationError(f"{field_name} must be a timezone-aware datetime.")
    return value.astimezone(UTC)


def validate_timezone_name(timezone_name: str) -> ZoneInfo:
    """Validate an IANA timezone name deterministically via ``zoneinfo.ZoneInfo``."""
    if not isinstance(timezone_name, str) or not timezone_name.strip():
        raise QuotaConfigurationError("reset_timezone must be a non-empty IANA timezone name.")
    cleaned = timezone_name.strip()
    if cleaned != timezone_name or len(cleaned) > 64:
        raise QuotaConfigurationError("Invalid reset_timezone value.")
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise QuotaConfigurationError("Unknown or unsupported IANA timezone.") from exc


def compute_calendar_day_bounds(at_utc: datetime, timezone_name: str) -> WindowBounds:
    """Compute exact UTC ``[bucket_start, bucket_end)`` for the local calendar day.

    Accurately handles 23-hour spring-forward DST days, 25-hour fall-back DST
    days, month/year rollovers, leap days, and exact midnight transitions in
    the configured IANA timezone (e.g., ``America/Los_Angeles``).
    """
    utc_instant = ensure_utc(at_utc, field_name="at_utc")
    tz = validate_timezone_name(timezone_name)
    local_dt = utc_instant.astimezone(tz)
    local_date = local_dt.date()
    next_local_date = local_date + timedelta(days=1)

    start_local = datetime(
        local_date.year,
        local_date.month,
        local_date.day,
        0,
        0,
        0,
        tzinfo=tz,
        fold=0,
    )
    end_local = datetime(
        next_local_date.year,
        next_local_date.month,
        next_local_date.day,
        0,
        0,
        0,
        tzinfo=tz,
        fold=0,
    )
    return WindowBounds(
        bucket_start=start_local.astimezone(UTC),
        bucket_end=end_local.astimezone(UTC),
    )


def compute_rolling_bounds(at_utc: datetime, window_seconds: int) -> WindowBounds:
    """Compute ``[at_utc, at_utc + window_seconds)`` ledger metadata for a rolling row."""
    if isinstance(window_seconds, bool) or not isinstance(window_seconds, int) or window_seconds < 1:
        raise QuotaValidationError("window_seconds must be a positive integer.")
    utc_instant = ensure_utc(at_utc, field_name="at_utc")
    return WindowBounds(
        bucket_start=utc_instant,
        bucket_end=utc_instant + timedelta(seconds=window_seconds),
    )


def rolling_window_cutoff(at_utc: datetime, window_seconds: int) -> datetime:
    """Return the inclusive lower cutoff ``at_utc - window_seconds`` for active rolling rows.

    Matches ADR-0005 / Design Doc Section 7: rows with ``created_at >= cutoff``
    (Group A) or ``dispatched_at >= cutoff`` (Group B) are counted as active.
    """
    if isinstance(window_seconds, bool) or not isinstance(window_seconds, int) or window_seconds < 1:
        raise QuotaValidationError("window_seconds must be a positive integer.")
    utc_instant = ensure_utc(at_utc, field_name="at_utc")
    return utc_instant - timedelta(seconds=window_seconds)


def _safe_add_seconds(
    base_utc: datetime,
    seconds: int,
    *,
    max_wait_seconds: int | None = None,
) -> tuple[int, datetime, bool, bool]:
    """Add seconds to ``base_utc`` safely without shortening valid representable deadlines.

    Returns ``(bounded_seconds, target_utc, was_clamped, is_unrepresentable)``.
    When ``max_wait_seconds`` is ``None``, all valid representable UTC timestamps
    up to ``MAX_REPRESENTABLE_COOLDOWN_UTC`` are preserved verbatim without clamping.
    """
    max_representable = max(
        0,
        int((MAX_REPRESENTABLE_COOLDOWN_UTC - base_utc).total_seconds()),
    )
    is_unrepresentable = seconds > max_representable
    if max_wait_seconds is not None:
        effective_cap = min(max_wait_seconds, max_representable)
        was_clamped = seconds > effective_cap
        bounded = min(seconds, effective_cap)
        target = (
            MAX_REPRESENTABLE_COOLDOWN_UTC
            if bounded == max_representable and is_unrepresentable
            else base_utc + timedelta(seconds=bounded)
        )
        return bounded, target, was_clamped, is_unrepresentable

    if is_unrepresentable:
        return max_representable, MAX_REPRESENTABLE_COOLDOWN_UTC, True, True
    return seconds, base_utc + timedelta(seconds=seconds), False, False


def parse_retry_after(
    header_value: str | None,
    *,
    now_utc: datetime,
    max_wait_seconds: int | None = DEFAULT_MAX_RETRY_AFTER_SECONDS,
) -> ParsedRetryAfter:
    """Parse HTTP ``Retry-After`` delta-seconds or HTTP-date without shortening valid deadlines.

    - Valid representable numeric and HTTP-date deadlines (including multi-week or
      multi-month waits such as 45 days / 3,888,000s) are preserved verbatim when
      ``max_wait_seconds`` is ``None``.
    - Unrepresentable extreme future deadlines (e.g. overflowing Python ``datetime``
      or year >= 10000) fail conservatively to ``MAX_REPRESENTABLE_COOLDOWN_UTC``
      with ``is_unrepresentable=True`` instead of overflowing or failing open.
    """
    now = ensure_utc(now_utc, field_name="now_utc")
    if max_wait_seconds is not None:
        if (
            isinstance(max_wait_seconds, bool)
            or not isinstance(max_wait_seconds, int)
            or max_wait_seconds < 1
        ):
            raise QuotaValidationError("max_wait_seconds must be a positive integer.")

    if header_value is None:
        return ParsedRetryAfter(
            valid=False,
            wait_seconds=None,
            retry_at=None,
            was_clamped=False,
            was_past_date=False,
            source="missing",
        )

    raw = header_value.strip()
    if not raw:
        return ParsedRetryAfter(
            valid=False,
            wait_seconds=None,
            retry_at=None,
            was_clamped=False,
            was_past_date=False,
            source="invalid",
        )

    # 1. Explicit ASCII non-negative integer or decimal delta-seconds.
    #    - Rejects non-ASCII Unicode digits (e.g. '²', Arabic-Indic digits).
    #    - Strips leading zeros BEFORE int() conversion so inputs like '0'*5000 + '60'
    #      never hit Python's 4300-digit integer conversion limit.
    #    - Uses exact integer ceiling for fractional values to avoid float overflow.
    if len(raw) <= _MAX_RAW_NUMERIC_HEADER_CHARS and _ASCII_NUMERIC_RE.fullmatch(raw):
        if "." in raw:
            raw_int, raw_frac = raw.split(".", 1)
        else:
            raw_int, raw_frac = raw, ""
        int_part = raw_int.lstrip("0") or "0"
        if len(int_part) > 15:
            max_rep = max(0, int((MAX_REPRESENTABLE_COOLDOWN_UTC - now).total_seconds()))
            if max_wait_seconds is not None and max_wait_seconds < max_rep:
                return ParsedRetryAfter(
                    valid=True,
                    wait_seconds=max_wait_seconds,
                    retry_at=now + timedelta(seconds=max_wait_seconds),
                    was_clamped=True,
                    was_past_date=False,
                    source="delta_seconds",
                    is_unrepresentable=True,
                )
            return ParsedRetryAfter(
                valid=True,
                wait_seconds=max_rep,
                retry_at=MAX_REPRESENTABLE_COOLDOWN_UTC,
                was_clamped=True,
                was_past_date=False,
                source="delta_seconds",
                is_unrepresentable=True,
            )

        whole_seconds = int(int_part)
        has_nonzero_frac = any(ch != "0" for ch in raw_frac)
        seconds = whole_seconds + (1 if has_nonzero_frac else 0)
        clamped, retry_at, was_clamped, is_unrep = _safe_add_seconds(
            now, seconds, max_wait_seconds=max_wait_seconds
        )
        return ParsedRetryAfter(
            valid=True,
            wait_seconds=clamped,
            retry_at=retry_at,
            was_clamped=was_clamped,
            was_past_date=False,
            source="delta_seconds",
            is_unrepresentable=is_unrep,
        )

    if len(raw) > 128:
        return ParsedRetryAfter(
            valid=False,
            wait_seconds=None,
            retry_at=None,
            was_clamped=False,
            was_past_date=False,
            source="invalid",
        )

    # 2. HTTP-date per RFC 9110 / RFC 7231 (with OverflowError protection during UTC conversion)
    try:
        parsed_dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        if _UNREPRESENTABLE_HTTP_DATE_YEAR_RE.fullmatch(raw):
            max_rep = max(0, int((MAX_REPRESENTABLE_COOLDOWN_UTC - now).total_seconds()))
            if max_wait_seconds is not None and max_wait_seconds < max_rep:
                return ParsedRetryAfter(
                    valid=True,
                    wait_seconds=max_wait_seconds,
                    retry_at=now + timedelta(seconds=max_wait_seconds),
                    was_clamped=True,
                    was_past_date=False,
                    source="http_date",
                    is_unrepresentable=True,
                )
            return ParsedRetryAfter(
                valid=True,
                wait_seconds=max_rep,
                retry_at=MAX_REPRESENTABLE_COOLDOWN_UTC,
                was_clamped=True,
                was_past_date=False,
                source="http_date",
                is_unrepresentable=True,
            )
        return ParsedRetryAfter(
            valid=False,
            wait_seconds=None,
            retry_at=None,
            was_clamped=False,
            was_past_date=False,
            source="invalid",
        )

    if parsed_dt is None:
        return ParsedRetryAfter(
            valid=False,
            wait_seconds=None,
            retry_at=None,
            was_clamped=False,
            was_past_date=False,
            source="invalid",
        )

    try:
        if parsed_dt.tzinfo is None or parsed_dt.utcoffset() is None:
            parsed_utc = parsed_dt.replace(tzinfo=UTC)
        else:
            parsed_utc = parsed_dt.astimezone(UTC)
    except OverflowError:
        if parsed_dt.year >= 9999:
            max_rep = max(0, int((MAX_REPRESENTABLE_COOLDOWN_UTC - now).total_seconds()))
            if max_wait_seconds is not None and max_wait_seconds < max_rep:
                return ParsedRetryAfter(
                    valid=True,
                    wait_seconds=max_wait_seconds,
                    retry_at=now + timedelta(seconds=max_wait_seconds),
                    was_clamped=True,
                    was_past_date=False,
                    source="http_date",
                    is_unrepresentable=True,
                )
            return ParsedRetryAfter(
                valid=True,
                wait_seconds=max_rep,
                retry_at=MAX_REPRESENTABLE_COOLDOWN_UTC,
                was_clamped=True,
                was_past_date=False,
                source="http_date",
                is_unrepresentable=True,
            )
        return ParsedRetryAfter(
            valid=True,
            wait_seconds=0,
            retry_at=now,
            was_clamped=False,
            was_past_date=True,
            source="http_date",
            is_unrepresentable=False,
        )

    delta_seconds = (parsed_utc - now).total_seconds()
    if delta_seconds <= 0:
        return ParsedRetryAfter(
            valid=True,
            wait_seconds=0,
            retry_at=now,
            was_clamped=False,
            was_past_date=True,
            source="http_date",
        )

    if parsed_utc > MAX_REPRESENTABLE_COOLDOWN_UTC:
        max_rep = max(0, int((MAX_REPRESENTABLE_COOLDOWN_UTC - now).total_seconds()))
        return ParsedRetryAfter(
            valid=True,
            wait_seconds=max_rep,
            retry_at=MAX_REPRESENTABLE_COOLDOWN_UTC,
            was_clamped=True,
            was_past_date=False,
            source="http_date",
            is_unrepresentable=True,
        )

    wait = int(math.ceil(delta_seconds))
    if max_wait_seconds is None:
        return ParsedRetryAfter(
            valid=True,
            wait_seconds=wait,
            retry_at=parsed_utc,
            was_clamped=False,
            was_past_date=False,
            source="http_date",
            is_unrepresentable=False,
        )

    clamped, retry_at, was_clamped, is_unrep = _safe_add_seconds(
        now, wait, max_wait_seconds=max_wait_seconds
    )
    return ParsedRetryAfter(
        valid=True,
        wait_seconds=clamped,
        retry_at=retry_at,
        was_clamped=was_clamped,
        was_past_date=False,
        source="http_date",
        is_unrepresentable=is_unrep,
    )


def compute_backoff_delay(
    *,
    attempt_number: int,
    base_delay_seconds: int,
    max_delay_seconds: int,
    max_retries: int,
    now_utc: datetime,
    retry_after_header: str | None = None,
    max_retry_after_seconds: int | None = DEFAULT_MAX_RETRY_AFTER_SECONDS,
    defer_threshold_seconds: int = 120,
    jitter_fn: JitterFn | None = None,
) -> RetryDecision:
    """Compute bounded local exponential backoff with jitter while never shortening valid Retry-After.

    Local backoff is bounded by ``max_delay_seconds``; valid representable provider
    ``Retry-After`` waits are preserved verbatim (default ``max_retry_after_seconds=None``)
    and marked ``should_defer=True`` when ``>= defer_threshold_seconds``.
    Unrepresentable provider deadlines stop automatic retries conservatively with
    ``should_retry=False, should_defer=True``.
    """
    now = ensure_utc(now_utc, field_name="now_utc")
    if isinstance(attempt_number, bool) or not isinstance(attempt_number, int) or attempt_number < 1:
        raise QuotaValidationError("attempt_number must be an integer >= 1.")
    if isinstance(base_delay_seconds, bool) or not isinstance(base_delay_seconds, int) or base_delay_seconds < 1:
        raise QuotaValidationError("base_delay_seconds must be an integer >= 1.")
    if isinstance(max_delay_seconds, bool) or not isinstance(max_delay_seconds, int) or max_delay_seconds < base_delay_seconds:
        raise QuotaValidationError("max_delay_seconds must be >= base_delay_seconds.")
    if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
        raise QuotaValidationError("max_retries must be an integer >= 0.")

    parsed = parse_retry_after(
        retry_after_header,
        now_utc=now,
        max_wait_seconds=max_retry_after_seconds,
    )

    if parsed.valid and parsed.is_unrepresentable:
        return RetryDecision(
            should_retry=False,
            should_defer=True,
            delay_seconds=parsed.wait_seconds,
            retry_at=parsed.retry_at,
            retry_after_parsed=parsed,
            reason="unrepresentable_retry_after",
        )

    if attempt_number > max_retries:
        return RetryDecision(
            should_retry=False,
            should_defer=False,
            delay_seconds=None,
            retry_at=None,
            retry_after_parsed=parsed,
            reason="max_retries_exceeded",
        )

    exponent = min(attempt_number - 1, 20)
    raw_backoff = min(max_delay_seconds, base_delay_seconds * (1 << exponent))
    sampler = jitter_fn if jitter_fn is not None else random.uniform
    low = max(1.0, raw_backoff * 0.8)
    high = float(min(max_delay_seconds, max(1, int(math.ceil(raw_backoff * 1.2)))))
    if low > high:
        low = high
    jittered = int(math.ceil(max(low, min(high, float(sampler(low, high))))))

    if parsed.valid and parsed.wait_seconds is not None and parsed.wait_seconds >= jittered:
        delay = parsed.wait_seconds
        retry_at = (
            parsed.retry_at
            if parsed.retry_at is not None
            else _safe_add_seconds(now, delay, max_wait_seconds=max_retry_after_seconds)[1]
        )
        reason = "retry_after_honored"
    else:
        delay, retry_at, _, _ = _safe_add_seconds(
            now, jittered, max_wait_seconds=max_delay_seconds
        )
        reason = "exponential_backoff"

    should_defer = delay >= defer_threshold_seconds
    return RetryDecision(
        should_retry=True,
        should_defer=should_defer,
        delay_seconds=delay,
        retry_at=retry_at,
        retry_after_parsed=parsed,
        reason=reason,
    )
