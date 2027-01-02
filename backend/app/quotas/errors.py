"""Sanitized domain exceptions for ViralFlow shared free-tier quota management (VF-049).

All exception messages are strictly sanitized and must never include provider
API keys, database URLs, authorization headers, or raw upstream responses.
"""

from __future__ import annotations

from datetime import datetime


class QuotaError(Exception):
    """Base exception for all quota management domain failures."""

    error_code: str = "quota_error"

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if error_code is not None:
            self.error_code = error_code


class QuotaConfigurationError(QuotaError):
    """Raised when provider, model, metric, timezone, or margin policies are invalid."""

    error_code = "quota_configuration_invalid"


class QuotaValidationError(QuotaError):
    """Raised when a caller supplies invalid identifiers, units, or timestamps."""

    error_code = "quota_validation_error"


class ProviderDisabledError(QuotaError):
    """Raised when a provider or model is disabled or unconfigured (fail closed)."""

    error_code = "provider_disabled"

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        model_id: str = "",
        disabled_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.model_id = model_id
        self.disabled_reason = disabled_reason


class ProviderFreeTierIneligibleError(QuotaError):
    """Raised when free-tier eligibility is false, missing, or unverified."""

    error_code = "free_tier_ineligible"

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        model_id: str = "",
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.model_id = model_id
        self.reason = reason


class ProviderBillingBlockedError(QuotaError):
    """Raised when a provider is blocked after HTTP 402 Payment Required (fail closed)."""

    error_code = "billing_required_blocked"

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        model_id: str = "",
        quota_scope: str = "",
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.model_id = model_id
        self.quota_scope = quota_scope
        self.reason = reason


class ProviderCooldownActiveError(QuotaError):
    """Raised when a shared cross-process provider cooldown is currently active."""

    error_code = "provider_cooldown_active"

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        model_id: str = "",
        quota_scope: str = "",
        cooldown_until: datetime,
        retry_after_seconds: int,
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.model_id = model_id
        self.quota_scope = quota_scope
        self.cooldown_until = cooldown_until
        self.retry_after_seconds = retry_after_seconds
        self.reason = reason


class QuotaExhaustedError(QuotaError):
    """Raised when reserving or dispatching would exceed a free-tier or fairness cap."""

    error_code = "quota_exhausted"

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        model_id: str = "",
        quota_scope: str = "",
        violated_metric: str,
        violated_scope: str,
        reset_at: datetime | None = None,
        retry_after_seconds: int | None = None,
        is_channel_fairness_limit: bool = False,
        persisted_state: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.model_id = model_id
        self.quota_scope = quota_scope
        self.violated_metric = violated_metric
        self.violated_scope = violated_scope
        self.reset_at = reset_at
        self.retry_after_seconds = retry_after_seconds
        self.is_channel_fairness_limit = is_channel_fairness_limit
        self.persisted_state = persisted_state


class QuotaIdempotencyConflictError(QuotaError):
    """Raised when a request_key is reused with mismatched attempt identity or units."""

    error_code = "quota_idempotency_conflict"


class QuotaReservationNotFoundError(QuotaError):
    """Raised when the target reservation or physical attempt rows cannot be found."""

    error_code = "quota_reservation_not_found"


class QuotaReservationExpiredError(QuotaError):
    """Raised when a pre-dispatch reservation has elapsed past expires_at."""

    error_code = "quota_reservation_expired"

    def __init__(
        self,
        message: str,
        *,
        persisted_state: str = "expired",
    ) -> None:
        super().__init__(message)
        self.persisted_state = persisted_state


class QuotaStateTransitionError(QuotaError):
    """Raised on unauthorized quota lifecycle transitions or duplicate dispatch calls."""

    error_code = "invalid_quota_state_transition"


class QuotaConfirmationConflictError(QuotaError):
    """Raised when repeated confirmation disagrees with already confirmed values."""

    error_code = "quota_confirmation_conflict"


class QuotaStorageUnavailableError(QuotaError):
    """Raised when PostgreSQL storage or lock acquisition fails safely."""

    error_code = "quota_storage_unavailable"
