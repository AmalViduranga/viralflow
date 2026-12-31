"""Versioned HTTP background job management & worker monitoring endpoints (/api/v1/jobs).

Implements VF-043 matching ``docs/api/jobs-api.md``:
- ``GET  /api/v1/jobs``                 — paginated owner-scoped job list + status counts
- ``GET  /api/v1/jobs/summary``         — owner-scoped queue summary + sanitized worker fleet
- ``POST /api/v1/jobs/mock``            — non-production gated mock job submission
- ``GET  /api/v1/jobs/{job_id}``        — owner-scoped job detail + ordered attempt history
- ``POST /api/v1/jobs/{job_id}/cancel`` — optimistic-locked job cancellation
- ``POST /api/v1/jobs/{job_id}/retry``  — idempotent manual retry creating a linked logical job

Security & consistency controls:
- Reuses existing MFA session authentication, Origin/Sec-Fetch-Site validation,
  session-bound CSRF verification, and strict ``channels.owner_id == current_user.id``
  isolation (returning ``404`` for missing or foreign jobs/channels).
- Omits any generic arbitrary ``POST /api/v1/jobs`` endpoint by design.
- Enforces independent startup AND runtime production lockout for mock jobs.
- Supports ``X-ViralFlow-Background-Poll: 1`` non-extending reads on GET endpoints.
- Validates mutations non-extending and atomically refreshes idle session activity
  ONLY on successful mutations right before transaction commit (preserving 24-hour
  absolute session lifetime and rolling back cleanly on errors).
- Applies bounded per-admin sliding-window mutation rate limiting (``429`` +
  ``Retry-After``) without modifying database schema or auth lockout buckets.
- Never exposes ``lease_token``, raw ``worker_id``, ``runtime_metadata``, DB URLs,
  credentials, internal paths, hostnames/IPs, or another owner's ``current_job_id``.
- Every response includes ``Cache-Control: no-store`` and ``Pragma: no-cache``.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
import math
import threading
from typing import Annotated, Any, Literal, NoReturn
import uuid

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.routes.auth import (
    NO_STORE_HEADERS,
    _apply_no_store_headers,
    _raise_for_auth_exception,
    get_auth_clock,
    get_auth_db,
    get_cookie_config,
    get_mfa_session_guard,
    get_session_service,
    require_authenticated_admin,
    require_authenticated_admin_non_extending,
    verify_session_csrf,
)
from app.auth.cookies import AuthCookieConfig, read_session_cookie
from app.auth.exceptions import AuthenticationError
from app.auth.sessions import SessionService, ValidatedSession
from app.core.config import AppEnvironment, Settings
from app.jobs.contracts import (
    CancelJobCommand,
    DEFAULT_LIST_LIMIT,
    EnqueueJobCommand,
    JobAttemptSummary,
    JobDetail,
    JobListFilters,
    JobSummary,
    MAX_LIST_LIMIT,
    QueueActorContext,
    QueueCountsSummary,
    RetryJobCommand,
    VALID_JOB_LIST_SORTS,
    WorkerHeartbeatSummary,
    ensure_utc_datetime,
)
from app.jobs.exceptions import (
    ActiveRetryAlreadyExistsError,
    JobQueueError,
    JobValidationError,
    MockJobsDisabledError,
)
from app.jobs.policies import (
    DEFAULT_JOB_TYPE_REGISTRY,
    IDEMPOTENCY_KEY_MAX_LEN,
    validate_idempotency_key,
)
from app.jobs.repository import QUEUED_CAPACITY_STATUSES, JobQueueRepository
from app.jobs.service import JobLifecycleService
from app.models.channel import Channel, ChannelStatus
from app.models.job import JOB_TYPE_REGEX, Job, JobStatus

JOBS_ROUTER_PREFIX = "/api/v1/jobs"
IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"

_MAX_TRACKED_RATE_LIMIT_ACTORS = 1024
_VALID_JOB_STATUS_VALUES: frozenset[str] = frozenset(st.value for st in JobStatus)

router = APIRouter(prefix=JOBS_ROUTER_PREFIX, tags=["jobs"])


# ---------------------------------------------------------------------------
# Bounded Per-Admin Sliding-Window Rate Limiter (Zero Schema / Redis Overhead)
# ---------------------------------------------------------------------------


class JobMutationRateLimiter:
    """Thread-safe bounded sliding-window rate limiter for admin job mutations."""

    def __init__(
        self,
        *,
        max_requests: int = 30,
        window_seconds: int = 60,
        max_tracked_actors: int = _MAX_TRACKED_RATE_LIMIT_ACTORS,
    ) -> None:
        if max_requests < 1:
            raise ValueError("max_requests must be >= 1.")
        if window_seconds < 1:
            raise ValueError("window_seconds must be >= 1.")
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._max_tracked_actors = max(16, max_tracked_actors)
        self._lock = threading.Lock()
        self._buckets: dict[uuid.UUID, deque[datetime]] = {}

    @property
    def max_requests(self) -> int:
        return self._max_requests

    @property
    def window_seconds(self) -> int:
        return self._window_seconds

    def check_and_consume(
        self,
        actor_id: uuid.UUID,
        *,
        now: datetime | None = None,
    ) -> tuple[bool, int]:
        """Record a mutation attempt if within budget, else return ``(False, retry_after)``."""
        current = (
            ensure_utc_datetime(now, field_name="now")
            if now is not None
            else datetime.now(UTC)
        )
        cutoff = current - timedelta(seconds=self._window_seconds)

        with self._lock:
            # Prune stale actors if bounded capacity is approached.
            if (
                actor_id not in self._buckets
                and len(self._buckets) >= self._max_tracked_actors
            ):
                stale_actors = [
                    key
                    for key, entries in self._buckets.items()
                    if not entries or entries[-1] <= cutoff
                ]
                for key in stale_actors:
                    del self._buckets[key]
                while len(self._buckets) >= self._max_tracked_actors:
                    oldest_key = next(iter(self._buckets))
                    del self._buckets[oldest_key]

            entries = self._buckets.get(actor_id)
            if entries is None:
                entries = deque()
                self._buckets[actor_id] = entries

            while entries and entries[0] <= cutoff:
                entries.popleft()

            if len(entries) >= self._max_requests:
                oldest = entries[0]
                unlock_at = oldest + timedelta(seconds=self._window_seconds)
                retry_after = max(1, math.ceil((unlock_at - current).total_seconds()))
                return False, retry_after

            entries.append(current)
            return True, 0


# ---------------------------------------------------------------------------
# Strict Request & Sanitized Response Pydantic Schemas
# ---------------------------------------------------------------------------


class JobPaginationMetaResponse(BaseModel):
    """Pagination metadata returned by ``GET /api/v1/jobs``."""

    total: int
    limit: int
    offset: int


class JobStatusCountsResponse(BaseModel):
    """Aggregate owner-scoped job counts across all seven lifecycle statuses."""

    queued: int = 0
    running: int = 0
    retry_scheduled: int = 0
    cancel_requested: int = 0
    completed: int = 0
    failed: int = 0
    cancelled: int = 0


class JobSummaryResponse(BaseModel):
    """Sanitized administrator-facing job summary (zero lease tokens or worker IDs)."""

    id: uuid.UUID
    channel_id: uuid.UUID
    channel_slug: str
    channel_display_name: str
    job_type: str
    is_simulated: bool
    status: str
    priority: int
    idempotency_key: str
    retried_from_job_id: uuid.UUID | None
    progress_percent: int
    progress_message: str | None
    attempt_count: int
    max_attempts: int
    timeout_seconds: int
    scheduled_for: datetime
    expires_at: datetime | None
    execution_deadline_at: datetime | None
    last_heartbeat_at: datetime | None
    last_error_code: str | None
    last_error_message: str | None
    cancel_requested_at: datetime | None
    cancel_reason: str | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime
    version: int


class JobAttemptSummaryResponse(BaseModel):
    """Sanitized execution attempt summary (zero lease tokens or raw worker IDs)."""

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
    created_at: datetime


class JobDetailResponse(JobSummaryResponse):
    """Full sanitized owner-scoped job detail including ordered attempt history."""

    input_payload: dict[str, Any]
    result_payload: dict[str, Any] | None
    latest_retry_job_id: uuid.UUID | None
    attempts: list[JobAttemptSummaryResponse]


class JobListResponse(BaseModel):
    """Response envelope for ``GET /api/v1/jobs``."""

    items: list[JobSummaryResponse]
    pagination: JobPaginationMetaResponse
    counts_by_status: JobStatusCountsResponse


class JobSummaryScopeResponse(BaseModel):
    """Scope filter echoed by ``GET /api/v1/jobs/summary``."""

    channel_id: uuid.UUID | None = None


class JobCapacitySummaryResponse(BaseModel):
    """Owner-scoped queue backlog utilization and configured capacity bounds."""

    queued_global: int
    max_queued_global: int
    queued_channel: int | None
    max_queued_per_channel: int
    max_active_per_channel: int


class WorkerStatusItemResponse(BaseModel):
    """Sanitized worker heartbeat item (omits worker_id, host IPs, paths, runtime_metadata)."""

    worker_name: str
    status: str
    is_online: bool
    is_stale: bool
    concurrency_limit: int
    supported_job_types: list[str]
    current_job_id: uuid.UUID | None
    started_at: datetime
    last_heartbeat_at: datetime


class WorkerFleetSummaryResponse(BaseModel):
    """Aggregate worker availability summary."""

    online_count: int
    busy_count: int
    idle_count: int
    draining_count: int
    offline_count: int
    stale_count: int
    stale_threshold_seconds: int
    items: list[WorkerStatusItemResponse]


class JobsOverviewSummaryResponse(BaseModel):
    """Response envelope for ``GET /api/v1/jobs/summary``."""

    scope: JobSummaryScopeResponse
    counts_by_status: JobStatusCountsResponse
    active_jobs_count: int
    capacity: JobCapacitySummaryResponse
    workers: WorkerFleetSummaryResponse
    unclaimable_queued_count: int
    mock_jobs_enabled: bool
    observed_at: datetime


class CancelJobRequest(BaseModel):
    """Optimistic-locked cancellation request for ``POST /api/v1/jobs/{job_id}/cancel``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    version: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=200)


