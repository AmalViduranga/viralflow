"""FastAPI-independent PostgreSQL job queue repository and atomic claiming engine.

Transaction & Lock-Ordering Contract (VF-037 / VF-039):
- Callers (FastAPI routes or future worker loops) own explicit ``Session``
  commits and rollbacks. Repository methods NEVER call ``db.commit()`` so
  multi-step workflows remain atomic and callers cannot begin executing a
  claimed job before its claim transaction commits.
- Deterministic lock acquisition order across the backend prevents deadlocks:
    1. ``GLOBAL_QUEUE_ENQUEUE_LOCK_KEY`` (transaction-scoped advisory lock,
       enqueue only)
    2. ``channels`` row (``FOR UPDATE``, enqueue and channel lifecycle)
    3. ``channel_settings`` row (``FOR UPDATE``, channel lifecycle)
    4. ``channel_claim_lock_key(channel_id)`` (transaction-scoped advisory lock:
       blocking in ``pause``/``archive``, non-blocking ``pg_try_advisory_xact_lock``
       in ``claim_next_job``)
    5. ``jobs`` row (non-blocking ``FOR UPDATE SKIP LOCKED`` in ``claim_next_job``)
    6. ``job_attempts`` insert (``claim_next_job``)
    7. ``audit_logs`` insert (``enqueue_job``)
- Because ``claim_next_job`` never locks ``channels`` rows and acquires both the
  per-channel advisory lock and ``jobs`` row lock non-blockingly, it cannot
  deadlock with channel lifecycle transitions or enqueue operations, and preserves
  least-privilege read-only ``SELECT`` access on ``channels`` for the future
  dedicated ``ai-worker`` PostgreSQL role.
- All time-sensitive eligibility and lease/deadline decisions evaluate
  authoritative post-lock PostgreSQL ``clock_timestamp()`` (not transaction-start
  ``now()``) unless an explicit test clock ``now_fn`` is injected.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import uuid

from sqlalchemy import func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.jobs.contracts import (
    ClaimedJob,
    ClaimJobCommand,
    EnqueueJobCommand,
    EnqueueJobResult,
    JobAttemptSummary,
    JobDetail,
    JobListFilters,
    JobListResult,
    JobSummary,
    MAX_LEASE_SECONDS,
    MIN_LEASE_SECONDS,
    QueueCountsSummary,
    QueuePolicyConfig,
    UpsertWorkerHeartbeatCommand,
    WorkerFleetSummary,
    WorkerHeartbeatSummary,
    ensure_utc_datetime,
)
from app.jobs.exceptions import (
    ChannelQueueLimitReachedError,
    GlobalQueueCapacityExceededError,
    InvalidClaimRequestError,
    JobChannelArchivedError,
    JobChannelNotFoundError,
    JobIdempotencyConflictError,
    JobNotFoundError,
    JobQueueError,
    JobQueueStorageUnavailableError,
    JobValidationError,
)
from app.jobs.policies import (
    ChannelGenerationQuotaPolicy,
    DEFAULT_JOB_TYPE_REGISTRY,
    JobTypeRegistry,
    Milestone05NoopQuotaPolicy,
    compute_request_fingerprint,
    evaluate_worker_liveness,
    is_mock_job_type,
    validate_and_canonicalize_json_object,
    validate_idempotency_key,
    validate_worker_identity,
)
from app.models.audit_log import AuditLog
from app.models.channel import Channel, ChannelStatus
from app.models.channel_settings import ChannelSettings
from app.models.job import ACTIVE_JOB_STATUSES, JOB_TYPE_REGEX, Job, JobStatus
from app.models.job_attempt import JobAttempt, JobAttemptStatus
from app.models.worker_heartbeat import (
    WORKER_RUNTIME_METADATA_APP_MAX_BYTES,
    WORKER_RUNTIME_METADATA_DB_TEXT_MAX_BYTES,
    WorkerHeartbeat,
    WorkerStatus,
)

# Transaction-scoped PostgreSQL advisory lock key for global enqueue capacity checks.
# Never use session-scoped advisory locks on pooled connections.
GLOBAL_QUEUE_ENQUEUE_LOCK_KEY: int = 0x5646_0001_0000_0001

QUEUED_CAPACITY_STATUSES: tuple[str, ...] = (
    JobStatus.QUEUED.value,
    JobStatus.RETRY_SCHEDULED.value,
)
ACTIVE_CAPACITY_STATUSES: tuple[str, ...] = tuple(sorted(ACTIVE_JOB_STATUSES))

_CLAIM_CANDIDATE_BATCH_SIZE = 50
_MAX_CLAIM_SCAN_ROUNDS = 10


def channel_claim_lock_key(channel_id: uuid.UUID) -> int:
    """Derive a deterministic signed 64-bit PostgreSQL advisory lock key per channel.

    Shared between ``JobQueueRepository.claim_next_job`` (non-blocking
    ``pg_try_advisory_xact_lock``) and ``transition_channel_lifecycle``
    (blocking ``pg_advisory_xact_lock`` on ``pause``/``archive``) to serialize
    concurrent claims against channel pause/archive transitions and enforce
    per-channel active-job caps atomically without requiring ``UPDATE``
    privileges on ``channels`` for the worker role.
    """
    digest = hashlib.sha256(b"viralflow:channel_claim_v1:" + channel_id.bytes).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


def _is_postgresql(db: Session) -> bool:
    return db.bind is not None and db.bind.dialect.name == "postgresql"


def _get_db_now(
    db: Session,
    now_fn: Callable[[], datetime] | None,
) -> datetime:
    """Return authoritative post-lock PostgreSQL clock_timestamp() or injected UTC clock."""
    if now_fn is not None:
        return ensure_utc_datetime(now_fn(), field_name="now")
    if _is_postgresql(db):
        ts = db.execute(text("SELECT clock_timestamp()")).scalar_one()
        assert isinstance(ts, datetime)
        return ensure_utc_datetime(ts, field_name="clock_timestamp")
    return datetime.now(UTC)


def _coerce_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _is_idempotency_unique_violation(exc: IntegrityError) -> bool:
    orig = exc.orig
    sqlstate = getattr(orig, "sqlstate", None)
    diag = getattr(orig, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None) if diag is not None else None
    if sqlstate == "23505" and constraint_name == "uq_jobs_channel_id_idempotency_key":
        return True
    err_text = str(orig).lower()
    return (
        "uq_jobs_channel_id_idempotency_key" in err_text
        or "unique constraint failed: jobs.channel_id, jobs.idempotency_key" in err_text
    )


def _to_job_summary(
    job: Job,
    *,
    channel_slug: str,
    channel_display_name: str,
) -> JobSummary:
    """Project a Job ORM instance to a sanitized admin-facing JobSummary."""
    return JobSummary(
        id=job.id,
        channel_id=job.channel_id,
        channel_slug=channel_slug,
        channel_display_name=channel_display_name,
        job_type=job.job_type,
        is_simulated=is_mock_job_type(job.job_type),
        status=job.status,
        priority=job.priority,
        progress_percent=job.progress_percent,
        progress_message=job.progress_message,
        attempt_count=job.attempt_count,
        max_attempts=job.max_attempts,
        timeout_seconds=job.timeout_seconds,
        scheduled_for=_coerce_utc(job.scheduled_for) or datetime.now(UTC),
        expires_at=_coerce_utc(job.expires_at),
        started_at=_coerce_utc(job.started_at),
        completed_at=_coerce_utc(job.completed_at),
        last_heartbeat_at=_coerce_utc(job.last_heartbeat_at),
        last_error_code=job.last_error_code,
        last_error_message=job.last_error_message,
        cancel_requested_at=_coerce_utc(job.cancel_requested_at),
        cancel_reason=job.cancel_reason,
        retried_from_job_id=job.retried_from_job_id,
        created_at=_coerce_utc(job.created_at) or datetime.now(UTC),
        updated_at=_coerce_utc(job.updated_at) or datetime.now(UTC),
        version=job.version,
        idempotency_key=job.idempotency_key,
        execution_deadline_at=_coerce_utc(job.execution_deadline_at),
    )


def _to_attempt_summary(attempt: JobAttempt) -> JobAttemptSummary:
    """Project a JobAttempt ORM instance omitting lease_token and raw worker_id."""
    started_at = _coerce_utc(attempt.started_at) or datetime.now(UTC)
    return JobAttemptSummary(
        id=attempt.id,
        attempt_number=attempt.attempt_number,
        worker_name=attempt.worker_name,
        status=attempt.status,
        started_at=started_at,
        finished_at=_coerce_utc(attempt.finished_at),
        duration_ms=attempt.duration_ms,
        error_code=attempt.error_code,
        error_message=attempt.error_message,
        retryable=attempt.retryable,
        result_summary=dict(attempt.result_summary)
        if attempt.result_summary is not None
        else None,
        created_at=_coerce_utc(attempt.created_at) or started_at,
    )


def _channel_status_warning(channel_status: str) -> str | None:
    if channel_status == ChannelStatus.DRAFT.value:
        return (
            "Channel is currently in draft status; job is queued and will not "
            "be claimed until the channel is activated."
        )
    if channel_status == ChannelStatus.PAUSED.value:
        return (
            "Channel is currently paused; job is queued and will not be claimed "
            "until the channel is resumed to active status."
        )
    return None


class JobQueueRepository:
    """PostgreSQL-backed background job queue repository (VF-039).

    Scope: validated enqueueing, deterministic request-fingerprint idempotency,
    atomic capacity enforcement, ``FOR UPDATE SKIP LOCKED`` claiming with
    priority aging and per-channel fairness, and strict owner-scoped reads.
    """

    def __init__(
        self,
        *,
        policy: QueuePolicyConfig | None = None,
        registry: JobTypeRegistry | None = None,
        quota_policy: ChannelGenerationQuotaPolicy | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._policy = policy or QueuePolicyConfig()
        self._registry = registry or DEFAULT_JOB_TYPE_REGISTRY
        self._quota_policy = quota_policy or Milestone05NoopQuotaPolicy()
        self._now_fn = now_fn

    @property
    def policy(self) -> QueuePolicyConfig:
        return self._policy

    def enqueue_job(
        self,
        db: Session,
        command: EnqueueJobCommand,
    ) -> EnqueueJobResult:
        """Atomically validate, deduplicate, capacity-check, enqueue, and audit a job.

        Caller owns ``db.commit()`` / ``db.rollback()``.
        """
        # 1. Pure validation BEFORE acquiring any database lock.
        if not (1 <= command.priority <= 100):
            raise JobValidationError("priority must be between 1 and 100.")
        if not (1 <= command.max_attempts <= 10):
            raise JobValidationError("max_attempts must be between 1 and 10.")
        if not (5 <= command.timeout_seconds <= 3600):
            raise JobValidationError("timeout_seconds must be between 5 and 3600.")

        idempotency_key = validate_idempotency_key(command.idempotency_key)

        explicit_scheduled_for: datetime | None = None
        if command.scheduled_for is not None:
            try:
                explicit_scheduled_for = ensure_utc_datetime(
                    command.scheduled_for, field_name="scheduled_for"
                )
            except ValueError as exc:
                raise JobValidationError(str(exc)) from None

        explicit_expires_at: datetime | None = None
        if command.expires_at is not None:
            try:
                explicit_expires_at = ensure_utc_datetime(
                    command.expires_at, field_name="expires_at"
                )
            except ValueError as exc:
                raise JobValidationError(str(exc)) from None

        if (
            explicit_scheduled_for is not None
            and explicit_expires_at is not None
            and explicit_expires_at <= explicit_scheduled_for
        ):
            raise JobValidationError("expires_at must be later than scheduled_for.")

        spec, canonical_payload = self._registry.validate_for_enqueue(
            job_type=command.job_type,
            raw_payload=command.input_payload,
            max_attempts=command.max_attempts,
            timeout_seconds=command.timeout_seconds,
            policy=self._policy,
        )

        fingerprint = compute_request_fingerprint(
            channel_id=command.channel_id,
            job_type=spec.job_type,
            canonical_input_payload=canonical_payload,
            retried_from_job_id=None,
            priority=command.priority,
            max_attempts=command.max_attempts,
            timeout_seconds=command.timeout_seconds,
            scheduled_for=explicit_scheduled_for,
            expires_at=explicit_expires_at,
        )

        try:
            # 2. Acquire deterministic locks: global enqueue advisory lock -> channel row lock.
            if _is_postgresql(db):
                db.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_key)"),
                    {"lock_key": GLOBAL_QUEUE_ENQUEUE_LOCK_KEY},
                )

            channel_stmt = select(Channel).where(
                Channel.id == command.channel_id,
                Channel.owner_id == command.actor.owner_id,
            )
            if _is_postgresql(db):
                channel_stmt = channel_stmt.with_for_update()
            channel = db.execute(
                channel_stmt,
                execution_options={"populate_existing": True},
            ).scalar_one_or_none()
            if channel is None:
                raise JobChannelNotFoundError()

            if channel.status == ChannelStatus.ARCHIVED.value:
                raise JobChannelArchivedError()

            warning = _channel_status_warning(channel.status)

            # 3. Resolve existing (channel_id, idempotency_key) BEFORE capacity & quota checks
            # so an authorized identical replay succeeds even when the queue is at full capacity.
            existing = db.execute(
                select(Job).where(
                    Job.channel_id == channel.id,
                    Job.idempotency_key == idempotency_key,
                )
            ).scalar_one_or_none()
            if existing is not None:
                if hmac.compare_digest(existing.request_fingerprint, fingerprint):
                    return EnqueueJobResult(
                        job=_to_job_summary(
                            existing,
                            channel_slug=channel.slug,
                            channel_display_name=channel.display_name,
                        ),
                        idempotent_replay=True,
                        channel_status_warning=warning,
                    )
                raise JobIdempotencyConflictError()

            # 4. Authoritative post-lock DB timestamp & expiration check.
            db_now = _get_db_now(db, self._now_fn)
            if explicit_expires_at is not None and explicit_expires_at <= db_now:
                raise JobValidationError("expires_at must be in the future.")
            effective_scheduled_for = (
                explicit_scheduled_for if explicit_scheduled_for is not None else db_now
            )

            # 5. Atomic per-channel and global queued backlog capacity checks.
            # Note: queued + retry_scheduled (including future-scheduled and expired rows
            # awaiting future cleanup) count toward queued capacity; terminal and active
            # statuses do not.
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

            # 6. Extensible channel generation quota boundary (bypassed for mock_* jobs).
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

            # 7. Atomically insert logical job + sanitized audit event inside SAVEPOINT
            # so any unexpected unique conflict rolls back cleanly without poisoning the outer tx.
            job_id = uuid.uuid4()
            job = Job(
                id=job_id,
                channel_id=channel.id,
                created_by_user_id=command.actor.created_by_user_id,
                retried_from_job_id=None,
                job_type=spec.job_type,
                status=JobStatus.QUEUED.value,
                priority=command.priority,
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
                input_payload=canonical_payload,
                result_payload=None,
                progress_percent=0,
                progress_message=None,
                scheduled_for=effective_scheduled_for,
                expires_at=explicit_expires_at,
                attempt_count=0,
                max_attempts=command.max_attempts,
                timeout_seconds=command.timeout_seconds,
                created_at=db_now,
                updated_at=db_now,
                version=1,
            )
            audit = AuditLog(
                id=uuid.uuid4(),
                actor_id=command.actor.created_by_user_id,
                channel_id=channel.id,
                action="job.enqueued",
                entity_type="job",
                entity_id=job_id,
                details={
                    "job_id": str(job_id),
                    "job_type": spec.job_type,
                    "is_simulated": spec.is_simulated,
                    "priority": command.priority,
                    "channel_status": channel.status,
                },
                created_at=db_now,
            )

            try:
                with db.begin_nested():
                    db.add(job)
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
                            return EnqueueJobResult(
                                job=_to_job_summary(
                                    winner,
                                    channel_slug=channel.slug,
                                    channel_display_name=channel.display_name,
                                ),
                                idempotent_replay=True,
                                channel_status_warning=warning,
                            )
                        raise JobIdempotencyConflictError() from None
                raise JobQueueStorageUnavailableError() from None

            return EnqueueJobResult(
                job=_to_job_summary(
                    job,
                    channel_slug=channel.slug,
                    channel_display_name=channel.display_name,
                ),
                idempotent_replay=False,
                channel_status_warning=warning,
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    def claim_next_job(
        self,
        db: Session,
        command: ClaimJobCommand,
    ) -> ClaimedJob | None:
        """Atomically claim the highest effective-priority eligible job and open an attempt.

        Caller MUST commit ``db`` before executing the claimed job handler so
        ownership and ``job_attempts`` persistence are durable prior to side effects.
        """
        # 1. Validate worker identity, supported job types, and lease bounds before DB access.
        try:
            worker_id, worker_name = validate_worker_identity(
                worker_id=command.worker_id,
                worker_name=command.worker_name,
            )
        except JobValidationError as exc:
            raise InvalidClaimRequestError(exc.message) from None

        if not command.supported_job_types:
            raise InvalidClaimRequestError(
                "supported_job_types must contain at least one job type."
            )

        unique_types: list[str] = []
        seen_types: set[str] = set()
        for raw_type in command.supported_job_types:
            if not isinstance(raw_type, str) or not JOB_TYPE_REGEX.fullmatch(raw_type):
                raise InvalidClaimRequestError(
                    f"Invalid supported job type format: {raw_type!r}."
                )
            if raw_type not in seen_types:
                seen_types.add(raw_type)
                unique_types.append(raw_type)

        lease_seconds = (
            command.lease_seconds
            if command.lease_seconds is not None
            else self._policy.default_lease_seconds
        )
        if not (MIN_LEASE_SECONDS <= lease_seconds <= MAX_LEASE_SECONDS):
            raise InvalidClaimRequestError(
                f"lease_seconds must be between {MIN_LEASE_SECONDS} and {MAX_LEASE_SECONDS}."
            )

        # Defense-in-depth mock exclusion: never claim mock_* jobs in production or
        # whenever enable_mock_jobs is False (including previously queued mock_* rows).
        eligible_job_types = tuple(
            jt
            for jt in unique_types
            if not is_mock_job_type(jt) or self._policy.mock_execution_allowed
        )
        if not eligible_job_types:
            return None

        try:
            is_pg = _is_postgresql(db)
            # 2. Bounded scan + non-blocking per-channel advisory lock + FOR UPDATE SKIP LOCKED
            # + post-lock clock_timestamp(). Looping with excluded channels/jobs ensures a
            # locked channel with many queued jobs cannot starve other eligible channels.
            skipped_channels: set[uuid.UUID] = set()
            skipped_jobs: set[uuid.UUID] = set()
            acquired_channels: set[uuid.UUID] = set()
            eligible_type_set = set(eligible_job_types)

            active_per_channel_sq = (
                select(func.count(Job.id))
                .where(
                    Job.channel_id == Channel.id,
                    Job.status.in_(ACTIVE_CAPACITY_STATUSES),
                )
                .correlate(Channel)
                .scalar_subquery()
            )
            running_attempt_exists = (
                select(JobAttempt.id)
                .where(
                    JobAttempt.job_id == Job.id,
                    JobAttempt.status == JobAttemptStatus.RUNNING.value,
                )
                .correlate(Job)
                .exists()
            )

            for _scan_round in range(_MAX_CLAIM_SCAN_ROUNDS):
                scan_now = _get_db_now(db, self._now_fn)
                candidate_filters = [
                    Job.status.in_(QUEUED_CAPACITY_STATUSES),
                    Job.scheduled_for <= scan_now,
                    or_(Job.expires_at.is_(None), Job.expires_at > scan_now),
                    Job.attempt_count < Job.max_attempts,
                    Job.job_type.in_(eligible_job_types),
                    Channel.status == ChannelStatus.ACTIVE.value,
                    ~running_attempt_exists,
                    active_per_channel_sq < self._policy.max_active_per_channel,
                ]
                if not self._policy.mock_execution_allowed:
                    candidate_filters.append(~Job.job_type.like("mock_%"))
                if skipped_channels:
                    candidate_filters.append(Channel.id.notin_(skipped_channels))
                if skipped_jobs:
                    candidate_filters.append(Job.id.notin_(skipped_jobs))

                if is_pg:
                    aging_bonus = func.floor(
                        func.greatest(
                            0,
                            func.extract("epoch", scan_now - Job.scheduled_for),
                        )
                        / self._policy.priority_aging_step_seconds
                    )
                    effective_priority = func.least(100, Job.priority + aging_bonus)
                    candidate_rows = db.execute(
                        select(Job.id, Job.channel_id)
                        .join(Channel, Channel.id == Job.channel_id)
                        .where(*candidate_filters)
                        .order_by(
                            effective_priority.desc(),
                            Job.scheduled_for.asc(),
                            Job.created_at.asc(),
                            Job.id.asc(),
                        )
                        .limit(_CLAIM_CANDIDATE_BATCH_SIZE)
                    ).all()
                    candidates: list[tuple[uuid.UUID, uuid.UUID]] = [
                        (row[0], row[1]) for row in candidate_rows
                    ]
                else:
                    # Portable SQLite fallback with identical priority aging math.
                    raw_candidates = db.execute(
                        select(
                            Job.id,
                            Job.channel_id,
                            Job.priority,
                            Job.scheduled_for,
                            Job.created_at,
                        )
                        .join(Channel, Channel.id == Job.channel_id)
                        .where(*candidate_filters)
                    ).all()
                    step_secs = self._policy.priority_aging_step_seconds

                    def _sort_key(
                        row: tuple[uuid.UUID, uuid.UUID, int, datetime, datetime],
                    ) -> tuple[int, datetime, datetime, str]:
                        jid, _cid, prio, sched, created = row
                        sched_utc = _coerce_utc(sched) or scan_now
                        created_utc = _coerce_utc(created) or scan_now
                        wait_secs = max(0.0, (scan_now - sched_utc).total_seconds())
                        eff_prio = min(100, prio + int(wait_secs // step_secs))
                        return (-eff_prio, sched_utc, created_utc, str(jid))

                    raw_candidates_sorted = sorted(raw_candidates, key=_sort_key)[
                        :_CLAIM_CANDIDATE_BATCH_SIZE
                    ]
                    candidates = [(r[0], r[1]) for r in raw_candidates_sorted]

                if not candidates:
                    return None

                for cand_job_id, cand_channel_id in candidates:
                    if cand_channel_id in skipped_channels or cand_job_id in skipped_jobs:
                        continue

                    if is_pg and cand_channel_id not in acquired_channels:
                        got_lock = bool(
                            db.execute(
                                text("SELECT pg_try_advisory_xact_lock(:ch_key)"),
                                {"ch_key": channel_claim_lock_key(cand_channel_id)},
                            ).scalar_one()
                        )
                        if not got_lock:
                            skipped_channels.add(cand_channel_id)
                            continue
                        acquired_channels.add(cand_channel_id)

                    job_lock_stmt = select(Job).where(Job.id == cand_job_id)
                    if is_pg:
                        job_lock_stmt = job_lock_stmt.with_for_update(skip_locked=True)
                    job = db.execute(
                        job_lock_stmt,
                        execution_options={"populate_existing": True},
                    ).scalar_one_or_none()
                    if job is None:
                        skipped_jobs.add(cand_job_id)
                        continue

                    # Post-lock authoritative fresh DB time (prevents stale transaction-start claims).
                    db_now = _get_db_now(db, self._now_fn)

                    # Re-read channel status under the per-channel advisory lock (fresh snapshot).
                    channel_status = db.execute(
                        select(Channel.status).where(Channel.id == job.channel_id)
                    ).scalar_one_or_none()
                    if channel_status != ChannelStatus.ACTIVE.value:
                        skipped_channels.add(job.channel_id)
                        continue

                    # Re-check per-channel active cap under the per-channel advisory lock.
                    active_count = int(
                        db.execute(
                            select(func.count(Job.id)).where(
                                Job.channel_id == job.channel_id,
                                Job.status.in_(ACTIVE_CAPACITY_STATUSES),
                            )
                        ).scalar_one()
                    )
                    if active_count >= self._policy.max_active_per_channel:
                        skipped_channels.add(job.channel_id)
                        continue

                    # Revalidate job eligibility against fresh post-lock db_now.
                    job_scheduled = _coerce_utc(job.scheduled_for) or db_now
                    job_expires = _coerce_utc(job.expires_at)
                    if (
                        job.status not in QUEUED_CAPACITY_STATUSES
                        or job_scheduled > db_now
                        or (job_expires is not None and job_expires <= db_now)
                        or job.attempt_count >= job.max_attempts
                        or job.job_type not in eligible_type_set
                        or (
                            is_mock_job_type(job.job_type)
                            and not self._policy.mock_execution_allowed
                        )
                    ):
                        skipped_jobs.add(job.id)
                        continue

                    has_running_attempt = (
                        db.execute(
                            select(JobAttempt.id).where(
                                JobAttempt.job_id == job.id,
                                JobAttempt.status == JobAttemptStatus.RUNNING.value,
                            )
                        ).scalar_one_or_none()
                        is not None
                    )
                    if has_running_attempt:
                        skipped_jobs.add(job.id)
                        continue

                    # 4. Atomic claim transition + single running job_attempts row.
                    lease_token = uuid.uuid4()
                    execution_deadline_at = db_now + timedelta(seconds=job.timeout_seconds)
                    candidate_lease_expires = db_now + timedelta(seconds=lease_seconds)
                    lease_expires_at = min(candidate_lease_expires, execution_deadline_at)

                    job.status = JobStatus.RUNNING.value
                    job.attempt_count += 1
                    job.locked_by = worker_id
                    job.lease_token = lease_token
                    job.lease_expires_at = lease_expires_at
                    job.execution_deadline_at = execution_deadline_at
                    job.last_heartbeat_at = db_now
                    if job.started_at is None:
                        job.started_at = db_now
                    job.progress_percent = 0
                    job.progress_message = None
                    job.updated_at = db_now
                    job.version += 1

                    attempt = JobAttempt(
                        id=uuid.uuid4(),
                        job_id=job.id,
                        channel_id=job.channel_id,
                        attempt_number=job.attempt_count,
                        worker_id=worker_id,
                        worker_name=worker_name,
                        lease_token=lease_token,
                        status=JobAttemptStatus.RUNNING.value,
                        started_at=db_now,
                        finished_at=None,
                        duration_ms=None,
                        error_code=None,
                        error_message=None,
                        retryable=None,
                        result_summary=None,
                        created_at=db_now,
                    )
                    db.add(attempt)
                    db.flush()

                    return ClaimedJob(
                        job_id=job.id,
                        channel_id=job.channel_id,
                        job_type=job.job_type,
                        attempt_id=attempt.id,
                        attempt_number=attempt.attempt_number,
                        max_attempts=job.max_attempts,
                        worker_id=worker_id,
                        worker_name=worker_name,
                        lease_token=lease_token,
                        lease_expires_at=lease_expires_at,
                        execution_deadline_at=execution_deadline_at,
                        timeout_seconds=job.timeout_seconds,
                        input_payload=dict(job.input_payload),
                        version=job.version,
                        claimed_at=db_now,
                    )

                if len(candidates) < _CLAIM_CANDIDATE_BATCH_SIZE:
                    return None

            return None
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    # -----------------------------------------------------------------------
    # Owner-Scoped Safe Read Operations (Zero Lease Token / Raw Worker ID Exposure)
    # -----------------------------------------------------------------------

    def get_job_detail(
        self,
        db: Session,
        *,
        owner_id: uuid.UUID,
        job_id: uuid.UUID,
    ) -> JobDetail:
        """Fetch an owner-scoped sanitized job detail with ordered attempt history."""
        try:
            row = db.execute(
                select(Job, Channel.slug, Channel.display_name)
                .join(Channel, Channel.id == Job.channel_id)
                .where(Job.id == job_id, Channel.owner_id == owner_id)
            ).one_or_none()
            if row is None:
                raise JobNotFoundError()

            job, channel_slug, channel_display_name = row
            attempt_rows = (
                db.execute(
                    select(JobAttempt)
                    .where(
                        JobAttempt.job_id == job.id,
                        JobAttempt.channel_id == job.channel_id,
                    )
                    .order_by(
                        JobAttempt.attempt_number.asc(),
                        JobAttempt.started_at.asc(),
                        JobAttempt.id.asc(),
                    )
                )
                .scalars()
                .all()
            )
            latest_retry_job_id = db.execute(
                select(Job.id)
                .where(
                    Job.channel_id == job.channel_id,
                    Job.retried_from_job_id == job.id,
                )
                .order_by(Job.created_at.desc(), Job.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            return JobDetail(
                summary=_to_job_summary(
                    job,
                    channel_slug=channel_slug,
                    channel_display_name=channel_display_name,
                ),
                idempotency_key=job.idempotency_key,
                input_payload=dict(job.input_payload),
                result_payload=dict(job.result_payload)
                if job.result_payload is not None
                else None,
                attempts=tuple(_to_attempt_summary(a) for a in attempt_rows),
                latest_retry_job_id=latest_retry_job_id,
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    def list_job_attempts(
        self,
        db: Session,
        *,
        owner_id: uuid.UUID,
        job_id: uuid.UUID,
    ) -> tuple[JobAttemptSummary, ...]:
        """Return ordered sanitized attempt history for an owner-scoped job."""
        detail = self.get_job_detail(db, owner_id=owner_id, job_id=job_id)
        return detail.attempts

    def list_jobs(
        self,
        db: Session,
        *,
        owner_id: uuid.UUID,
        filters: JobListFilters | None = None,
    ) -> JobListResult:
        """List owner-scoped sanitized job summaries with filtering and bounded pagination."""
        effective_filters = filters or JobListFilters()
        try:
            conditions = [Channel.owner_id == owner_id]
            if effective_filters.channel_id is not None:
                owned_channel = db.execute(
                    select(Channel.id).where(
                        Channel.id == effective_filters.channel_id,
                        Channel.owner_id == owner_id,
                    )
                ).scalar_one_or_none()
                if owned_channel is None:
                    raise JobChannelNotFoundError()
                conditions.append(Job.channel_id == effective_filters.channel_id)
            if effective_filters.statuses:
                conditions.append(Job.status.in_(effective_filters.statuses))
            if effective_filters.job_type is not None:
                conditions.append(Job.job_type == effective_filters.job_type)
            if effective_filters.created_after is not None:
                conditions.append(Job.created_at >= effective_filters.created_after)
            if effective_filters.created_before is not None:
                conditions.append(Job.created_at <= effective_filters.created_before)

            if effective_filters.sort == "created_at_asc":
                order_clause = (Job.created_at.asc(), Job.id.asc())
            elif effective_filters.sort == "priority_desc":
                order_clause = (Job.priority.desc(), Job.created_at.desc(), Job.id.desc())
            elif effective_filters.sort == "scheduled_for_asc":
                order_clause = (Job.scheduled_for.asc(), Job.id.asc())
            else:
                order_clause = (Job.created_at.desc(), Job.id.desc())

            total = int(
                db.execute(
                    select(func.count(Job.id))
                    .join(Channel, Channel.id == Job.channel_id)
                    .where(*conditions)
                ).scalar_one()
            )
            rows = db.execute(
                select(Job, Channel.slug, Channel.display_name)
                .join(Channel, Channel.id == Job.channel_id)
                .where(*conditions)
                .order_by(*order_clause)
                .limit(effective_filters.limit)
                .offset(effective_filters.offset)
            ).all()
            items = tuple(
                _to_job_summary(
                    job,
                    channel_slug=slug,
                    channel_display_name=display_name,
                )
                for job, slug, display_name in rows
            )
            return JobListResult(
                items=items,
                total=total,
                limit=effective_filters.limit,
                offset=effective_filters.offset,
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    def get_queue_summary(
        self,
        db: Session,
        *,
        owner_id: uuid.UUID,
        channel_id: uuid.UUID | None = None,
    ) -> QueueCountsSummary:
        """Return aggregate owner-scoped job counts grouped by lifecycle status."""
        try:
            conditions = [Channel.owner_id == owner_id]
            if channel_id is not None:
                owned_channel = db.execute(
                    select(Channel.id).where(
                        Channel.id == channel_id,
                        Channel.owner_id == owner_id,
                    )
                ).scalar_one_or_none()
                if owned_channel is None:
                    raise JobChannelNotFoundError()
                conditions.append(Job.channel_id == channel_id)

            grouped = db.execute(
                select(Job.status, func.count(Job.id))
                .join(Channel, Channel.id == Job.channel_id)
                .where(*conditions)
                .group_by(Job.status)
            ).all()
            counts = {status.value: 0 for status in JobStatus}
            for st, cnt in grouped:
                if st in counts:
                    counts[st] = int(cnt)
            return QueueCountsSummary(
                queued=counts[JobStatus.QUEUED.value],
                running=counts[JobStatus.RUNNING.value],
                retry_scheduled=counts[JobStatus.RETRY_SCHEDULED.value],
                cancel_requested=counts[JobStatus.CANCEL_REQUESTED.value],
                completed=counts[JobStatus.COMPLETED.value],
                failed=counts[JobStatus.FAILED.value],
                cancelled=counts[JobStatus.CANCELLED.value],
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    # -----------------------------------------------------------------------
    # Worker Heartbeat Persistence & Stale Worker Evaluation (VF-039)
    # -----------------------------------------------------------------------

    def upsert_worker_heartbeat(
        self,
        db: Session,
        command: UpsertWorkerHeartbeatCommand,
    ) -> WorkerHeartbeatSummary:
        """Atomically insert or update a worker liveness row in ``worker_heartbeats``.

        Caller owns ``db.commit()`` / ``db.rollback()``. Returns a sanitized
        ``WorkerHeartbeatSummary`` omitting raw ``worker_id`` and ``runtime_metadata``.
        """
        worker_id, worker_name = validate_worker_identity(
            worker_id=command.worker_id,
            worker_name=command.worker_name,
        )

        valid_statuses = {member.value for member in WorkerStatus}
        if command.status not in valid_statuses:
            raise JobValidationError(f"Invalid worker status: {command.status!r}.")

        if (
            command.status in {WorkerStatus.IDLE.value, WorkerStatus.OFFLINE.value}
            and command.current_job_id is not None
        ):
            raise JobValidationError(
                "current_job_id must be None when worker status is 'idle' or 'offline'."
            )

        if not (1 <= command.concurrency_limit <= 8):
            raise JobValidationError("concurrency_limit must be between 1 and 8.")

        unique_types: list[str] = []
        seen_types: set[str] = set()
        for raw_type in command.supported_job_types:
            if not isinstance(raw_type, str) or not JOB_TYPE_REGEX.fullmatch(raw_type):
                raise JobValidationError(
                    f"Invalid supported job type format: {raw_type!r}."
                )
            if raw_type not in seen_types:
                seen_types.add(raw_type)
                unique_types.append(raw_type)
        if len(unique_types) > 100:
            raise JobValidationError("supported_job_types cannot exceed 100 entries.")

        canonical_metadata = validate_and_canonicalize_json_object(
            command.runtime_metadata,
            app_max_bytes=WORKER_RUNTIME_METADATA_APP_MAX_BYTES,
            db_text_max_bytes=WORKER_RUNTIME_METADATA_DB_TEXT_MAX_BYTES,
            field_name="runtime_metadata",
        )

        explicit_started_at: datetime | None = None
        if command.started_at is not None:
            try:
                explicit_started_at = ensure_utc_datetime(
                    command.started_at, field_name="started_at"
                )
            except ValueError as exc:
                raise JobValidationError(str(exc)) from None

        try:
            if command.current_job_id is not None:
                job_exists = db.execute(
                    select(Job.id).where(Job.id == command.current_job_id)
                ).scalar_one_or_none()
                if job_exists is None:
                    raise JobNotFoundError()

            db_now = _get_db_now(db, self._now_fn)
            effective_started_at = explicit_started_at if explicit_started_at is not None else db_now
            if effective_started_at > db_now:
                raise JobValidationError("started_at cannot be later than current database time.")

            if _is_postgresql(db):
                # When using real PostgreSQL time (self._now_fn is None), evaluate
                # clock_timestamp() INSIDE the SQL statement while PostgreSQL holds
                # the conflicting row lock and guard monotonically with GREATEST(...)
                # so a writer waiting on a row lock can never overwrite a newer
                # last_heartbeat_at or updated_at with an older pre-lock timestamp.
                use_sql_clock = self._now_fn is None
                write_ts = func.clock_timestamp() if use_sql_clock else db_now
                monotonic_hb = func.greatest(WorkerHeartbeat.last_heartbeat_at, write_ts)
                monotonic_updated = func.greatest(WorkerHeartbeat.updated_at, write_ts)

                insert_stmt = pg_insert(WorkerHeartbeat).values(
                    worker_id=worker_id,
                    worker_name=worker_name,
                    status=command.status,
                    current_job_id=command.current_job_id,
                    concurrency_limit=command.concurrency_limit,
                    supported_job_types=unique_types,
                    runtime_metadata=canonical_metadata,
                    started_at=(
                        explicit_started_at if explicit_started_at is not None else write_ts
                    ),
                    last_heartbeat_at=write_ts,
                    updated_at=write_ts,
                )
                update_values: dict[str, object] = {
                    "worker_name": insert_stmt.excluded.worker_name,
                    "status": insert_stmt.excluded.status,
                    "current_job_id": insert_stmt.excluded.current_job_id,
                    "concurrency_limit": insert_stmt.excluded.concurrency_limit,
                    "supported_job_types": insert_stmt.excluded.supported_job_types,
                    "runtime_metadata": insert_stmt.excluded.runtime_metadata,
                    "last_heartbeat_at": monotonic_hb,
                    "updated_at": monotonic_updated,
                }
                if explicit_started_at is not None:
                    update_values["started_at"] = func.least(
                        explicit_started_at,
                        monotonic_hb,
                    )
                else:
                    # Preserve the earliest startup timestamp across concurrent writers
                    # while guaranteeing ck_worker_heartbeats_heartbeat_gte_started_at.
                    update_values["started_at"] = func.least(
                        WorkerHeartbeat.started_at,
                        monotonic_hb,
                    )

                if use_sql_clock:
                    upsert_stmt = insert_stmt.on_conflict_do_update(
                        index_elements=[WorkerHeartbeat.worker_id],
                        set_=update_values,
                    ).returning(WorkerHeartbeat)
                else:
                    # With an injected explicit clock, never allow an older timestamp
                    # to overwrite a strictly newer persisted heartbeat row.
                    upsert_stmt = insert_stmt.on_conflict_do_update(
                        index_elements=[WorkerHeartbeat.worker_id],
                        set_=update_values,
                        where=(WorkerHeartbeat.last_heartbeat_at <= db_now),
                    ).returning(WorkerHeartbeat)

                row = db.execute(
                    upsert_stmt,
                    execution_options={"populate_existing": True},
                ).scalar_one_or_none()
                if row is None:
                    row = db.get(WorkerHeartbeat, worker_id)
                    if row is None:
                        raise JobQueueStorageUnavailableError()
            else:
                row = db.get(WorkerHeartbeat, worker_id)
                if row is None:
                    row = WorkerHeartbeat(
                        worker_id=worker_id,
                        worker_name=worker_name,
                        status=command.status,
                        current_job_id=command.current_job_id,
                        concurrency_limit=command.concurrency_limit,
                        supported_job_types=unique_types,
                        runtime_metadata=canonical_metadata,
                        started_at=effective_started_at,
                        last_heartbeat_at=db_now,
                        updated_at=db_now,
                    )
                    db.add(row)
                else:
                    existing_hb = _coerce_utc(row.last_heartbeat_at) or db_now
                    if existing_hb <= db_now:
                        row.worker_name = worker_name
                        row.status = command.status
                        row.current_job_id = command.current_job_id
                        row.concurrency_limit = command.concurrency_limit
                        row.supported_job_types = unique_types
                        row.runtime_metadata = canonical_metadata
                        if explicit_started_at is not None:
                            row.started_at = min(explicit_started_at, db_now)
                        else:
                            existing_started = _coerce_utc(row.started_at) or db_now
                            row.started_at = min(existing_started, db_now)
                        row.last_heartbeat_at = db_now
                        existing_updated = _coerce_utc(row.updated_at) or db_now
                        row.updated_at = max(existing_updated, db_now)
                db.flush()

            row_hb = _coerce_utc(row.last_heartbeat_at) or db_now
            return _to_worker_heartbeat_summary(
                row,
                observed_at=max(db_now, row_hb),
                stale_threshold_seconds=self._policy.worker_stale_threshold_seconds,
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None

    def list_worker_heartbeats(
        self,
        db: Session,
        *,
        stale_threshold_seconds: int | None = None,
        limit: int = 50,
    ) -> WorkerFleetSummary:
        """Return bounded sanitized worker heartbeats evaluated against stale threshold."""
        if not (1 <= limit <= 100):
            raise JobValidationError("limit must be between 1 and 100.")
        threshold = (
            stale_threshold_seconds
            if stale_threshold_seconds is not None
            else self._policy.worker_stale_threshold_seconds
        )
        # Validate threshold eagerly even when 0 worker rows exist.
        evaluate_worker_liveness(
            status=WorkerStatus.OFFLINE.value,
            last_heartbeat_at=datetime(2026, 1, 1, tzinfo=UTC),
            observed_at=datetime(2026, 1, 1, tzinfo=UTC),
            stale_threshold_seconds=threshold,
        )

        try:
            observed_at = _get_db_now(db, self._now_fn)
            rows = (
                db.execute(
                    select(WorkerHeartbeat)
                    .order_by(
                        WorkerHeartbeat.last_heartbeat_at.desc(),
                        WorkerHeartbeat.worker_name.asc(),
                    )
                    .limit(limit)
                )
                .scalars()
                .all()
            )
            items = tuple(
                _to_worker_heartbeat_summary(
                    row,
                    observed_at=observed_at,
                    stale_threshold_seconds=threshold,
                )
                for row in rows
            )
            online_count = sum(1 for item in items if item.is_online)
            busy_count = sum(
                1 for item in items if item.is_online and item.status == WorkerStatus.BUSY.value
            )
            idle_count = sum(
                1 for item in items if item.is_online and item.status == WorkerStatus.IDLE.value
            )
            draining_count = sum(
                1
                for item in items
                if item.is_online and item.status == WorkerStatus.DRAINING.value
            )
            offline_count = sum(
                1 for item in items if item.status == WorkerStatus.OFFLINE.value
            )
            stale_count = sum(1 for item in items if item.is_stale)

            return WorkerFleetSummary(
                online_count=online_count,
                busy_count=busy_count,
                idle_count=idle_count,
                draining_count=draining_count,
                offline_count=offline_count,
                stale_count=stale_count,
                stale_threshold_seconds=threshold,
                observed_at=observed_at,
                items=items,
            )
        except JobQueueError:
            raise
        except SQLAlchemyError:
            raise JobQueueStorageUnavailableError() from None


def _to_worker_heartbeat_summary(
    row: WorkerHeartbeat,
    *,
    observed_at: datetime,
    stale_threshold_seconds: int,
) -> WorkerHeartbeatSummary:
    started_at = _coerce_utc(row.started_at) or observed_at
    last_heartbeat_at = _coerce_utc(row.last_heartbeat_at) or observed_at
    updated_at = _coerce_utc(row.updated_at) or observed_at
    is_online, is_stale = evaluate_worker_liveness(
        status=row.status,
        last_heartbeat_at=last_heartbeat_at,
        observed_at=observed_at,
        stale_threshold_seconds=stale_threshold_seconds,
    )
    return WorkerHeartbeatSummary(
        worker_name=row.worker_name,
        status=row.status,
        is_online=is_online,
        is_stale=is_stale,
        concurrency_limit=row.concurrency_limit,
        supported_job_types=tuple(row.supported_job_types or ()),
        current_job_id=row.current_job_id,
        started_at=started_at,
        last_heartbeat_at=last_heartbeat_at,
        updated_at=updated_at,
    )
