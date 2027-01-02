"""Concurrency-safe shared free-tier QuotaService backed by PostgreSQL api_usage (VF-049/VF-049A).

Transaction & Concurrency Contract:
- Strictly FastAPI-independent; importable by both ``backend/`` and ``ai-worker/``.
- Default ``auto_commit=True`` makes each quota operation a self-contained short
  transaction:
  1. Result DTOs are ALWAYS materialized from ORM rows BEFORE ``db.commit()`` so
     default SQLAlchemy ``Session(expire_on_commit=True)`` NEVER triggers a
     post-commit lazy load or leaves ``db.in_transaction() == True``.
  2. ``mark_dispatching()`` STRICTLY requires ``auto_commit=True`` and a clean
     Session (no active outer/nested/externally-managed transaction) so durable
     dispatch authorization is returned ONLY after confirmed PostgreSQL commit.
  3. Intentional state-persisting rejection paths in ``mark_dispatching()``
     (``reserved -> expired`` or ``reserved -> released``) commit durably before
     raising domain errors and only set ``persisted_state`` after commit succeeds.
  4. Zero database connections or locks are held across external HTTP calls.
- Deadlock-Free Single-Pass Lock Acquisition Order:
  1. Deduplicated ascending signed 64-bit PostgreSQL ``pg_advisory_xact_lock`` keys
     derived from date-independent quota scopes (``rolling`` / ``calendar``),
     cooldown state, ``physical_attempt_id``, and ``request_key`` (bounded
     ``lock_timeout <= 5000ms``). Never acquires a second lock set after midnight.
  2. Target ``api_usage`` rows locked ``FOR UPDATE ORDER BY id ASC``.
- Inclusive Rolling Boundary (ADR-0005 / Design Doc §7):
  Active rolling consumption counts ``created_at >= db_now - W`` (Group A) and
  ``dispatched_at >= db_now - W`` (Group B); ``next_eligible_at`` is strictly
  ``earliest_active_ts + W + 1 microsecond``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import math
import uuid

from sqlalchemy import Connection, func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.api_usage import (
    ApiUsage,
    ApiUsageMetric,
    ApiUsageState,
    ApiUsageWindowKind,
)
from app.quotas.contracts import (
    ConfirmQuotaCommand,
    ConfirmQuotaResult,
    MarkDispatchingCommand,
    MarkDispatchingResult,
    MarkQuotaUnknownCommand,
    MarkQuotaUnknownResult,
    MetricAvailability,
    ProviderCooldownState,
    ProviderEligibilityDecision,
    ProviderErrorHandlingDecision,
    QuotaSnapshot,
    ReconcileStaleReservationsResult,
    RecordProviderCooldownCommand,
    ReleaseQuotaCommand,
    ReleaseQuotaResult,
    ReserveQuotaCommand,
    ReserveQuotaResult,
    ReservedQuotaRow,
    sanitize_failure_code,
)
from app.quotas.cooldowns import (
    AuditLogProviderCooldownStore,
    ProviderCooldownStore,
)
from app.quotas.errors import (
    ProviderBillingBlockedError,
    ProviderCooldownActiveError,
    ProviderDisabledError,
    ProviderFreeTierIneligibleError,
    QuotaConfigurationError,
    QuotaConfirmationConflictError,
    QuotaError,
    QuotaExhaustedError,
    QuotaIdempotencyConflictError,
    QuotaReservationExpiredError,
    QuotaReservationNotFoundError,
    QuotaStateTransitionError,
    QuotaStorageUnavailableError,
    QuotaValidationError,
)
from app.quotas.locks import (
    QuotaLockTarget,
    acquire_quota_advisory_locks,
    calendar_lock_target,
    cooldown_lock_target,
    physical_attempt_lock_target,
    request_key_lock_target,
    rolling_lock_target,
)
from app.quotas.policies import (
    MetricLimitPolicy,
    ProviderQuotaPolicy,
    QuotaPolicyRegistry,
    ResolvedMetricGovernance,
    validate_model_id,
    validate_provider_name,
    validate_quota_scope,
)
from app.quotas.reconciliation import (
    DISPATCHED_COUNTED_STATES,
    evaluate_provider_error_response,
    run_stale_reconciliation_batch,
    validate_quota_transition,
)
from app.quotas.windows import (
    JitterFn,
    MAX_LOCAL_COOLDOWN_SECONDS,
    MAX_REPRESENTABLE_COOLDOWN_UTC,
    WindowBounds,
    _safe_add_seconds,
    compute_calendar_day_bounds,
    compute_rolling_bounds,
    ensure_utc,
    parse_retry_after,
    rolling_window_cutoff,
)


def _is_postgresql(db: Session) -> bool:
    return db.bind is not None and db.bind.dialect.name == "postgresql"


def _coerce_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _get_db_now(
    db: Session,
    now_fn: Callable[[], datetime] | None,
) -> datetime:
    if now_fn is not None:
        return ensure_utc(now_fn(), field_name="now")
    if _is_postgresql(db):
        ts = db.execute(text("SELECT clock_timestamp()")).scalar_one()
        assert isinstance(ts, datetime)
        return ensure_utc(ts, field_name="clock_timestamp")
    return datetime.now(UTC)


def _to_reserved_row(row: ApiUsage) -> ReservedQuotaRow:
    return ReservedQuotaRow(
        id=row.id,
        provider=row.provider,
        model_id=row.model_id,
        quota_scope=row.quota_scope,
        metric=row.metric,
        window_kind=row.window_kind,
        bucket_start=_coerce_utc(row.bucket_start) or datetime.now(UTC),
        bucket_end=_coerce_utc(row.bucket_end) or datetime.now(UTC),
        units_reserved=int(row.units_reserved),
        units_confirmed=int(row.units_confirmed) if row.units_confirmed is not None else None,
        state=row.state,
        dispatched_at=_coerce_utc(row.dispatched_at),
        expires_at=_coerce_utc(row.expires_at) or datetime.now(UTC),
        reconciled_at=_coerce_utc(row.reconciled_at),
        provider_status_code=row.provider_status_code,
        failure_code=row.failure_code,
        created_at=_coerce_utc(row.created_at) or datetime.now(UTC),
    )


def _is_unique_violation(exc: IntegrityError) -> bool:
    orig = exc.orig
    sqlstate = getattr(orig, "sqlstate", None)
    if sqlstate == "23505":
        return True
    err_text = str(orig).lower()
    return (
        "uq_api_usage_scope_metric_request_key" in err_text
        or "unique constraint failed" in err_text
    )


def _has_external_connection_transaction(db: Session) -> bool:
    """Return True if ``db`` is bound directly to a ``Connection`` with an active transaction."""
    bind = db.bind
    return isinstance(bind, Connection) and bind.in_transaction()


@dataclass(frozen=True, slots=True)
class _UsageBreakdown:
    units_reserved: int
    units_dispatching: int
    units_confirmed: int
    units_unknown: int
    earliest_active_ts: datetime | None

    @property
    def active_total(self) -> int:
        return (
            self.units_reserved
            + self.units_dispatching
            + self.units_confirmed
            + self.units_unknown
        )


class QuotaService:
    """Shared concurrency-safe PostgreSQL free-tier quota manager."""

    def __init__(
        self,
        registry: QuotaPolicyRegistry,
        *,
        cooldown_store: ProviderCooldownStore | None = None,
        now_fn: Callable[[], datetime] | None = None,
        jitter_fn: JitterFn | None = None,
        auto_commit: bool = True,
    ) -> None:
        self._registry = registry
        self._cooldown_store: ProviderCooldownStore = (
            cooldown_store or AuditLogProviderCooldownStore()
        )
        self._now_fn = now_fn
        self._jitter_fn = jitter_fn
        self._auto_commit = auto_commit

    @property
    def registry(self) -> QuotaPolicyRegistry:
        return self._registry

    def _finish_commit(self, db: Session) -> None:
        if self._auto_commit:
            db.commit()

    def _finish_rollback(self, db: Session) -> None:
        if self._auto_commit:
            try:
                db.rollback()
            except SQLAlchemyError:
                pass

    def _release_read_transaction(self, db: Session, *, started_in_tx: bool) -> None:
        """Close an implicit read-only transaction opened by a read helper when auto_commit=True."""
        if self._auto_commit and not started_in_tx and db.in_transaction():
            try:
                db.rollback()
            except SQLAlchemyError:
                pass

    # -----------------------------------------------------------------------
    # Internal Policy, Cooldown & Window Helpers
    # -----------------------------------------------------------------------

    def _resolve_policy(
        self,
        provider: str,
        quota_scope: str | None,
    ) -> ProviderQuotaPolicy:
        policy = self._registry.get_provider_policy(provider, quota_scope)
        if policy is None:
            raise ProviderDisabledError(
                f"Provider '{provider}' is not configured in QuotaPolicyRegistry.",
                provider=provider,
                disabled_reason="Provider is not configured.",
            )
        return policy

    def _validate_static_policy_eligibility(
        self,
        policy: ProviderQuotaPolicy,
        *,
        model_id: str,
    ) -> None:
        if not policy.enabled:
            raise ProviderDisabledError(
                policy.disabled_reason or f"Provider '{policy.provider}' is disabled.",
                provider=policy.provider,
                model_id=model_id,
                disabled_reason=policy.disabled_reason or "Provider is disabled by configuration.",
            )
        if not policy.free_tier_eligible or not policy.free_tier_only:
            raise ProviderFreeTierIneligibleError(
                policy.disabled_reason
                or f"Provider '{policy.provider}' is not eligible for zero-cost free tier.",
                provider=policy.provider,
                model_id=model_id,
                reason=policy.disabled_reason or "Provider free-tier eligibility is not verified.",
            )
        if model_id == "":
            if not policy.allow_global_only_requests:
                raise QuotaValidationError(
                    f"Provider '{policy.provider}' requires a configured model_id."
                )
            return

        mp = policy.model_policy_for(model_id)
        if mp is None and policy.models:
            raise ProviderDisabledError(
                f"Requested model is not allowlisted for provider '{policy.provider}'.",
                provider=policy.provider,
                model_id="",
                disabled_reason="Requested model is not allowlisted.",
            )
        if mp is not None and not mp.enabled:
            raise ProviderDisabledError(
                mp.disabled_reason or f"Model '{model_id}' is disabled.",
                provider=policy.provider,
                model_id=model_id,
                disabled_reason=mp.disabled_reason or "Model is disabled by configuration.",
            )
        if mp is not None and not mp.free_tier_eligible:
            raise ProviderFreeTierIneligibleError(
                mp.disabled_reason
                or f"Model '{model_id}' is not marked free-tier eligible.",
                provider=policy.provider,
                model_id=model_id,
                reason=mp.disabled_reason or "Model free-tier eligibility is not verified.",
            )

    def _validate_mandatory_dimensions(
        self,
        policy: ProviderQuotaPolicy,
        *,
        model_id: str,
        requested_metric_set: frozenset[ApiUsageMetric],
        channel_id: uuid.UUID | None,
    ) -> None:
        required_metrics = policy.required_metrics_for(model_id)
        missing = required_metrics - requested_metric_set
        if missing:
            missing_names = ", ".join(sorted(m.value for m in missing))
            raise QuotaValidationError(
                f"Missing mandatory quota metric(s) for provider='{policy.provider}' "
                f"model_id='{model_id}': {missing_names}."
            )
        if channel_id is None and policy.requires_channel_id(model_id, requested_metric_set):
            raise QuotaValidationError(
                f"channel_id is required for provider='{policy.provider}' because "
                "per-channel fairness limits apply."
            )

    def _read_effective_cooldown_state(
        self,
        db: Session,
        *,
        provider: str,
        model_id: str,
        quota_scope: str,
        db_now: datetime,
    ) -> tuple[bool, datetime | None, str | None]:
        """Inspect provider-wide (``model_id=''``) and model-specific durable cooldowns."""
        states: list[ProviderCooldownState] = []
        global_state = self._cooldown_store.get_latest_state(
            db,
            provider=provider,
            model_id="",
            quota_scope=quota_scope,
        )
        if global_state is not None:
            states.append(global_state)
        if model_id != "":
            model_state = self._cooldown_store.get_latest_state(
                db,
                provider=provider,
                model_id=model_id,
                quota_scope=quota_scope,
            )
            if model_state is not None:
                states.append(model_state)

        billing_blocked = False
        billing_reason: str | None = None
        max_cooldown_until: datetime | None = None
        cooldown_reason: str | None = None

        for st in states:
            if st.billing_required_blocked:
                billing_blocked = True
                billing_reason = st.reason or "billing_required_blocked"
            if st.cooldown_until is not None and st.cooldown_until > db_now:
                if max_cooldown_until is None or st.cooldown_until > max_cooldown_until:
                    max_cooldown_until = st.cooldown_until
                    cooldown_reason = st.reason or "rate_limited"

        if billing_blocked:
            return True, max_cooldown_until, billing_reason
        return False, max_cooldown_until, cooldown_reason

    def _evaluate_eligibility_locked(
        self,
        db: Session,
        *,
        policy: ProviderQuotaPolicy | None,
        provider: str,
        model_id: str,
        quota_scope: str,
        db_now: datetime,
    ) -> ProviderEligibilityDecision:
        if policy is None:
            return ProviderEligibilityDecision(
                provider=provider,
                model_id=model_id,
                quota_scope=quota_scope,
                eligible=False,
                status="disabled",
                disabled_reason="Provider is not configured.",
                cooldown_until=None,
                retry_after_seconds=None,
                billing_required_blocked=False,
            )

        if not policy.enabled:
            return ProviderEligibilityDecision(
                provider=provider,
                model_id=model_id,
                quota_scope=policy.quota_scope,
                eligible=False,
                status="disabled",
                disabled_reason=policy.disabled_reason
                or "Provider is disabled by configuration.",
                cooldown_until=None,
                retry_after_seconds=None,
                billing_required_blocked=False,
            )

        if not policy.free_tier_eligible or not policy.free_tier_only:
            return ProviderEligibilityDecision(
                provider=provider,
                model_id=model_id,
                quota_scope=policy.quota_scope,
                eligible=False,
                status="ineligible",
                disabled_reason=policy.disabled_reason
                or "Provider free-tier eligibility is not verified.",
                cooldown_until=None,
                retry_after_seconds=None,
                billing_required_blocked=False,
            )

        if model_id != "":
            model_policy = policy.model_policy_for(model_id)
            if model_policy is None:
                if policy.models:
                    return ProviderEligibilityDecision(
                        provider=provider,
                        model_id="",
                        quota_scope=policy.quota_scope,
                        eligible=False,
                        status="disabled",
                        disabled_reason="Requested model is not allowlisted for the configured provider.",
                        cooldown_until=None,
                        retry_after_seconds=None,
                        billing_required_blocked=False,
                    )
            else:
                if not model_policy.enabled:
                    return ProviderEligibilityDecision(
                        provider=provider,
                        model_id=model_id,
                        quota_scope=policy.quota_scope,
                        eligible=False,
                        status="disabled",
                        disabled_reason=model_policy.disabled_reason
                        or f"Model '{model_id}' is disabled by configuration.",
                        cooldown_until=None,
                        retry_after_seconds=None,
                        billing_required_blocked=False,
                    )
                if not model_policy.free_tier_eligible:
                    return ProviderEligibilityDecision(
                        provider=provider,
                        model_id=model_id,
                        quota_scope=policy.quota_scope,
                        eligible=False,
                        status="ineligible",
                        disabled_reason=model_policy.disabled_reason
                        or f"Model '{model_id}' is not marked free-tier eligible.",
                        cooldown_until=None,
                        retry_after_seconds=None,
                        billing_required_blocked=False,
                    )

        billing_blocked, cooldown_until, reason = self._read_effective_cooldown_state(
            db,
            provider=provider,
            model_id=model_id,
            quota_scope=policy.quota_scope,
            db_now=db_now,
        )
        if billing_blocked:
            return ProviderEligibilityDecision(
                provider=provider,
                model_id=model_id,
                quota_scope=policy.quota_scope,
                eligible=False,
                status="billing_required_blocked",
                disabled_reason=reason or "billing_required_blocked",
                cooldown_until=cooldown_until,
                retry_after_seconds=None,
                billing_required_blocked=True,
            )
        if cooldown_until is not None and cooldown_until > db_now:
            wait_sec = max(1, int(math.ceil((cooldown_until - db_now).total_seconds())))
            return ProviderEligibilityDecision(
                provider=provider,
                model_id=model_id,
                quota_scope=policy.quota_scope,
                eligible=False,
                status="cooldown",
                disabled_reason=reason or "rate_limited",
                cooldown_until=cooldown_until,
                retry_after_seconds=wait_sec,
                billing_required_blocked=False,
            )

        return ProviderEligibilityDecision(
            provider=provider,
            model_id=model_id,
            quota_scope=policy.quota_scope,
            eligible=True,
            status="available",
            disabled_reason=None,
            cooldown_until=None,
            retry_after_seconds=None,
            billing_required_blocked=False,
        )

    def _raise_for_ineligible(self, decision: ProviderEligibilityDecision) -> None:
        if decision.eligible:
            return
        if decision.status == "billing_required_blocked":
            raise ProviderBillingBlockedError(
                f"Provider '{decision.provider}' is blocked pending free-tier billing review.",
                provider=decision.provider,
                model_id=decision.model_id,
                quota_scope=decision.quota_scope,
                reason=decision.disabled_reason,
            )
        if decision.status == "cooldown" and decision.cooldown_until is not None:
            raise ProviderCooldownActiveError(
                f"Provider '{decision.provider}' is in cooldown until {decision.cooldown_until.isoformat()}.",
                provider=decision.provider,
                model_id=decision.model_id,
                quota_scope=decision.quota_scope,
                cooldown_until=decision.cooldown_until,
                retry_after_seconds=decision.retry_after_seconds or 1,
                reason=decision.disabled_reason,
            )
        if decision.status == "ineligible":
            raise ProviderFreeTierIneligibleError(
                decision.disabled_reason
                or f"Provider '{decision.provider}' is not eligible for zero-cost free tier.",
                provider=decision.provider,
                model_id=decision.model_id,
                reason=decision.disabled_reason,
            )
        raise ProviderDisabledError(
            decision.disabled_reason or f"Provider '{decision.provider}' is disabled.",
            provider=decision.provider,
            model_id=decision.model_id,
            disabled_reason=decision.disabled_reason,
        )

    def _compute_bounds_for_governance(
        self,
        gov: ResolvedMetricGovernance,
        *,
        at_utc: datetime,
    ) -> WindowBounds:
        if gov.window_kind is ApiUsageWindowKind.ROLLING_SECONDS:
            assert gov.window_seconds is not None
            return compute_rolling_bounds(at_utc, gov.window_seconds)
        assert gov.reset_timezone is not None
        return compute_calendar_day_bounds(at_utc, gov.reset_timezone)

    def _build_lock_targets(
        self,
        *,
        provider: str,
        quota_scope: str,
        model_id: str,
        governances: list[ResolvedMetricGovernance],
        physical_attempt_id: uuid.UUID | None = None,
        request_key: str | None = None,
        include_cooldown: bool = True,
    ) -> list[QuotaLockTarget]:
        """Construct the complete date-independent advisory lock set for ONE single sorted pass."""
        targets: list[QuotaLockTarget] = []
        if include_cooldown:
            targets.append(
                cooldown_lock_target(
                    provider=provider,
                    model_id="",
                    quota_scope=quota_scope,
                )
            )
            if model_id != "":
                targets.append(
                    cooldown_lock_target(
                        provider=provider,
                        model_id=model_id,
                        quota_scope=quota_scope,
                    )
                )

        if physical_attempt_id is not None:
            targets.append(
                physical_attempt_lock_target(
                    provider=provider,
                    quota_scope=quota_scope,
                    physical_attempt_id=physical_attempt_id,
                )
            )
        if request_key is not None:
            targets.append(
                request_key_lock_target(
                    provider=provider,
                    quota_scope=quota_scope,
                    request_key=request_key,
                )
            )

        for gov in governances:
            metric_val = gov.metric.value
            if gov.window_kind is ApiUsageWindowKind.ROLLING_SECONDS:
                if gov.global_limit is not None or model_id == "":
                    targets.append(
                        rolling_lock_target(
                            provider=provider,
                            model_id="",
                            quota_scope=quota_scope,
                            metric=metric_val,
                        )
                    )
                if gov.model_limit is not None and model_id != "":
                    targets.append(
                        rolling_lock_target(
                            provider=provider,
                            model_id=model_id,
                            quota_scope=quota_scope,
                            metric=metric_val,
                        )
                    )
            else:
                # Date-independent calendar lock prevents midnight rollover 40P01 deadlocks!
                if gov.global_limit is not None or model_id == "":
                    targets.append(
                        calendar_lock_target(
                            provider=provider,
                            model_id="",
                            quota_scope=quota_scope,
                            metric=metric_val,
                        )
                    )
                if gov.model_limit is not None and model_id != "":
                    targets.append(
                        calendar_lock_target(
                            provider=provider,
                            model_id=model_id,
                            quota_scope=quota_scope,
                            metric=metric_val,
                        )
                    )
        return targets

    def _build_lock_targets_from_rows(
        self,
        *,
        provider: str,
        quota_scope: str,
        rows: list[ApiUsage],
        physical_attempt_id: uuid.UUID,
        request_key: str,
        include_cooldown: bool = False,
    ) -> list[QuotaLockTarget]:
        """Build matching date-independent scope locks for existing rows (used by confirm/release/unknown)."""
        model_id = rows[0].model_id
        policy = self._registry.get_provider_policy(provider, quota_scope)
        targets: list[QuotaLockTarget] = [
            physical_attempt_lock_target(
                provider=provider,
                quota_scope=quota_scope,
                physical_attempt_id=physical_attempt_id,
            ),
            request_key_lock_target(
                provider=provider,
                quota_scope=quota_scope,
                request_key=request_key,
            ),
        ]
        if include_cooldown:
            targets.append(
                cooldown_lock_target(provider=provider, model_id="", quota_scope=quota_scope)
            )
            if model_id != "":
                targets.append(
                    cooldown_lock_target(
                        provider=provider, model_id=model_id, quota_scope=quota_scope
                    )
                )

        for row in rows:
            is_rolling = row.window_kind == ApiUsageWindowKind.ROLLING_SECONDS.value
            metric_enum = ApiUsageMetric(row.metric)
            has_global = (
                policy is None
                or policy.global_limit_for(metric_enum) is not None
                or model_id == ""
            )
            model_pol = policy.model_policy_for(model_id) if policy is not None else None
            has_model = model_id != "" and (
                policy is None
                or (model_pol is not None and model_pol.limit_for(metric_enum) is not None)
            )
            if is_rolling:
                if has_global:
                    targets.append(
                        rolling_lock_target(
                            provider=provider,
                            model_id="",
                            quota_scope=quota_scope,
                            metric=row.metric,
                        )
                    )
                if has_model:
                    targets.append(
                        rolling_lock_target(
                            provider=provider,
                            model_id=model_id,
                            quota_scope=quota_scope,
                            metric=row.metric,
                        )
                    )
            else:
                if has_global:
                    targets.append(
                        calendar_lock_target(
                            provider=provider,
                            model_id="",
                            quota_scope=quota_scope,
                            metric=row.metric,
                        )
                    )
                if has_model:
                    targets.append(
                        calendar_lock_target(
                            provider=provider,
                            model_id=model_id,
                            quota_scope=quota_scope,
                            metric=row.metric,
                        )
                    )
        return targets

    def _query_usage_breakdown(
        self,
        db: Session,
        *,
        provider: str,
        quota_scope: str,
        metric: ApiUsageMetric,
        window_kind: ApiUsageWindowKind,
        window_seconds: int | None,
        bucket_start: datetime,
        db_now: datetime,
        model_id_filter: str | None,
        channel_id_filter: uuid.UUID | None,
        exclude_row_ids: set[uuid.UUID] | None = None,
    ) -> _UsageBreakdown:
        """Compute disjoint Group A (active pre-dispatch reserved) + Group B (dispatched).

        Uses inclusive rolling cutoffs (``>= db_now - window_seconds``) matching
        ADR-0005 / Design Doc Section 7.
        """
        common_filters = [
            ApiUsage.provider == provider,
            ApiUsage.quota_scope == quota_scope,
            ApiUsage.metric == metric.value,
        ]
        if model_id_filter is not None:
            common_filters.append(ApiUsage.model_id == model_id_filter)
        if channel_id_filter is not None:
            common_filters.append(ApiUsage.channel_id == channel_id_filter)
        if exclude_row_ids:
            common_filters.append(ApiUsage.id.not_in(tuple(exclude_row_ids)))

        if window_kind is ApiUsageWindowKind.ROLLING_SECONDS:
            assert window_seconds is not None
            cutoff = rolling_window_cutoff(db_now, window_seconds)

            # Group A: active pre-dispatch reserved rows inside inclusive rolling window
            res_stmt = select(
                func.coalesce(func.sum(ApiUsage.units_reserved), 0),
                func.min(ApiUsage.created_at),
            ).where(
                *common_filters,
                ApiUsage.state == ApiUsageState.RESERVED.value,
                ApiUsage.dispatched_at.is_(None),
                ApiUsage.expires_at > db_now,
                ApiUsage.created_at >= cutoff,
            )
            res_row = db.execute(res_stmt).one()
            units_reserved = int(res_row[0] or 0)
            earliest_reserved = _coerce_utc(res_row[1]) if units_reserved > 0 else None

            # Group B: dispatched rows (dispatching / confirmed / unknown) by dispatched_at >= cutoff
            disp_stmt = (
                select(
                    ApiUsage.state,
                    func.coalesce(
                        func.sum(
                            func.coalesce(ApiUsage.units_confirmed, ApiUsage.units_reserved)
                        ),
                        0,
                    ),
                    func.min(ApiUsage.dispatched_at),
                )
                .where(
                    *common_filters,
                    ApiUsage.state.in_(DISPATCHED_COUNTED_STATES),
                    ApiUsage.dispatched_at.is_not(None),
                    ApiUsage.dispatched_at >= cutoff,
                )
                .group_by(ApiUsage.state)
            )
            disp_rows = db.execute(disp_stmt).all()
        else:
            # Calendar day bucket [bucket_start, bucket_end)
            res_stmt = select(
                func.coalesce(func.sum(ApiUsage.units_reserved), 0),
                func.min(ApiUsage.created_at),
            ).where(
                *common_filters,
                ApiUsage.bucket_start == bucket_start,
                ApiUsage.state == ApiUsageState.RESERVED.value,
                ApiUsage.dispatched_at.is_(None),
                ApiUsage.expires_at > db_now,
            )
            res_row = db.execute(res_stmt).one()
            units_reserved = int(res_row[0] or 0)
            earliest_reserved = _coerce_utc(res_row[1]) if units_reserved > 0 else None

            disp_stmt = (
                select(
                    ApiUsage.state,
                    func.coalesce(
                        func.sum(
                            func.coalesce(ApiUsage.units_confirmed, ApiUsage.units_reserved)
                        ),
                        0,
                    ),
                    func.min(ApiUsage.dispatched_at),
                )
                .where(
                    *common_filters,
                    ApiUsage.bucket_start == bucket_start,
                    ApiUsage.state.in_(DISPATCHED_COUNTED_STATES),
                )
                .group_by(ApiUsage.state)
            )
            disp_rows = db.execute(disp_stmt).all()

        units_dispatching = 0
        units_confirmed = 0
        units_unknown = 0
        earliest_candidates: list[datetime] = []
        if earliest_reserved is not None:
            earliest_candidates.append(earliest_reserved)

        for state_val, summed_units, min_ts in disp_rows:
            amount = int(summed_units or 0)
            if state_val == ApiUsageState.DISPATCHING.value:
                units_dispatching = amount
            elif state_val == ApiUsageState.CONFIRMED.value:
                units_confirmed = amount
            elif state_val == ApiUsageState.UNKNOWN.value:
                units_unknown = amount
            coerced_min = _coerce_utc(min_ts)
            if amount > 0 and coerced_min is not None:
                earliest_candidates.append(coerced_min)

        earliest_active = min(earliest_candidates) if earliest_candidates else None
        return _UsageBreakdown(
            units_reserved=units_reserved,
            units_dispatching=units_dispatching,
            units_confirmed=units_confirmed,
            units_unknown=units_unknown,
            earliest_active_ts=earliest_active,
        )

    def _compute_next_eligible_at(
        self,
        *,
        limit_policy: MetricLimitPolicy,
        bounds: WindowBounds,
        earliest_active_ts: datetime | None,
        db_now: datetime,
    ) -> datetime | None:
        if limit_policy.effective_limit == 0:
            return None
        if limit_policy.window_kind is ApiUsageWindowKind.CALENDAR_DAY_TZ:
            return bounds.bucket_end
        assert limit_policy.window_seconds is not None
        # With inclusive >= cutoff, earliest_active_ts drops out at earliest + W + 1 microsecond.
        if earliest_active_ts is not None:
            candidate = (
                earliest_active_ts
                + timedelta(seconds=limit_policy.window_seconds)
                + timedelta(microseconds=1)
            )
            if candidate > db_now:
                return candidate
        return db_now + timedelta(seconds=limit_policy.window_seconds, microseconds=1)

    def _check_single_limit_policy(
        self,
        db: Session,
        *,
        provider: str,
        quota_scope: str,
        model_id_filter: str | None,
        scope_label: str,
        limit_policy: MetricLimitPolicy,
        bounds: WindowBounds,
        requested_units: int,
        channel_id: uuid.UUID | None,
        db_now: datetime,
        exclude_row_ids: set[uuid.UUID] | None = None,
    ) -> None:
        breakdown = self._query_usage_breakdown(
            db,
            provider=provider,
            quota_scope=quota_scope,
            metric=limit_policy.metric,
            window_kind=limit_policy.window_kind,
            window_seconds=limit_policy.window_seconds,
            bucket_start=bounds.bucket_start,
            db_now=db_now,
            model_id_filter=model_id_filter,
            channel_id_filter=None,
            exclude_row_ids=exclude_row_ids,
        )
        if breakdown.active_total + requested_units + limit_policy.safety_margin > limit_policy.limit:
            next_at = self._compute_next_eligible_at(
                limit_policy=limit_policy,
                bounds=bounds,
                earliest_active_ts=breakdown.earliest_active_ts,
                db_now=db_now,
            )
            retry_sec = (
                max(1, int(math.ceil((next_at - db_now).total_seconds())))
                if next_at is not None and next_at > db_now
                else None
            )
            raise QuotaExhaustedError(
                f"Quota exhausted for provider='{provider}' metric='{limit_policy.metric.value}' "
                f"scope='{scope_label}' (active={breakdown.active_total}, "
                f"requested={requested_units}, effective_limit={limit_policy.effective_limit}).",
                provider=provider,
                model_id=model_id_filter or "",
                quota_scope=quota_scope,
                violated_metric=limit_policy.metric.value,
                violated_scope=scope_label,
                reset_at=next_at,
                retry_after_seconds=retry_sec,
                is_channel_fairness_limit=False,
                persisted_state=None,
            )

        if channel_id is not None and limit_policy.channel_fairness_cap is not None:
            ch_breakdown = self._query_usage_breakdown(
                db,
                provider=provider,
                quota_scope=quota_scope,
                metric=limit_policy.metric,
                window_kind=limit_policy.window_kind,
                window_seconds=limit_policy.window_seconds,
                bucket_start=bounds.bucket_start,
                db_now=db_now,
                model_id_filter=model_id_filter,
                channel_id_filter=channel_id,
                exclude_row_ids=exclude_row_ids,
            )
            if ch_breakdown.active_total + requested_units > limit_policy.channel_fairness_cap:
                next_at = self._compute_next_eligible_at(
                    limit_policy=limit_policy,
                    bounds=bounds,
                    earliest_active_ts=ch_breakdown.earliest_active_ts,
                    db_now=db_now,
                )
                retry_sec = (
                    max(1, int(math.ceil((next_at - db_now).total_seconds())))
                    if next_at is not None and next_at > db_now
                    else None
                )
                raise QuotaExhaustedError(
                    f"Channel fairness cap exceeded for provider='{provider}' "
                    f"metric='{limit_policy.metric.value}' scope='{scope_label}' "
                    f"(channel_active={ch_breakdown.active_total}, "
                    f"requested={requested_units}, cap={limit_policy.channel_fairness_cap}).",
                    provider=provider,
                    model_id=model_id_filter or "",
                    quota_scope=quota_scope,
                    violated_metric=limit_policy.metric.value,
                    violated_scope=f"{scope_label}:channel_fairness",
                    reset_at=next_at,
                    retry_after_seconds=retry_sec,
                    is_channel_fairness_limit=True,
                    persisted_state=None,
                )

    def _verify_idempotent_replay(
        self,
        existing_rows: list[ApiUsage],
        *,
        command: ReserveQuotaCommand,
        resolved_scope: str,
    ) -> ReserveQuotaResult:
        expected_metrics = {item.metric.value: item.units for item in command.requested_metrics}
        actual_metrics = {row.metric: int(row.units_reserved) for row in existing_rows}

        if len(existing_rows) != len(expected_metrics) or actual_metrics != expected_metrics:
            raise QuotaIdempotencyConflictError(
                "request_key was already used with a different set of metrics or reserved units."
            )

        for row in existing_rows:
            if (
                row.model_id != command.model_id
                or row.quota_scope != resolved_scope
                or row.logical_operation_id != command.logical_operation_id
                or row.physical_attempt_id != command.physical_attempt_id
                or row.channel_id != command.channel_id
            ):
                raise QuotaIdempotencyConflictError(
                    "request_key conflicts with an existing reservation with different identity fields."
                )
            # Tolerate row.job_id / row.job_attempt_id becoming NULL after retention cleanup,
            # while rejecting conflicting non-null job/attempt links.
            if (row.job_id is not None and row.job_id != command.job_id) or (
                row.job_id is None and row.state == ApiUsageState.RESERVED.value and command.job_id is not None
            ):
                raise QuotaIdempotencyConflictError(
                    "request_key conflicts with an existing reservation's job_id."
                )
            if (
                row.job_attempt_id is not None and row.job_attempt_id != command.job_attempt_id
            ) or (
                row.job_attempt_id is None
                and row.state == ApiUsageState.RESERVED.value
                and command.job_attempt_id is not None
            ):
                raise QuotaIdempotencyConflictError(
                    "request_key conflicts with an existing reservation's job_attempt_id."
                )

        sorted_rows = sorted(existing_rows, key=lambda r: (r.metric, str(r.id)))
        return ReserveQuotaResult(
            physical_attempt_id=command.physical_attempt_id,
            logical_operation_id=command.logical_operation_id,
            request_key=command.request_key,
            provider=command.provider,
            model_id=command.model_id,
            quota_scope=resolved_scope,
            channel_id=command.channel_id,
            rows=tuple(_to_reserved_row(r) for r in sorted_rows),
            idempotent_replay=True,
            reserved_at=_coerce_utc(sorted_rows[0].created_at) or datetime.now(UTC),
        )

    def _load_attempt_rows(
        self,
        db: Session,
        *,
        provider: str,
        quota_scope: str,
        request_key: str,
        physical_attempt_id: uuid.UUID,
        for_update: bool,
    ) -> list[ApiUsage]:
        stmt = (
            select(ApiUsage)
            .where(
                ApiUsage.provider == provider,
                ApiUsage.quota_scope == quota_scope,
                ApiUsage.request_key == request_key,
            )
            .order_by(ApiUsage.id.asc())
        )
        if for_update and _is_postgresql(db):
            stmt = stmt.with_for_update()
        rows = list(
            db.execute(stmt, execution_options={"populate_existing": True})
            .scalars()
            .all()
        )
        if not rows:
            raise QuotaReservationNotFoundError(
                f"No quota reservation found for provider='{provider}'."
            )
        for row in rows:
            if row.physical_attempt_id != physical_attempt_id:
                raise QuotaIdempotencyConflictError(
                    "Target reservation belongs to a different physical_attempt_id."
                )
        return rows

    # -----------------------------------------------------------------------
    # Public Operations
    # -----------------------------------------------------------------------

    def reserve_quota(
        self,
        db: Session,
        command: ReserveQuotaCommand,
    ) -> ReserveQuotaResult:
        """Atomically reserve all mandatory + requested quota dimensions in one locked pass."""
        policy = self._resolve_policy(command.provider, command.quota_scope)
        resolved_scope = policy.quota_scope

        # 1. Fail closed on static provider/model enablement & free-tier config.
        self._validate_static_policy_eligibility(policy, model_id=command.model_id)

        # 2. Enforce all mandatory global + model quota dimensions and required channel_id.
        ordered_requests = sorted(command.requested_metrics, key=lambda r: r.metric.value)
        requested_metric_set = frozenset(req.metric for req in ordered_requests)
        self._validate_mandatory_dimensions(
            policy,
            model_id=command.model_id,
            requested_metric_set=requested_metric_set,
            channel_id=command.channel_id,
        )

        governances = [
            self._registry.resolve_metric_governance(
                policy, model_id=command.model_id, metric=req.metric
            )
            for req in ordered_requests
        ]

        ttl_seconds = (
            command.reservation_ttl_seconds
            if command.reservation_ttl_seconds is not None
            else policy.reservation_ttl_seconds
        )

        try:
            # 3. Single-pass date-independent sorted advisory locks (deadlock-free across midnight).
            lock_targets = self._build_lock_targets(
                provider=command.provider,
                quota_scope=resolved_scope,
                model_id=command.model_id,
                governances=governances,
                physical_attempt_id=command.physical_attempt_id,
                request_key=command.request_key,
                include_cooldown=True,
            )
            acquire_quota_advisory_locks(db, lock_targets)

            # Authoritative post-lock timestamp (clock_timestamp() on PostgreSQL).
            db_now = _get_db_now(db, self._now_fn)

            # 4. Enforce strict 1-to-1 identity between request_key and physical_attempt_id.
            existing_by_key = list(
                db.execute(
                    select(ApiUsage)
                    .where(
                        ApiUsage.provider == command.provider,
                        ApiUsage.quota_scope == resolved_scope,
                        ApiUsage.request_key == command.request_key,
                    )
                    .order_by(ApiUsage.id.asc()),
                    execution_options={"populate_existing": True},
                )
                .scalars()
                .all()
            )
            existing_by_attempt = list(
                db.execute(
                    select(ApiUsage)
                    .where(
                        ApiUsage.provider == command.provider,
                        ApiUsage.quota_scope == resolved_scope,
                        ApiUsage.physical_attempt_id == command.physical_attempt_id,
                    )
                    .order_by(ApiUsage.id.asc()),
                    execution_options={"populate_existing": True},
                )
                .scalars()
                .all()
            )

            if existing_by_attempt and any(
                r.request_key != command.request_key for r in existing_by_attempt
            ):
                raise QuotaIdempotencyConflictError(
                    "physical_attempt_id is already bound to a different request_key."
                )

            if existing_by_key:
                # Build result DTO BEFORE commit so expire_on_commit=True never reopens a transaction!
                replay = self._verify_idempotent_replay(
                    existing_by_key,
                    command=command,
                    resolved_scope=resolved_scope,
                )
                self._finish_commit(db)
                return replay

            # 5. Provider/model eligibility + durable cooldown / HTTP 402 check.
            eligibility = self._evaluate_eligibility_locked(
                db,
                policy=policy,
                provider=command.provider,
                model_id=command.model_id,
                quota_scope=resolved_scope,
                db_now=db_now,
            )
            self._raise_for_ineligible(eligibility)

            # 6. Validate ALL applicable dimensions atomically before inserting any row.
            bounds_by_metric: dict[ApiUsageMetric, WindowBounds] = {}
            for req, gov in zip(ordered_requests, governances, strict=True):
                bounds = self._compute_bounds_for_governance(gov, at_utc=db_now)
                bounds_by_metric[req.metric] = bounds
                if gov.global_limit is not None:
                    self._check_single_limit_policy(
                        db,
                        provider=command.provider,
                        quota_scope=resolved_scope,
                        model_id_filter=None,
                        scope_label="global",
                        limit_policy=gov.global_limit,
                        bounds=bounds,
                        requested_units=req.units,
                        channel_id=command.channel_id,
                        db_now=db_now,
                    )
                if gov.model_limit is not None:
                    self._check_single_limit_policy(
                        db,
                        provider=command.provider,
                        quota_scope=resolved_scope,
                        model_id_filter=command.model_id,
                        scope_label=f"model:{command.model_id}",
                        limit_policy=gov.model_limit,
                        bounds=bounds,
                        requested_units=req.units,
                        channel_id=command.channel_id,
                        db_now=db_now,
                    )

            # 7. Insert all required ledger rows atomically (1 row per metric).
            expires_at = db_now + timedelta(seconds=ttl_seconds)
            created_rows: list[ApiUsage] = []
            for req, gov in zip(ordered_requests, governances, strict=True):
                bounds = bounds_by_metric[req.metric]
                row = ApiUsage(
                    id=uuid.uuid4(),
                    provider=command.provider,
                    model_id=command.model_id,
                    quota_scope=resolved_scope,
                    metric=req.metric.value,
                    logical_operation_id=command.logical_operation_id,
                    physical_attempt_id=command.physical_attempt_id,
                    request_key=command.request_key,
                    channel_id=command.channel_id,
                    job_id=command.job_id,
                    job_attempt_id=command.job_attempt_id,
                    window_kind=gov.window_kind.value,
                    bucket_start=bounds.bucket_start,
                    bucket_end=bounds.bucket_end,
                    units_reserved=req.units,
                    units_confirmed=None,
                    dispatched_at=None,
                    state=ApiUsageState.RESERVED.value,
                    expires_at=expires_at,
                    reconciled_at=None,
                    provider_status_code=None,
                    failure_code=None,
                    created_at=db_now,
                    updated_at=db_now,
                )
                db.add(row)
                created_rows.append(row)

            db.flush()
            # Materialize immutable DTO BEFORE commit (prevents expire_on_commit lazy reloads!).
            result = ReserveQuotaResult(
                physical_attempt_id=command.physical_attempt_id,
                logical_operation_id=command.logical_operation_id,
                request_key=command.request_key,
                provider=command.provider,
                model_id=command.model_id,
                quota_scope=resolved_scope,
                channel_id=command.channel_id,
                rows=tuple(_to_reserved_row(r) for r in created_rows),
                idempotent_replay=False,
                reserved_at=db_now,
            )
            self._finish_commit(db)
            return result
        except IntegrityError as exc:
            self._finish_rollback(db)
            if _is_unique_violation(exc):
                raise QuotaIdempotencyConflictError(
                    "Concurrent conflicting quota reservation detected for request_key."
                ) from None
            raise QuotaStorageUnavailableError(
                "Quota storage rejected the reservation due to an integrity constraint."
            ) from None
        except QuotaError:
            self._finish_rollback(db)
            raise
        except SQLAlchemyError:
            self._finish_rollback(db)
            raise QuotaStorageUnavailableError(
                "Quota storage is temporarily unavailable."
            ) from None

    def mark_dispatching(
        self,
        db: Session,
        command: MarkDispatchingCommand,
    ) -> MarkDispatchingResult:
        """Atomically revalidate limits/rollover/cooldowns and durably commit ``dispatched_at``.

        Safety invariants:
        - Requires ``auto_commit=True`` and a clean Session (no active outer,
          nested, or externally-managed Connection transaction) so durable
          dispatch authorization is NEVER returned before PostgreSQL commit
          succeeds and unrelated caller writes are never committed.
        - Replaying ``mark_dispatching`` on an already-dispatched attempt raises
          ``QuotaStateTransitionError`` and never authorizes a duplicate send.
        - Releases the DB connection cleanly on return (``not db.in_transaction()``
          even under default ``Session(expire_on_commit=True)``).
        """
        if not self._auto_commit:
            raise QuotaConfigurationError(
                "mark_dispatching requires QuotaService(auto_commit=True) so the durable "
                "dispatch marker commits before authorizing an external send."
            )
        if db.in_nested_transaction():
            raise QuotaStateTransitionError(
                "mark_dispatching cannot run inside a nested transaction (SAVEPOINT)."
            )
        if _has_external_connection_transaction(db):
            raise QuotaStateTransitionError(
                "mark_dispatching cannot run on a Session bound to an externally managed "
                "Connection transaction."
            )
        if db.in_transaction():
            raise QuotaStateTransitionError(
                "mark_dispatching requires a clean Session with no active outer transaction."
            )

        policy = self._resolve_policy(command.provider, command.quota_scope)
        resolved_scope = policy.quota_scope

        try:
            # Non-locking preview to identify model_id and reserved metrics so we can
            # acquire the complete date-independent advisory lock set BEFORE row locks.
            preview_rows = self._load_attempt_rows(
                db,
                provider=command.provider,
                quota_scope=resolved_scope,
                request_key=command.request_key,
                physical_attempt_id=command.physical_attempt_id,
                for_update=False,
            )
            model_id = preview_rows[0].model_id
            if command.model_id is not None and command.model_id != model_id:
                raise QuotaIdempotencyConflictError(
                    "model_id does not match the reserved quota attempt."
                )
            channel_id = preview_rows[0].channel_id
            if command.channel_id is not None and command.channel_id != channel_id:
                raise QuotaIdempotencyConflictError(
                    "channel_id does not match the reserved quota attempt."
                )

            governances = [
                self._registry.resolve_metric_governance(
                    policy,
                    model_id=model_id,
                    metric=ApiUsageMetric(r.metric),
                )
                for r in preview_rows
            ]

            # Single-pass date-independent advisory locks BEFORE FOR UPDATE row locks.
            lock_targets = self._build_lock_targets(
                provider=command.provider,
                quota_scope=resolved_scope,
                model_id=model_id,
                governances=governances,
                physical_attempt_id=command.physical_attempt_id,
                request_key=command.request_key,
                include_cooldown=True,
            )
            acquire_quota_advisory_locks(db, lock_targets)

            # Lock target rows AFTER advisory locks (deterministic order).
            rows = self._load_attempt_rows(
                db,
                provider=command.provider,
                quota_scope=resolved_scope,
                request_key=command.request_key,
                physical_attempt_id=command.physical_attempt_id,
                for_update=True,
            )
            db_now = _get_db_now(db, self._now_fn)

            # Verify every row is strictly 'reserved' with dispatched_at IS NULL.
            for row in rows:
                if row.state != ApiUsageState.RESERVED.value or row.dispatched_at is not None:
                    raise QuotaStateTransitionError(
                        f"Cannot mark reservation dispatching from state '{row.state}'; "
                        "duplicate dispatch authorization is forbidden."
                    )

            # 1. Check reservation TTL expiration -> durably commit reserved -> expired!
            if any((_coerce_utc(r.expires_at) or db_now) <= db_now for r in rows):
                for row in rows:
                    validate_quota_transition(row.state, ApiUsageState.EXPIRED.value)
                    row.state = ApiUsageState.EXPIRED.value
                    row.reconciled_at = db_now
                    row.failure_code = "reservation_ttl_expired"
                    row.updated_at = db_now
                db.flush()
                db.commit()
                raise QuotaReservationExpiredError(
                    "Pre-dispatch quota reservation expired before dispatch.",
                    persisted_state=ApiUsageState.EXPIRED.value,
                )

            # 2. Revalidate current provider eligibility, HTTP 402 block, and cooldowns -> release if blocked.
            eligibility = self._evaluate_eligibility_locked(
                db,
                policy=policy,
                provider=command.provider,
                model_id=model_id,
                quota_scope=resolved_scope,
                db_now=db_now,
            )
            if not eligibility.eligible:
                failure_code = (
                    sanitize_failure_code(eligibility.disabled_reason, strict=False)
                    if eligibility.disabled_reason is not None
                    else None
                ) or sanitize_failure_code(eligibility.status, strict=False) or "provider_disabled"
                for row in rows:
                    validate_quota_transition(row.state, ApiUsageState.RELEASED.value)
                    row.state = ApiUsageState.RELEASED.value
                    row.reconciled_at = db_now
                    row.failure_code = failure_code
                    row.updated_at = db_now
                db.flush()
                db.commit()
                self._raise_for_ineligible(eligibility)

            # 3. Revalidate mandatory dimensions & channel fairness (in case policy tightened post-reserve).
            reserved_metric_set = frozenset(ApiUsageMetric(r.metric) for r in rows)
            try:
                self._validate_mandatory_dimensions(
                    policy,
                    model_id=model_id,
                    requested_metric_set=reserved_metric_set,
                    channel_id=channel_id,
                )
            except QuotaValidationError:
                for rel_row in rows:
                    validate_quota_transition(rel_row.state, ApiUsageState.RELEASED.value)
                    rel_row.state = ApiUsageState.RELEASED.value
                    rel_row.reconciled_at = db_now
                    rel_row.failure_code = "policy_dimensions_changed"
                    rel_row.updated_at = db_now
                db.flush()
                db.commit()
                raise

            # 4. Revalidate every metric at db_now (rolling windows & calendar rollover), excluding self rows.
            self_ids = {r.id for r in rows}
            rolled_over = False
            new_bounds_by_row: dict[uuid.UUID, WindowBounds] = {}
            gov_by_metric = {g.metric.value: g for g in governances}

            for row in rows:
                gov = gov_by_metric[row.metric]
                current_bounds = self._compute_bounds_for_governance(gov, at_utc=db_now)
                row_bucket_end = _coerce_utc(row.bucket_end) or db_now
                if gov.window_kind is ApiUsageWindowKind.CALENDAR_DAY_TZ and db_now >= row_bucket_end:
                    rolled_over = True
                    new_bounds_by_row[row.id] = current_bounds
                    eval_bounds = current_bounds
                else:
                    eval_bounds = (
                        current_bounds
                        if gov.window_kind is ApiUsageWindowKind.ROLLING_SECONDS
                        else WindowBounds(
                            bucket_start=_coerce_utc(row.bucket_start) or current_bounds.bucket_start,
                            bucket_end=row_bucket_end,
                        )
                    )

                try:
                    if gov.global_limit is not None:
                        self._check_single_limit_policy(
                            db,
                            provider=command.provider,
                            quota_scope=resolved_scope,
                            model_id_filter=None,
                            scope_label="global",
                            limit_policy=gov.global_limit,
                            bounds=eval_bounds,
                            requested_units=int(row.units_reserved),
                            channel_id=channel_id,
                            db_now=db_now,
                            exclude_row_ids=self_ids,
                        )
                    if gov.model_limit is not None:
                        self._check_single_limit_policy(
                            db,
                            provider=command.provider,
                            quota_scope=resolved_scope,
                            model_id_filter=model_id,
                            scope_label=f"model:{model_id}",
                            limit_policy=gov.model_limit,
                            bounds=eval_bounds,
                            requested_units=int(row.units_reserved),
                            channel_id=channel_id,
                            db_now=db_now,
                            exclude_row_ids=self_ids,
                        )
                except QuotaExhaustedError as exhausted_exc:
                    reason = (
                        "calendar_rollover_quota_exhausted"
                        if rolled_over
                        else "dispatch_revalidation_quota_exhausted"
                    )
                    for rel_row in rows:
                        validate_quota_transition(rel_row.state, ApiUsageState.RELEASED.value)
                        rel_row.state = ApiUsageState.RELEASED.value
                        rel_row.reconciled_at = db_now
                        rel_row.failure_code = reason
                        rel_row.updated_at = db_now
                    db.flush()
                    db.commit()
                    exhausted_exc.persisted_state = ApiUsageState.RELEASED.value
                    raise

            # 5. Transition rows, materialize DTO BEFORE commit, commit durably, then return!
            for row in rows:
                validate_quota_transition(row.state, ApiUsageState.DISPATCHING.value)
                if row.id in new_bounds_by_row:
                    nb = new_bounds_by_row[row.id]
                    row.bucket_start = nb.bucket_start
                    row.bucket_end = nb.bucket_end
                row.state = ApiUsageState.DISPATCHING.value
                row.dispatched_at = db_now
                row.updated_at = db_now

            db.flush()
            result = MarkDispatchingResult(
                physical_attempt_id=command.physical_attempt_id,
                request_key=command.request_key,
                dispatched_at=db_now,
                rolled_over_bucket=rolled_over,
                rows=tuple(_to_reserved_row(r) for r in rows),
            )
            db.commit()
            return result
        except (
            QuotaReservationExpiredError,
            QuotaExhaustedError,
            ProviderBillingBlockedError,
            ProviderCooldownActiveError,
            ProviderDisabledError,
            ProviderFreeTierIneligibleError,
        ):
            # Intentional persisted transitions (expired / released) were committed above;
            # only rollback if the session is somehow still in a transaction (e.g. commit never ran).
            if db.in_transaction():
                self._finish_rollback(db)
            raise
        except QuotaError:
            if db.in_transaction():
                self._finish_rollback(db)
            raise
        except SQLAlchemyError:
            self._finish_rollback(db)
            raise QuotaStorageUnavailableError(
                "Dispatch marker commit failed or outcome is ambiguous; do not send "
                "without reconciling ledger state."
            ) from None

    def confirm_quota(
        self,
        db: Session,
        command: ConfirmQuotaCommand,
    ) -> ConfirmQuotaResult:
        """Idempotently reconcile dispatched or unknown rows to ``confirmed`` with actual units.

        Acquires matching date-independent scope advisory locks BEFORE row locks
        so increased actual consumption (``units_confirmed > units_reserved``)
        cannot race a simultaneous ``reserve_quota()`` decision.
        Preserves original ``dispatched_at``, ``bucket_start``, and ``bucket_end``
        and succeeds independently of job lease state.
        """
        sanitized_failure = sanitize_failure_code(command.failure_code, strict=True)

        try:
            preview_rows = self._load_attempt_rows(
                db,
                provider=command.provider,
                quota_scope=command.quota_scope,
                request_key=command.request_key,
                physical_attempt_id=command.physical_attempt_id,
                for_update=False,
            )
            lock_targets = self._build_lock_targets_from_rows(
                provider=command.provider,
                quota_scope=command.quota_scope,
                rows=preview_rows,
                physical_attempt_id=command.physical_attempt_id,
                request_key=command.request_key,
                include_cooldown=False,
            )
            acquire_quota_advisory_locks(db, lock_targets)

            rows = self._load_attempt_rows(
                db,
                provider=command.provider,
                quota_scope=command.quota_scope,
                request_key=command.request_key,
                physical_attempt_id=command.physical_attempt_id,
                for_update=True,
            )

            reserved_metric_set = {ApiUsageMetric(r.metric) for r in rows}
            if command.actual_units_by_metric is not None:
                unknown_metrics = set(command.actual_units_by_metric.keys()) - reserved_metric_set
                if unknown_metrics:
                    raise QuotaValidationError(
                        f"actual_units_by_metric includes unreserved metrics: "
                        f"{sorted(m.value for m in unknown_metrics)}."
                    )

            target_units: dict[uuid.UUID, int] = {}
            for row in rows:
                metric_enum = ApiUsageMetric(row.metric)
                if (
                    command.actual_units_by_metric is not None
                    and metric_enum in command.actual_units_by_metric
                ):
                    target_units[row.id] = int(command.actual_units_by_metric[metric_enum])
                else:
                    target_units[row.id] = int(row.units_reserved)

            if all(r.state == ApiUsageState.CONFIRMED.value for r in rows):
                for row in rows:
                    if int(row.units_confirmed or 0) != target_units[row.id]:
                        raise QuotaConfirmationConflictError(
                            f"Conflicting repeated confirmation for metric '{row.metric}'."
                        )
                    if (
                        command.provider_status_code is not None
                        and row.provider_status_code != command.provider_status_code
                    ):
                        raise QuotaConfirmationConflictError(
                            "Conflicting provider_status_code on repeated confirmation."
                        )
                    if (
                        sanitized_failure is not None
                        and row.failure_code != sanitized_failure
                    ):
                        raise QuotaConfirmationConflictError(
                            "Conflicting failure_code on repeated confirmation."
                        )
                reconciled_at = _coerce_utc(rows[0].reconciled_at) or _get_db_now(
                    db, self._now_fn
                )
                replay_res = ConfirmQuotaResult(
                    physical_attempt_id=command.physical_attempt_id,
                    request_key=command.request_key,
                    reconciled_at=reconciled_at,
                    idempotent_replay=True,
                    rows=tuple(_to_reserved_row(r) for r in rows),
                )
                self._finish_commit(db)
                return replay_res

            db_now = _get_db_now(db, self._now_fn)
            for row in rows:
                validate_quota_transition(row.state, ApiUsageState.CONFIRMED.value)
                if row.dispatched_at is None:
                    raise QuotaStateTransitionError(
                        "Cannot confirm quota row without a committed dispatched_at marker."
                    )
                row.state = ApiUsageState.CONFIRMED.value
                row.units_confirmed = target_units[row.id]
                row.reconciled_at = db_now
                if command.provider_status_code is not None:
                    row.provider_status_code = command.provider_status_code
                if sanitized_failure is not None:
                    row.failure_code = sanitized_failure
                row.updated_at = db_now

            db.flush()
            result = ConfirmQuotaResult(
                physical_attempt_id=command.physical_attempt_id,
                request_key=command.request_key,
                reconciled_at=db_now,
                idempotent_replay=False,
                rows=tuple(_to_reserved_row(r) for r in rows),
            )
            self._finish_commit(db)
            return result
        except QuotaError:
            self._finish_rollback(db)
            raise
        except SQLAlchemyError:
            self._finish_rollback(db)
            raise QuotaStorageUnavailableError(
                "Quota storage failed during usage confirmation."
            ) from None

    def release_quota_before_dispatch(
        self,
        db: Session,
        command: ReleaseQuotaCommand,
    ) -> ReleaseQuotaResult:
        """Release a pre-dispatch reservation ONLY when ``dispatched_at IS NULL``."""
        sanitized_reason = sanitize_failure_code(command.reason, strict=True)

        try:
            preview_rows = self._load_attempt_rows(
                db,
                provider=command.provider,
                quota_scope=command.quota_scope,
                request_key=command.request_key,
                physical_attempt_id=command.physical_attempt_id,
                for_update=False,
            )
            lock_targets = self._build_lock_targets_from_rows(
                provider=command.provider,
                quota_scope=command.quota_scope,
                rows=preview_rows,
                physical_attempt_id=command.physical_attempt_id,
                request_key=command.request_key,
                include_cooldown=False,
            )
            acquire_quota_advisory_locks(db, lock_targets)

            rows = self._load_attempt_rows(
                db,
                provider=command.provider,
                quota_scope=command.quota_scope,
                request_key=command.request_key,
                physical_attempt_id=command.physical_attempt_id,
                for_update=True,
            )

            if all(r.state == ApiUsageState.RELEASED.value for r in rows):
                replay_res = ReleaseQuotaResult(
                    physical_attempt_id=command.physical_attempt_id,
                    request_key=command.request_key,
                    released_count=0,
                    already_released=True,
                    rows=tuple(_to_reserved_row(r) for r in rows),
                )
                self._finish_commit(db)
                return replay_res

            db_now = _get_db_now(db, self._now_fn)
            for row in rows:
                if row.dispatched_at is not None:
                    raise QuotaStateTransitionError(
                        "Cannot release a quota reservation that has already been dispatched."
                    )
                validate_quota_transition(row.state, ApiUsageState.RELEASED.value)
                row.state = ApiUsageState.RELEASED.value
                row.reconciled_at = db_now
                if sanitized_reason is not None:
                    row.failure_code = sanitized_reason
                row.updated_at = db_now

            db.flush()
            result = ReleaseQuotaResult(
                physical_attempt_id=command.physical_attempt_id,
                request_key=command.request_key,
                released_count=len(rows),
                already_released=False,
                rows=tuple(_to_reserved_row(r) for r in rows),
            )
            self._finish_commit(db)
            return result
        except QuotaError:
            self._finish_rollback(db)
            raise
        except SQLAlchemyError:
            self._finish_rollback(db)
            raise QuotaStorageUnavailableError(
                "Quota storage failed during pre-dispatch release."
            ) from None

    def mark_quota_unknown(
        self,
        db: Session,
        command: MarkQuotaUnknownCommand,
    ) -> MarkQuotaUnknownResult:
        """Transition dispatched rows to conservative ``unknown`` state (preserving ``dispatched_at``)."""
        sanitized_failure = (
            sanitize_failure_code(command.failure_code, strict=True)
            or "provider_timeout_or_ambiguous"
        )

        try:
            preview_rows = self._load_attempt_rows(
                db,
                provider=command.provider,
                quota_scope=command.quota_scope,
                request_key=command.request_key,
                physical_attempt_id=command.physical_attempt_id,
                for_update=False,
            )
            lock_targets = self._build_lock_targets_from_rows(
                provider=command.provider,
                quota_scope=command.quota_scope,
                rows=preview_rows,
                physical_attempt_id=command.physical_attempt_id,
                request_key=command.request_key,
                include_cooldown=False,
            )
            acquire_quota_advisory_locks(db, lock_targets)

            rows = self._load_attempt_rows(
                db,
                provider=command.provider,
                quota_scope=command.quota_scope,
                request_key=command.request_key,
                physical_attempt_id=command.physical_attempt_id,
                for_update=True,
            )

            if all(r.state == ApiUsageState.UNKNOWN.value for r in rows):
                replay_res = MarkQuotaUnknownResult(
                    physical_attempt_id=command.physical_attempt_id,
                    request_key=command.request_key,
                    unknown_count=0,
                    already_unknown=True,
                    rows=tuple(_to_reserved_row(r) for r in rows),
                )
                self._finish_commit(db)
                return replay_res

            db_now = _get_db_now(db, self._now_fn)
            for row in rows:
                if row.dispatched_at is None:
                    raise QuotaStateTransitionError(
                        "Cannot mark an undispatched reservation as unknown; release it instead."
                    )
                validate_quota_transition(row.state, ApiUsageState.UNKNOWN.value)
                row.state = ApiUsageState.UNKNOWN.value
                row.reconciled_at = db_now
                row.failure_code = sanitized_failure
                if command.provider_status_code is not None:
                    row.provider_status_code = command.provider_status_code
                row.updated_at = db_now

            db.flush()
            result = MarkQuotaUnknownResult(
                physical_attempt_id=command.physical_attempt_id,
                request_key=command.request_key,
                unknown_count=len(rows),
                already_unknown=False,
                rows=tuple(_to_reserved_row(r) for r in rows),
            )
            self._finish_commit(db)
            return result
        except QuotaError:
            self._finish_rollback(db)
            raise
        except SQLAlchemyError:
            self._finish_rollback(db)
            raise QuotaStorageUnavailableError(
                "Quota storage failed while marking dispatched rows unknown."
            ) from None

    def reconcile_stale_reservations(
        self,
        db: Session,
        *,
        provider: str | None = None,
        quota_scope: str | None = None,
        stale_dispatch_timeout_seconds: int | None = None,
        batch_size: int = 100,
    ) -> ReconcileStaleReservationsResult:
        """Bounded atomic attempt-group crash-recovery sweep.

        ``batch_size`` limits complete physical attempts per phase (never splitting
        multi-metric rows of one physical attempt across states). Honors per-provider
        ``stale_dispatch_timeout_seconds`` during unfiltered sweeps.
        """
        if provider is not None:
            validate_provider_name(provider)
        if quota_scope is not None:
            validate_quota_scope(quota_scope)

        per_provider_map: dict[tuple[str, str], int] | None = None
        if stale_dispatch_timeout_seconds is None:
            full_map = self._registry.stale_dispatch_timeout_map()
            filtered_map = {
                (p, s): t
                for (p, s), t in full_map.items()
                if (provider is None or p == provider)
                and (quota_scope is None or s == quota_scope)
            }
            if filtered_map:
                per_provider_map = filtered_map
        timeout_sec = stale_dispatch_timeout_seconds
        if timeout_sec is None:
            if provider is not None and quota_scope is not None:
                pol = self._registry.get_provider_policy(provider, quota_scope)
                timeout_sec = pol.stale_dispatch_timeout_seconds if pol is not None else 180
            elif provider is not None:
                try:
                    pol = self._registry.get_provider_policy(provider, None)
                    timeout_sec = pol.stale_dispatch_timeout_seconds if pol is not None else 180
                except QuotaConfigurationError:
                    timeout_sec = 180
            else:
                timeout_sec = 180

        try:
            db_now = _get_db_now(db, self._now_fn)
            result = run_stale_reconciliation_batch(
                db,
                db_now=db_now,
                stale_dispatch_timeout_seconds=timeout_sec,
                provider=provider,
                quota_scope=quota_scope,
                per_provider_stale_timeouts=per_provider_map,
                batch_size=batch_size,
            )
            self._finish_commit(db)
            return result
        except QuotaError:
            self._finish_rollback(db)
            raise
        except SQLAlchemyError:
            self._finish_rollback(db)
            raise QuotaStorageUnavailableError(
                "Quota storage failed during stale reservation reconciliation."
            ) from None

    def record_provider_cooldown(
        self,
        db: Session,
        command: RecordProviderCooldownCommand,
    ) -> ProviderCooldownState:
        """Durably persist a cross-process provider cooldown or provider-wide HTTP 402 block.

        HTTP ``402 Payment Required`` (or ``billing_required_blocked=True``) is
        normalized to ``model_id = ''`` so the billing block applies provider-wide
        across all sibling models in ``quota_scope``.
        """
        policy = self._registry.get_provider_policy(command.provider, command.quota_scope)
        cooldown_cfg = policy.cooldown_policy if policy is not None else None
        max_local_cd = (
            cooldown_cfg.max_cooldown_seconds
            if cooldown_cfg is not None
            else MAX_LOCAL_COOLDOWN_SECONDS
        )

        billing_blocked = command.billing_required_blocked or (
            command.http_status_code == 402
        )
        # HTTP 402 / billing blocks ALWAYS scope provider-wide (model_id = '').
        effective_model_id = "" if billing_blocked else command.model_id

        try:
            lock_targets = [
                cooldown_lock_target(
                    provider=command.provider,
                    model_id="",
                    quota_scope=command.quota_scope,
                )
            ]
            if effective_model_id != "":
                lock_targets.append(
                    cooldown_lock_target(
                        provider=command.provider,
                        model_id=effective_model_id,
                        quota_scope=command.quota_scope,
                    )
                )
            acquire_quota_advisory_locks(db, lock_targets)
            db_now = _get_db_now(db, self._now_fn)

            reason = (
                "billing_required_blocked"
                if billing_blocked
                else sanitize_failure_code(command.reason, strict=True) or "rate_limited"
            )

            cooldown_until: datetime | None = None
            if not billing_blocked:
                parsed = parse_retry_after(
                    command.retry_after_header,
                    now_utc=db_now,
                    max_wait_seconds=None,
                )
                if parsed.valid and parsed.is_unrepresentable:
                    cooldown_until = MAX_REPRESENTABLE_COOLDOWN_UTC
                    reason = "unrepresentable_retry_after"
                else:
                    candidate_deadlines: list[datetime] = []
                    if (
                        parsed.valid
                        and parsed.retry_at is not None
                        and parsed.wait_seconds is not None
                        and parsed.wait_seconds > 0
                    ):
                        # Preserve valid representable provider Retry-After deadline verbatim
                        # (never shortened by max_local_cd or max_backoff_seconds).
                        candidate_deadlines.append(parsed.retry_at)
                    if command.explicit_cooldown_seconds is not None:
                        _, explicit_at, _, _ = _safe_add_seconds(
                            db_now,
                            command.explicit_cooldown_seconds,
                            max_wait_seconds=None,
                        )
                        candidate_deadlines.append(explicit_at)
                    if candidate_deadlines:
                        cooldown_until = max(candidate_deadlines)
                    else:
                        if command.http_status_code == 503:
                            default_wait = (
                                cooldown_cfg.default_503_cooldown_seconds
                                if cooldown_cfg is not None
                                else 30
                            )
                        else:
                            default_wait = (
                                cooldown_cfg.default_429_cooldown_seconds
                                if cooldown_cfg is not None
                                else 60
                            )
                        cooldown_until = db_now + timedelta(
                            seconds=min(default_wait, max_local_cd)
                        )

            state = self._cooldown_store.record_state(
                db,
                provider=command.provider,
                model_id=effective_model_id,
                quota_scope=command.quota_scope,
                cooldown_until=cooldown_until,
                billing_required_blocked=billing_blocked,
                reason=reason,
                http_status_code=command.http_status_code,
                db_now=db_now,
                channel_id=command.channel_id,
            )
            self._finish_commit(db)
            return state
        except QuotaError:
            self._finish_rollback(db)
            raise
        except SQLAlchemyError:
            self._finish_rollback(db)
            raise QuotaStorageUnavailableError(
                "Quota storage failed while recording provider cooldown."
            ) from None

    def clear_provider_block(
        self,
        db: Session,
        *,
        provider: str,
        quota_scope: str,
        model_id: str = "",
        reason: str = "operator_review_cleared",
    ) -> ProviderCooldownState:
        """Durably record an explicit operator clear of a cooldown or HTTP 402 block.

        Clearing a specific ``model_id`` NEVER clears a provider-wide (``model_id=''``)
        billing block.
        """
        validate_provider_name(provider)
        validate_quota_scope(quota_scope)
        validate_model_id(model_id, allow_empty=True)
        safe_reason = sanitize_failure_code(reason, strict=True) or "operator_review_cleared"

        try:
            acquire_quota_advisory_locks(
                db,
                [
                    cooldown_lock_target(
                        provider=provider,
                        model_id=model_id,
                        quota_scope=quota_scope,
                    )
                ],
            )
            db_now = _get_db_now(db, self._now_fn)
            state = self._cooldown_store.clear_state(
                db,
                provider=provider,
                model_id=model_id,
                quota_scope=quota_scope,
                reason=safe_reason,
                db_now=db_now,
            )
            self._finish_commit(db)
            return state
        except QuotaError:
            self._finish_rollback(db)
            raise
        except SQLAlchemyError:
            self._finish_rollback(db)
            raise QuotaStorageUnavailableError(
                "Quota storage failed while clearing provider block."
            ) from None

    def handle_provider_error(
        self,
        *,
        provider: str,
        quota_scope: str | None = None,
        http_status_code: int | None,
        retry_after_header: str | None = None,
        attempt_number: int = 1,
        now_utc: datetime | None = None,
        is_timeout: bool = False,
        is_connection_error: bool = False,
        missing_usage_receipt: bool = False,
    ) -> ProviderErrorHandlingDecision:
        """Pure reusable provider error policy decision (zero DB I/O or sleeps)."""
        policy = self._registry.get_provider_policy(provider, quota_scope)
        now = (
            ensure_utc(now_utc, field_name="now_utc")
            if now_utc is not None
            else (
                ensure_utc(self._now_fn(), field_name="now")
                if self._now_fn is not None
                else datetime.now(UTC)
            )
        )
        return evaluate_provider_error_response(
            http_status_code=http_status_code,
            retry_after_header=retry_after_header,
            attempt_number=attempt_number,
            cooldown_policy=policy.cooldown_policy if policy is not None else None,
            now_utc=now,
            is_timeout=is_timeout,
            is_connection_error=is_connection_error,
            missing_usage_receipt=missing_usage_receipt,
            jitter_fn=self._jitter_fn,
        )

    def evaluate_provider_eligibility(
        self,
        db: Session,
        *,
        provider: str,
        model_id: str = "",
        quota_scope: str | None = None,
    ) -> ProviderEligibilityDecision:
        """Read-only evaluation of provider/model configuration, free-tier status, and cooldowns."""
        validate_provider_name(provider)
        validate_model_id(model_id, allow_empty=True)
        policy = self._registry.get_provider_policy(provider, quota_scope)
        effective_scope = (
            policy.quota_scope
            if policy is not None
            else (validate_quota_scope(quota_scope) if quota_scope is not None else "unconfigured")
        )
        started_in_tx = db.in_transaction()
        try:
            db_now = _get_db_now(db, self._now_fn)
            return self._evaluate_eligibility_locked(
                db,
                policy=policy,
                provider=provider,
                model_id=model_id,
                quota_scope=effective_scope,
                db_now=db_now,
            )
        except SQLAlchemyError:
            raise QuotaStorageUnavailableError(
                "Quota storage failed while evaluating provider eligibility."
            ) from None
        finally:
            self._release_read_transaction(db, started_in_tx=started_in_tx)

    def calculate_available_capacity(
        self,
        db: Session,
        *,
        provider: str,
        metric: ApiUsageMetric,
        model_id: str = "",
        quota_scope: str | None = None,
        channel_id: uuid.UUID | None = None,
    ) -> MetricAvailability:
        """Read-only local capacity calculation accounting for all applicable limiting scopes.

        When both a model-specific limit and a shared provider-global limit apply
        to ``metric``, ``remaining_estimated`` and ``is_exhausted`` reflect the
        tightest constraint across global, model, and channel fairness scopes.
        Informational only; callers MUST enforce caps via ``reserve_quota()``.
        """
        validate_provider_name(provider)
        validate_model_id(model_id, allow_empty=True)
        policy = self._resolve_policy(provider, quota_scope)
        gov = self._registry.resolve_metric_governance(
            policy, model_id=model_id, metric=metric
        )
        limit_policy = (
            gov.model_limit
            if (model_id != "" and gov.model_limit is not None)
            else gov.global_limit
        )
        assert limit_policy is not None
        model_filter = model_id if (model_id != "" and gov.model_limit is not None) else None
        display_model_id = model_id if model_filter is not None else ""
        constraining_global = (
            gov.global_limit
            if (model_filter is not None and gov.global_limit is not None)
            else None
        )

        started_in_tx = db.in_transaction()
        try:
            db_now = _get_db_now(db, self._now_fn)
            bounds = self._compute_bounds_for_governance(gov, at_utc=db_now)
            return self._build_metric_availability(
                db,
                provider=policy.provider,
                quota_scope=policy.quota_scope,
                display_model_id=display_model_id,
                model_id_filter=model_filter,
                limit_policy=limit_policy,
                bounds=bounds,
                channel_id=channel_id,
                db_now=db_now,
                constraining_global_limit=constraining_global,
            )
        except SQLAlchemyError:
            raise QuotaStorageUnavailableError(
                "Quota storage failed while calculating available capacity."
            ) from None
        finally:
            self._release_read_transaction(db, started_in_tx=started_in_tx)

    def _build_metric_availability(
        self,
        db: Session,
        *,
        provider: str,
        quota_scope: str,
        display_model_id: str,
        model_id_filter: str | None,
        limit_policy: MetricLimitPolicy,
        bounds: WindowBounds,
        channel_id: uuid.UUID | None,
        db_now: datetime,
        constraining_global_limit: MetricLimitPolicy | None = None,
    ) -> MetricAvailability:
        breakdown = self._query_usage_breakdown(
            db,
            provider=provider,
            quota_scope=quota_scope,
            metric=limit_policy.metric,
            window_kind=limit_policy.window_kind,
            window_seconds=limit_policy.window_seconds,
            bucket_start=bounds.bucket_start,
            db_now=db_now,
            model_id_filter=model_id_filter,
            channel_id_filter=None,
        )
        remaining = max(0, limit_policy.effective_limit - breakdown.active_total)

        channel_active: int | None = None
        channel_remaining: int | None = None
        ch_exhausted = False
        earliest_for_reset = breakdown.earliest_active_ts

        if channel_id is not None and limit_policy.channel_fairness_cap is not None:
            ch_breakdown = self._query_usage_breakdown(
                db,
                provider=provider,
                quota_scope=quota_scope,
                metric=limit_policy.metric,
                window_kind=limit_policy.window_kind,
                window_seconds=limit_policy.window_seconds,
                bucket_start=bounds.bucket_start,
                db_now=db_now,
                model_id_filter=model_id_filter,
                channel_id_filter=channel_id,
            )
            channel_active = ch_breakdown.active_total
            channel_remaining = max(0, limit_policy.channel_fairness_cap - channel_active)
            ch_exhausted = channel_remaining == 0
            if ch_exhausted and ch_breakdown.earliest_active_ts is not None:
                earliest_for_reset = ch_breakdown.earliest_active_ts

        # Factor in shared provider-global cap when inspecting a model-specific bucket
        # so model availability NEVER reports positive capacity while global quota is exhausted!
        effective_remaining = remaining
        effective_limit_policy = limit_policy
        if constraining_global_limit is not None:
            glob_bd = self._query_usage_breakdown(
                db,
                provider=provider,
                quota_scope=quota_scope,
                metric=constraining_global_limit.metric,
                window_kind=constraining_global_limit.window_kind,
                window_seconds=constraining_global_limit.window_seconds,
                bucket_start=bounds.bucket_start,
                db_now=db_now,
                model_id_filter=None,
                channel_id_filter=None,
            )
            glob_rem = max(0, constraining_global_limit.effective_limit - glob_bd.active_total)
            if glob_rem < effective_remaining:
                effective_remaining = glob_rem
                effective_limit_policy = constraining_global_limit
                earliest_for_reset = glob_bd.earliest_active_ts
            if channel_id is not None and constraining_global_limit.channel_fairness_cap is not None:
                glob_ch_bd = self._query_usage_breakdown(
                    db,
                    provider=provider,
                    quota_scope=quota_scope,
                    metric=constraining_global_limit.metric,
                    window_kind=constraining_global_limit.window_kind,
                    window_seconds=constraining_global_limit.window_seconds,
                    bucket_start=bounds.bucket_start,
                    db_now=db_now,
                    model_id_filter=None,
                    channel_id_filter=channel_id,
                )
                glob_ch_rem = max(
                    0, constraining_global_limit.channel_fairness_cap - glob_ch_bd.active_total
                )
                if channel_remaining is None or glob_ch_rem < channel_remaining:
                    channel_active = glob_ch_bd.active_total
                    channel_remaining = glob_ch_rem
                if glob_ch_rem == 0:
                    ch_exhausted = True
                    earliest_for_reset = glob_ch_bd.earliest_active_ts

        if channel_remaining is not None and channel_remaining < effective_remaining:
            effective_remaining = channel_remaining

        is_exhausted = effective_remaining == 0 or ch_exhausted
        next_eligible = (
            self._compute_next_eligible_at(
                limit_policy=effective_limit_policy,
                bounds=bounds,
                earliest_active_ts=earliest_for_reset,
                db_now=db_now,
            )
            if is_exhausted
            else None
        )

        window_start = (
            rolling_window_cutoff(db_now, limit_policy.window_seconds)
            if (
                limit_policy.window_kind is ApiUsageWindowKind.ROLLING_SECONDS
                and limit_policy.window_seconds is not None
            )
            else bounds.bucket_start
        )
        window_end = (
            db_now
            if limit_policy.window_kind is ApiUsageWindowKind.ROLLING_SECONDS
            else bounds.bucket_end
        )

        return MetricAvailability(
            provider=provider,
            model_id=display_model_id,
            quota_scope=quota_scope,
            metric=limit_policy.metric.value,
            window_kind=limit_policy.window_kind.value,
            reset_timezone=limit_policy.reset_timezone,
            bucket_start=window_start,
            bucket_end=window_end,
            configured_limit=limit_policy.limit,
            safety_margin=limit_policy.safety_margin,
            effective_limit=limit_policy.effective_limit,
            units_reserved=breakdown.units_reserved,
            units_dispatching=breakdown.units_dispatching,
            units_confirmed=breakdown.units_confirmed,
            units_unknown=breakdown.units_unknown,
            active_total=breakdown.active_total,
            remaining_estimated=effective_remaining,
            is_exhausted=is_exhausted,
            next_eligible_at=next_eligible,
            channel_fairness_cap=limit_policy.channel_fairness_cap,
            channel_active_total=channel_active,
            channel_remaining_estimated=channel_remaining,
        )

    def get_quota_snapshot(
        self,
        db: Session,
        *,
        provider: str,
        model_id: str = "",
        quota_scope: str | None = None,
        channel_id: uuid.UUID | None = None,
    ) -> QuotaSnapshot:
        """Return a read-only local quota snapshot across all global + model metrics."""
        validate_provider_name(provider)
        validate_model_id(model_id, allow_empty=True)
        policy = self._registry.get_provider_policy(provider, quota_scope)
        effective_scope = (
            policy.quota_scope
            if policy is not None
            else (validate_quota_scope(quota_scope) if quota_scope is not None else "unconfigured")
        )
        started_in_tx = db.in_transaction()
        try:
            db_now = _get_db_now(db, self._now_fn)
            eligibility = self._evaluate_eligibility_locked(
                db,
                policy=policy,
                provider=provider,
                model_id=model_id,
                quota_scope=effective_scope,
                db_now=db_now,
            )
            if policy is None:
                return QuotaSnapshot(
                    provider=provider,
                    model_id=model_id,
                    quota_scope=effective_scope,
                    observed_at=db_now,
                    eligibility=eligibility,
                    buckets=(),
                )

            buckets: list[MetricAvailability] = []
            # 1. Provider-global buckets (model_id='')
            for gl in sorted(policy.global_limits, key=lambda x: x.metric.value):
                bounds = (
                    compute_rolling_bounds(db_now, gl.window_seconds or 60)
                    if gl.window_kind is ApiUsageWindowKind.ROLLING_SECONDS
                    else compute_calendar_day_bounds(db_now, gl.reset_timezone or "UTC")
                )
                buckets.append(
                    self._build_metric_availability(
                        db,
                        provider=policy.provider,
                        quota_scope=policy.quota_scope,
                        display_model_id="",
                        model_id_filter=None,
                        limit_policy=gl,
                        bounds=bounds,
                        channel_id=channel_id,
                        db_now=db_now,
                    )
                )

            # 2. Model-specific buckets (constrained by matching global limits on same metric)
            target_models = (
                [m for m in policy.models if m.model_id == model_id]
                if model_id != ""
                else sorted(policy.models, key=lambda m: m.model_id)
            )
            for mp in target_models:
                for ml in sorted(mp.limits, key=lambda x: x.metric.value):
                    bounds = (
                        compute_rolling_bounds(db_now, ml.window_seconds or 60)
                        if ml.window_kind is ApiUsageWindowKind.ROLLING_SECONDS
                        else compute_calendar_day_bounds(db_now, ml.reset_timezone or "UTC")
                    )
                    buckets.append(
                        self._build_metric_availability(
                            db,
                            provider=policy.provider,
                            quota_scope=policy.quota_scope,
                            display_model_id=mp.model_id,
                            model_id_filter=mp.model_id,
                            limit_policy=ml,
                            bounds=bounds,
                            channel_id=channel_id,
                            db_now=db_now,
                            constraining_global_limit=policy.global_limit_for(ml.metric),
                        )
                    )

            return QuotaSnapshot(
                provider=policy.provider,
                model_id=model_id,
                quota_scope=policy.quota_scope,
                observed_at=db_now,
                eligibility=eligibility,
                buckets=tuple(buckets),
            )
        except SQLAlchemyError:
            raise QuotaStorageUnavailableError(
                "Quota storage failed while building quota snapshot."
            ) from None
        finally:
            self._release_read_transaction(db, started_in_tx=started_in_tx)