class RetryJobRequest(BaseModel):
    """Optimistic-locked idempotent manual retry request for ``POST /api/v1/jobs/{job_id}/retry``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    version: int = Field(ge=1)
    idempotency_key: str | None = Field(
        default=None, min_length=1, max_length=IDEMPOTENCY_KEY_MAX_LEN
    )


class EnqueueMockJobRequest(BaseModel):
    """Strictly allowlisted non-production mock job request for ``POST /api/v1/jobs/mock``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    channel_id: uuid.UUID
    job_type: Literal["mock_noop", "mock_pipeline_simulation"]
    idempotency_key: str | None = Field(
        default=None, min_length=1, max_length=IDEMPOTENCY_KEY_MAX_LEN
    )
    priority: int = Field(default=50, ge=1, le=100)
    max_attempts: int = Field(default=3, ge=1, le=5)
    timeout_seconds: int = Field(default=60, ge=5, le=300)
    scheduled_for: datetime | None = Field(default=None)
    expires_at: datetime | None = Field(default=None)
    input_payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("scheduled_for", "expires_at", mode="after")
    @classmethod
    def _require_timezone_aware(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Timestamp must include an explicit timezone offset (UTC).")
        return value.astimezone(UTC)


class JobSubmissionResponse(BaseModel):
    """Response envelope for ``POST /api/v1/jobs/{job_id}/retry`` and ``POST /api/v1/jobs/mock``."""

    job: JobSummaryResponse
    idempotent_replay: bool
    channel_status_warning: str | None = None


# ---------------------------------------------------------------------------
# Serialization, Validation, Error Mapping & Session Refresh Helpers
# ---------------------------------------------------------------------------


def _jobs_http_error(
    status_code: int,
    *,
    code: str,
    message: str,
    extra_detail: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> HTTPException:
    detail: dict[str, Any] = {"code": code, "message": message}
    if extra_detail:
        detail.update(extra_detail)
    headers = dict(NO_STORE_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    return HTTPException(
        status_code=status_code,
        detail=detail,
        headers=headers,
    )


def _raise_for_job_error(exc: JobQueueError) -> NoReturn:
    extra_detail: dict[str, Any] | None = None
    if isinstance(exc, ActiveRetryAlreadyExistsError):
        existing_id = exc.details.get("existing_retry_job_id")
        if isinstance(existing_id, str) and existing_id:
            extra_detail = {"existing_retry_job_id": existing_id}
    raise _jobs_http_error(
        exc.status_code,
        code=exc.code,
        message=exc.message,
        extra_detail=extra_detail,
    ) from None


def _serialize_job_summary(item: JobSummary) -> JobSummaryResponse:
    return JobSummaryResponse(
        id=item.id,
        channel_id=item.channel_id,
        channel_slug=item.channel_slug,
        channel_display_name=item.channel_display_name,
        job_type=item.job_type,
        is_simulated=item.is_simulated,
        status=item.status,
        priority=item.priority,
        idempotency_key=item.idempotency_key,
        retried_from_job_id=item.retried_from_job_id,
        progress_percent=item.progress_percent,
        progress_message=item.progress_message,
        attempt_count=item.attempt_count,
        max_attempts=item.max_attempts,
        timeout_seconds=item.timeout_seconds,
        scheduled_for=item.scheduled_for,
        expires_at=item.expires_at,
        execution_deadline_at=item.execution_deadline_at,
        last_heartbeat_at=item.last_heartbeat_at,
        last_error_code=item.last_error_code,
        last_error_message=item.last_error_message,
        cancel_requested_at=item.cancel_requested_at,
        cancel_reason=item.cancel_reason,
        started_at=item.started_at,
        completed_at=item.completed_at,
        created_at=item.created_at,
        updated_at=item.updated_at,
        version=item.version,
    )


def _serialize_attempt_summary(item: JobAttemptSummary) -> JobAttemptSummaryResponse:
    return JobAttemptSummaryResponse(
        id=item.id,
        attempt_number=item.attempt_number,
        worker_name=item.worker_name,
        status=item.status,
        started_at=item.started_at,
        finished_at=item.finished_at,
        duration_ms=item.duration_ms,
        error_code=item.error_code,
        error_message=item.error_message,
        retryable=item.retryable,
        result_summary=item.result_summary,
        created_at=item.created_at or item.started_at,
    )


def _serialize_job_detail(detail: JobDetail) -> JobDetailResponse:
    summary_data = _serialize_job_summary(detail.summary).model_dump()
    return JobDetailResponse(
        **summary_data,
        input_payload=detail.input_payload,
        result_payload=detail.result_payload,
        latest_retry_job_id=detail.latest_retry_job_id,
        attempts=[_serialize_attempt_summary(a) for a in detail.attempts],
    )


def _serialize_status_counts(counts: QueueCountsSummary) -> JobStatusCountsResponse:
    return JobStatusCountsResponse(
        queued=counts.queued,
        running=counts.running,
        retry_scheduled=counts.retry_scheduled,
        cancel_requested=counts.cancel_requested,
        completed=counts.completed,
        failed=counts.failed,
        cancelled=counts.cancelled,
    )


def _validate_safe_ascii_idempotency_key(raw_key: str) -> str:
    """Validate 1..128 printable safe ASCII characters with zero whitespace/control chars."""
    validated = validate_idempotency_key(raw_key)
    if not all(33 <= ord(ch) <= 126 for ch in validated):
        raise JobValidationError(
            "idempotency_key must contain only printable safe ASCII characters."
        )
    return validated


def _resolve_idempotency_key(
    *,
    body_key: str | None,
    header_key: str | None,
    required: bool,
) -> str | None:
    """Resolve and strictly validate idempotency key from body and/or Idempotency-Key header."""
    if body_key is not None and header_key is not None and body_key != header_key:
        raise _jobs_http_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="validation_error",
            message="Idempotency-Key header and request body idempotency_key must match.",
        )
    chosen = body_key if body_key is not None else header_key
    if chosen is None:
        if required:
            raise _jobs_http_error(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                code="validation_error",
                message="idempotency_key is required in the request body or Idempotency-Key header.",
            )
        return None
    try:
        return _validate_safe_ascii_idempotency_key(chosen)
    except JobValidationError as exc:
        raise _jobs_http_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            code=exc.code,
            message=exc.message,
        ) from None


def _parse_job_status_filter(raw_status: str | None) -> tuple[str, ...] | None:
    if raw_status is None:
        return None
    trimmed = raw_status.strip()
    if not trimmed:
        return None
    parsed: list[str] = []
    seen: set[str] = set()
    for part in trimmed.split(","):
        token = part.strip().lower()
        if not token:
            continue
        if token not in _VALID_JOB_STATUS_VALUES:
            raise _jobs_http_error(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                code="validation_error",
                message=f"Unsupported job status filter '{token}'.",
            )
        if token not in seen:
            seen.add(token)
            parsed.append(token)
    if not parsed:
        return None
    return tuple(parsed)


def _get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _get_job_mutation_rate_limiter(request: Request) -> JobMutationRateLimiter:
    existing: JobMutationRateLimiter | None = getattr(
        request.app.state, "job_mutation_rate_limiter", None
    )
    if existing is None:
        settings = _get_settings(request)
        existing = JobMutationRateLimiter(
            max_requests=settings.jobs_mutation_rate_limit_max_requests,
            window_seconds=settings.jobs_mutation_rate_limit_window_seconds,
        )
        request.app.state.job_mutation_rate_limiter = existing
    return existing


def _enforce_job_mutation_rate_limit(
    request: Request,
    *,
    actor_id: uuid.UUID,
    now: datetime | None,
) -> None:
    limiter = _get_job_mutation_rate_limiter(request)
    allowed, retry_after = limiter.check_and_consume(actor_id, now=now)
    if not allowed:
        raise _jobs_http_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            code="rate_limited",
            message="Too many job management requests. Try again later.",
            extra_headers={"Retry-After": str(retry_after)},
        )


