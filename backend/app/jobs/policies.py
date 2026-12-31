"""Job type allowlists, payload safety validators, fingerprinting, and quota boundaries.

All validators are pure, FastAPI-independent, and deterministic so both the
FastAPI control plane (VF-043) and dedicated ``ai-worker`` (VF-041/VF-042)
enforce identical safety guarantees.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import json
import math
import re
from typing import Any, Literal, Protocol
import uuid

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.orm import Session

from app.jobs.contracts import (
    DEFAULT_WORKER_STALE_THRESHOLD_SECONDS,
    MAX_WORKER_STALE_THRESHOLD_SECONDS,
    MIN_WORKER_STALE_THRESHOLD_SECONDS,
    QueuePolicyConfig,
    ensure_utc_datetime,
)
from app.jobs.exceptions import (
    JobPayloadTooLargeError,
    JobValidationError,
    MockJobsDisabledError,
    UnsupportedJobTypeError,
)
from app.models.channel import Channel
from app.models.channel_settings import ChannelSettings
from app.models.job import (
    JOB_INPUT_PAYLOAD_APP_MAX_BYTES,
    JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES,
    JOB_TYPE_REGEX,
)
from app.models.worker_heartbeat import WorkerStatus

# Payload structural & numeric safety bounds.
MAX_JSON_DEPTH = 8
MAX_JSON_COLLECTION_ITEMS = 500
MAX_JSON_TOTAL_NODES = 4_000
MAX_JSON_NUMERIC_ABS = 10**15
MAX_JSON_NUMERIC_STR_LEN = 32

IDEMPOTENCY_KEY_MAX_LEN = 128
WORKER_ID_MAX_LEN = 128
WORKER_NAME_MAX_LEN = 80
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x1f\x7f\s]")

# Recursive deny-list for accidental credential/secret smuggling in job payloads.
FORBIDDEN_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "oauth_token",
        "session_token",
        "csrf_token",
        "lease_token",
        "api_key",
        "apikey",
        "credential",
        "credentials",
        "credential_ref",
        "authorization",
        "cookie",
        "cookies",
        "dsn",
        "database_url",
        "private_key",
        "totp_secret",
        "recovery_code",
    }
)


def is_mock_job_type(job_type: str) -> bool:
    """Return True if a job_type belongs to the non-production mock namespace."""
    return job_type.startswith("mock_")


def validate_idempotency_key(raw_key: str) -> str:
    """Validate an idempotency key matching DB CHECK ck_jobs_idempotency_key_format."""
    if not isinstance(raw_key, str):
        raise JobValidationError("idempotency_key must be a string.")
    if not (1 <= len(raw_key) <= IDEMPOTENCY_KEY_MAX_LEN):
        raise JobValidationError(
            f"idempotency_key must be between 1 and {IDEMPOTENCY_KEY_MAX_LEN} characters."
        )
    if _CONTROL_OR_SPACE_RE.search(raw_key):
        raise JobValidationError(
            "idempotency_key must not contain whitespace or control characters."
        )
    return raw_key


def validate_worker_identity(*, worker_id: str, worker_name: str) -> tuple[str, str]:
    """Validate worker_id and worker_name matching VF-038 database constraints."""
    if not isinstance(worker_id, str) or not (1 <= len(worker_id) <= WORKER_ID_MAX_LEN):
        raise JobValidationError(
            f"worker_id must be between 1 and {WORKER_ID_MAX_LEN} characters."
        )
    if _CONTROL_OR_SPACE_RE.search(worker_id):
        raise JobValidationError(
            "worker_id must not contain whitespace or control characters."
        )
    if not isinstance(worker_name, str):
        raise JobValidationError("worker_name must be a string.")
    stripped_name = worker_name.strip()
    if not (1 <= len(stripped_name) <= WORKER_NAME_MAX_LEN):
        raise JobValidationError(
            f"worker_name must be between 1 and {WORKER_NAME_MAX_LEN} non-whitespace characters."
        )
    if re.search(r"[\x00-\x1f\x7f]", stripped_name):
        raise JobValidationError("worker_name must not contain control characters.")
    return worker_id, stripped_name


def _validate_json_value(
    value: Any,
    *,
    depth: int,
    node_counter: list[int],
) -> Any:
    """Recursively validate JSON-compatibility, depth, size, numeric safety, and forbidden keys."""
    if depth > MAX_JSON_DEPTH:
        raise JobValidationError(
            f"JSON payload exceeds maximum nesting depth of {MAX_JSON_DEPTH}."
        )
    node_counter[0] += 1
    if node_counter[0] > MAX_JSON_TOTAL_NODES:
        raise JobValidationError(
            f"JSON payload exceeds maximum total node count of {MAX_JSON_TOTAL_NODES}."
        )

    if value is None or isinstance(value, bool):
        return value

    if isinstance(value, int):
        if abs(value) > MAX_JSON_NUMERIC_ABS:
            raise JobValidationError(
                "Numeric value exceeds maximum allowed magnitude for safe JSONB storage."
            )
        return value

    if isinstance(value, float):
        if not math.isfinite(value):
            raise JobValidationError(
                "Non-finite floating-point values (NaN, Infinity) are not allowed."
            )
        if abs(value) > MAX_JSON_NUMERIC_ABS:
            raise JobValidationError(
                "Floating-point value exceeds maximum allowed magnitude for safe JSONB storage."
            )
        # Guard against tiny/extreme scientific exponents (e.g. 1e-1000 or 1e1000) that
        # expand into long decimal strings under PostgreSQL JSONB numeric normalization.
        if value != 0.0 and abs(value) < 1e-12:
            raise JobValidationError(
                "Floating-point magnitude is too small for bounded PostgreSQL JSONB normalization."
            )
        rendered = format(value, "f").rstrip("0").rstrip(".")
        if len(rendered) > MAX_JSON_NUMERIC_STR_LEN:
            raise JobValidationError(
                "Numeric precision exceeds bounded PostgreSQL JSONB representation."
            )
        return value

    if isinstance(value, str):
        if "\x00" in value:
            raise JobValidationError("JSON strings must not contain NUL characters.")
        return value

    if isinstance(value, list):
        if len(value) > MAX_JSON_COLLECTION_ITEMS:
            raise JobValidationError(
                f"JSON array exceeds maximum length of {MAX_JSON_COLLECTION_ITEMS}."
            )
        return [
            _validate_json_value(item, depth=depth + 1, node_counter=node_counter)
            for item in value
        ]

    if isinstance(value, dict):
        if len(value) > MAX_JSON_COLLECTION_ITEMS:
            raise JobValidationError(
                f"JSON object exceeds maximum key count of {MAX_JSON_COLLECTION_ITEMS}."
            )
        normalized: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise JobValidationError("JSON object keys must be strings.")
            if "\x00" in k:
                raise JobValidationError("JSON object keys must not contain NUL characters.")
            if k.strip().lower() in FORBIDDEN_PAYLOAD_KEYS:
                raise JobValidationError(
                    f"Payload key '{k}' is forbidden for security reasons."
                )
            normalized[k] = _validate_json_value(
                v, depth=depth + 1, node_counter=node_counter
            )
        return normalized

    raise JobValidationError(
        f"Unsupported payload value type '{type(value).__name__}'; only JSON primitives, objects, and arrays are allowed."
    )


def validate_and_canonicalize_json_object(
    payload: Any,
    *,
    app_max_bytes: int = JOB_INPUT_PAYLOAD_APP_MAX_BYTES,
    db_text_max_bytes: int = JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES,
    field_name: str = "input_payload",
) -> dict[str, Any]:
    """Validate a JSON object against structural, numeric, security, and dual byte limits.

    Explicitly verifies BOTH:
    1. Application compact canonical UTF-8 byte length <= ``app_max_bytes`` (16,384 B for input).
    2. PostgreSQL-spaced JSON text estimate (``separators=(", ", ": ")``) <= ``db_text_max_bytes``
       (24,576 B for input), ensuring compatibility with VF-038 ``octet_length(col::text)`` CHECKs.
    """
    if not isinstance(payload, dict):
        raise JobValidationError(f"{field_name} must be a JSON object.")

    normalized = _validate_json_value(payload, depth=1, node_counter=[0])
    assert isinstance(normalized, dict)

    try:
        compact_json = json.dumps(
            normalized,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        pg_spaced_json = json.dumps(
            normalized,
            sort_keys=True,
            separators=(", ", ": "),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise JobValidationError(f"{field_name} is not valid JSON.") from exc

    compact_bytes = len(compact_json.encode("utf-8"))
    if compact_bytes > app_max_bytes:
        raise JobPayloadTooLargeError(
            f"{field_name} exceeds maximum compact UTF-8 size of {app_max_bytes} bytes."
        )

    pg_text_bytes = len(pg_spaced_json.encode("utf-8"))
    if pg_text_bytes > db_text_max_bytes:
        raise JobPayloadTooLargeError(
            f"{field_name} exceeds database JSONB text representation ceiling of {db_text_max_bytes} bytes."
        )

    return normalized


# ---------------------------------------------------------------------------
# Controlled Milestone 05 Job-Type Schemas & Extensible Allowlist Registry
# ---------------------------------------------------------------------------


def _validate_optional_mock_label(value: str | None) -> str | None:
    if value is None:
        return None
    trimmed = value.strip()
    if not trimmed:
        raise ValueError("label must not be blank.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in trimmed):
        raise ValueError("label must not contain control characters.")
    return trimmed


class MockNoopPayload(BaseModel):
    """Strict payload schema for ``mock_noop`` (dev/test only)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    label: str | None = Field(default=None, min_length=1, max_length=80)

    @field_validator("label", mode="after")
    @classmethod
    def _validate_label(cls, value: str | None) -> str | None:
        return _validate_optional_mock_label(value)


