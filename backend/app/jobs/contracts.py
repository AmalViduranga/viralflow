"""Typed FastAPI-independent domain contracts for ViralFlow background job queue operations.

Clearly separates:
- Internal worker-facing claim contracts (``ClaimJobCommand``, ``ClaimedJob``),
  which carry execution ownership metadata including ``lease_token``,
  ``attempt_id``, ``worker_id``, and validated ``input_payload``.
- Safe administrator-facing read contracts (``JobSummary``, ``JobDetail``,
  ``JobAttemptSummary``, ``QueueSummary``), which strictly omit worker-only
  ``lease_token`` values and raw internal ``worker_id`` identifiers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
import uuid

from app.jobs.exceptions import InvalidQueueConfigurationError
from app.jobs.lifecycle import (
    DEFAULT_RETRY_BASE_DELAY_SECONDS,
    DEFAULT_RETRY_JITTER_MAX_FACTOR,
    DEFAULT_RETRY_JITTER_MIN_FACTOR,
    DEFAULT_RETRY_MAX_DELAY_SECONDS,
    RetryBackoffPolicy,
)
from app.models.job import JobStatus

DEFAULT_MAX_QUEUED_PER_CHANNEL = 25
DEFAULT_MAX_QUEUED_GLOBAL = 200
DEFAULT_MAX_ACTIVE_PER_CHANNEL = 1
DEFAULT_LEASE_SECONDS = 90
MIN_LEASE_SECONDS = 5
MAX_LEASE_SECONDS = 900
DEFAULT_PRIORITY_AGING_STEP_SECONDS = 300
DEFAULT_WORKER_STALE_THRESHOLD_SECONDS = 90
MIN_WORKER_STALE_THRESHOLD_SECONDS = 5
MAX_WORKER_STALE_THRESHOLD_SECONDS = 3600
DEFAULT_LIST_LIMIT = 20
MAX_LIST_LIMIT = 50


def ensure_utc_datetime(value: datetime, *, field_name: str) -> datetime:
    """Validate that a datetime is timezone-aware and normalize it to UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be a timezone-aware datetime.")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class QueuePolicyConfig:
    """Validated queue capacity, fairness, lease, and mock-safety configuration."""

    max_queued_per_channel: int = DEFAULT_MAX_QUEUED_PER_CHANNEL
    max_queued_global: int = DEFAULT_MAX_QUEUED_GLOBAL
    max_active_per_channel: int = DEFAULT_MAX_ACTIVE_PER_CHANNEL
    default_lease_seconds: int = DEFAULT_LEASE_SECONDS
    priority_aging_step_seconds: int = DEFAULT_PRIORITY_AGING_STEP_SECONDS
    worker_stale_threshold_seconds: int = DEFAULT_WORKER_STALE_THRESHOLD_SECONDS
    retry_base_delay_seconds: float = DEFAULT_RETRY_BASE_DELAY_SECONDS
    retry_max_delay_seconds: float = DEFAULT_RETRY_MAX_DELAY_SECONDS
    retry_jitter_min_factor: float = DEFAULT_RETRY_JITTER_MIN_FACTOR
    retry_jitter_max_factor: float = DEFAULT_RETRY_JITTER_MAX_FACTOR
    app_env: str = "development"
    enable_mock_jobs: bool = False

    def __post_init__(self) -> None:
        normalized_env = self.app_env.strip().lower()
        if normalized_env not in {"development", "testing", "production"}:
            raise InvalidQueueConfigurationError(
                "Queue app_env must be 'development', 'testing', or 'production'."
            )
        object.__setattr__(self, "app_env", normalized_env)

        if normalized_env == "production" and self.enable_mock_jobs:
            raise InvalidQueueConfigurationError(
                "enable_mock_jobs cannot be enabled when app_env is 'production'."
            )
        if not (1 <= self.max_queued_per_channel <= 1000):
            raise InvalidQueueConfigurationError(
                "max_queued_per_channel must be between 1 and 1000."
            )
        if not (self.max_queued_per_channel <= self.max_queued_global <= 10_000):
            raise InvalidQueueConfigurationError(
                "max_queued_global must be >= max_queued_per_channel and <= 10000."
            )
        if not (1 <= self.max_active_per_channel <= 20):
            raise InvalidQueueConfigurationError(
                "max_active_per_channel must be between 1 and 20."
            )
        if not (MIN_LEASE_SECONDS <= self.default_lease_seconds <= MAX_LEASE_SECONDS):
            raise InvalidQueueConfigurationError(
                f"default_lease_seconds must be between {MIN_LEASE_SECONDS} and {MAX_LEASE_SECONDS}."
            )
        if not (60 <= self.priority_aging_step_seconds <= 86_400):
            raise InvalidQueueConfigurationError(
                "priority_aging_step_seconds must be between 60 and 86400."
            )
        if not (
            MIN_WORKER_STALE_THRESHOLD_SECONDS
            <= self.worker_stale_threshold_seconds
            <= MAX_WORKER_STALE_THRESHOLD_SECONDS
        ):
            raise InvalidQueueConfigurationError(
                f"worker_stale_threshold_seconds must be between "
                f"{MIN_WORKER_STALE_THRESHOLD_SECONDS} and {MAX_WORKER_STALE_THRESHOLD_SECONDS}."
            )
        # Validate retry backoff configuration bounds eagerly.
        RetryBackoffPolicy(
            base_delay_seconds=self.retry_base_delay_seconds,
            max_delay_seconds=self.retry_max_delay_seconds,
            jitter_min_factor=self.retry_jitter_min_factor,
            jitter_max_factor=self.retry_jitter_max_factor,
        )

    @property
    def retry_backoff(self) -> RetryBackoffPolicy:
        """Return the validated bounded exponential backoff policy."""
        return RetryBackoffPolicy(
            base_delay_seconds=self.retry_base_delay_seconds,
            max_delay_seconds=self.retry_max_delay_seconds,
            jitter_min_factor=self.retry_jitter_min_factor,
            jitter_max_factor=self.retry_jitter_max_factor,
        )

    @property
    def mock_execution_allowed(self) -> bool:
        """Return True strictly when non-production AND explicitly enabled."""
        return self.app_env != "production" and self.enable_mock_jobs