def _build_queue_services(
    settings: Settings,
    clock: Callable[[], datetime | None],
) -> tuple[JobQueueRepository, JobLifecycleService]:
    policy = settings.to_queue_policy_config()
    now_sample = clock()
    now_fn: Callable[[], datetime] | None = (
        (lambda: clock() or datetime.now(UTC)) if now_sample is not None else None
    )
    repo = JobQueueRepository(
        policy=policy,
        registry=DEFAULT_JOB_TYPE_REGISTRY,
        now_fn=now_fn,
    )
    svc = JobLifecycleService(
        policy=policy,
        registry=DEFAULT_JOB_TYPE_REGISTRY,
        now_fn=now_fn,
    )
    return repo, svc


def _refresh_idle_and_commit(
    request: Request,
    db: Session,
    session_service: SessionService,
    cookie_config: AuthCookieConfig,
    mfa_guard: Callable[[Session, ValidatedSession], None],
    now: datetime | None,
) -> None:
    """Revalidate session + MFA, refresh idle activity atomically, and commit."""
    raw_token = read_session_cookie(request, cookie_config)
    try:
        refreshed = session_service.validate_session(
            db,
            raw_token=raw_token,
            allow_idle_extension=True,
            background_poll_opt_out=False,
            now=now,
        )
    except AuthenticationError as exc:
        db.rollback()
        _raise_for_auth_exception(exc)

    try:
        mfa_guard(db, refreshed)
    except Exception:
        db.rollback()
        raise

    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise _jobs_http_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            code="service_unavailable",
            message="Background job service is temporarily unavailable.",
        ) from None


