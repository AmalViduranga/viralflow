"""Immutable typed request/response contracts for ViralFlow QuotaService (VF-049/VF-049A)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
import re
import uuid

from app.models.api_usage import ApiUsageMetric
from app.quotas.errors import QuotaValidationError
from app.quotas.policies import (
    validate_model_id,
    validate_provider_name,
    validate_quota_scope,
)
from app.quotas.windows import MAX_REPRESENTABLE_WAIT_SECONDS, ParsedRetryAfter

_NON_CONTROL_SPACE_REGEX = re.compile(r"^[^\x00-\x1f\x7f\s]+$")
_FAILURE_CODE_SLUG_REGEX = re.compile(r"^[a-z][a-z0-9_]{1,63}$")

QUOTA_LOCAL_ESTIMATE_DISCLAIMER = (
    "Usage values reflect locally tracked reservations and confirmations in ViralFlow "
    "and cannot detect out-of-band usage of the same external provider project or key."
)

# Canonical allowlisted internal machine-readable failure/reason codes.
# Raw upstream provider bodies, URLs, query parameters, tokens, and free text are forbidden.
ALLOWED_QUOTA_FAILURE_CODES: frozenset[str] = frozenset(
    {
        "rate_limited",
        "provider_unavailable",
        "billing_required_blocked",
        "provider_timeout",
        "provider_connection_interrupted",
        "provider_timeout_or_ambiguous",
        "missing_usage_receipt",
        "invalid_request",
        "cancelled_pre_send",
        "pre_send_cancel",
        "reservation_ttl_expired",
        "dispatch_stale_assumed_consumed",
        "calendar_rollover_quota_exhausted",
        "dispatch_revalidation_quota_exhausted",
        "policy_dimensions_changed",
        "provider_disabled",
        "free_tier_ineligible",
        "provider_cooldown_active",
        "operator_review_cleared",
        "verified_free_project_config",
        "provider_request_failed",
        "provider_error",
        "invalid_reason",
        "unknown",
        "corrupt_provider_quota_state",
        "unrepresentable_retry_after",
    }
)
_HTTP_STATUS_FAILURE_CODE_REGEX = re.compile(r"^provider_http_([1-5][0-9]{2})$")

# All metrics require strictly positive units (>= 1) on reservation requests so callers
# cannot bypass zero-budget limits with 0-unit reservations. (ConfirmQuotaCommand still
# permits 0 actual confirmed units when a provider reports zero billable/consumed units.)
POSITIVE_RESERVATION_METRICS: frozenset[ApiUsageMetric] = frozenset(ApiUsageMetric)


def _validate_non_empty_text(value: str, *, field_name: str, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise QuotaValidationError(
            f"{field_name} must be a non-empty string with length <= {max_len}."
        )
    return value


def _validate_request_key(request_key: str) -> str:
    if (
        not isinstance(request_key, str)
        or not (1 <= len(request_key) <= 200)
        or not _NON_CONTROL_SPACE_REGEX.fullmatch(request_key)
    ):
        raise QuotaValidationError(
            "request_key must be 1..200 characters without whitespace or control characters."
        )
    return request_key


def _validate_non_negative_int(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise QuotaValidationError(f"{field_name} must be a non-negative integer.")
    return value


def _validate_positive_int(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise QuotaValidationError(f"{field_name} must be a positive integer (>= 1).")
    return value


def sanitize_failure_code(raw: str | None, *, strict: bool = True) -> str | None:
    """Validate and enforce strictly sanitized machine-readable failure/reason codes.

    - Rejects free text, whitespace, URLs, query parameters, tokens, and control
      characters (raises ``QuotaValidationError`` when ``strict=True``, or maps
      to ``'invalid_reason'`` when ``strict=False``).
    - Requires the code to be in ``ALLOWED_QUOTA_FAILURE_CODES`` or match
      ``provider_http_<100..599>``.
    """
    if raw is None:
        return None
    if not isinstance(raw, str):
        if strict:
            raise QuotaValidationError("failure_code must be a string or None.")
        return "invalid_reason"
    if raw == "":
        return None
    if raw != raw.strip() or not _FAILURE_CODE_SLUG_REGEX.fullmatch(raw):
        if strict:
            raise QuotaValidationError(
                "failure_code must be a sanitized lowercase snake_case domain code "
                "(no whitespace, URLs, or free text)."
            )
        return "invalid_reason"
    if raw in ALLOWED_QUOTA_FAILURE_CODES or _HTTP_STATUS_FAILURE_CODE_REGEX.fullmatch(raw):
        return raw
    if strict:
        raise QuotaValidationError(
            "Unsupported failure_code; use an allowlisted domain failure code."
        )
    return "invalid_reason"


@dataclass(frozen=True, slots=True)
class MetricUsageRequest:
    """Requested positive consumption (>= 1) for a single quota metric on a physical attempt."""

    metric: ApiUsageMetric
    units: int

    def __post_init__(self) -> None:
        if not isinstance(self.metric, ApiUsageMetric):
            try:
                object.__setattr__(self, "metric", ApiUsageMetric(str(self.metric)))
            except ValueError as exc:
                raise QuotaValidationError(
                    "Invalid quota metric; expected an ApiUsageMetric value."
                ) from exc
        _validate_positive_int(self.units, field_name=f"units[{self.metric.value}]")


@dataclass(frozen=True, slots=True)
class ReserveQuotaCommand:
    """Atomic multi-metric reservation command for one physical provider attempt."""

    provider: str
    logical_operation_id: str
    physical_attempt_id: uuid.UUID
    request_key: str
    requested_metrics: tuple[MetricUsageRequest, ...]
    model_id: str = ""
    quota_scope: str | None = None
    channel_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    job_attempt_id: uuid.UUID | None = None
    reservation_ttl_seconds: int | None = None

    def __post_init__(self) -> None:
        validate_provider_name(self.provider)
        validate_model_id(self.model_id, allow_empty=True)
        if self.quota_scope is not None:
            validate_quota_scope(self.quota_scope)
        _validate_non_empty_text(
            self.logical_operation_id, field_name="logical_operation_id", max_len=128
        )
        if not isinstance(self.physical_attempt_id, uuid.UUID):
            raise QuotaValidationError("physical_attempt_id must be a UUID.")
        _validate_request_key(self.request_key)
        if not self.requested_metrics:
            raise QuotaValidationError(
                "requested_metrics must include at least one MetricUsageRequest."
            )
        seen: set[ApiUsageMetric] = set()
        for item in self.requested_metrics:
            if not isinstance(item, MetricUsageRequest):
                raise QuotaValidationError(
                    "requested_metrics must contain MetricUsageRequest instances."
                )
            if item.metric in seen:
                raise QuotaValidationError(
                    f"Duplicate metric '{item.metric.value}' in ReserveQuotaCommand."
                )
            seen.add(item.metric)
        if self.reservation_ttl_seconds is not None:
            if (
                isinstance(self.reservation_ttl_seconds, bool)
                or not isinstance(self.reservation_ttl_seconds, int)
                or not (5 <= self.reservation_ttl_seconds <= 3_600)
            ):
                raise QuotaValidationError(
                    "reservation_ttl_seconds must be between 5 and 3600."
                )


@dataclass(frozen=True, slots=True)
class ReservedQuotaRow:
    """Immutable view of one ``api_usage`` ledger row."""

    id: uuid.UUID
    provider: str
    model_id: str
    quota_scope: str
    metric: str
    window_kind: str
    bucket_start: datetime
    bucket_end: datetime
    units_reserved: int
    units_confirmed: int | None
    state: str
    dispatched_at: datetime | None
    expires_at: datetime
    reconciled_at: datetime | None
    provider_status_code: int | None
    failure_code: str | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ReserveQuotaResult:
    """Result of an atomic multi-metric ``reserve_quota`` invocation."""

    physical_attempt_id: uuid.UUID
    logical_operation_id: str
    request_key: str
    provider: str
    model_id: str
    quota_scope: str
    channel_id: uuid.UUID | None
    rows: tuple[ReservedQuotaRow, ...]
    idempotent_replay: bool
    reserved_at: datetime


@dataclass(frozen=True, slots=True)
class MarkDispatchingCommand:
    """Pre-send revalidation and durable dispatch-marker command."""

    provider: str
    quota_scope: str
    physical_attempt_id: uuid.UUID
    request_key: str
    model_id: str | None = None
    channel_id: uuid.UUID | None = None

    def __post_init__(self) -> None:
        validate_provider_name(self.provider)
        validate_quota_scope(self.quota_scope)
        if self.model_id is not None:
            validate_model_id(self.model_id, allow_empty=True)
        if not isinstance(self.physical_attempt_id, uuid.UUID):
            raise QuotaValidationError("physical_attempt_id must be a UUID.")
        _validate_request_key(self.request_key)


@dataclass(frozen=True, slots=True)
class MarkDispatchingResult:
    """Durable pre-send dispatch authorization returned ONLY after DB commit."""

    physical_attempt_id: uuid.UUID
    request_key: str
    dispatched_at: datetime
    rolled_over_bucket: bool
    rows: tuple[ReservedQuotaRow, ...]


@dataclass(frozen=True, slots=True)
class ConfirmQuotaCommand:
    """Idempotent usage reconciliation command after a provider response arrives."""

    provider: str
    quota_scope: str
    physical_attempt_id: uuid.UUID
    request_key: str
    actual_units_by_metric: Mapping[ApiUsageMetric, int] | None = None
    provider_status_code: int | None = None
    failure_code: str | None = None

    def __post_init__(self) -> None:
        validate_provider_name(self.provider)
        validate_quota_scope(self.quota_scope)
        if not isinstance(self.physical_attempt_id, uuid.UUID):
            raise QuotaValidationError("physical_attempt_id must be a UUID.")
        _validate_request_key(self.request_key)
        if self.provider_status_code is not None:
            if (
                isinstance(self.provider_status_code, bool)
                or not isinstance(self.provider_status_code, int)
                or not (100 <= self.provider_status_code <= 599)
            ):
                raise QuotaValidationError(
                    "provider_status_code must be an integer between 100 and 599."
                )
        if self.failure_code is not None:
            object.__setattr__(
                self, "failure_code", sanitize_failure_code(self.failure_code, strict=True)
            )
        if self.actual_units_by_metric is not None:
            for metric_key, units_val in self.actual_units_by_metric.items():
                if not isinstance(metric_key, ApiUsageMetric):
                    raise QuotaValidationError(
                        "actual_units_by_metric keys must be ApiUsageMetric values."
                    )
                _validate_non_negative_int(
                    units_val, field_name=f"actual_units[{metric_key.value}]"
                )


@dataclass(frozen=True, slots=True)
class ConfirmQuotaResult:
    """Result of an idempotent ``confirm_quota`` reconciliation."""

    physical_attempt_id: uuid.UUID
    request_key: str
    reconciled_at: datetime
    idempotent_replay: bool
    rows: tuple[ReservedQuotaRow, ...]


@dataclass(frozen=True, slots=True)
class ReleaseQuotaCommand:
    """Pre-dispatch release command (strictly forbidden once ``dispatched_at`` is set)."""

    provider: str
    quota_scope: str
    physical_attempt_id: uuid.UUID
    request_key: str
    reason: str | None = None

    def __post_init__(self) -> None:
        validate_provider_name(self.provider)
        validate_quota_scope(self.quota_scope)
        if not isinstance(self.physical_attempt_id, uuid.UUID):
            raise QuotaValidationError("physical_attempt_id must be a UUID.")
        _validate_request_key(self.request_key)
        if self.reason is not None:
            object.__setattr__(
                self, "reason", sanitize_failure_code(self.reason, strict=True)
            )


@dataclass(frozen=True, slots=True)
class ReleaseQuotaResult:
    """Result of releasing a pre-dispatch quota reservation."""

    physical_attempt_id: uuid.UUID
    request_key: str
    released_count: int
    already_released: bool
    rows: tuple[ReservedQuotaRow, ...]


@dataclass(frozen=True, slots=True)
class MarkQuotaUnknownCommand:
    """Conservative ambiguity transition for dispatched calls whose outcome is uncertain."""

    provider: str
    quota_scope: str
    physical_attempt_id: uuid.UUID
    request_key: str
    failure_code: str = "provider_timeout_or_ambiguous"
    provider_status_code: int | None = None

    def __post_init__(self) -> None:
        validate_provider_name(self.provider)
        validate_quota_scope(self.quota_scope)
        if not isinstance(self.physical_attempt_id, uuid.UUID):
            raise QuotaValidationError("physical_attempt_id must be a UUID.")
        _validate_request_key(self.request_key)
        sanitized = sanitize_failure_code(self.failure_code, strict=True)
        if sanitized is None:
            raise QuotaValidationError("failure_code must not be empty.")
        object.__setattr__(self, "failure_code", sanitized)
        if self.provider_status_code is not None:
            if (
                isinstance(self.provider_status_code, bool)
                or not isinstance(self.provider_status_code, int)
                or not (100 <= self.provider_status_code <= 599)
            ):
                raise QuotaValidationError(
                    "provider_status_code must be an integer between 100 and 599."
                )


@dataclass(frozen=True, slots=True)
class MarkQuotaUnknownResult:
    """Result of transitioning dispatched rows to conservative ``unknown`` state."""

    physical_attempt_id: uuid.UUID
    request_key: str
    unknown_count: int
    already_unknown: bool
    rows: tuple[ReservedQuotaRow, ...]


@dataclass(frozen=True, slots=True)
class ReconcileStaleReservationsResult:
    """Summary of one bounded ``reconcile_stale_reservations`` sweep (unit = complete attempts)."""

    expired_reserved_count: int
    unknown_dispatching_count: int
    reconciled_at: datetime
    expired_attempts_count: int = 0
    unknown_attempts_count: int = 0


@dataclass(frozen=True, slots=True)
class RecordProviderCooldownCommand:
    """Durable cross-process provider cooldown or HTTP 402 billing-block command."""

    provider: str
    quota_scope: str
    model_id: str = ""
    http_status_code: int | None = None
    retry_after_header: str | None = None
    explicit_cooldown_seconds: int | None = None
    reason: str = "rate_limited"
    billing_required_blocked: bool = False
    channel_id: uuid.UUID | None = None

    def __post_init__(self) -> None:
        validate_provider_name(self.provider)
        validate_quota_scope(self.quota_scope)
        validate_model_id(self.model_id, allow_empty=True)
        if self.http_status_code is not None:
            if (
                isinstance(self.http_status_code, bool)
                or not isinstance(self.http_status_code, int)
                or not (100 <= self.http_status_code <= 599)
            ):
                raise QuotaValidationError(
                    "http_status_code must be an integer between 100 and 599."
                )
        if self.explicit_cooldown_seconds is not None:
            if (
                isinstance(self.explicit_cooldown_seconds, bool)
                or not isinstance(self.explicit_cooldown_seconds, int)
                or not (1 <= self.explicit_cooldown_seconds <= MAX_REPRESENTABLE_WAIT_SECONDS)
            ):
                raise QuotaValidationError(
                    f"explicit_cooldown_seconds must be between 1 and {MAX_REPRESENTABLE_WAIT_SECONDS}."
                )
        sanitized = sanitize_failure_code(self.reason, strict=True)
        if sanitized is None:
            raise QuotaValidationError("reason must be a non-empty allowlisted domain code.")
        object.__setattr__(self, "reason", sanitized)


@dataclass(frozen=True, slots=True)
class ProviderCooldownState:
    """Current durable cooldown and billing-block state for a provider/model scope."""

    provider: str
    model_id: str
    quota_scope: str
    cooldown_until: datetime | None
    billing_required_blocked: bool
    reason: str | None
    http_status_code: int | None
    recorded_at: datetime | None


@dataclass(frozen=True, slots=True)
class ProviderEligibilityDecision:
    """Read-only evaluation of whether a provider/model is currently eligible to run."""

    provider: str
    model_id: str
    quota_scope: str
    eligible: bool
    status: str  # "available" | "disabled" | "ineligible" | "cooldown" | "billing_required_blocked"
    disabled_reason: str | None
    cooldown_until: datetime | None
    retry_after_seconds: int | None
    billing_required_blocked: bool


@dataclass(frozen=True, slots=True)
class ProviderErrorHandlingDecision:
    """Reusable policy decision for upstream HTTP 429/503/402/timeout/network failures."""

    http_status_code: int | None
    failure_code: str
    retryable: bool
    billing_required_blocked: bool
    cooldown_seconds: int | None
    cooldown_until: datetime | None
    retry_delay_seconds: int | None
    retry_at: datetime | None
    should_defer: bool
    retry_after_parsed: ParsedRetryAfter


@dataclass(frozen=True, slots=True)
class MetricAvailability:
    """Locally estimated quota usage and remaining capacity for one metric scope."""

    provider: str
    model_id: str
    quota_scope: str
    metric: str
    window_kind: str
    reset_timezone: str | None
    bucket_start: datetime
    bucket_end: datetime
    configured_limit: int
    safety_margin: int
    effective_limit: int
    units_reserved: int
    units_dispatching: int
    units_confirmed: int
    units_unknown: int
    active_total: int
    remaining_estimated: int
    is_exhausted: bool
    next_eligible_at: datetime | None
    channel_fairness_cap: int | None = None
    channel_active_total: int | None = None
    channel_remaining_estimated: int | None = None


@dataclass(frozen=True, slots=True)
class QuotaSnapshot:
    """Informational read-only quota snapshot (never replaces atomic reservation)."""

    provider: str
    model_id: str
    quota_scope: str
    observed_at: datetime
    eligibility: ProviderEligibilityDecision
    buckets: tuple[MetricAvailability, ...]
    tracking_basis: str = "local_estimate"
    disclaimer: str = QUOTA_LOCAL_ESTIMATE_DISCLAIMER