@dataclass(frozen=True, slots=True)
class QueueActorContext:
    """Explicit authorization context for job queue enqueue and read operations."""

    owner_id: uuid.UUID
    created_by_user_id: uuid.UUID | None = None
    is_system: bool = False

    def __post_init__(self) -> None:
        if not self.is_system and self.created_by_user_id is None:
            object.__setattr__(self, "created_by_user_id", self.owner_id)
        if not self.is_system and self.created_by_user_id != self.owner_id:
            raise ValueError(
                "Non-system actor created_by_user_id must match owner_id."
            )


@dataclass(frozen=True, slots=True)
class EnqueueJobCommand:
    """Validated submission parameters for ``enqueue_job``."""

    actor: QueueActorContext
    channel_id: uuid.UUID
    job_type: str
    idempotency_key: str
    input_payload: dict[str, Any] = field(default_factory=dict)
    priority: int = 50
    max_attempts: int = 3
    timeout_seconds: int = 300
    scheduled_for: datetime | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ClaimJobCommand:
    """Worker-side request parameters for atomic ``claim_next_job``."""

    worker_id: str
    worker_name: str
    supported_job_types: tuple[str, ...]
    lease_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class ClaimedJob:
    """Internal worker-facing ownership handle returned ONLY on successful claim.

    Security boundary: contains ``lease_token`` and ``worker_id`` required by
    the worker execution loop and future VF-040 fencing calls. Never serialize
    this dataclass directly into public administrator API responses.
    """

    job_id: uuid.UUID
    channel_id: uuid.UUID
    job_type: str
    attempt_id: uuid.UUID
    attempt_number: int
    max_attempts: int
    worker_id: str
    worker_name: str
    lease_token: uuid.UUID
    lease_expires_at: datetime
    execution_deadline_at: datetime
    timeout_seconds: int
    input_payload: dict[str, Any]
    version: int
    claimed_at: datetime

    def __repr__(self) -> str:
        return (
            f"<ClaimedJob job_id={self.job_id!r} channel_id={self.channel_id!r} "
            f"job_type={self.job_type!r} attempt_id={self.attempt_id!r} "
            f"attempt_number={self.attempt_number!r} version={self.version!r}>"
        )


@dataclass(frozen=True, slots=True)
class JobAttemptSummary:
    """Safe administrator-facing execution attempt record (omits lease_token & raw worker_id)."""

    id: uuid.UUID
    attempt_number: int
    worker_name: str
    status: str
    started_at: datetime
    finished_at: datetime | None
    duration_ms: int | None
    error_code: str | None
    error_message: str | None
    retryable: bool | None
    result_summary: dict[str, Any] | None
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class JobSummary:
    """Safe administrator-facing job projection (never exposes lease_token or raw worker_id)."""

    id: uuid.UUID
    channel_id: uuid.UUID
    channel_slug: str
    channel_display_name: str
    job_type: str
    is_simulated: bool
    status: str
    priority: int
    progress_percent: int
    progress_message: str | None
    attempt_count: int
    max_attempts: int
    timeout_seconds: int
    scheduled_for: datetime
    expires_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    last_heartbeat_at: datetime | None
    last_error_code: str | None
    last_error_message: str | None
    cancel_requested_at: datetime | None
    cancel_reason: str | None
    retried_from_job_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    version: int
    idempotency_key: str = ""
    execution_deadline_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class JobDetail:
    """Safe administrator-facing job detail including validated payloads and attempt history."""

    summary: JobSummary
    idempotency_key: str
    input_payload: dict[str, Any]
    result_payload: dict[str, Any] | None
    attempts: tuple[JobAttemptSummary, ...]
    latest_retry_job_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class EnqueueJobResult:
    """Result of an atomic ``enqueue_job`` invocation."""

    job: JobSummary
    idempotent_replay: bool
    channel_status_warning: str | None = None