def _resolve_owned_worker_job_ids(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID | None,
    worker_items: tuple[WorkerHeartbeatSummary, ...],
) -> set[uuid.UUID]:
    """Return the subset of worker ``current_job_id`` values owned by ``owner_id``."""
    candidate_ids = {
        item.current_job_id
        for item in worker_items
        if item.current_job_id is not None
    }
    if not candidate_ids:
        return set()
    stmt = (
        select(Job.id)
        .join(Channel, Channel.id == Job.channel_id)
        .where(
            Job.id.in_(candidate_ids),
            Channel.owner_id == owner_id,
        )
    )
    if channel_id is not None:
        stmt = stmt.where(Job.channel_id == channel_id)
    rows = db.execute(stmt).scalars().all()
    return set(rows)


def _count_unclaimable_queued_jobs(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID | None,
    online_supported_types: set[str],
) -> int:
    """Count owner-scoped queued/retry_scheduled jobs currently unclaimable by active workers."""
    conditions: list[Any] = [
        Channel.owner_id == owner_id,
        Job.status.in_(QUEUED_CAPACITY_STATUSES),
    ]
    if channel_id is not None:
        conditions.append(Job.channel_id == channel_id)

    if online_supported_types:
        conditions.append(
            or_(
                Channel.status != ChannelStatus.ACTIVE.value,
                ~Job.job_type.in_(online_supported_types),
            )
        )
    # When zero workers are online (online_supported_types is empty), every queued job
    # is currently unclaimable until a worker comes online.
    return int(
        db.execute(
            select(func.count(Job.id))
            .join(Channel, Channel.id == Job.channel_id)
            .where(*conditions)
        ).scalar_one()
    )


