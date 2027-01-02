"""Validated, strongly typed provider/model/metric quota policy configuration (VF-049/VF-049A).

Design guarantees:
- Fail closed by default: providers and models default to ``enabled=False`` and
  ``free_tier_eligible=False``.
- Strictly prohibits paid fallback (``free_tier_only=True`` required).
- Every configured metric defaults to ``required=True`` so callers cannot omit
  mandatory quota dimensions; endpoint-optional metrics (such as YouTube
  ``search_calls_day``) must explicitly set ``required=False``.
- Separates bounded local backoff (``max_backoff_seconds``) and local fallback
  cooldowns (``max_cooldown_seconds``) from valid provider-required ``Retry-After``
  deadlines, which are preserved verbatim without artificial truncation.
- Never stores API keys, tokens, or credentials.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

from app.models.api_usage import ApiUsageMetric, ApiUsageWindowKind
from app.quotas.errors import QuotaConfigurationError
from app.quotas.windows import (
    MAX_LOCAL_COOLDOWN_SECONDS,
    validate_timezone_name,
)

PROVIDER_NAME_REGEX = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
NON_CONTROL_SPACE_REGEX = re.compile(r"^[^\x00-\x1f\x7f\s]+$")
_SENSITIVE_REASON_PATTERN = re.compile(
    r"(https?://|[?&](?:key|token|api_key|secret|password)=|bearer\s+|aiza[0-9a-z_-]+|gsk_[0-9a-z_-]+|sk-[0-9a-z_-]+|[\x00-\x1f\x7f])",
    re.IGNORECASE,
)

MIN_RESERVATION_TTL_SECONDS = 5
MAX_RESERVATION_TTL_SECONDS = 3_600
MIN_STALE_DISPATCH_SECONDS = 5
MAX_STALE_DISPATCH_SECONDS = 3_600
MAX_ROLLING_WINDOW_SECONDS = 86_400
MAX_COOLDOWN_SECONDS = MAX_LOCAL_COOLDOWN_SECONDS


def _validate_int_bounds(
    value: object,
    *,
    field_name: str,
    minimum: int,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise QuotaConfigurationError(f"{field_name} must be an integer.")
    if value < minimum:
        raise QuotaConfigurationError(f"{field_name} must be >= {minimum}.")
    if maximum is not None and value > maximum:
        raise QuotaConfigurationError(f"{field_name} must be <= {maximum}.")
    return value


def _validate_disabled_reason(reason: str | None) -> str | None:
    if reason is None:
        return None
    if not isinstance(reason, str) or len(reason) > 200:
        raise QuotaConfigurationError("disabled_reason must be a string <= 200 characters.")
    if _SENSITIVE_REASON_PATTERN.search(reason):
        raise QuotaConfigurationError(
            "disabled_reason must not contain URLs, query parameters, credentials, or control characters."
        )
    return reason


def validate_provider_name(provider: str) -> str:
    """Validate canonical provider slug matching DB ``ck_api_usage_provider_format``."""
    if not isinstance(provider, str) or not PROVIDER_NAME_REGEX.fullmatch(provider):
        raise QuotaConfigurationError(
            "provider must match '^[a-z][a-z0-9_-]{1,63}$'."
        )
    return provider


def validate_quota_scope(quota_scope: str) -> str:
    """Validate non-empty quota scope matching DB ``ck_api_usage_quota_scope_format``."""
    if (
        not isinstance(quota_scope, str)
        or not (1 <= len(quota_scope) <= 128)
        or not NON_CONTROL_SPACE_REGEX.fullmatch(quota_scope)
    ):
        raise QuotaConfigurationError(
            "quota_scope must be 1..128 characters without whitespace or control characters."
        )
    return quota_scope


def validate_model_id(model_id: str, *, allow_empty: bool) -> str:
    """Validate model_id matching DB ``ck_api_usage_model_id_length``."""
    if not isinstance(model_id, str):
        raise QuotaConfigurationError("model_id must be a string.")
    if model_id == "":
        if allow_empty:
            return ""
        raise QuotaConfigurationError("model_id must be non-empty for model-specific policies.")
    if len(model_id) > 128 or not NON_CONTROL_SPACE_REGEX.fullmatch(model_id):
        raise QuotaConfigurationError(
            "model_id must be <= 128 characters without whitespace or control characters."
        )
    return model_id


@dataclass(frozen=True, slots=True)
class MetricLimitPolicy:
    """Validated ceiling, accounting window, safety margin, fairness cap, and requirement flag."""

    metric: ApiUsageMetric
    limit: int
    window_kind: ApiUsageWindowKind
    window_seconds: int | None = None
    reset_timezone: str | None = None
    safety_margin: int = 0
    channel_fairness_cap: int | None = None
    required: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.metric, ApiUsageMetric):
            try:
                object.__setattr__(self, "metric", ApiUsageMetric(str(self.metric)))
            except ValueError as exc:
                raise QuotaConfigurationError(
                    "Unsupported quota metric; expected an ApiUsageMetric value."
                ) from exc

        if not isinstance(self.window_kind, ApiUsageWindowKind):
            try:
                object.__setattr__(
                    self, "window_kind", ApiUsageWindowKind(str(self.window_kind))
                )
            except ValueError as exc:
                raise QuotaConfigurationError(
                    "Unsupported quota window_kind; expected an ApiUsageWindowKind value."
                ) from exc

        if not isinstance(self.required, bool):
            raise QuotaConfigurationError("MetricLimitPolicy.required must be a boolean.")

        _validate_int_bounds(self.limit, field_name="limit", minimum=0)
        _validate_int_bounds(
            self.safety_margin,
            field_name="safety_margin",
            minimum=0,
            maximum=self.limit,
        )

        if self.window_kind is ApiUsageWindowKind.ROLLING_SECONDS:
            if self.window_seconds is None:
                raise QuotaConfigurationError(
                    f"rolling_seconds metric '{self.metric.value}' requires window_seconds."
                )
            _validate_int_bounds(
                self.window_seconds,
                field_name="window_seconds",
                minimum=1,
                maximum=MAX_ROLLING_WINDOW_SECONDS,
            )
            if self.reset_timezone is not None:
                raise QuotaConfigurationError(
                    f"rolling_seconds metric '{self.metric.value}' must not set reset_timezone."
                )
        else:
            if self.reset_timezone is None:
                raise QuotaConfigurationError(
                    f"calendar_day_tz metric '{self.metric.value}' requires reset_timezone."
                )
            validate_timezone_name(self.reset_timezone)
            if self.window_seconds is not None:
                raise QuotaConfigurationError(
                    f"calendar_day_tz metric '{self.metric.value}' must not set window_seconds."
                )

        if self.channel_fairness_cap is not None:
            _validate_int_bounds(
                self.channel_fairness_cap,
                field_name="channel_fairness_cap",
                minimum=0,
                maximum=self.effective_limit,
            )

    @property
    def effective_limit(self) -> int:
        """Maximum reservable units after subtracting the safety margin."""
        return max(0, self.limit - self.safety_margin)


@dataclass(frozen=True, slots=True)
class CooldownPolicy:
    """Validated local cooldown and retry backoff parameters.

    ``max_cooldown_seconds`` bounds local fallback cooldowns when a provider does
    not return a valid ``Retry-After`` header. Valid representable provider
    ``Retry-After`` deadlines (numeric or HTTP-date, including >30-day waits) are
    always preserved verbatim and are never shortened by ``max_cooldown_seconds``
    or ``max_backoff_seconds``.
    """

    default_429_cooldown_seconds: int = 60
    default_503_cooldown_seconds: int = 30
    max_cooldown_seconds: int = MAX_LOCAL_COOLDOWN_SECONDS
    base_backoff_seconds: int = 15
    max_backoff_seconds: int = 900
    max_retries: int = 3
    defer_threshold_seconds: int = 120

    def __post_init__(self) -> None:
        _validate_int_bounds(
            self.default_429_cooldown_seconds,
            field_name="default_429_cooldown_seconds",
            minimum=1,
            maximum=MAX_COOLDOWN_SECONDS,
        )
        _validate_int_bounds(
            self.default_503_cooldown_seconds,
            field_name="default_503_cooldown_seconds",
            minimum=1,
            maximum=MAX_COOLDOWN_SECONDS,
        )
        _validate_int_bounds(
            self.max_cooldown_seconds,
            field_name="max_cooldown_seconds",
            minimum=max(
                self.default_429_cooldown_seconds,
                self.default_503_cooldown_seconds,
            ),
            maximum=MAX_COOLDOWN_SECONDS,
        )
        _validate_int_bounds(
            self.base_backoff_seconds,
            field_name="base_backoff_seconds",
            minimum=1,
            maximum=3_600,
        )
        _validate_int_bounds(
            self.max_backoff_seconds,
            field_name="max_backoff_seconds",
            minimum=self.base_backoff_seconds,
            maximum=MAX_COOLDOWN_SECONDS,
        )
        _validate_int_bounds(
            self.max_retries,
            field_name="max_retries",
            minimum=0,
            maximum=10,
        )
        _validate_int_bounds(
            self.defer_threshold_seconds,
            field_name="defer_threshold_seconds",
            minimum=1,
            maximum=MAX_COOLDOWN_SECONDS,
        )


@dataclass(frozen=True, slots=True)
class ModelQuotaPolicy:
    """Validated model-specific free-tier quota limits for a configured model ID."""

    model_id: str
    enabled: bool = False
    free_tier_eligible: bool = False
    disabled_reason: str | None = None
    limits: tuple[MetricLimitPolicy, ...] = ()
    default_token_estimate: int = 0

    def __post_init__(self) -> None:
        validate_model_id(self.model_id, allow_empty=False)
        if not isinstance(self.enabled, bool):
            raise QuotaConfigurationError("ModelQuotaPolicy.enabled must be a boolean.")
        if not isinstance(self.free_tier_eligible, bool):
            raise QuotaConfigurationError("ModelQuotaPolicy.free_tier_eligible must be a boolean.")
        _validate_int_bounds(
            self.default_token_estimate,
            field_name="default_token_estimate",
            minimum=0,
        )
        _validate_disabled_reason(self.disabled_reason)

        seen_metrics: set[ApiUsageMetric] = set()
        for entry in self.limits:
            if not isinstance(entry, MetricLimitPolicy):
                raise QuotaConfigurationError("limits must contain MetricLimitPolicy entries.")
            if entry.metric in seen_metrics:
                raise QuotaConfigurationError(
                    f"Duplicate metric '{entry.metric.value}' in model policy '{self.model_id}'."
                )
            seen_metrics.add(entry.metric)

    def limit_for(self, metric: ApiUsageMetric) -> MetricLimitPolicy | None:
        for entry in self.limits:
            if entry.metric is metric:
                return entry
        return None


@dataclass(frozen=True, slots=True)
class ProviderQuotaPolicy:
    """Validated free-tier quota policy for one ``(provider, quota_scope)`` pool."""

    provider: str
    quota_scope: str
    enabled: bool = False
    free_tier_eligible: bool = False
    free_tier_only: bool = True
    disabled_reason: str | None = None
    global_limits: tuple[MetricLimitPolicy, ...] = ()
    models: tuple[ModelQuotaPolicy, ...] = ()
    allow_global_only_requests: bool | None = None
    reservation_ttl_seconds: int = 120
    stale_dispatch_timeout_seconds: int = 180
    cooldown_policy: CooldownPolicy = CooldownPolicy()

    def __post_init__(self) -> None:
        validate_provider_name(self.provider)
        validate_quota_scope(self.quota_scope)
        if not isinstance(self.enabled, bool):
            raise QuotaConfigurationError("ProviderQuotaPolicy.enabled must be a boolean.")
        if not isinstance(self.free_tier_eligible, bool):
            raise QuotaConfigurationError(
                "ProviderQuotaPolicy.free_tier_eligible must be a boolean."
            )
        if self.free_tier_only is not True:
            raise QuotaConfigurationError(
                "free_tier_only must be True; automatic paid fallback is forbidden."
            )
        _validate_disabled_reason(self.disabled_reason)

        _validate_int_bounds(
            self.reservation_ttl_seconds,
            field_name="reservation_ttl_seconds",
            minimum=MIN_RESERVATION_TTL_SECONDS,
            maximum=MAX_RESERVATION_TTL_SECONDS,
        )
        _validate_int_bounds(
            self.stale_dispatch_timeout_seconds,
            field_name="stale_dispatch_timeout_seconds",
            minimum=MIN_STALE_DISPATCH_SECONDS,
            maximum=MAX_STALE_DISPATCH_SECONDS,
        )

        global_by_metric: dict[ApiUsageMetric, MetricLimitPolicy] = {}
        for entry in self.global_limits:
            if not isinstance(entry, MetricLimitPolicy):
                raise QuotaConfigurationError(
                    "global_limits must contain MetricLimitPolicy entries."
                )
            if entry.metric in global_by_metric:
                raise QuotaConfigurationError(
                    f"Duplicate global metric '{entry.metric.value}' for provider '{self.provider}'."
                )
            global_by_metric[entry.metric] = entry

        seen_models: set[str] = set()
        for model_policy in self.models:
            if not isinstance(model_policy, ModelQuotaPolicy):
                raise QuotaConfigurationError("models must contain ModelQuotaPolicy entries.")
            if model_policy.model_id in seen_models:
                raise QuotaConfigurationError(
                    f"Duplicate model_id '{model_policy.model_id}' for provider '{self.provider}'."
                )
            seen_models.add(model_policy.model_id)
            for model_metric in model_policy.limits:
                global_metric = global_by_metric.get(model_metric.metric)
                if global_metric is not None:
                    if (
                        global_metric.window_kind is not model_metric.window_kind
                        or global_metric.window_seconds != model_metric.window_seconds
                        or global_metric.reset_timezone != model_metric.reset_timezone
                    ):
                        raise QuotaConfigurationError(
                            f"Model '{model_policy.model_id}' metric '{model_metric.metric.value}' "
                            "must match the global window_kind, window_seconds, and reset_timezone."
                        )

        if self.allow_global_only_requests is None:
            object.__setattr__(self, "allow_global_only_requests", not bool(self.models))
        elif not isinstance(self.allow_global_only_requests, bool):
            raise QuotaConfigurationError(
                "allow_global_only_requests must be a boolean or None."
            )

        if self.enabled:
            has_any_limit = bool(self.global_limits) or any(
                bool(m.limits) for m in self.models
            )
            if not has_any_limit:
                raise QuotaConfigurationError(
                    f"Enabled provider '{self.provider}' must configure at least one quota limit."
                )

    def global_limit_for(self, metric: ApiUsageMetric) -> MetricLimitPolicy | None:
        for entry in self.global_limits:
            if entry.metric is metric:
                return entry
        return None

    def model_policy_for(self, model_id: str) -> ModelQuotaPolicy | None:
        for entry in self.models:
            if entry.model_id == model_id:
                return entry
        return None

    def required_metrics_for(self, model_id: str) -> frozenset[ApiUsageMetric]:
        """Return all mandatory metrics that MUST be reserved for ``(provider, model_id)``."""
        required: set[ApiUsageMetric] = {
            gl.metric for gl in self.global_limits if gl.required
        }
        if model_id != "":
            mp = self.model_policy_for(model_id)
            if mp is not None:
                required.update(ml.metric for ml in mp.limits if ml.required)
        return frozenset(required)

    def requires_channel_id(
        self,
        model_id: str,
        metrics: frozenset[ApiUsageMetric],
    ) -> bool:
        """Return True if any applicable limit enforces a per-channel fairness cap."""
        for metric in metrics:
            gl = self.global_limit_for(metric)
            if gl is not None and gl.channel_fairness_cap is not None:
                return True
            if model_id != "":
                mp = self.model_policy_for(model_id)
                if mp is not None:
                    ml = mp.limit_for(metric)
                    if ml is not None and ml.channel_fairness_cap is not None:
                        return True
        return False


@dataclass(frozen=True, slots=True)
class ResolvedMetricGovernance:
    """Combined global + model-specific limits governing one metric for a single request."""

    metric: ApiUsageMetric
    window_kind: ApiUsageWindowKind
    window_seconds: int | None
    reset_timezone: str | None
    global_limit: MetricLimitPolicy | None
    model_limit: MetricLimitPolicy | None


class QuotaPolicyRegistry:
    """Immutable registry of validated provider quota policies (zero hardcoded live ceilings)."""

    def __init__(self, policies: tuple[ProviderQuotaPolicy, ...] = ()) -> None:
        by_key: dict[tuple[str, str], ProviderQuotaPolicy] = {}
        by_provider: dict[str, list[ProviderQuotaPolicy]] = {}
        for policy in policies:
            if not isinstance(policy, ProviderQuotaPolicy):
                raise QuotaConfigurationError(
                    "QuotaPolicyRegistry requires ProviderQuotaPolicy instances."
                )
            key = (policy.provider, policy.quota_scope)
            if key in by_key:
                raise QuotaConfigurationError(
                    f"Duplicate quota policy for provider={policy.provider!r}, "
                    f"quota_scope={policy.quota_scope!r}."
                )
            by_key[key] = policy
            by_provider.setdefault(policy.provider, []).append(policy)
        self._by_key = by_key
        self._by_provider = {k: tuple(v) for k, v in by_provider.items()}

    def list_provider_policies(self) -> tuple[ProviderQuotaPolicy, ...]:
        """Return all registered provider policies in deterministic key order."""
        return tuple(self._by_key[k] for k in sorted(self._by_key))

    def get_provider_policy(
        self,
        provider: str,
        quota_scope: str | None = None,
    ) -> ProviderQuotaPolicy | None:
        """Resolve a provider policy by ``(provider, quota_scope)`` or unique ``provider``."""
        validate_provider_name(provider)
        if quota_scope is not None:
            validate_quota_scope(quota_scope)
            return self._by_key.get((provider, quota_scope))
        candidates = self._by_provider.get(provider, ())
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            raise QuotaConfigurationError(
                f"Multiple quota_scopes configured for provider '{provider}'; "
                "caller must specify quota_scope explicitly."
            )
        return None

    def stale_dispatch_timeout_map(self) -> dict[tuple[str, str], int]:
        """Return configured ``stale_dispatch_timeout_seconds`` per ``(provider, quota_scope)``."""
        return {
            key: policy.stale_dispatch_timeout_seconds
            for key, policy in self._by_key.items()
        }

    def resolve_metric_governance(
        self,
        policy: ProviderQuotaPolicy,
        *,
        model_id: str,
        metric: ApiUsageMetric,
    ) -> ResolvedMetricGovernance:
        """Resolve global + model-specific limits for ``metric``, failing closed if unconfigured."""
        global_limit = policy.global_limit_for(metric)
        model_limit: MetricLimitPolicy | None = None
        if model_id != "":
            model_policy = policy.model_policy_for(model_id)
            if model_policy is not None:
                model_limit = model_policy.limit_for(metric)

        authoritative = model_limit or global_limit
        if authoritative is None:
            raise QuotaConfigurationError(
                f"No quota limit configured for provider='{policy.provider}' "
                f"and metric='{metric.value}'."
            )

        return ResolvedMetricGovernance(
            metric=metric,
            window_kind=authoritative.window_kind,
            window_seconds=authoritative.window_seconds,
            reset_timezone=authoritative.reset_timezone,
            global_limit=global_limit,
            model_limit=model_limit,
        )
