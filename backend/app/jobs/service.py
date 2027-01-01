"""Transactional job lifecycle, 5-point lease fencing, retry, recovery & retention service (VF-040).

Strictly FastAPI-independent domain service sharing the lock ordering and
caller-owned transaction contract established in VF-039:

Deterministic Lock Acquisition Order (Deadlock-Free):
    1. ``GLOBAL_QUEUE_ENQUEUE_LOCK_KEY`` (advisory lock: ``enqueue_job``, ``retry_job``)
    2. ``channels`` row (``FOR UPDATE``: ``enqueue_job``, ``retry_job``, ``transition_channel_lifecycle``)
    3. ``channel_settings`` row (``FOR UPDATE``: ``transition_channel_lifecycle``)
    4. ``channel_claim_lock_key(channel_id)`` (advisory lock: ``pause``/``archive``, ``claim_next_job``)
    5. ``jobs`` row(s) (``FOR UPDATE`` / ``FOR UPDATE SKIP LOCKED``, ``id ASC`` in batches)
    6. ``job_attempts`` row(s) (``FOR UPDATE``)
    7. ``audit_logs`` insert (append-only)

Caller Transaction Ownership:
    Every method flushes inside the caller's active ``Session`` and NEVER calls
    ``db.commit()`` or ``db.rollback()``, preserving full rollback atomicity.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
import hmac
import uuid

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, aliased

from app.jobs.contracts import (
    CancelJobCommand,
    CancelJobResult,
    ChannelArchiveJobsResult,
    CompleteJobCommand,
    ExpireOverdueJobsResult,
    FailJobCommand,
    FinalizeCancelledJobCommand,
    JobSummary,
    LeaseRenewalResult,
    MAX_LEASE_SECONDS,
    MIN_LEASE_SECONDS,
    PurgeTerminalJobsResult,
    PurgeWorkerHeartbeatsResult,
    QueuePolicyConfig,
    RecoveredLeaseItem,
    RecoverStaleLeasesResult,
    RenewJobLeaseCommand,
    RetryJobCommand,
    RetryJobResult,
    UpdateJobProgressCommand,
    WorkerJobTransitionResult,
    WorkerLeaseProof,
)
from app.jobs.exceptions import (
    ActiveRetryAlreadyExistsError,
    ChannelQueueLimitReachedError,
    GlobalQueueCapacityExceededError,
    InvalidJobStateTransitionError,
    JobChannelArchivedError,
    JobIdempotencyConflictError,
    JobLeaseLostError,
    JobNotFoundError,
    JobQueueError,
    JobQueueStorageUnavailableError,
    JobValidationError,
    JobVersionConflictError,
)
from app.jobs.lifecycle import (
    ACTIVE_LEASED_JOB_STATUSES,
    FailureKind,
    JitterFn,
    RETRYABLE_ORIGINAL_STATUSES,
    TERMINAL_JOB_STATUSES,
    sanitize_cancel_reason,
    sanitize_error_code,
    sanitize_error_message,
    sanitize_progress_message,
    validate_job_transition,
)
from app.jobs.policies import (
    ChannelGenerationQuotaPolicy,
    DEFAULT_JOB_TYPE_REGISTRY,
    JobTypeRegistry,
    Milestone05NoopQuotaPolicy,
    compute_request_fingerprint,
    validate_and_canonicalize_json_object,
    validate_idempotency_key,
)
from app.jobs.repository import (
    GLOBAL_QUEUE_ENQUEUE_LOCK_KEY,
    QUEUED_CAPACITY_STATUSES,
    _coerce_utc,
    _get_db_now,
    _is_idempotency_unique_violation,
    _is_postgresql,
    _to_job_summary,
)
from app.models.audit_log import AuditLog
from app.models.channel import Channel, ChannelStatus
from app.models.channel_settings import ChannelSettings
from app.models.content_idea import ContentIdea
from app.models.job import (
    JOB_RESULT_PAYLOAD_APP_MAX_BYTES,
    JOB_RESULT_PAYLOAD_DB_TEXT_MAX_BYTES,
    Job,
    JobStatus,
)
from app.models.job_attempt import (
    JOB_ATTEMPT_RESULT_SUMMARY_APP_MAX_BYTES,
    JOB_ATTEMPT_RESULT_SUMMARY_DB_TEXT_MAX_BYTES,
    JobAttempt,
    JobAttemptStatus,
)
from app.models.worker_heartbeat import WorkerHeartbeat

CHANNEL_ARCHIVED_CANCEL_REASON = "channel_archived"
JOB_EXPIRED_CANCEL_REASON = "job_expired"

_NON_TERMINAL_JOB_STATUSES: tuple[str, ...] = (
    JobStatus.QUEUED.value,
    JobStatus.RUNNING.value,
    JobStatus.RETRY_SCHEDULED.value,
    JobStatus.CANCEL_REQUESTED.value,
)
_ARCHIVE_AFFECTED_JOB_STATUSES: tuple[str, ...] = (
    JobStatus.QUEUED.value,
    JobStatus.RETRY_SCHEDULED.value,
    JobStatus.RUNNING.value,
)


def _clear_job_lease_fields(job: Job) -> None:
    """Release all active lease ownership columns when leaving an active leased state."""
    job.locked_by = None
    job.lease_token = None
    job.lease_expires_at = None
    job.execution_deadline_at = None


def _compute_attempt_timing(
    *,
    attempt: JobAttempt,
    db_now: datetime,
) -> tuple[datetime, int]:
    """Compute monotonic ``(finished_at, duration_ms)`` satisfying DB CHECK constraints."""
    started = _coerce_utc(attempt.started_at) or db_now
    finished_at = max(db_now, started)
    duration_ms = max(0, int((finished_at - started).total_seconds() * 1000))
    return finished_at, duration_ms


def _compute_terminal_completed_at(
    *,
    job: Job,
    db_now: datetime,
) -> datetime:
    """Compute monotonic ``completed_at >= COALESCE(started_at, created_at)``."""
    floor_ts = _coerce_utc(job.started_at) or _coerce_utc(job.created_at) or db_now
    return max(db_now, floor_ts)


def _to_worker_job_transition_result(
    *,
    job: Job,
    attempt_id: uuid.UUID,
) -> WorkerJobTransitionResult:
    """Map an updated ``Job`` to a least-privilege worker transition result (zero ``channels`` reads)."""
    return WorkerJobTransitionResult(
        job_id=job.id,
        channel_id=job.channel_id,
        attempt_id=attempt_id,
        job_type=job.job_type,
        status=job.status,
        attempt_count=job.attempt_count,
        max_attempts=job.max_attempts,
        progress_percent=job.progress_percent,
        scheduled_for=_coerce_utc(job.scheduled_for) or datetime.now(UTC),
        completed_at=_coerce_utc(job.completed_at),
        last_error_code=job.last_error_code,
        last_error_message=job.last_error_message,
        cancel_reason=job.cancel_reason,
        version=job.version,
        updated_at=_coerce_utc(job.updated_at) or datetime.now(UTC),
    )


class JobLifecycleService:
    """FastAPI-independent transactional job lifecycle, fencing, recovery, and retention service."""

    def __init__(
        self,
        *,
        policy: QueuePolicyConfig | None = None,
        registry: JobTypeRegistry | None = None,
        quota_policy: ChannelGenerationQuotaPolicy | None = None,
        now_fn: Callable[[], datetime] | None = None,
        jitter_fn: JitterFn | None = None,
    ) -> None:
        self._policy = policy or QueuePolicyConfig()
        self._registry = registry or DEFAULT_JOB_TYPE_REGISTRY
        self._quota_policy = quota_policy or Milestone05NoopQuotaPolicy()
        self._now_fn = now_fn
        self._jitter_fn = jitter_fn

    # -----------------------------------------------------------------------
    # Shared 5-Point Worker Lease Fencing + Post-Lock clock_timestamp() Guard
    # -----------------------------------------------------------------------

    def _lock_and_verify_worker_lease(
        self,
        db: Session,
        *,
        lease: WorkerLeaseProof,
        authorized_statuses: frozenset[str],
        require_within_execution_deadline: bool,
    ) -> tuple[Job, JobAttempt, datetime]:
        """Atomically lock ``jobs`` -> ``job_attempts``, read post-lock time, and validate ownership.

        Enforces all 5 worker fencing points plus optional hard execution deadline:
        1. Target job exists (``jobs.id == lease.job_id``).
        2. Matching ``jobs.lease_token == lease.lease_token``.
        3. Matching active ``job_attempts`` row (``id == attempt_id``, same job/channel,
           ``status == 'running'``, ``lease_token == lease.lease_token``).
        4. Current ``jobs.status`` is in ``authorized_statuses``.
        5. Unexpired lease evaluated via post-lock DB time (``lease_expires_at > db_now``).
        6. When required, hard execution deadline (``execution_deadline_at > db_now``).

        Raises ``JobLeaseLostError`` without mutating any row if any check fails.
        """
        is_pg = _is_postgresql(db)

        job_stmt = select(Job).where(Job.id == lease.job_id)
        if is_pg:
            job_stmt = job_stmt.with_for_update()
        job = db.execute(
            job_stmt,
            execution_options={"populate_existing": True},
        ).scalar_one_or_none()
        if job is None:
            raise JobLeaseLostError()

        attempt_stmt = select(JobAttempt).where(
            JobAttempt.id == lease.attempt_id,
            JobAttempt.job_id == job.id,
            JobAttempt.channel_id == job.channel_id,
        )
        if is_pg:
            attempt_stmt = attempt_stmt.with_for_update()
        attempt = db.execute(
            attempt_stmt,
            execution_options={"populate_existing": True},
        ).scalar_one_or_none()

        # Post-lock authoritative PostgreSQL clock_timestamp() (never stale transaction now()).
        db_now = _get_db_now(db, self._now_fn)

        lease_expires = _coerce_utc(job.lease_expires_at)
        exec_deadline = _coerce_utc(job.execution_deadline_at)

        if (
            attempt is None
            or job.lease_token is None
            or job.lease_token != lease.lease_token
            or attempt.status != JobAttemptStatus.RUNNING.value
            or attempt.lease_token != lease.lease_token
            or job.status not in authorized_statuses
            or lease_expires is None
            or lease_expires <= db_now
        ):
            raise JobLeaseLostError()

        if require_within_execution_deadline and (
            exec_deadline is None or exec_deadline <= db_now
        ):
            raise JobLeaseLostError()

        return job, attempt, db_now

    # -----------------------------------------------------------------------
    # PHASE 3 — Strictly Fenced Worker Lifecycle Operations
    # -----------------------------------------------------------------------

    def renew_job_lease(
        self,
        db: Session,
        command: RenewJobLeaseCommand,
    ) -> LeaseRenewalResult:
        """Atomically renew an active job lease, clamped strictly to ``execution_deadline_at``.

        Returns current ``jobs.status`` and ``cancel_requested`` flag so the worker
        detects cooperative cancellation on its next heartbeat without extra queries.
        """
        lease_seconds = (
            command.lease_seconds
            if command.lease_seconds is not None
            else self._policy.default_lease_seconds
        )
        if not (MIN_LEASE_SECONDS <= lease_seconds <= MAX_LEASE_SECONDS):
            raise JobValidationError(
                f"lease_seconds must be between {MIN_LEASE_SECONDS} and {MAX_LEASE_SECONDS}."
            )
        if command.progress_percent is not None and not (
            0 <= command.progress_percent <= 100
        ):
            raise JobValidationError("progress_percent must be between 0 and 100.")
        sanitized_progress_msg = (
            sanitize_progress_message(command.progress_message)
            if command.progress_message is not None
            else None
        )

        try:
            job, attempt, db_now = self._lock_and_verify_worker_lease(
                db,
                lease=command.lease,
                authorized_statuses=ACTIVE_LEASED_JOB_STATUSES,
                require_within_execution_deadline=True,
            )
            exec_deadline = _coerce_utc(job.execution_deadline_at)
            assert exec_deadline is not None

            candidate_lease = db_now + timedelta(seconds=lease_seconds)
            new_lease_expires = min(candidate_lease, exec_deadline)

            job.lease_expires_at = new_lease_expires
            job.last_heartbeat_at = db_now
            if command.progress_percent is not None:
                job.progress_percent = command.progress_percent
            if command.progress_message is not None:
                job.progress_message = sanitized_progress_msg
            job.updated_at = db_now
            job.version += 1
            db.flush()

            return LeaseRenewalResult(
                job_id=job.id,
                attempt_id=attempt.id,
                status=job.status,
                cancel_requested=(job.status == JobStatus.CANCEL_REQUESTED.value),
                lease_expires_at=new_lease_expires,
                execution_deadline_at=exec_deadline,
                last_heartbeat_at=db_now,
                progress_percent=job.progress_percent,
                progress_message=job.progress_message,
                version=job.version,
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    def update_job_progress(
        self,
        db: Session,
        command: UpdateJobProgressCommand,
    ) -> LeaseRenewalResult:
        """Atomically persist bounded progress updates under strict 5-point lease fencing."""
        if not (0 <= command.progress_percent <= 100):
            raise JobValidationError("progress_percent must be between 0 and 100.")
        sanitized_progress_msg = sanitize_progress_message(command.progress_message)

        try:
            job, attempt, db_now = self._lock_and_verify_worker_lease(
                db,
                lease=command.lease,
                authorized_statuses=ACTIVE_LEASED_JOB_STATUSES,
                require_within_execution_deadline=True,
            )
            lease_expires = _coerce_utc(job.lease_expires_at)
            exec_deadline = _coerce_utc(job.execution_deadline_at)
            assert lease_expires is not None and exec_deadline is not None

            job.progress_percent = command.progress_percent
            job.progress_message = sanitized_progress_msg
            job.last_heartbeat_at = db_now
            job.updated_at = db_now
            job.version += 1
            db.flush()

            return LeaseRenewalResult(
                job_id=job.id,
                attempt_id=attempt.id,
                status=job.status,
                cancel_requested=(job.status == JobStatus.CANCEL_REQUESTED.value),
                lease_expires_at=lease_expires,
                execution_deadline_at=exec_deadline,
                last_heartbeat_at=db_now,
                progress_percent=job.progress_percent,
                progress_message=job.progress_message,
                version=job.version,
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    def complete_job(
        self,
        db: Session,
        command: CompleteJobCommand,
    ) -> WorkerJobTransitionResult:
        """Atomically finalize a job as ``completed`` and its running attempt as ``succeeded``.

        Permits completing a ``cancel_requested`` job if the worker finished before
        observing cancellation while all 5 lease ownership checks and the hard
        execution deadline remain valid (first atomic fenced DB transition wins).
        """
        canonical_result = validate_and_canonicalize_json_object(
            command.result_payload,
            app_max_bytes=JOB_RESULT_PAYLOAD_APP_MAX_BYTES,
            db_text_max_bytes=JOB_RESULT_PAYLOAD_DB_TEXT_MAX_BYTES,
            field_name="result_payload",
        )
        canonical_summary: dict[str, object] | None = None
        if command.result_summary is not None:
            canonical_summary = validate_and_canonicalize_json_object(
                command.result_summary,
                app_max_bytes=JOB_ATTEMPT_RESULT_SUMMARY_APP_MAX_BYTES,
                db_text_max_bytes=JOB_ATTEMPT_RESULT_SUMMARY_DB_TEXT_MAX_BYTES,
                field_name="result_summary",
            )

        try:
            job, attempt, db_now = self._lock_and_verify_worker_lease(
                db,
                lease=command.lease,
                authorized_statuses=ACTIVE_LEASED_JOB_STATUSES,
                require_within_execution_deadline=True,
            )
            validate_job_transition(job.status, JobStatus.COMPLETED.value)

            finished_at, duration_ms = _compute_attempt_timing(
                attempt=attempt, db_now=db_now
            )
            completed_at = _compute_terminal_completed_at(job=job, db_now=finished_at)

            attempt.status = JobAttemptStatus.SUCCEEDED.value
            attempt.finished_at = finished_at
            attempt.duration_ms = duration_ms
            attempt.error_code = None
            attempt.error_message = None
            attempt.retryable = None
            attempt.result_summary = canonical_summary

            job.status = JobStatus.COMPLETED.value
            job.progress_percent = 100
            job.result_payload = canonical_result
            job.last_error_code = None
            job.last_error_message = None
            job.completed_at = completed_at
            job.last_heartbeat_at = db_now
            job.updated_at = db_now
            _clear_job_lease_fields(job)
            job.version += 1

            db.flush()
            return _to_worker_job_transition_result(job=job, attempt_id=attempt.id)
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    # -----------------------------------------------------------------------
    # PHASE 4 — Failure Classification, Timeout & Bounded Exponential Backoff
    # -----------------------------------------------------------------------

    def fail_job(
        self,
        db: Session,
        command: FailJobCommand,
    ) -> WorkerJobTransitionResult:
        """Atomically record attempt failure and transition job to retry, failed, or cancelled.

        - Transient / timeout failures with remaining attempts schedule ``retry_scheduled``
          with bounded exponential backoff + jitter, unless ``cancel_requested`` (never
          auto-retries cancelled jobs) or the retry window exceeds ``expires_at``.
        - Permanent failures and exhausted retries transition to terminal ``failed``
          and record a sanitized ``job.failed`` audit event atomically.
        """
        try:
            kind = FailureKind(command.failure_kind)
        except ValueError:
            raise JobValidationError(
                f"failure_kind must be one of {[k.value for k in FailureKind]}."
            ) from None

        error_code = sanitize_error_code(command.error_code)
        error_message = sanitize_error_message(command.error_message) or "Job execution failed."

        canonical_summary: dict[str, object] | None = None
        if command.result_summary is not None:
            canonical_summary = validate_and_canonicalize_json_object(
                command.result_summary,
                app_max_bytes=JOB_ATTEMPT_RESULT_SUMMARY_APP_MAX_BYTES,
                db_text_max_bytes=JOB_ATTEMPT_RESULT_SUMMARY_DB_TEXT_MAX_BYTES,
                field_name="result_summary",
            )

        try:
            # Timeout finalization may occur right at/after execution_deadline_at while
            # lease_expires_at is still valid; all 5 lease ownership checks still apply.
            job, attempt, db_now = self._lock_and_verify_worker_lease(
                db,
                lease=command.lease,
                authorized_statuses=ACTIVE_LEASED_JOB_STATUSES,
                require_within_execution_deadline=False,
            )
            previous_status = job.status
            finished_at, duration_ms = _compute_attempt_timing(
                attempt=attempt, db_now=db_now
            )

            if kind is FailureKind.TIMEOUT:
                attempt_status = JobAttemptStatus.TIMED_OUT.value
                retryable = True
            elif kind is FailureKind.TRANSIENT:
                attempt_status = JobAttemptStatus.RETRYABLE_FAILED.value
                retryable = True
            else:
                attempt_status = JobAttemptStatus.PERMANENT_FAILED.value
                retryable = False

            audit: AuditLog | None = None

            if previous_status == JobStatus.CANCEL_REQUESTED.value:
                if kind is FailureKind.PERMANENT:
                    target_status = JobStatus.FAILED.value
                else:
                    # Never schedule automatic retries once cancellation has been requested.
                    target_status = JobStatus.CANCELLED.value
            else:
                can_retry_attempts = retryable and job.attempt_count < job.max_attempts
                if can_retry_attempts:
                    delay_seconds = self._policy.retry_backoff.compute_delay_seconds(
                        attempt_number=job.attempt_count,
                        jitter_fn=self._jitter_fn,
                    )
                    next_scheduled_for = db_now + timedelta(seconds=delay_seconds)
                    job_expires = _coerce_utc(job.expires_at)
                    if job_expires is None or next_scheduled_for < job_expires:
                        target_status = JobStatus.RETRY_SCHEDULED.value
                        job.scheduled_for = next_scheduled_for
                    else:
                        target_status = JobStatus.FAILED.value
                        error_message = (
                            sanitize_error_message(
                                f"{error_message} (retry window exceeds job expiration)"
                            )
                            or error_message
                        )
                else:
                    target_status = JobStatus.FAILED.value

            validate_job_transition(previous_status, target_status)

            attempt.status = attempt_status
            attempt.finished_at = finished_at
            attempt.duration_ms = duration_ms
            attempt.error_code = error_code
            attempt.error_message = error_message
            attempt.retryable = retryable
            attempt.result_summary = canonical_summary

            job.status = target_status
            job.last_error_code = error_code
            job.last_error_message = error_message
            job.last_heartbeat_at = db_now
            job.updated_at = db_now
            _clear_job_lease_fields(job)
            job.version += 1

            if target_status == JobStatus.FAILED.value:
                job.completed_at = _compute_terminal_completed_at(
                    job=job, db_now=finished_at
                )
                audit = AuditLog(
                    id=uuid.uuid4(),
                    actor_id=None,
                    channel_id=job.channel_id,
                    action="job.failed",
                    entity_type="job",
                    entity_id=job.id,
                    details={
                        "job_id": str(job.id),
                        "job_type": job.job_type,
                        "attempt_count": job.attempt_count,
                        "error_code": error_code,
                    },
                    created_at=db_now,
                )
            elif target_status == JobStatus.CANCELLED.value:
                job.completed_at = _compute_terminal_completed_at(
                    job=job, db_now=finished_at
                )
                if job.cancel_reason is None:
                    job.cancel_reason = "cancelled_before_retry"
                audit = AuditLog(
                    id=uuid.uuid4(),
                    actor_id=job.cancel_requested_by,
                    channel_id=job.channel_id,
                    action="job.cancelled",
                    entity_type="job",
                    entity_id=job.id,
                    details={
                        "job_id": str(job.id),
                        "previous_status": previous_status,
                        "reason": job.cancel_reason,
                    },
                    created_at=db_now,
                )

            if audit is not None:
                db.add(audit)
            db.flush()

            return _to_worker_job_transition_result(job=job, attempt_id=attempt.id)
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    def finalize_cancelled_job(
        self,
        db: Session,
        command: FinalizeCancelledJobCommand,
    ) -> WorkerJobTransitionResult:
        """Cooperatively finalize a ``cancel_requested`` job as ``cancelled`` under lease fencing."""
        sanitized_reason = sanitize_cancel_reason(command.reason)
        canonical_summary: dict[str, object] | None = None
        if command.result_summary is not None:
            canonical_summary = validate_and_canonicalize_json_object(
                command.result_summary,
                app_max_bytes=JOB_ATTEMPT_RESULT_SUMMARY_APP_MAX_BYTES,
                db_text_max_bytes=JOB_ATTEMPT_RESULT_SUMMARY_DB_TEXT_MAX_BYTES,
                field_name="result_summary",
            )

        try:
            job, attempt, db_now = self._lock_and_verify_worker_lease(
                db,
                lease=command.lease,
                authorized_statuses=frozenset({JobStatus.CANCEL_REQUESTED.value}),
                require_within_execution_deadline=False,
            )
            previous_status = job.status
            validate_job_transition(previous_status, JobStatus.CANCELLED.value)

            finished_at, duration_ms = _compute_attempt_timing(
                attempt=attempt, db_now=db_now
            )
            completed_at = _compute_terminal_completed_at(job=job, db_now=finished_at)

            attempt.status = JobAttemptStatus.CANCELLED.value
            attempt.finished_at = finished_at
            attempt.duration_ms = duration_ms
            attempt.retryable = False
            attempt.result_summary = canonical_summary

            job.status = JobStatus.CANCELLED.value
            job.completed_at = completed_at
            if job.cancel_reason is None and sanitized_reason is not None:
                job.cancel_reason = sanitized_reason
            job.last_heartbeat_at = db_now
            job.updated_at = db_now
            _clear_job_lease_fields(job)
            job.version += 1

            audit = AuditLog(
                id=uuid.uuid4(),
                actor_id=job.cancel_requested_by,
                channel_id=job.channel_id,
                action="job.cancelled",
                entity_type="job",
                entity_id=job.id,
                details={
                    "job_id": str(job.id),
                    "previous_status": previous_status,
                    "reason": job.cancel_reason,
                },
                created_at=db_now,
            )
            db.add(audit)
            db.flush()

            return _to_worker_job_transition_result(job=job, attempt_id=attempt.id)
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    # -----------------------------------------------------------------------
    # PHASE 5 — Owner-Scoped Administrator Cancellation & Idempotent Manual Retry
    # -----------------------------------------------------------------------

    def cancel_job(
        self,
        db: Session,
        command: CancelJobCommand,
    ) -> CancelJobResult:
        """Owner-scoped optimistic-versioned job cancellation.

        - ``queued`` / ``retry_scheduled`` -> immediate ``cancelled`` (``job.cancelled``).
        - ``running`` -> ``cancel_requested`` (``job.cancel_requested``).
        - ``cancel_requested`` (matching version) -> idempotent no-op.
        - Terminal states -> ``InvalidJobStateTransitionError`` (409).
        """
        if command.expected_version < 1:
            raise JobValidationError("expected_version must be >= 1.")
        sanitized_reason = sanitize_cancel_reason(command.reason)

        try:
            is_pg = _is_postgresql(db)
            stmt = (
                select(Job, Channel.slug, Channel.display_name)
                .join(Channel, Channel.id == Job.channel_id)
                .where(
                    Job.id == command.job_id,
                    Channel.owner_id == command.actor.owner_id,
                )
            )
            if is_pg:
                stmt = stmt.with_for_update(of=Job)
            row = db.execute(
                stmt,
                execution_options={"populate_existing": True},
            ).one_or_none()
            if row is None:
                raise JobNotFoundError()

            job, channel_slug, channel_display_name = row

            if job.version != command.expected_version:
                raise JobVersionConflictError()

            if job.status in TERMINAL_JOB_STATUSES:
                raise InvalidJobStateTransitionError(
                    f"Cannot cancel job in terminal status '{job.status}'."
                )

            if job.status == JobStatus.CANCEL_REQUESTED.value:
                return CancelJobResult(
                    job=_to_job_summary(
                        job,
                        channel_slug=channel_slug,
                        channel_display_name=channel_display_name,
                    ),
                    already_cancel_requested=True,
                )

            db_now = _get_db_now(db, self._now_fn)
            created_at = _coerce_utc(job.created_at) or db_now
            cancel_ts = max(db_now, created_at)
            previous_status = job.status

            if previous_status in {
                JobStatus.QUEUED.value,
                JobStatus.RETRY_SCHEDULED.value,
            }:
                validate_job_transition(previous_status, JobStatus.CANCELLED.value)
                job.status = JobStatus.CANCELLED.value
                job.completed_at = _compute_terminal_completed_at(
                    job=job, db_now=cancel_ts
                )
                job.cancel_requested_at = cancel_ts
                job.cancel_requested_by = command.actor.created_by_user_id
                job.cancel_reason = sanitized_reason
                job.updated_at = db_now
                job.version += 1
                audit_action = "job.cancelled"
            elif previous_status == JobStatus.RUNNING.value:
                validate_job_transition(
                    previous_status, JobStatus.CANCEL_REQUESTED.value
                )
                job.status = JobStatus.CANCEL_REQUESTED.value
                job.cancel_requested_at = cancel_ts
                job.cancel_requested_by = command.actor.created_by_user_id
                job.cancel_reason = sanitized_reason
                job.updated_at = db_now
                job.version += 1
                audit_action = "job.cancel_requested"
            else:
                raise InvalidJobStateTransitionError(
                    f"Cannot cancel job in status '{previous_status}'."
                )

            audit = AuditLog(
                id=uuid.uuid4(),
                actor_id=command.actor.created_by_user_id,
                channel_id=job.channel_id,
                action=audit_action,
                entity_type="job",
                entity_id=job.id,
                details={
                    "job_id": str(job.id),
                    "previous_status": previous_status,
                    "new_status": job.status,
                    "reason": sanitized_reason,
                },
                created_at=db_now,
            )
            db.add(audit)
            db.flush()

            return CancelJobResult(
                job=_to_job_summary(
                    job,
                    channel_slug=channel_slug,
                    channel_display_name=channel_display_name,
                ),
                already_cancel_requested=False,
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    def retry_job(
        self,
        db: Session,
        command: RetryJobCommand,
    ) -> RetryJobResult:
        """Idempotently create a new logical queued child job from a terminal failed/cancelled job.

        Preserves strict global lock acquisition order to prevent deadlocks:
        ``GLOBAL_QUEUE_ENQUEUE_LOCK_KEY`` -> ``channels FOR UPDATE`` -> ``jobs FOR UPDATE``.
        """
        if command.expected_version < 1:
            raise JobValidationError("expected_version must be >= 1.")
        explicit_idem_key: str | None = None
        if command.idempotency_key is not None:
            explicit_idem_key = validate_idempotency_key(command.idempotency_key)

        try:
            is_pg = _is_postgresql(db)

            # Lightweight read-only lookup to resolve owning channel_id before locking
            # in deterministic global order (advisory -> channel -> original job).
            channel_id = db.execute(
                select(Job.channel_id)
                .join(Channel, Channel.id == Job.channel_id)
                .where(
                    Job.id == command.job_id,
                    Channel.owner_id == command.actor.owner_id,
                )
            ).scalar_one_or_none()
            if channel_id is None:
                raise JobNotFoundError()

            if is_pg:
                db.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_key)"),
                    {"lock_key": GLOBAL_QUEUE_ENQUEUE_LOCK_KEY},
                )

            channel_stmt = select(Channel).where(
                Channel.id == channel_id,
                Channel.owner_id == command.actor.owner_id,
            )
            if is_pg:
                channel_stmt = channel_stmt.with_for_update()
            channel = db.execute(
                channel_stmt,
                execution_options={"populate_existing": True},
            ).scalar_one_or_none()
            if channel is None:
                raise JobNotFoundError()

            if channel.status == ChannelStatus.ARCHIVED.value:
                raise JobChannelArchivedError()

            orig_stmt = select(Job).where(
                Job.id == command.job_id,
                Job.channel_id == channel.id,
            )
            if is_pg:
                orig_stmt = orig_stmt.with_for_update()
            original = db.execute(
                orig_stmt,
                execution_options={"populate_existing": True},
            ).scalar_one_or_none()
            if original is None:
                raise JobNotFoundError()

            if original.version != command.expected_version:
                raise JobVersionConflictError()

            if original.status not in RETRYABLE_ORIGINAL_STATUSES:
                raise InvalidJobStateTransitionError(
                    f"Only failed or cancelled jobs can be retried; current status is '{original.status}'."
                )

            # Validate job_type allowlist, production mock lockout, and payload integrity.
            spec, canonical_payload = self._registry.validate_for_enqueue(
                job_type=original.job_type,
                raw_payload=dict(original.input_payload),
                max_attempts=original.max_attempts,
                timeout_seconds=original.timeout_seconds,
                policy=self._policy,
            )

            idempotency_key = (
                explicit_idem_key
                if explicit_idem_key is not None
                else validate_idempotency_key(f"retry:{original.id}:v{original.version}")
            )
            fingerprint = compute_request_fingerprint(
                channel_id=channel.id,
                job_type=spec.job_type,
                canonical_input_payload=canonical_payload,
                retried_from_job_id=original.id,
                priority=original.priority,
                max_attempts=original.max_attempts,
                timeout_seconds=original.timeout_seconds,
                scheduled_for=None,
                expires_at=None,
            )

            # Resolve exact idempotency replay BEFORE active-child / capacity checks.
            existing_by_key = db.execute(
                select(Job).where(
                    Job.channel_id == channel.id,
                    Job.idempotency_key == idempotency_key,
                )
            ).scalar_one_or_none()
            if existing_by_key is not None:
                if hmac.compare_digest(existing_by_key.request_fingerprint, fingerprint):
                    return RetryJobResult(
                        job=_to_job_summary(
                            existing_by_key,
                            channel_slug=channel.slug,
                            channel_display_name=channel.display_name,
                        ),
                        idempotent_replay=True,
                    )
                raise JobIdempotencyConflictError()

            # Block spawning parallel active retries with different idempotency keys.
            existing_active_child_id = db.execute(
                select(Job.id)
                .where(
                    Job.channel_id == channel.id,
                    Job.retried_from_job_id == original.id,
                    Job.status.in_(_NON_TERMINAL_JOB_STATUSES),
                )
                .limit(1)
            ).scalar_one_or_none()
            if existing_active_child_id is not None:
                raise ActiveRetryAlreadyExistsError(
                    details={"existing_retry_job_id": str(existing_active_child_id)}
                )

            db_now = _get_db_now(db, self._now_fn)

            # Enforce per-channel and global queued capacity caps + quota hook.
            channel_queued_count = int(
                db.execute(
                    select(func.count(Job.id)).where(
                        Job.channel_id == channel.id,
                        Job.status.in_(QUEUED_CAPACITY_STATUSES),
                    )
                ).scalar_one()
            )
            if channel_queued_count >= self._policy.max_queued_per_channel:
                raise ChannelQueueLimitReachedError(
                    details={
                        "channel_id": str(channel.id),
                        "limit": self._policy.max_queued_per_channel,
                    }
                )

            global_queued_count = int(
                db.execute(
                    select(func.count(Job.id)).where(
                        Job.status.in_(QUEUED_CAPACITY_STATUSES)
                    )
                ).scalar_one()
            )
            if global_queued_count >= self._policy.max_queued_global:
                raise GlobalQueueCapacityExceededError(
                    details={"limit": self._policy.max_queued_global}
                )

            channel_settings = db.execute(
                select(ChannelSettings).where(ChannelSettings.channel_id == channel.id)
            ).scalar_one_or_none()
            self._quota_policy.check_enqueue_allowed(
                db,
                channel=channel,
                settings=channel_settings,
                job_spec=spec,
                now_utc=db_now,
            )

            child_id = uuid.uuid4()
            child = Job(
                id=child_id,
                channel_id=channel.id,
                created_by_user_id=command.actor.created_by_user_id,
                retried_from_job_id=original.id,
                job_type=spec.job_type,
                status=JobStatus.QUEUED.value,
                priority=original.priority,
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
                input_payload=canonical_payload,
                result_payload=None,
                progress_percent=0,
                progress_message=None,
                scheduled_for=db_now,
                expires_at=None,
                attempt_count=0,
                max_attempts=original.max_attempts,
                timeout_seconds=original.timeout_seconds,
                created_at=db_now,
                updated_at=db_now,
                version=1,
            )
            audit = AuditLog(
                id=uuid.uuid4(),
                actor_id=command.actor.created_by_user_id,
                channel_id=channel.id,
                action="job.retried",
                entity_type="job",
                entity_id=child_id,
                details={
                    "job_id": str(child_id),
                    "retried_from_job_id": str(original.id),
                    "job_type": spec.job_type,
                    "is_simulated": spec.is_simulated,
                },
                created_at=db_now,
            )

            try:
                with db.begin_nested():
                    db.add(child)
                    db.add(audit)
                    db.flush()
            except IntegrityError as exc:
                if _is_idempotency_unique_violation(exc):
                    winner = db.execute(
                        select(Job).where(
                            Job.channel_id == channel.id,
                            Job.idempotency_key == idempotency_key,
                        )
                    ).scalar_one_or_none()
                    if winner is not None:
                        if hmac.compare_digest(winner.request_fingerprint, fingerprint):
                            return RetryJobResult(
                                job=_to_job_summary(
                                    winner,
                                    channel_slug=channel.slug,
                                    channel_display_name=channel.display_name,
                                ),
                                idempotent_replay=True,
                            )
                        raise JobIdempotencyConflictError() from None
                raise JobQueueStorageUnavailableError() from None

            return RetryJobResult(
                job=_to_job_summary(
                    child,
                    channel_slug=channel.slug,
                    channel_display_name=channel.display_name,
                ),
                idempotent_replay=False,
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    # -----------------------------------------------------------------------
    # PHASE 6 — Bounded Crash Recovery & Overdue Expiration Sweeps
    # -----------------------------------------------------------------------

    def recover_stale_leases(
        self,
        db: Session,
        *,
        limit: int = 20,
    ) -> RecoverStaleLeasesResult:
        """Reclaim a bounded batch of expired ``running`` or ``cancel_requested`` job leases.

        Uses ``FOR UPDATE SKIP LOCKED`` so concurrent recovery sweeps never process
        the same job twice. Evaluates fresh post-lock ``clock_timestamp()`` per job.
        """
        if not (1 <= limit <= 200):
            raise JobValidationError("limit must be between 1 and 200.")

        try:
            is_pg = _is_postgresql(db)
            scan_now = _get_db_now(db, self._now_fn)

            stmt = (
                select(Job)
                .where(
                    Job.status.in_(tuple(ACTIVE_LEASED_JOB_STATUSES)),
                    or_(
                        Job.lease_expires_at <= scan_now,
                        Job.execution_deadline_at <= scan_now,
                    ),
                )
                .order_by(Job.lease_expires_at.asc(), Job.id.asc())
                .limit(limit)
            )
            if is_pg:
                stmt = stmt.with_for_update(skip_locked=True)

            locked_jobs = (
                db.execute(stmt, execution_options={"populate_existing": True})
                .scalars()
                .all()
            )
            recovered: list[RecoveredLeaseItem] = []

            for job in locked_jobs:
                db_now = _get_db_now(db, self._now_fn)
                lease_expires = _coerce_utc(job.lease_expires_at)
                exec_deadline = _coerce_utc(job.execution_deadline_at)

                # Revalidate under row lock against fresh post-lock db_now.
                is_lease_expired = lease_expires is not None and lease_expires <= db_now
                is_deadline_reached = (
                    exec_deadline is not None and exec_deadline <= db_now
                )
                if job.status not in ACTIVE_LEASED_JOB_STATUSES or not (
                    is_lease_expired or is_deadline_reached
                ):
                    continue

                previous_status = job.status

                # Lock matching running attempt row (if present).
                attempt_stmt = select(JobAttempt).where(
                    JobAttempt.job_id == job.id,
                    JobAttempt.channel_id == job.channel_id,
                    JobAttempt.status == JobAttemptStatus.RUNNING.value,
                )
                if is_pg:
                    attempt_stmt = attempt_stmt.with_for_update()
                attempt = db.execute(
                    attempt_stmt,
                    execution_options={"populate_existing": True},
                ).scalar_one_or_none()

                hit_hard_timeout = (
                    is_deadline_reached
                    and lease_expires is not None
                    and exec_deadline is not None
                    and lease_expires >= exec_deadline
                )

                if previous_status == JobStatus.CANCEL_REQUESTED.value:
                    attempt_outcome = JobAttemptStatus.LEASE_EXPIRED.value
                    target_status = JobStatus.CANCELLED.value
                    error_code = "lease_expired_during_cancel"
                    error_message = "Worker lease expired before cooperative cancellation completed."
                else:
                    attempt_outcome = (
                        JobAttemptStatus.TIMED_OUT.value
                        if hit_hard_timeout
                        else JobAttemptStatus.LEASE_EXPIRED.value
                    )
                    error_code = (
                        "execution_timeout" if hit_hard_timeout else "worker_lease_expired"
                    )
                    error_message = (
                        "Job execution exceeded its configured timeout deadline."
                        if hit_hard_timeout
                        else "Worker lease expired before heartbeat renewal or completion."
                    )

                    if job.attempt_count < job.max_attempts:
                        delay_seconds = self._policy.retry_backoff.compute_delay_seconds(
                            attempt_number=max(1, job.attempt_count),
                            jitter_fn=self._jitter_fn,
                        )
                        next_scheduled_for = db_now + timedelta(seconds=delay_seconds)
                        job_expires = _coerce_utc(job.expires_at)
                        if job_expires is None or next_scheduled_for < job_expires:
                            target_status = JobStatus.RETRY_SCHEDULED.value
                            job.scheduled_for = next_scheduled_for
                        else:
                            target_status = JobStatus.FAILED.value
                            error_message = (
                                f"{error_message} (retry window exceeds job expiration)"
                            )
                    else:
                        target_status = JobStatus.FAILED.value

                validate_job_transition(previous_status, target_status)

                previous_worker_name: str | None = None
                attempt_id: uuid.UUID
                finished_at = db_now
                if attempt is not None:
                    finished_at, duration_ms = _compute_attempt_timing(
                        attempt=attempt, db_now=db_now
                    )
                    attempt.status = attempt_outcome
                    attempt.finished_at = finished_at
                    attempt.duration_ms = duration_ms
                    attempt.error_code = error_code
                    attempt.error_message = sanitize_error_message(error_message)
                    attempt.retryable = target_status == JobStatus.RETRY_SCHEDULED.value
                    previous_worker_name = attempt.worker_name
                    attempt_id = attempt.id
                else:
                    attempt_id = uuid.UUID(int=0)

                job.status = target_status
                job.last_error_code = error_code
                job.last_error_message = sanitize_error_message(error_message)
                job.updated_at = db_now
                _clear_job_lease_fields(job)
                job.version += 1

                if target_status == JobStatus.CANCELLED.value:
                    job.completed_at = _compute_terminal_completed_at(
                        job=job, db_now=finished_at
                    )
                    if job.cancel_reason is None:
                        job.cancel_reason = error_code
                elif target_status == JobStatus.FAILED.value:
                    job.completed_at = _compute_terminal_completed_at(
                        job=job, db_now=finished_at
                    )

                audit = AuditLog(
                    id=uuid.uuid4(),
                    actor_id=None,
                    channel_id=job.channel_id,
                    action="job.lease_recovered",
                    entity_type="job",
                    entity_id=job.id,
                    details={
                        "job_id": str(job.id),
                        "attempt_number": job.attempt_count,
                        "previous_status": previous_status,
                        "outcome_status": target_status,
                        "attempt_outcome": attempt_outcome,
                        "previous_worker_name": previous_worker_name,
                    },
                    created_at=db_now,
                )
                db.add(audit)
                recovered.append(
                    RecoveredLeaseItem(
                        job_id=job.id,
                        attempt_id=attempt_id,
                        previous_status=previous_status,
                        new_status=target_status,
                        attempt_outcome=attempt_outcome,
                    )
                )

            db.flush()
            return RecoverStaleLeasesResult(
                recovered_count=len(recovered),
                items=tuple(recovered),
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    def expire_overdue_jobs(
        self,
        db: Session,
        *,
        limit: int = 50,
    ) -> ExpireOverdueJobsResult:
        """Cancel a bounded batch of unclaimed ``queued``/``retry_scheduled`` jobs past ``expires_at``."""
        if not (1 <= limit <= 500):
            raise JobValidationError("limit must be between 1 and 500.")

        try:
            is_pg = _is_postgresql(db)
            scan_now = _get_db_now(db, self._now_fn)

            stmt = (
                select(Job)
                .where(
                    Job.status.in_(QUEUED_CAPACITY_STATUSES),
                    Job.expires_at.is_not(None),
                    Job.expires_at <= scan_now,
                )
                .order_by(Job.expires_at.asc(), Job.id.asc())
                .limit(limit)
            )
            if is_pg:
                stmt = stmt.with_for_update(skip_locked=True)

            locked_jobs = (
                db.execute(stmt, execution_options={"populate_existing": True})
                .scalars()
                .all()
            )
            expired_ids: list[uuid.UUID] = []

            for job in locked_jobs:
                db_now = _get_db_now(db, self._now_fn)
                job_expires = _coerce_utc(job.expires_at)
                if (
                    job.status not in QUEUED_CAPACITY_STATUSES
                    or job_expires is None
                    or job_expires > db_now
                ):
                    continue

                previous_status = job.status
                validate_job_transition(previous_status, JobStatus.CANCELLED.value)

                created_at = _coerce_utc(job.created_at) or db_now
                cancel_ts = max(db_now, created_at)

                job.status = JobStatus.CANCELLED.value
                job.completed_at = _compute_terminal_completed_at(
                    job=job, db_now=cancel_ts
                )
                job.cancel_requested_at = cancel_ts
                job.cancel_requested_by = None
                job.cancel_reason = JOB_EXPIRED_CANCEL_REASON
                job.updated_at = db_now
                job.version += 1

                db.add(
                    AuditLog(
                        id=uuid.uuid4(),
                        actor_id=None,
                        channel_id=job.channel_id,
                        action="job.cancelled",
                        entity_type="job",
                        entity_id=job.id,
                        details={
                            "job_id": str(job.id),
                            "previous_status": previous_status,
                            "reason": JOB_EXPIRED_CANCEL_REASON,
                        },
                        created_at=db_now,
                    )
                )
                expired_ids.append(job.id)

            db.flush()
            return ExpireOverdueJobsResult(
                expired_count=len(expired_ids),
                expired_job_ids=tuple(expired_ids),
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    # -----------------------------------------------------------------------
    # PHASE 7 — Channel Archival Atomic Job Cancellation Hook
    # -----------------------------------------------------------------------

    def cancel_channel_jobs_on_archive(
        self,
        db: Session,
        *,
        channel_id: uuid.UUID,
        actor_id: uuid.UUID | None,
        now_utc: datetime | None = None,
    ) -> ChannelArchiveJobsResult:
        """Atomically cancel queued/retry jobs and flag running jobs ``cancel_requested``.

        MUST be invoked inside ``transition_channel_lifecycle(..., action='archive')``
        after acquiring ``channels FOR UPDATE``, ``channel_settings FOR UPDATE``,
        and ``pg_advisory_xact_lock(channel_claim_lock_key(channel_id))``.
        """
        try:
            is_pg = _is_postgresql(db)
            stmt = (
                select(Job)
                .where(
                    Job.channel_id == channel_id,
                    Job.status.in_(_ARCHIVE_AFFECTED_JOB_STATUSES),
                )
                .order_by(Job.id.asc())
            )
            if is_pg:
                stmt = stmt.with_for_update()

            locked_jobs = (
                db.execute(stmt, execution_options={"populate_existing": True})
                .scalars()
                .all()
            )
            if not locked_jobs:
                return ChannelArchiveJobsResult(
                    cancelled_queued_count=0,
                    cancel_requested_running_count=0,
                )

            db_now = (
                now_utc.astimezone(UTC)
                if now_utc is not None
                else _get_db_now(db, self._now_fn)
            )
            cancelled_count = 0
            cancel_requested_count = 0

            for job in locked_jobs:
                previous_status = job.status
                created_at = _coerce_utc(job.created_at) or db_now
                cancel_ts = max(db_now, created_at)

                if previous_status in {
                    JobStatus.QUEUED.value,
                    JobStatus.RETRY_SCHEDULED.value,
                }:
                    validate_job_transition(previous_status, JobStatus.CANCELLED.value)
                    job.status = JobStatus.CANCELLED.value
                    job.completed_at = _compute_terminal_completed_at(
                        job=job, db_now=cancel_ts
                    )
                    job.cancel_requested_at = cancel_ts
                    job.cancel_requested_by = actor_id
                    job.cancel_reason = CHANNEL_ARCHIVED_CANCEL_REASON
                    job.updated_at = db_now
                    job.version += 1
                    audit_action = "job.cancelled"
                    cancelled_count += 1
                elif previous_status == JobStatus.RUNNING.value:
                    validate_job_transition(
                        previous_status, JobStatus.CANCEL_REQUESTED.value
                    )
                    job.status = JobStatus.CANCEL_REQUESTED.value
                    job.cancel_requested_at = cancel_ts
                    job.cancel_requested_by = actor_id
                    job.cancel_reason = CHANNEL_ARCHIVED_CANCEL_REASON
                    job.updated_at = db_now
                    job.version += 1
                    audit_action = "job.cancel_requested"
                    cancel_requested_count += 1
                else:
                    continue

                db.add(
                    AuditLog(
                        id=uuid.uuid4(),
                        actor_id=actor_id,
                        channel_id=channel_id,
                        action=audit_action,
                        entity_type="job",
                        entity_id=job.id,
                        details={
                            "job_id": str(job.id),
                            "previous_status": previous_status,
                            "new_status": job.status,
                            "reason": CHANNEL_ARCHIVED_CANCEL_REASON,
                        },
                        created_at=db_now,
                    )
                )

            db.flush()
            return ChannelArchiveJobsResult(
                cancelled_queued_count=cancelled_count,
                cancel_requested_running_count=cancel_requested_count,
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    # -----------------------------------------------------------------------
    # PHASE 8 — Explicit Opt-In Safe Leaf-First Retention Cleanup Helpers
    # -----------------------------------------------------------------------

    def purge_expired_terminal_jobs(
        self,
        db: Session,
        *,
        retention_days: int = 30,
        batch_size: int = 100,
    ) -> PurgeTerminalJobsResult:
        """Explicit opt-in leaf-first cleanup of old terminal jobs and their attempts.

        Safety invariants:
        - NEVER scheduled automatically.
        - Selects only terminal jobs (``completed``, ``failed``, ``cancelled``) older
          than ``retention_days`` that have NO referencing child in ``retried_from_job_id``
          (preserving active and recent retry chains automatically).
        - Locks leaf rows with ``FOR UPDATE SKIP LOCKED`` so concurrent manual retries
          never race destructively with deletion.
        - Atomically detaches ``content_ideas.source_job_id = NULL`` (preserving all
          editorial ideas and respecting composite ``fk_content_ideas_channel_source_job
          ON DELETE RESTRICT``) BEFORE deleting ``job_attempts`` and leaf ``jobs`` rows
          inside the caller's single transaction.
        - Leaves ``api_usage`` historical quota rows intact (nullable ``job_id`` and
          ``job_attempt_id`` automatically become ``NULL`` via ``ON DELETE SET NULL``).
        - NEVER deletes ``content_ideas``, ``api_usage``, or ``audit_logs``.
        """
        if not (1 <= retention_days <= 3650):
            raise JobValidationError("retention_days must be between 1 and 3650.")
        if not (1 <= batch_size <= 500):
            raise JobValidationError("batch_size must be between 1 and 500.")

        try:
            is_pg = _is_postgresql(db)
            db_now = _get_db_now(db, self._now_fn)
            cutoff = db_now - timedelta(days=retention_days)

            child_job = aliased(Job)
            has_child_retry = (
                select(child_job.id)
                .where(
                    child_job.channel_id == Job.channel_id,
                    child_job.retried_from_job_id == Job.id,
                )
                .exists()
            )

            leaf_stmt = (
                select(Job.id, Job.channel_id)
                .where(
                    Job.status.in_(tuple(TERMINAL_JOB_STATUSES)),
                    Job.completed_at.is_not(None),
                    Job.completed_at < cutoff,
                    ~has_child_retry,
                )
                .order_by(Job.completed_at.asc(), Job.id.asc())
                .limit(batch_size)
            )
            if is_pg:
                leaf_stmt = leaf_stmt.with_for_update(skip_locked=True)

            leaf_rows = list(db.execute(leaf_stmt).all())
            if not leaf_rows:
                return PurgeTerminalJobsResult(
                    deleted_attempts_count=0,
                    deleted_jobs_count=0,
                )

            leaf_ids = [row[0] for row in leaf_rows]
            # Re-verify no child retry appeared on any locked leaf before deletion.
            referenced_parent_ids = set(
                db.execute(
                    select(Job.retried_from_job_id).where(
                        Job.retried_from_job_id.in_(leaf_ids)
                    )
                )
                .scalars()
                .all()
            )
            deletable_rows = [
                (jid, cid) for jid, cid in leaf_rows if jid not in referenced_parent_ids
            ]
            if not deletable_rows:
                return PurgeTerminalJobsResult(
                    deleted_attempts_count=0,
                    deleted_jobs_count=0,
                )

            deletable_ids = [jid for jid, _ in deletable_rows]
            deletable_channel_ids = list({cid for _, cid in deletable_rows})

            # Detach content_ideas job lineage inside the same transaction so
            # composite fk_content_ideas_channel_source_job (ON DELETE RESTRICT)
            # succeeds while preserving all editorial content ideas. Scoping by
            # both channel_id and source_job_id lets PostgreSQL use
            # ix_content_ideas_channel_source_job directly.
            detached_ideas = db.execute(
                update(ContentIdea)
                .where(
                    ContentIdea.channel_id.in_(deletable_channel_ids),
                    ContentIdea.source_job_id.in_(deletable_ids),
                    ContentIdea.source_job_id.is_not(None),
                )
                .values(source_job_id=None, updated_at=db_now)
            )
            # Delete child job_attempts first to satisfy ON DELETE RESTRICT cleanly.
            attempts_del = db.execute(
                delete(JobAttempt).where(JobAttempt.job_id.in_(deletable_ids))
            )
            jobs_del = db.execute(delete(Job).where(Job.id.in_(deletable_ids)))
            db.flush()

            return PurgeTerminalJobsResult(
                deleted_attempts_count=int(attempts_del.rowcount or 0),
                deleted_jobs_count=int(jobs_del.rowcount or 0),
                detached_ideas_count=int(detached_ideas.rowcount or 0),
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    def purge_stale_worker_heartbeats(
        self,
        db: Session,
        *,
        stale_days: int = 7,
        batch_size: int = 100,
    ) -> PurgeWorkerHeartbeatsResult:
        """Explicit opt-in cleanup of old ``worker_heartbeats`` with ``current_job_id IS NULL``."""
        if not (1 <= stale_days <= 3650):
            raise JobValidationError("stale_days must be between 1 and 3650.")
        if not (1 <= batch_size <= 500):
            raise JobValidationError("batch_size must be between 1 and 500.")

        try:
            is_pg = _is_postgresql(db)
            db_now = _get_db_now(db, self._now_fn)
            cutoff = db_now - timedelta(days=stale_days)

            stmt = (
                select(WorkerHeartbeat.worker_id)
                .where(
                    WorkerHeartbeat.current_job_id.is_(None),
                    WorkerHeartbeat.last_heartbeat_at < cutoff,
                )
                .order_by(
                    WorkerHeartbeat.last_heartbeat_at.asc(),
                    WorkerHeartbeat.worker_id.asc(),
                )
                .limit(batch_size)
            )
            if is_pg:
                stmt = stmt.with_for_update(skip_locked=True)

            worker_ids = list(db.execute(stmt).scalars().all())
            if not worker_ids:
                return PurgeWorkerHeartbeatsResult(deleted_heartbeats_count=0)

            res = db.execute(
                delete(WorkerHeartbeat).where(
                    WorkerHeartbeat.worker_id.in_(worker_ids),
                    WorkerHeartbeat.current_job_id.is_(None),
                )
            )
            db.flush()
            return PurgeWorkerHeartbeatsResult(
                deleted_heartbeats_count=int(res.rowcount or 0)
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None


def cancel_channel_jobs_on_archive(
    db: Session,
    *,
    channel_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    now_utc: datetime | None = None,
) -> ChannelArchiveJobsResult:
    """Module-level convenience wrapper used by ``transition_channel_lifecycle``."""
    return JobLifecycleService().cancel_channel_jobs_on_archive(
        db,
        channel_id=channel_id,
        actor_id=actor_id,
        now_utc=now_utc,
    )
