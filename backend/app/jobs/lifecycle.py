"""Explicit seven-state job lifecycle state machine, retry backoff, and sanitization (VF-040).

Strictly FastAPI-independent so both the backend control plane and the future
dedicated ``ai-worker`` process enforce identical state-transition, backoff,
and error-sanitization invariants.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
import math
import random
import re

from app.jobs.exceptions import (
    InvalidJobStateTransitionError,
    InvalidQueueConfigurationError,
    JobValidationError,
)
from app.models.job import JobStatus

# ---------------------------------------------------------------------------
# Seven-State Lifecycle Transition Matrix (ADR-0004 / background-job-queue-design.md §3.2)
# ---------------------------------------------------------------------------

TERMINAL_JOB_STATUSES: frozenset[str] = frozenset(
    {
        JobStatus.COMPLETED.value,
        JobStatus.FAILED.value,
        JobStatus.CANCELLED.value,
    }
)

ACTIVE_LEASED_JOB_STATUSES: frozenset[str] = frozenset(
    {
        JobStatus.RUNNING.value,
        JobStatus.CANCEL_REQUESTED.value,
    }
)

RETRYABLE_ORIGINAL_STATUSES: frozenset[str] = frozenset(
    {
        JobStatus.FAILED.value,
        JobStatus.CANCELLED.value,
    }
)

ALLOWED_JOB_TRANSITIONS: dict[str, frozenset[str]] = {
    JobStatus.QUEUED.value: frozenset(
        {
            JobStatus.RUNNING.value,
            JobStatus.CANCELLED.value,
        }
    ),
    JobStatus.RUNNING.value: frozenset(
        {
            JobStatus.COMPLETED.value,
            JobStatus.RETRY_SCHEDULED.value,
            JobStatus.FAILED.value,
            JobStatus.CANCEL_REQUESTED.value,
        }
    ),
    JobStatus.RETRY_SCHEDULED.value: frozenset(
        {
            JobStatus.RUNNING.value,
            JobStatus.CANCELLED.value,
        }
    ),
    JobStatus.CANCEL_REQUESTED.value: frozenset(
        {
            JobStatus.CANCELLED.value,
            JobStatus.COMPLETED.value,
            JobStatus.FAILED.value,
        }
    ),
    JobStatus.COMPLETED.value: frozenset(),
    JobStatus.FAILED.value: frozenset(),
    JobStatus.CANCELLED.value: frozenset(),
}


def is_terminal_job_status(status: str) -> bool:
    """Return True if ``status`` is an immutable terminal job state."""
    return status in TERMINAL_JOB_STATUSES


def can_transition_job_status(from_status: str, to_status: str) -> bool:
    """Return True iff ``from_status -> to_status`` is permitted by the 7-state matrix."""
    allowed = ALLOWED_JOB_TRANSITIONS.get(from_status)
    if allowed is None:
        return False
    return to_status in allowed


def validate_job_transition(from_status: str, to_status: str) -> None:
    """Enforce the explicit 7-state transition matrix; fail closed on illegal transitions."""
    if not can_transition_job_status(from_status, to_status):
        raise InvalidJobStateTransitionError(
            f"Cannot transition job from '{from_status}' to '{to_status}'."
        )


# ---------------------------------------------------------------------------
# Failure Classification & Bounded Exponential Backoff with Injectable Jitter
# ---------------------------------------------------------------------------


class FailureKind(StrEnum):
    """Supported failure classifications for worker attempt failures."""

    TRANSIENT = "transient"
    PERMANENT = "permanent"
    TIMEOUT = "timeout"


DEFAULT_RETRY_BASE_DELAY_SECONDS: float = 30.0
DEFAULT_RETRY_MAX_DELAY_SECONDS: float = 900.0
DEFAULT_RETRY_JITTER_MIN_FACTOR: float = 0.8
DEFAULT_RETRY_JITTER_MAX_FACTOR: float = 1.2

JitterFn = Callable[[float, float], float]


@dataclass(frozen=True, slots=True)
class RetryBackoffPolicy:
    """Bounded exponential backoff with configurable maximum delay and injectable jitter.

    Formula:
        ``raw = base_delay_seconds * (2 ** (attempt_number - 1))``
        ``capped = min(max_delay_seconds, raw)``
        ``jittered = capped * jitter_fn(jitter_min_factor, jitter_max_factor)``
        ``delay = min(max_delay_seconds, max(1.0, jittered))``
    """

    base_delay_seconds: float = DEFAULT_RETRY_BASE_DELAY_SECONDS
    max_delay_seconds: float = DEFAULT_RETRY_MAX_DELAY_SECONDS
    jitter_min_factor: float = DEFAULT_RETRY_JITTER_MIN_FACTOR
    jitter_max_factor: float = DEFAULT_RETRY_JITTER_MAX_FACTOR

    def __post_init__(self) -> None:
        if not math.isfinite(self.base_delay_seconds) or not (
            1.0 <= self.base_delay_seconds <= 3600.0
        ):
            raise InvalidQueueConfigurationError(
                "retry_base_delay_seconds must be finite and between 1 and 3600."
            )
        if not math.isfinite(self.max_delay_seconds) or not (
            self.base_delay_seconds <= self.max_delay_seconds <= 86_400.0
        ):
            raise InvalidQueueConfigurationError(
                "retry_max_delay_seconds must be >= retry_base_delay_seconds and <= 86400."
            )
        if not math.isfinite(self.jitter_min_factor) or not (
            0.1 <= self.jitter_min_factor <= 1.0
        ):
            raise InvalidQueueConfigurationError(
                "retry_jitter_min_factor must be between 0.1 and 1.0."
            )
        if not math.isfinite(self.jitter_max_factor) or not (
            self.jitter_min_factor <= self.jitter_max_factor <= 2.0
        ):
            raise InvalidQueueConfigurationError(
                "retry_jitter_max_factor must be >= retry_jitter_min_factor and <= 2.0."
            )

    def compute_delay_seconds(
        self,
        *,
        attempt_number: int,
        jitter_fn: JitterFn | None = None,
    ) -> float:
        """Compute bounded backoff delay in seconds for ``attempt_number`` (1-indexed)."""
        if attempt_number < 1 or attempt_number > 10:
            raise JobValidationError("attempt_number must be between 1 and 10.")

        exponent = attempt_number - 1
        raw_delay = self.base_delay_seconds * (2**exponent)
        capped_delay = min(self.max_delay_seconds, raw_delay)

        sampler = jitter_fn if jitter_fn is not None else random.uniform
        raw_factor = float(sampler(self.jitter_min_factor, self.jitter_max_factor))
        if not math.isfinite(raw_factor):
            raw_factor = 1.0
        clamped_factor = min(
            self.jitter_max_factor, max(self.jitter_min_factor, raw_factor)
        )
        return min(self.max_delay_seconds, max(1.0, capped_delay * clamped_factor))


# ---------------------------------------------------------------------------
# Error Code, Error Message, Cancel Reason & Progress Message Sanitization
# ---------------------------------------------------------------------------

MAX_ERROR_CODE_LENGTH = 64
MAX_ERROR_MESSAGE_LENGTH = 500
MAX_CANCEL_REASON_LENGTH = 200
MAX_PROGRESS_MESSAGE_LENGTH = 200

_ERROR_CODE_REGEX = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,63}$")
_CONTROL_CHARS_REGEX = re.compile(r"[\x00-\x1f\x7f]+")
_TRACEBACK_MARKER_REGEX = re.compile(
    r"Traceback\s*\(most recent call last\):.*",
    re.IGNORECASE | re.DOTALL,
)
_FILE_LINE_FRAME_REGEX = re.compile(
    r'File\s+"[^"]+",\s+line\s+\d+,\s+in\s+\S+.*',
    re.IGNORECASE | re.DOTALL,
)
_URI_CREDENTIALS_REGEX = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+.-]{1,24}://)([^\s/@]+@)?([^\s\"'<>]+)",
    re.IGNORECASE,
)
_BEARER_TOKEN_REGEX = re.compile(
    r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}",
    re.IGNORECASE,
)
_JWT_REGEX = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)
_SENSITIVE_KV_REGEX = re.compile(
    r"(?i)\b("
    r"password|passwd|pwd|secret|token|access_token|refresh_token|"
    r"api[_-]?key|authorization|cookie|set-cookie|credential|private[_-]?key|"
    r"database[_-]?url|dsn|session[_-]?id|csrf[_-]?token|lease[_-]?token"
    r")(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)"
)


def sanitize_error_code(raw_code: str) -> str:
    """Validate and normalize a machine-readable error code (1..64 safe chars)."""
    if not isinstance(raw_code, str):
        raise JobValidationError("error_code must be a string.")
    cleaned = raw_code.strip()
    if not cleaned or len(cleaned) > MAX_ERROR_CODE_LENGTH:
        raise JobValidationError(
            f"error_code must be between 1 and {MAX_ERROR_CODE_LENGTH} characters."
        )
    if not _ERROR_CODE_REGEX.fullmatch(cleaned):
        raise JobValidationError(
            "error_code contains invalid characters."
        )
    return cleaned


def sanitize_error_message(raw_message: str | None) -> str | None:
    """Sanitize a stored error message, redacting secrets/URLs/tracebacks (<= 500 chars)."""
    if raw_message is None:
        return None
    if not isinstance(raw_message, str):
        raise JobValidationError("error_message must be a string.")

    text_val = _TRACEBACK_MARKER_REGEX.sub("[traceback redacted]", raw_message)
    text_val = _FILE_LINE_FRAME_REGEX.sub("[stack frame redacted]", text_val)
    text_val = _URI_CREDENTIALS_REGEX.sub(r"\1[redacted-url]", text_val)
    text_val = _BEARER_TOKEN_REGEX.sub(r"\1 [redacted]", text_val)
    text_val = _JWT_REGEX.sub("[redacted-jwt]", text_val)
    text_val = _SENSITIVE_KV_REGEX.sub(r"\1\2[redacted]", text_val)
    text_val = _CONTROL_CHARS_REGEX.sub(" ", text_val)
    text_val = " ".join(text_val.split()).strip()

    if not text_val:
        return "Job execution failed."
    if len(text_val) > MAX_ERROR_MESSAGE_LENGTH:
        return text_val[: MAX_ERROR_MESSAGE_LENGTH - 3].rstrip() + "..."
    return text_val


def sanitize_cancel_reason(raw_reason: str | None) -> str | None:
    """Sanitize an optional cancellation reason (<= 200 chars, no control chars)."""
    if raw_reason is None:
        return None
    if not isinstance(raw_reason, str):
        raise JobValidationError("cancel_reason must be a string.")
    if "\x00" in raw_reason:
        raise JobValidationError("cancel_reason must not contain NUL bytes.")
    cleaned = _CONTROL_CHARS_REGEX.sub(" ", raw_reason)
    cleaned = _URI_CREDENTIALS_REGEX.sub(r"\1[redacted-url]", cleaned)
    cleaned = _SENSITIVE_KV_REGEX.sub(r"\1\2[redacted]", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_CANCEL_REASON_LENGTH:
        raise JobValidationError(
            f"cancel_reason cannot exceed {MAX_CANCEL_REASON_LENGTH} characters."
        )
    return cleaned


def sanitize_progress_message(raw_message: str | None) -> str | None:
    """Sanitize an optional progress message (<= 200 chars, no control chars)."""
    if raw_message is None:
        return None
    if not isinstance(raw_message, str):
        raise JobValidationError("progress_message must be a string.")
    if "\x00" in raw_message:
        raise JobValidationError("progress_message must not contain NUL bytes.")
    cleaned = _CONTROL_CHARS_REGEX.sub(" ", raw_message)
    cleaned = _URI_CREDENTIALS_REGEX.sub(r"\1[redacted-url]", cleaned)
    cleaned = _SENSITIVE_KV_REGEX.sub(r"\1\2[redacted]", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_PROGRESS_MESSAGE_LENGTH:
        return cleaned[: MAX_PROGRESS_MESSAGE_LENGTH - 3].rstrip() + "..."
    return cleaned