VALID_JOB_LIST_SORTS: frozenset[str] = frozenset(
    {
        "created_at_desc",
        "created_at_asc",
        "priority_desc",
        "scheduled_for_asc",
    }
)


@dataclass(frozen=True, slots=True)
class JobListFilters:
    """Validated owner-scoped filtering and bounded pagination options."""

    channel_id: uuid.UUID | None = None
    statuses: tuple[str, ...] | None = None
    job_type: str | None = None
    created_after: datetime | None = None
    created_before: datetime | None = None
    limit: int = DEFAULT_LIST_LIMIT
    offset: int = 0
    sort: str = "created_at_desc"

    def __post_init__(self) -> None:
        if self.limit < 1 or self.limit > MAX_LIST_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIST_LIMIT}.")
        if self.offset < 0:
            raise ValueError("offset must be >= 0.")
        if self.sort not in VALID_JOB_LIST_SORTS:
            raise ValueError(f"Invalid job sort order: {self.sort!r}.")
        valid_statuses = {status.value for status in JobStatus}
        if self.statuses is not None:
            for st in self.statuses:
                if st not in valid_statuses:
                    raise ValueError(f"Invalid job status filter: {st!r}.")
        if self.created_after is not None:
            object.__setattr__(
                self,
                "created_after",
                ensure_utc_datetime(self.created_after, field_name="created_after"),
            )
        if self.created_before is not None:
            object.__setattr__(
                self,
                "created_before",
                ensure_utc_datetime(self.created_before, field_name="created_before"),
            )
        if (
            self.created_after is not None
            and self.created_before is not None
            and self.created_after > self.created_before
        ):
            raise ValueError("created_after must be <= created_before.")


@dataclass(frozen=True, slots=True)
class JobListResult:
    """Paginated owner-scoped job list result."""

    items: tuple[JobSummary, ...]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True, slots=True)
class QueueCountsSummary:
    """Aggregate owner-scoped job counts by lifecycle status."""

    queued: int = 0
    running: int = 0
    retry_scheduled: int = 0
    cancel_requested: int = 0
    completed: int = 0
    failed: int = 0
    cancelled: int = 0

    @property
    def active_jobs_count(self) -> int:
        return self.queued + self.running + self.retry_scheduled + self.cancel_requested

    @property
    def in_flight_count(self) -> int:
        return self.running + self.cancel_requested


@dataclass(frozen=True, slots=True)
class UpsertWorkerHeartbeatCommand:
    """Validated repository command for persisting a worker liveness heartbeat."""

    worker_id: str
    worker_name: str
    status: str = "idle"
    current_job_id: uuid.UUID | None = None
    concurrency_limit: int = 1
    supported_job_types: tuple[str, ...] = ()
    runtime_metadata: dict[str, Any] = field(default_factory=dict)
    started_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class WorkerHeartbeatSummary:
    """Sanitized administrator-facing worker heartbeat status.

    Intentionally omits raw internal ``worker_id`` and ``runtime_metadata``.
    """

    worker_name: str
    status: str
    is_online: bool
    is_stale: bool
    concurrency_limit: int
    supported_job_types: tuple[str, ...]
    current_job_id: uuid.UUID | None
    started_at: datetime
    last_heartbeat_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class WorkerFleetSummary:
    """Aggregate worker availability and sanitized liveness snapshot."""

    online_count: int
    busy_count: int
    idle_count: int
    draining_count: int
    offline_count: int
    stale_count: int
    stale_threshold_seconds: int
    observed_at: datetime
    items: tuple[WorkerHeartbeatSummary, ...]


# ---------------------------------------------------------------------------
# VF-040 Lifecycle, Lease Fencing, Cancellation, Retry, Recovery & Retention
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WorkerLeaseProof:
    """Internal worker fencing proof required for every worker-authorized write.

    ``__repr__`` redacts ``lease_token`` to prevent secret fencing tokens from
    appearing in application logs or exception traces.
    """

    job_id: uuid.UUID
    attempt_id: uuid.UUID
    lease_token: uuid.UUID

    def __repr__(self) -> str:
        return (
            f"<WorkerLeaseProof job_id={self.job_id!r} "
            f"attempt_id={self.attempt_id!r}>"
        )