# ---------------------------------------------------------------------------
# Static Routes (Registered Strictly Before Dynamic /{job_id} Routes)
# ---------------------------------------------------------------------------


@router.get(
    "",
    response_model=JobListResponse,
    status_code=status.HTTP_200_OK,
)
def list_jobs_endpoint(
    request: Request,
    response: Response,
    validated: Annotated[ValidatedSession, Depends(require_authenticated_admin)],
    db: Annotated[Session, Depends(get_auth_db)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
    channel_id: Annotated[uuid.UUID | None, Query()] = None,
    status_filter: Annotated[
        str | None,
        Query(alias="status", max_length=128),
    ] = None,
    job_type: Annotated[str | None, Query(max_length=64)] = None,
    created_after: Annotated[datetime | None, Query()] = None,
    created_before: Annotated[datetime | None, Query()] = None,
    sort: Annotated[str, Query(max_length=32)] = "created_at_desc",
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = DEFAULT_LIST_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> JobListResponse:
    """List owner-scoped jobs with bounded pagination, filtering, and status counts."""
    parsed_statuses = _parse_job_status_filter(status_filter)

    normalized_job_type: str | None = None
    if job_type is not None:
        trimmed_type = job_type.strip()
        if trimmed_type:
            if not JOB_TYPE_REGEX.fullmatch(trimmed_type):
                raise _jobs_http_error(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    code="validation_error",
                    message="job_type filter must be a valid lowercase slug.",
                )
            normalized_job_type = trimmed_type

    if sort not in VALID_JOB_LIST_SORTS:
        raise _jobs_http_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="validation_error",
            message=f"Unsupported sort order '{sort}'.",
        )

    try:
        filters = JobListFilters(
            channel_id=channel_id,
            statuses=parsed_statuses,
            job_type=normalized_job_type,
            created_after=created_after,
            created_before=created_before,
            limit=limit,
            offset=offset,
            sort=sort,
        )
    except ValueError as exc:
        raise _jobs_http_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="validation_error",
            message=str(exc),
        ) from None

    settings = _get_settings(request)
    repo, _svc = _build_queue_services(settings, clock)
    try:
        # Validate optional channel_id ownership + fetch owner-scoped status counts.
        counts = repo.get_queue_summary(
            db,
            owner_id=validated.user_id,
            channel_id=channel_id,
        )
        result = repo.list_jobs(
            db,
            owner_id=validated.user_id,
            filters=filters,
        )
    except JobQueueError as exc:
        _raise_for_job_error(exc)

    _apply_no_store_headers(response)
    return JobListResponse(
        items=[_serialize_job_summary(item) for item in result.items],
        pagination=JobPaginationMetaResponse(
            total=result.total,
            limit=result.limit,
            offset=result.offset,
        ),
        counts_by_status=_serialize_status_counts(counts),
    )