class MockPipelineSimulationPayload(BaseModel):
    """Strict payload schema for ``mock_pipeline_simulation`` (dev/test only)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    scenario: Literal[
        "succeed",
        "transient_fail_then_succeed",
        "permanent_fail",
        "timeout",
        "slow_cancellable",
        "temp_file_check",
    ]
    step_delay_ms: int = Field(default=200, ge=0, le=2000)
    label: str | None = Field(default=None, min_length=1, max_length=80)

    @field_validator("label", mode="after")
    @classmethod
    def _validate_label(cls, value: str | None) -> str | None:
        return _validate_optional_mock_label(value)


@dataclass(frozen=True, slots=True)
class JobTypeSpec:
    """Trusted application definition for an allowlisted job type."""

    job_type: str
    payload_model: type[BaseModel] | None = None
    is_simulated: bool = False
    counts_toward_daily_generation_quota: bool = False
    max_attempts_cap: int = 10
    max_timeout_seconds_cap: int = 3600


class JobTypeRegistry:
    """Closed trusted allowlist of enqueueable/claimable job types."""

    def __init__(self, specs: dict[str, JobTypeSpec]) -> None:
        for name, spec in specs.items():
            if not JOB_TYPE_REGEX.fullmatch(name) or name != spec.job_type:
                raise ValueError(f"Invalid job_type specification: {name!r}.")
        self._specs = dict(specs)

    def get(self, job_type: str) -> JobTypeSpec | None:
        return self._specs.get(job_type)

    def is_registered(self, job_type: str) -> bool:
        return job_type in self._specs

    def all_specs(self) -> dict[str, JobTypeSpec]:
        """Return a shallow copy of registered job-type specifications."""
        return dict(self._specs)

    def validate_for_enqueue(
        self,
        *,
        job_type: str,
        raw_payload: Any,
        max_attempts: int,
        timeout_seconds: int,
        policy: QueuePolicyConfig,
    ) -> tuple[JobTypeSpec, dict[str, Any]]:
        """Validate job_type allowlist, mock gates, bounds, and strict payload schema."""
        if not isinstance(job_type, str) or not JOB_TYPE_REGEX.fullmatch(job_type):
            raise UnsupportedJobTypeError("Job type format is invalid.")

        if is_mock_job_type(job_type) and not policy.mock_execution_allowed:
            raise MockJobsDisabledError()

        spec = self._specs.get(job_type)
        if spec is None:
            raise UnsupportedJobTypeError(
                f"Job type '{job_type}' is not in the trusted allowlist."
            )

        if spec.is_simulated and not policy.mock_execution_allowed:
            raise MockJobsDisabledError()

        if max_attempts > spec.max_attempts_cap:
            raise JobValidationError(
                f"max_attempts for '{job_type}' cannot exceed {spec.max_attempts_cap}."
            )
        if timeout_seconds > spec.max_timeout_seconds_cap:
            raise JobValidationError(
                f"timeout_seconds for '{job_type}' cannot exceed {spec.max_timeout_seconds_cap}."
            )

        # First enforce universal JSON/numeric/security/size validation on raw payload.
        canonical_raw = validate_and_canonicalize_json_object(
            raw_payload,
            app_max_bytes=JOB_INPUT_PAYLOAD_APP_MAX_BYTES,
            db_text_max_bytes=JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES,
            field_name="input_payload",
        )

        # Then validate against the job type's strict Pydantic schema if defined.
        if spec.payload_model is not None:
            try:
                parsed = spec.payload_model.model_validate(canonical_raw)
            except ValidationError:
                raise JobValidationError(
                    f"Payload failed strict schema validation for job type '{job_type}'."
                ) from None
            # Re-canonicalize validated output (fills explicit defaults deterministically).
            canonical_validated = validate_and_canonicalize_json_object(
                parsed.model_dump(mode="json", exclude_none=True),
                app_max_bytes=JOB_INPUT_PAYLOAD_APP_MAX_BYTES,
                db_text_max_bytes=JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES,
                field_name="input_payload",
            )
            return spec, canonical_validated

        return spec, canonical_raw


DEFAULT_JOB_TYPE_REGISTRY = JobTypeRegistry(
    {
        "mock_noop": JobTypeSpec(
            job_type="mock_noop",
            payload_model=MockNoopPayload,
            is_simulated=True,
            counts_toward_daily_generation_quota=False,
            max_attempts_cap=5,
            max_timeout_seconds_cap=300,
        ),
        "mock_pipeline_simulation": JobTypeSpec(
            job_type="mock_pipeline_simulation",
            payload_model=MockPipelineSimulationPayload,
            is_simulated=True,
            counts_toward_daily_generation_quota=False,
            max_attempts_cap=5,
            max_timeout_seconds_cap=300,
        ),
    }
)


# ---------------------------------------------------------------------------
# Deterministic SHA-256 Request Fingerprint (VF-037 / VF-039 Idempotency)
# ---------------------------------------------------------------------------


def _canonical_utc_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat()


def compute_request_fingerprint(
    *,
    channel_id: uuid.UUID,
    job_type: str,
    canonical_input_payload: dict[str, Any],
    retried_from_job_id: uuid.UUID | None,
    priority: int,
    max_attempts: int,
    timeout_seconds: int,
    scheduled_for: datetime | None,
    expires_at: datetime | None,
) -> str:
    """Compute deterministic lowercase 64-char SHA-256 hex request fingerprint.

    Excludes server-generated wall-clock timestamps when ``scheduled_for`` is
    omitted (``None``) so identical immediate retries hash identically while
    different explicit schedules, payloads, priorities, timeouts, or retry
    parents produce distinct fingerprints.
    """
    canonical_doc = {
        "channel_id": str(channel_id),
        "job_type": job_type,
        "input_payload": canonical_input_payload,
        "retried_from_job_id": (
            str(retried_from_job_id) if retried_from_job_id is not None else None
        ),
        "priority": priority,
        "max_attempts": max_attempts,
        "timeout_seconds": timeout_seconds,
        "scheduled_for": _canonical_utc_iso(scheduled_for),
        "expires_at": _canonical_utc_iso(expires_at),
    }
    serialized = json.dumps(
        canonical_doc,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


# ---------------------------------------------------------------------------
# Extensible Per-Channel Daily Generation Quota Boundary (Milestones 06-09)
# ---------------------------------------------------------------------------


class ChannelGenerationQuotaPolicy(Protocol):
    """Pre-enqueue hook for future channel-local daily generation quota accounting.

    Queue backlog limits (25 per channel / 200 global) are enforced unconditionally
    by ``JobQueueRepository``. Separate content-generation quotas
    (``channel_settings.daily_generation_limit`` evaluated in
    ``channel_settings.timezone``) will plug in here once real generation tables
    and handlers arrive in Milestones 06-09.
    """

    def check_enqueue_allowed(
        self,
        db: Session,
        *,
        channel: Channel,
        settings: ChannelSettings | None,
        job_spec: JobTypeSpec,
        now_utc: datetime,
    ) -> None:
        """Raise ``ChannelDailyQuotaExceededError`` if channel daily generation quota is full."""
        ...


class Milestone05NoopQuotaPolicy:
    """Milestone 05 default quota boundary.

    - Simulated ``mock_*`` jobs explicitly bypass real content generation quotas
      so testing never pollutes real channel publishing/generation statistics.
    - Non-simulated generation job types are deferred to Milestones 06-09; this
      hook preserves the exact timezone-aware channel boundary without inventing
      premature usage-history tables.
    """

    def check_enqueue_allowed(
        self,
        db: Session,
        *,
        channel: Channel,
        settings: ChannelSettings | None,
        job_spec: JobTypeSpec,
        now_utc: datetime,
    ) -> None:
        if job_spec.is_simulated or not job_spec.counts_toward_daily_generation_quota:
            return
        # Future Milestones 06-09 implement channel-local day counting here using
        # ZoneInfo(settings.timezone) and settings.daily_generation_limit.
        return


# ---------------------------------------------------------------------------
# Stale Worker Threshold Evaluation (VF-039 / docs/api/jobs-api.md §4.2)
# ---------------------------------------------------------------------------


def evaluate_worker_liveness(
    *,
    status: str,
    last_heartbeat_at: datetime,
    observed_at: datetime,
    stale_threshold_seconds: int = DEFAULT_WORKER_STALE_THRESHOLD_SECONDS,
) -> tuple[bool, bool]:
    """Evaluate ``(is_online, is_stale)`` for a persisted worker heartbeat row.

    Contract (``docs/api/jobs-api.md`` §4.2):
    - ``is_online`` is ``True`` iff ``status IN ('idle', 'busy', 'draining')``
      AND ``last_heartbeat_at >= observed_at - timedelta(seconds=stale_threshold_seconds)``.
    - Workers with ``status == 'offline'`` report ``is_online=False, is_stale=False``.
    - Workers with an active status whose heartbeat is older than the threshold
      report ``is_online=False, is_stale=True``.
    """
    valid_statuses = {member.value for member in WorkerStatus}
    if status not in valid_statuses:
        raise JobValidationError(f"Invalid worker status: {status!r}.")
    if not (
        MIN_WORKER_STALE_THRESHOLD_SECONDS
        <= stale_threshold_seconds
        <= MAX_WORKER_STALE_THRESHOLD_SECONDS
    ):
        raise JobValidationError(
            f"stale_threshold_seconds must be between "
            f"{MIN_WORKER_STALE_THRESHOLD_SECONDS} and {MAX_WORKER_STALE_THRESHOLD_SECONDS}."
        )

    try:
        hb_utc = ensure_utc_datetime(last_heartbeat_at, field_name="last_heartbeat_at")
        obs_utc = ensure_utc_datetime(observed_at, field_name="observed_at")
    except ValueError as exc:
        raise JobValidationError(str(exc)) from None

    if status == WorkerStatus.OFFLINE.value:
        return False, False

    cutoff = obs_utc - timedelta(seconds=stale_threshold_seconds)
    if hb_utc < cutoff:
        return False, True
    return True, False