@dataclass(frozen=True, slots=True)
class RenewJobLeaseCommand:
    """Fenced worker command to renew an active lease and optionally update progress."""

    lease: WorkerLeaseProof
    lease_seconds: int | None = None
    progress_percent: int | None = None
    progress_message: str | None = None


@dataclass(frozen=True, slots=True)
class LeaseRenewalResult:
    """Result of a fenced lease renewal or progress update."""

    job_id: uuid.UUID
    attempt_id: uuid.UUID
    status: str
    cancel_requested: bool
    lease_expires_at: datetime
    execution_deadline_at: datetime
    last_heartbeat_at: datetime
    progress_percent: int
    progress_message: str | None
    version: int


@dataclass(frozen=True, slots=True)
class UpdateJobProgressCommand:
    """Fenced worker command to report bounded execution progress without extending lease."""

    lease: WorkerLeaseProof
    progress_percent: int
    progress_message: str | None = None


@dataclass(frozen=True, slots=True)
class CompleteJobCommand:
    """Fenced worker command to atomically complete a job and its running attempt."""

    lease: WorkerLeaseProof
    result_payload: dict[str, Any] = field(default_factory=dict)
    result_summary: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class FailJobCommand:
    """Fenced worker command to fail an attempt with transient, permanent, or timeout semantics."""

    lease: WorkerLeaseProof
    error_code: str
    error_message: str
    failure_kind: str = "transient"
    result_summary: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class FinalizeCancelledJobCommand:
    """Fenced worker command to cooperatively finalize a ``cancel_requested`` job."""

    lease: WorkerLeaseProof
    reason: str | None = None
    result_summary: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class WorkerJobTransitionResult:
    """Worker-facing job state transition result for least-privilege DB compatibility.

    Intentionally excludes administrator presentation labels (``channel_slug``,
    ``channel_display_name``) so worker finalization queries (``complete_job``,
    ``fail_job``, ``finalize_cancelled_job``) never need SELECT privileges on
    restricted ``channels`` columns, and never expose ``lease_token``.
    """

    job_id: uuid.UUID
    channel_id: uuid.UUID
    attempt_id: uuid.UUID
    job_type: str
    status: str
    attempt_count: int
    max_attempts: int
    progress_percent: int
    scheduled_for: datetime
    completed_at: datetime | None
    last_error_code: str | None
    last_error_message: str | None
    cancel_reason: str | None
    version: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class CancelJobCommand:
    """Owner-scoped administrator command to cancel a non-terminal job."""

    actor: QueueActorContext
    job_id: uuid.UUID
    expected_version: int
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class CancelJobResult:
    """Result of an administrator job cancellation request."""

    job: JobSummary
    already_cancel_requested: bool = False


@dataclass(frozen=True, slots=True)
class RetryJobCommand:
    """Owner-scoped administrator command to idempotently create a retry child job."""

    actor: QueueActorContext
    job_id: uuid.UUID
    expected_version: int
    idempotency_key: str | None = None


@dataclass(frozen=True, slots=True)
class RetryJobResult:
    """Result of an administrator manual retry operation."""

    job: JobSummary
    idempotent_replay: bool


@dataclass(frozen=True, slots=True)
class RecoveredLeaseItem:
    """Summary of one stale lease recovered by ``recover_stale_leases``."""

    job_id: uuid.UUID
    attempt_id: uuid.UUID
    previous_status: str
    new_status: str
    attempt_outcome: str


@dataclass(frozen=True, slots=True)
class RecoverStaleLeasesResult:
    """Bounded result of a single ``recover_stale_leases`` maintenance sweep."""

    recovered_count: int
    items: tuple[RecoveredLeaseItem, ...]


@dataclass(frozen=True, slots=True)
class ExpireOverdueJobsResult:
    """Bounded result of a single ``expire_overdue_jobs`` maintenance sweep."""

    expired_count: int
    expired_job_ids: tuple[uuid.UUID, ...]


@dataclass(frozen=True, slots=True)
class ChannelArchiveJobsResult:
    """Summary of channel jobs updated inside an ``archive_channel`` transaction."""

    cancelled_queued_count: int
    cancel_requested_running_count: int


@dataclass(frozen=True, slots=True)
class PurgeTerminalJobsResult:
    """Summary of one opt-in leaf-first ``purge_expired_terminal_jobs`` invocation."""

    deleted_attempts_count: int
    deleted_jobs_count: int
    detached_ideas_count: int = 0


@dataclass(frozen=True, slots=True)
class PurgeWorkerHeartbeatsResult:
    """Summary of one opt-in ``purge_stale_worker_heartbeats`` invocation."""

    deleted_heartbeats_count: int