@router.get(
    "/summary",
    response_model=JobsOverviewSummaryResponse,
    status_code=status.HTTP_200_OK,
)
def get_jobs_summary_endpoint(
    request: Request,
    response: Response,
    validated: Annotated[ValidatedSession, Depends(require_authenticated_admin)],
    db: Annotated[Session, Depends(get_auth_db)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
    channel_id: Annotated[uuid.UUID | None, Query()] = None,
) -> JobsOverviewSummaryResponse:
    """Return owner-scoped queue totals, capacity usage, and sanitized worker availability."""
    settings = _get_settings(request)
    policy = settings.to_queue_policy_config()
    repo, _svc = _build_queue_services(settings, clock)

    try:
        scoped_counts = repo.get_queue_summary(
            db,
            owner_id=validated.user_id,
            channel_id=channel_id,
        )
        if channel_id is not None:
            owner_global_counts = repo.get_queue_summary(
                db,
                owner_id=validated.user_id,
                channel_id=None,
            )
            queued_channel: int | None = (
                scoped_counts.queued + scoped_counts.retry_scheduled
            )
        else:
            owner_global_counts = scoped_counts
            queued_channel = None

        fleet = repo.list_worker_heartbeats(db, limit=50)

        owned_active_job_ids = _resolve_owned_worker_job_ids(
            db,
            owner_id=validated.user_id,
            channel_id=channel_id,
            worker_items=fleet.items,
        )
        online_supported_types: set[str] = set()
        for worker in fleet.items:
            if worker.is_online:
                online_supported_types.update(worker.supported_job_types)

        unclaimable_count = _count_unclaimable_queued_jobs(
            db,
            owner_id=validated.user_id,
            channel_id=channel_id,
            online_supported_types=online_supported_types,
        )
    except JobQueueError as exc:
        _raise_for_job_error(exc)
    except SQLAlchemyError:
        raise _jobs_http_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            code="service_unavailable",
            message="Background job service is temporarily unavailable.",
        ) from None

    sanitized_workers = [
        WorkerStatusItemResponse(
            worker_name=item.worker_name,
            status=item.status,
            is_online=item.is_online,
            is_stale=item.is_stale,
            concurrency_limit=item.concurrency_limit,
            supported_job_types=list(item.supported_job_types),
            # Never disclose another owner's (or out-of-scope channel's) current_job_id.
            current_job_id=(
                item.current_job_id
                if item.current_job_id in owned_active_job_ids
                else None
            ),
            started_at=item.started_at,
            last_heartbeat_at=item.last_heartbeat_at,
        )
        for item in fleet.items
    ]

    _apply_no_store_headers(response)
    return JobsOverviewSummaryResponse(
        scope=JobSummaryScopeResponse(channel_id=channel_id),
        counts_by_status=_serialize_status_counts(scoped_counts),
        active_jobs_count=scoped_counts.active_jobs_count,
        capacity=JobCapacitySummaryResponse(
            queued_global=owner_global_counts.queued
            + owner_global_counts.retry_scheduled,
            max_queued_global=policy.max_queued_global,
            queued_channel=queued_channel,
            max_queued_per_channel=policy.max_queued_per_channel,
            max_active_per_channel=policy.max_active_per_channel,
        ),
        workers=WorkerFleetSummaryResponse(
            online_count=fleet.online_count,
            busy_count=fleet.busy_count,
            idle_count=fleet.idle_count,
            draining_count=fleet.draining_count,
            offline_count=fleet.offline_count,
            stale_count=fleet.stale_count,
            stale_threshold_seconds=fleet.stale_threshold_seconds,
            items=sanitized_workers,
        ),
        unclaimable_queued_count=unclaimable_count,
        mock_jobs_enabled=settings.mock_jobs_allowed,
        observed_at=fleet.observed_at,
    )


