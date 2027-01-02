"""Quota lifecycle state machine, atomic group stale reconciliation, and HTTP error policies (VF-049/VF-049A)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
import uuid

from sqlalchemy import and_, func, not_, or_, select
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session

from app.models.api_usage import ApiUsage, ApiUsageState
from app.quotas.contracts import (
    ProviderErrorHandlingDecision,
    ReconcileStaleReservationsResult,
)
from app.quotas.errors import QuotaStateTransitionError, QuotaValidationError
from app.quotas.policies import CooldownPolicy
from app.quotas.windows import (
    MAX_REPRESENTABLE_COOLDOWN_UTC,
    JitterFn,
    compute_backoff_delay,
    ensure_utc,
    parse_retry_after,
)

ALLOWED_QUOTA_TRANSITIONS: dict[str, frozenset[str]] = {
    ApiUsageState.RESERVED.value: frozenset(
        {
            ApiUsageState.DISPATCHING.value,
            ApiUsageState.RELEASED.value,
            ApiUsageState.EXPIRED.value,
        }
    ),
    ApiUsageState.DISPATCHING.value: frozenset(
        {
            ApiUsageState.CONFIRMED.value,
            ApiUsageState.UNKNOWN.value,
        }
    ),
    ApiUsageState.UNKNOWN.value: frozenset({ApiUsageState.CONFIRMED.value}),
    ApiUsageState.CONFIRMED.value: frozenset(),
    ApiUsageState.RELEASED.value: frozenset(),
    ApiUsageState.EXPIRED.value: frozenset(),
}

DISPATCHED_COUNTED_STATES: tuple[str, ...] = (
    ApiUsageState.DISPATCHING.value,
    ApiUsageState.CONFIRMED.value,
    ApiUsageState.UNKNOWN.value,
)


def validate_quota_transition(from_state: str, to_state: str) -> None:
    """Enforce the exact 6-state ``api_usage`` transition matrix."""
    allowed = ALLOWED_QUOTA_TRANSITIONS.get(from_state)
    if allowed is None or to_state not in allowed:
        raise QuotaStateTransitionError(
            f"Unauthorized quota state transition: '{from_state}' -> '{to_state}'."
        )


def evaluate_provider_error_response(
    *,
    http_status_code: int | None,
    retry_after_header: str | None = None,
    attempt_number: int = 1,
    cooldown_policy: CooldownPolicy | None = None,
    now_utc: datetime,
    is_timeout: bool = False,
    is_connection_error: bool = False,
    missing_usage_receipt: bool = False,
    jitter_fn: JitterFn | None = None,
) -> ProviderErrorHandlingDecision:
    """Classify provider HTTP/network failures into fail-closed cooldown and retry decisions.

    Guarantees:
    - HTTP ``402 Payment Required`` ALWAYS fails closed with
      ``billing_required_blocked=True`` and ``retryable=False``.
    - HTTP ``429`` and ``503`` preserve every valid representable provider
      ``Retry-After`` deadline verbatim (including multi-week/multi-month waits
      such as 45 days) without shortening by ``policy.max_cooldown_seconds``,
      while keeping local exponential backoff bounded by
      ``policy.max_backoff_seconds``. Unrepresentable deadlines fail
      conservatively to ``MAX_REPRESENTABLE_COOLDOWN_UTC`` with
      ``retryable=False, should_defer=True``.
    - Timeouts, connection interruptions, and missing usage receipts remain
      conservatively counted and bounded by ``max_retries``.
    """
    now = ensure_utc(now_utc, field_name="now_utc")
    policy = cooldown_policy or CooldownPolicy()

    parsed = parse_retry_after(
        retry_after_header,
        now_utc=now,
        max_wait_seconds=None,
    )

    if http_status_code == 402:
        return ProviderErrorHandlingDecision(
            http_status_code=402,
            failure_code="billing_required_blocked",
            retryable=False,
            billing_required_blocked=True,
            cooldown_seconds=None,
            cooldown_until=None,
            retry_delay_seconds=None,
            retry_at=None,
            should_defer=False,
            retry_after_parsed=parsed,
        )

    if http_status_code in (429, 503):
        if parsed.valid and parsed.is_unrepresentable:
            return ProviderErrorHandlingDecision(
                http_status_code=http_status_code,
                failure_code="unrepresentable_retry_after",
                retryable=False,
                billing_required_blocked=False,
                cooldown_seconds=parsed.wait_seconds,
                cooldown_until=MAX_REPRESENTABLE_COOLDOWN_UTC,
                retry_delay_seconds=None,
                retry_at=None,
                should_defer=True,
                retry_after_parsed=parsed,
            )

        default_wait = min(
            (
                policy.default_429_cooldown_seconds
                if http_status_code == 429
                else policy.default_503_cooldown_seconds
            ),
            policy.max_cooldown_seconds,
        )
        failure_code = "rate_limited" if http_status_code == 429 else "provider_unavailable"
        if (
            parsed.valid
            and parsed.retry_at is not None
            and parsed.wait_seconds is not None
            and parsed.wait_seconds > 0
        ):
            cooldown_seconds = max(default_wait, parsed.wait_seconds)
            cooldown_until = max(now + timedelta(seconds=default_wait), parsed.retry_at)
            retry_after_for_backoff = retry_after_header
        else:
            cooldown_seconds = default_wait
            cooldown_until = now + timedelta(seconds=default_wait)
            retry_after_for_backoff = str(default_wait)

        retry_dec = compute_backoff_delay(
            attempt_number=attempt_number,
            base_delay_seconds=policy.base_backoff_seconds,
            max_delay_seconds=policy.max_backoff_seconds,
            max_retries=policy.max_retries,
            now_utc=now,
            retry_after_header=retry_after_for_backoff,
            max_retry_after_seconds=None,
            defer_threshold_seconds=policy.defer_threshold_seconds,
            jitter_fn=jitter_fn,
        )
        final_retry_at = retry_dec.retry_at
        final_delay = retry_dec.delay_seconds
        if retry_dec.should_retry:
            if final_retry_at is None or final_retry_at < cooldown_until:
                final_retry_at = cooldown_until
            if final_delay is None or final_delay < cooldown_seconds:
                final_delay = cooldown_seconds
        return ProviderErrorHandlingDecision(
            http_status_code=http_status_code,
            failure_code=failure_code,
            retryable=retry_dec.should_retry,
            billing_required_blocked=False,
            cooldown_seconds=cooldown_seconds,
            cooldown_until=cooldown_until,
            retry_delay_seconds=final_delay,
            retry_at=final_retry_at,
            should_defer=retry_dec.should_defer
            or (final_delay is not None and final_delay >= policy.defer_threshold_seconds),
            retry_after_parsed=parsed,
        )

    if is_timeout or is_connection_error:
        failure_code = "provider_timeout" if is_timeout else "provider_connection_interrupted"
        retry_dec = compute_backoff_delay(
            attempt_number=attempt_number,
            base_delay_seconds=policy.base_backoff_seconds,
            max_delay_seconds=policy.max_backoff_seconds,
            max_retries=policy.max_retries,
            now_utc=now,
            retry_after_header=retry_after_header,
            max_retry_after_seconds=None,
            defer_threshold_seconds=policy.defer_threshold_seconds,
            jitter_fn=jitter_fn,
        )
        return ProviderErrorHandlingDecision(
            http_status_code=http_status_code,
            failure_code=failure_code,
            retryable=retry_dec.should_retry,
            billing_required_blocked=False,
            cooldown_seconds=None,
            cooldown_until=None,
            retry_delay_seconds=retry_dec.delay_seconds,
            retry_at=retry_dec.retry_at,
            should_defer=retry_dec.should_defer,
            retry_after_parsed=parsed,
        )

    if missing_usage_receipt:
        return ProviderErrorHandlingDecision(
            http_status_code=http_status_code,
            failure_code="missing_usage_receipt",
            retryable=False,
            billing_required_blocked=False,
            cooldown_seconds=None,
            cooldown_until=None,
            retry_delay_seconds=None,
            retry_at=None,
            should_defer=False,
            retry_after_parsed=parsed,
        )

    if http_status_code is not None and 500 <= http_status_code <= 599:
        retry_dec = compute_backoff_delay(
            attempt_number=attempt_number,
            base_delay_seconds=policy.base_backoff_seconds,
            max_delay_seconds=policy.max_backoff_seconds,
            max_retries=policy.max_retries,
            now_utc=now,
            retry_after_header=retry_after_header,
            max_retry_after_seconds=None,
            defer_threshold_seconds=policy.defer_threshold_seconds,
            jitter_fn=jitter_fn,
        )
        return ProviderErrorHandlingDecision(
            http_status_code=http_status_code,
            failure_code=f"provider_http_{http_status_code}",
            retryable=retry_dec.should_retry,
            billing_required_blocked=False,
            cooldown_seconds=None,
            cooldown_until=None,
            retry_delay_seconds=retry_dec.delay_seconds,
            retry_at=retry_dec.retry_at,
            should_defer=retry_dec.should_defer,
            retry_after_parsed=parsed,
        )

    return ProviderErrorHandlingDecision(
        http_status_code=http_status_code,
        failure_code=(
            f"provider_http_{http_status_code}"
            if http_status_code is not None
            else "provider_request_failed"
        ),
        retryable=False,
        billing_required_blocked=False,
        cooldown_seconds=None,
        cooldown_until=None,
        retry_delay_seconds=None,
        retry_at=None,
        should_defer=False,
        retry_after_parsed=parsed,
    )


def _is_lock_not_available(exc: BaseException) -> bool:
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None)
    if sqlstate == "55P03":
        return True
    return "could not obtain lock" in str(orig or exc).lower()


def _coerce_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        from datetime import UTC

        return value.replace(tzinfo=UTC)
    from datetime import UTC

    return value.astimezone(UTC)


def _try_lock_attempt_group(
    db: Session,
    *,
    provider: str,
    quota_scope: str,
    request_key: str,
    physical_attempt_id: uuid.UUID,
    is_pg: bool,
) -> list[ApiUsage] | None:
    """Atomically lock ALL sibling rows of one physical attempt group or skip it cleanly.

    Uses ``FOR UPDATE NOWAIT`` inside a ``SAVEPOINT`` on PostgreSQL: if ANY
    sibling row is currently locked by another transaction (such as a concurrent
    sweeper, ``mark_dispatching``, or ``confirm_quota``), the savepoint rolls
    back immediately and returns ``None`` so the entire attempt group is skipped
    without blocking or splitting lifecycle states across metrics.
    """
    stmt = (
        select(ApiUsage)
        .where(
            ApiUsage.provider == provider,
            ApiUsage.quota_scope == quota_scope,
            ApiUsage.request_key == request_key,
            ApiUsage.physical_attempt_id == physical_attempt_id,
        )
        .order_by(ApiUsage.id.asc())
    )
    if not is_pg:
        return list(
            db.execute(stmt, execution_options={"populate_existing": True})
            .scalars()
            .all()
        )

    stmt = stmt.with_for_update(nowait=True)
    try:
        with db.begin_nested():
            return list(
                db.execute(stmt, execution_options={"populate_existing": True})
                .scalars()
                .all()
            )
    except (OperationalError, DBAPIError) as exc:
        if _is_lock_not_available(exc):
            return None
        raise


def run_stale_reconciliation_batch(
    db: Session,
    *,
    db_now: datetime,
    stale_dispatch_timeout_seconds: int,
    provider: str | None = None,
    quota_scope: str | None = None,
    per_provider_stale_timeouts: Mapping[tuple[str, str], int] | None = None,
    batch_size: int = 100,
) -> ReconcileStaleReservationsResult:
    """Bounded atomic physical-attempt stale reservation and crash-recovery sweep.

    ``batch_size`` limits the maximum number of **complete physical attempt groups**
    (per transition phase), NEVER splitting a multi-metric attempt across states.

    Invariants:
    - Processes complete ``(provider, quota_scope, request_key, physical_attempt_id)``
      groups atomically.
    - Locks all sibling rows in deterministic ``id ASC`` order using ``FOR UPDATE
      NOWAIT`` inside a ``SAVEPOINT`` on PostgreSQL; if ANY sibling row is locked,
      the entire attempt group is skipped cleanly.
    - Revalidates state and timestamps across ALL sibling rows post-lock before
      mutating any row.
    - Honors per-provider ``stale_dispatch_timeout_seconds`` during unfiltered sweeps.
    - NEVER frees or releases rows with ``dispatched_at IS NOT NULL``.
    - NEVER deletes ledger history.
    """
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or not (1 <= batch_size <= 500):
        raise QuotaValidationError("batch_size must be between 1 and 500.")
    if (
        isinstance(stale_dispatch_timeout_seconds, bool)
        or not isinstance(stale_dispatch_timeout_seconds, int)
        or stale_dispatch_timeout_seconds < 1
    ):
        raise QuotaValidationError("stale_dispatch_timeout_seconds must be >= 1.")

    is_pg = db.bind is not None and db.bind.dialect.name == "postgresql"
    timeout_map = per_provider_stale_timeouts or {}

    # Over-fetch candidate attempt keys slightly so skipped locked groups still allow progress.
    candidate_limit = min(batch_size * 4, 2_000)

    # -----------------------------------------------------------------------
    # Phase 1: Expire stale pre-dispatch reserved attempt groups (dispatched_at IS NULL)
    # -----------------------------------------------------------------------
    reserved_group_stmt = (
        select(
            ApiUsage.provider,
            ApiUsage.quota_scope,
            ApiUsage.request_key,
            ApiUsage.physical_attempt_id,
            func.min(ApiUsage.expires_at).label("min_exp"),
        )
        .where(
            ApiUsage.state == ApiUsageState.RESERVED.value,
            ApiUsage.dispatched_at.is_(None),
            ApiUsage.expires_at <= db_now,
        )
        .group_by(
            ApiUsage.provider,
            ApiUsage.quota_scope,
            ApiUsage.request_key,
            ApiUsage.physical_attempt_id,
        )
        .order_by(
            func.min(ApiUsage.expires_at).asc(),
            ApiUsage.provider.asc(),
            ApiUsage.quota_scope.asc(),
            ApiUsage.request_key.asc(),
            ApiUsage.physical_attempt_id.asc(),
        )
        .limit(candidate_limit)
    )
    if provider is not None:
        reserved_group_stmt = reserved_group_stmt.where(ApiUsage.provider == provider)
    if quota_scope is not None:
        reserved_group_stmt = reserved_group_stmt.where(ApiUsage.quota_scope == quota_scope)

    reserved_candidates = db.execute(reserved_group_stmt).all()
    expired_rows_total = 0
    expired_attempts_total = 0

    for cand_provider, cand_scope, cand_rk, cand_pa, _min_exp in reserved_candidates:
        if expired_attempts_total >= batch_size:
            break
        group_rows = _try_lock_attempt_group(
            db,
            provider=cand_provider,
            quota_scope=cand_scope,
            request_key=cand_rk,
            physical_attempt_id=cand_pa,
            is_pg=is_pg,
        )
        if not group_rows:
            continue
        # Post-lock revalidation across ALL siblings in the group
        if not all(
            r.state == ApiUsageState.RESERVED.value
            and r.dispatched_at is None
            and (_coerce_utc(r.expires_at) or db_now) <= db_now
            for r in group_rows
        ):
            continue
        for row in group_rows:
            validate_quota_transition(row.state, ApiUsageState.EXPIRED.value)
            row.state = ApiUsageState.EXPIRED.value
            row.reconciled_at = db_now
            row.failure_code = "reservation_ttl_expired"
            row.updated_at = db_now
        expired_rows_total += len(group_rows)
        expired_attempts_total += 1

    # -----------------------------------------------------------------------
    # Phase 2: Mark stale dispatching attempt groups as conservative 'unknown'
    # -----------------------------------------------------------------------
    # Filter exact per-(provider, quota_scope) stale deadlines IN SQL BEFORE
    # applying GROUP BY / ORDER BY / LIMIT so older non-stale attempts from a
    # slow-timeout provider (e.g. 3600s) can never starve eligible stale attempts
    # from a fast-timeout provider (e.g. 30s).
    applicable_timeouts: list[tuple[tuple[str, str], int]] = []
    if timeout_map:
        for (map_provider, map_scope), map_timeout in sorted(timeout_map.items()):
            if provider is not None and map_provider != provider:
                continue
            if quota_scope is not None and map_scope != quota_scope:
                continue
            applicable_timeouts.append(((map_provider, map_scope), map_timeout))

    if applicable_timeouts:
        per_scope_stale_clauses = [
            and_(
                ApiUsage.provider == map_provider,
                ApiUsage.quota_scope == map_scope,
                ApiUsage.dispatched_at <= (db_now - timedelta(seconds=map_timeout)),
            )
            for (map_provider, map_scope), map_timeout in applicable_timeouts
        ]
        known_scope_clauses = [
            and_(
                ApiUsage.provider == map_provider,
                ApiUsage.quota_scope == map_scope,
            )
            for (map_provider, map_scope), _map_timeout in applicable_timeouts
        ]
        fallback_stale_clause = and_(
            not_(or_(*known_scope_clauses)),
            ApiUsage.dispatched_at <= (db_now - timedelta(seconds=stale_dispatch_timeout_seconds)),
        )
        stale_dispatch_predicate = or_(*per_scope_stale_clauses, fallback_stale_clause)
    else:
        stale_dispatch_predicate = ApiUsage.dispatched_at <= (
            db_now - timedelta(seconds=stale_dispatch_timeout_seconds)
        )

    dispatch_group_stmt = (
        select(
            ApiUsage.provider,
            ApiUsage.quota_scope,
            ApiUsage.request_key,
            ApiUsage.physical_attempt_id,
            func.min(ApiUsage.dispatched_at).label("min_disp"),
        )
        .where(
            ApiUsage.state == ApiUsageState.DISPATCHING.value,
            ApiUsage.dispatched_at.is_not(None),
            stale_dispatch_predicate,
        )
        .group_by(
            ApiUsage.provider,
            ApiUsage.quota_scope,
            ApiUsage.request_key,
            ApiUsage.physical_attempt_id,
        )
        .order_by(
            func.min(ApiUsage.dispatched_at).asc(),
            ApiUsage.provider.asc(),
            ApiUsage.quota_scope.asc(),
            ApiUsage.request_key.asc(),
            ApiUsage.physical_attempt_id.asc(),
        )
        .limit(candidate_limit)
    )
    if provider is not None:
        dispatch_group_stmt = dispatch_group_stmt.where(ApiUsage.provider == provider)
    if quota_scope is not None:
        dispatch_group_stmt = dispatch_group_stmt.where(ApiUsage.quota_scope == quota_scope)

    dispatch_candidates = db.execute(dispatch_group_stmt).all()
    unknown_rows_total = 0
    unknown_attempts_total = 0

    for cand_provider, cand_scope, cand_rk, cand_pa, _min_disp in dispatch_candidates:
        if unknown_attempts_total >= batch_size:
            break
        # Apply exact per-(provider, quota_scope) stale dispatch threshold post-lock as well.
        effective_timeout = timeout_map.get(
            (cand_provider, cand_scope), stale_dispatch_timeout_seconds
        )
        provider_cutoff = db_now - timedelta(seconds=effective_timeout)

        group_rows = _try_lock_attempt_group(
            db,
            provider=cand_provider,
            quota_scope=cand_scope,
            request_key=cand_rk,
            physical_attempt_id=cand_pa,
            is_pg=is_pg,
        )
        if not group_rows:
            continue
        # Post-lock revalidation across ALL siblings in the group
        if not all(
            r.state == ApiUsageState.DISPATCHING.value
            and r.dispatched_at is not None
            and (_coerce_utc(r.dispatched_at) or db_now) <= provider_cutoff
            for r in group_rows
        ):
            continue
        for row in group_rows:
            validate_quota_transition(row.state, ApiUsageState.UNKNOWN.value)
            row.state = ApiUsageState.UNKNOWN.value
            row.reconciled_at = db_now
            row.failure_code = "dispatch_stale_assumed_consumed"
            row.updated_at = db_now
        unknown_rows_total += len(group_rows)
        unknown_attempts_total += 1

    db.flush()
    return ReconcileStaleReservationsResult(
        expired_reserved_count=expired_rows_total,
        unknown_dispatching_count=unknown_rows_total,
        reconciled_at=db_now,
        expired_attempts_count=expired_attempts_total,
        unknown_attempts_count=unknown_attempts_total,
    )
