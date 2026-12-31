"""FastAPI-independent domain exceptions for ViralFlow background job queue operations.

HTTP status codes and machine-readable ``code`` values match
``docs/api/jobs-api.md`` so future VF-043 routes can map domain exceptions
cleanly without importing FastAPI inside ``app.jobs``.
"""

from __future__ import annotations

from typing import Any


class JobQueueError(Exception):
    """Base domain exception for background job queue operations."""

    status_code: int = 400
    code: str = "job_queue_error"
    default_message: str = "Background job request failed."

    def __init__(
        self,
        message: str | None = None,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.message = message or self.default_message
        self.details = details or {}
        super().__init__(self.message)


class JobNotFoundError(JobQueueError):
    """Raised when a job does not exist or belongs to another owner."""

    status_code = 404
    code = "job_not_found"
    default_message = "Job not found."


class JobChannelNotFoundError(JobQueueError):
    """Raised when a target channel does not exist or is not owned by the actor."""

    status_code = 404
    code = "channel_not_found"
    default_message = "Channel not found."


class JobChannelArchivedError(JobQueueError):
    """Raised when attempting to enqueue a job on an archived channel."""

    status_code = 409
    code = "channel_archived"
    default_message = "Archived channels cannot accept new jobs."


class JobIdempotencyConflictError(JobQueueError):
    """Raised when (channel_id, idempotency_key) is reused with a different payload/spec."""

    status_code = 409
    code = "job_idempotency_conflict"
    default_message = (
        "Idempotency key was already used with a different job request."
    )


class JobLeaseLostError(JobQueueError):
    """Raised when a worker's lease token, attempt ownership, state, or deadline check fails."""

    status_code = 409
    code = "job_lease_lost"
    default_message = "Worker lease ownership is no longer valid."


class InvalidJobStateTransitionError(JobQueueError):
    """Raised when a requested job lifecycle state transition is not permitted."""

    status_code = 409
    code = "invalid_job_state"
    default_message = "Job state does not allow the requested operation."


class JobVersionConflictError(JobQueueError):
    """Raised when an optimistic concurrency version check fails on a job mutation."""

    status_code = 409
    code = "version_conflict"
    default_message = "Job was modified concurrently. Refresh and retry."


class ActiveRetryAlreadyExistsError(JobQueueError):
    """Raised when a manual retry is requested while a non-terminal retry child already exists."""

    status_code = 409
    code = "active_retry_already_exists"
    default_message = "An active retry job already exists for this job."


class MockJobsDisabledError(JobQueueError):
    """Raised when mock job submission or claiming is attempted while disabled or in production."""

    status_code = 403
    code = "mock_jobs_disabled"
    default_message = "Mock jobs are disabled in this environment."


class JobValidationError(JobQueueError):
    """Raised when job submission inputs or payload invariants fail validation."""

    status_code = 422
    code = "validation_error"
    default_message = "Job request validation failed."


class UnsupportedJobTypeError(JobValidationError):
    """Raised when a job_type is malformed or absent from the trusted allowlist."""

    code = "unsupported_job_type"
    default_message = "Requested job type is not supported."


class JobPayloadTooLargeError(JobValidationError):
    """Raised when a job payload exceeds the application or JSONB safety byte limit."""

    code = "payload_too_large"
    default_message = "Job payload exceeds the maximum allowed byte size."


class InvalidClaimRequestError(JobQueueError):
    """Raised when a worker claim command contains invalid identity, types, or lease bounds."""

    status_code = 422
    code = "invalid_claim_request"
    default_message = "Worker claim request is invalid."


class ChannelQueueLimitReachedError(JobQueueError):
    """Raised when a channel reaches its queued + retry_scheduled backlog limit."""

    status_code = 429
    code = "channel_queue_limit_reached"
    default_message = "Channel queued job capacity limit has been reached."


class GlobalQueueCapacityExceededError(JobQueueError):
    """Raised when the global queued + retry_scheduled backlog limit is reached."""

    status_code = 429
    code = "queue_capacity_exceeded"
    default_message = "Global queued job capacity limit has been reached."


class ChannelDailyQuotaExceededError(JobQueueError):
    """Raised when a channel's daily content generation quota has been exhausted."""

    status_code = 429
    code = "daily_generation_limit_reached"
    default_message = "Channel daily generation quota has been reached."


class InvalidQueueConfigurationError(JobQueueError):
    """Raised when queue capacity, lease, or environment policy configuration is invalid."""

    status_code = 500
    code = "invalid_queue_configuration"
    default_message = "Background job queue configuration is invalid."


class JobQueueStorageUnavailableError(JobQueueError):
    """Raised when PostgreSQL storage fails or is temporarily unavailable (fail closed)."""

    status_code = 503
    code = "service_unavailable"
    default_message = "Background job queue storage is temporarily unavailable."