@router.post(
    "/mock",
    response_model=JobSubmissionResponse,
    status_code=status.HTTP_201_CREATED,
)
def enqueue_mock_job_endpoint(
    payload: EnqueueMockJobRequest,
    request: Request,
    response: Response,
    validated: Annotated[
        ValidatedSession, Depends(require_authenticated_admin_non_extending)
    ],
    _session_csrf: Annotated[None, Depends(verify_session_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
    idempotency_key_header: Annotated[
        str | None,
        Header(alias=IDEMPOTENCY_KEY_HEADER),
    ] = None,
) -> JobSubmissionResponse:
    """Enqueue an allowlisted simulated mock job (strictly non-production & gated)."""
    settings = _get_settings(request)
    # Independent runtime production & feature-flag guard (in addition to startup & domain guards).
    if settings.app_env is AppEnvironment.PRODUCTION or not settings.enable_mock_jobs:
        _raise_for_job_error(MockJobsDisabledError())

    now = clock()
    _enforce_job_mutation_rate_limit(request, actor_id=validated.user_id, now=now)

    resolved_key = _resolve_idempotency_key(
        body_key=payload.idempotency_key,
        header_key=idempotency_key_header,
        required=True,
    )
    assert resolved_key is not None

    repo, _svc = _build_queue_services(settings, clock)
    try:
        result = repo.enqueue_job(
            db,
            EnqueueJobCommand(
                actor=QueueActorContext(owner_id=validated.user_id),
                channel_id=payload.channel_id,
                job_type=payload.job_type,
                idempotency_key=resolved_key,
                input_payload=dict(payload.input_payload),
                priority=payload.priority,
                max_attempts=payload.max_attempts,
                timeout_seconds=payload.timeout_seconds,
                scheduled_for=payload.scheduled_for,
                expires_at=payload.expires_at,
            ),
        )
    except JobQueueError as exc:
        db.rollback()
        _raise_for_job_error(exc)

    _refresh_idle_and_commit(
        request, db, session_service, cookie_config, mfa_guard, now
    )
    response.status_code = (
        status.HTTP_200_OK if result.idempotent_replay else status.HTTP_201_CREATED
    )
    _apply_no_store_headers(response)
    return JobSubmissionResponse(
        job=_serialize_job_summary(result.job),
        idempotent_replay=result.idempotent_replay,
        channel_status_warning=result.channel_status_warning,
    )


# ---------------------------------------------------------------------------
# Dynamic /{job_id} Routes
# ---------------------------------------------------------------------------


@router.get(
    "/{job_id}",
    response_model=JobDetailResponse,
    status_code=status.HTTP_200_OK,
)
def get_job_detail_endpoint(
    job_id: uuid.UUID,
    request: Request,
    response: Response,
    validated: Annotated[ValidatedSession, Depends(require_authenticated_admin)],
    db: Annotated[Session, Depends(get_auth_db)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> JobDetailResponse:
    """Fetch complete sanitized detail and ordered attempt history for an owned job."""
    settings = _get_settings(request)
    repo, _svc = _build_queue_services(settings, clock)
    try:
        detail = repo.get_job_detail(
            db,
            owner_id=validated.user_id,
            job_id=job_id,
        )
    except JobQueueError as exc:
        _raise_for_job_error(exc)

    _apply_no_store_headers(response)
    return _serialize_job_detail(detail)


@router.post(
    "/{job_id}/cancel",
    response_model=JobSummaryResponse,
    status_code=status.HTTP_200_OK,
)
def cancel_job_endpoint(
    job_id: uuid.UUID,
    payload: CancelJobRequest,
    request: Request,
    response: Response,
    validated: Annotated[
        ValidatedSession, Depends(require_authenticated_admin_non_extending)
    ],
    _session_csrf: Annotated[None, Depends(verify_session_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> JobSummaryResponse:
    """Cancel a queued/retry_scheduled job immediately or flag a running job as cancel_requested."""
    now = clock()
    _enforce_job_mutation_rate_limit(request, actor_id=validated.user_id, now=now)

    settings = _get_settings(request)
    _repo, svc = _build_queue_services(settings, clock)
    try:
        result = svc.cancel_job(
            db,
            CancelJobCommand(
                actor=QueueActorContext(owner_id=validated.user_id),
                job_id=job_id,
                expected_version=payload.version,
                reason=payload.reason,
            ),
        )
    except JobQueueError as exc:
        db.rollback()
        _raise_for_job_error(exc)

    _refresh_idle_and_commit(
        request, db, session_service, cookie_config, mfa_guard, now
    )
    _apply_no_store_headers(response)
    return _serialize_job_summary(result.job)


@router.post(
    "/{job_id}/retry",
    response_model=JobSubmissionResponse,
    status_code=status.HTTP_201_CREATED,
)
def retry_job_endpoint(
    job_id: uuid.UUID,
    payload: RetryJobRequest,
    request: Request,
    response: Response,
    validated: Annotated[
        ValidatedSession, Depends(require_authenticated_admin_non_extending)
    ],
    _session_csrf: Annotated[None, Depends(verify_session_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
    idempotency_key_header: Annotated[
        str | None,
        Header(alias=IDEMPOTENCY_KEY_HEADER),
    ] = None,
) -> JobSubmissionResponse:
    """Idempotently create a new logical queued job linked to a terminal failed/cancelled job."""
    now = clock()
    _enforce_job_mutation_rate_limit(request, actor_id=validated.user_id, now=now)

    resolved_key = _resolve_idempotency_key(
        body_key=payload.idempotency_key,
        header_key=idempotency_key_header,
        required=False,
    )

    settings = _get_settings(request)
    _repo, svc = _build_queue_services(settings, clock)
    try:
        result = svc.retry_job(
            db,
            RetryJobCommand(
                actor=QueueActorContext(owner_id=validated.user_id),
                job_id=job_id,
                expected_version=payload.version,
                idempotency_key=resolved_key,
            ),
        )
    except JobQueueError as exc:
        db.rollback()
        _raise_for_job_error(exc)

    _refresh_idle_and_commit(
        request, db, session_service, cookie_config, mfa_guard, now
    )
    response.status_code = (
        status.HTTP_200_OK if result.idempotent_replay else status.HTTP_201_CREATED
    )
    _apply_no_store_headers(response)
    return JobSubmissionResponse(
        job=_serialize_job_summary(result.job),
        idempotent_replay=result.idempotent_replay,
    )
