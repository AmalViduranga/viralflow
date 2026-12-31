"""Safe handler execution context for ViralFlow AI Worker (VF-041).

Intentionally excludes internal fencing ``lease_token`` values and raw
SQLAlchemy ``Session`` handles so job handlers cannot bypass lease fencing,
leak fencing tokens, or hold database transactions open during execution.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
import threading
import uuid

from app.jobs.contracts import ensure_utc_datetime
from app.jobs.lifecycle import sanitize_progress_message
from worker.exceptions import HandlerCancelledError

ProgressReporter = Callable[[int, str | None], None]


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Scoped execution context passed to allowlisted ``JobHandler.execute(...)`` calls."""

    job_id: uuid.UUID
    channel_id: uuid.UUID
    attempt_id: uuid.UUID
    attempt_number: int
    job_type: str
    temp_dir: Path
    cancel_event: threading.Event
    execution_deadline_at: datetime
    _progress_reporter: ProgressReporter | None = None

    def __post_init__(self) -> None:
        if self.attempt_number < 1:
            raise ValueError("attempt_number must be >= 1.")
        object.__setattr__(
            self,
            "execution_deadline_at",
            ensure_utc_datetime(
                self.execution_deadline_at, field_name="execution_deadline_at"
            ),
        )

    def is_cancelled(self) -> bool:
        """Return True if cooperative cancellation or local lease-loss abort has been signaled."""
        return self.cancel_event.is_set()

    def check_cancelled(self) -> None:
        """Raise ``HandlerCancelledError`` immediately if cancellation has been signaled."""
        if self.cancel_event.is_set():
            raise HandlerCancelledError("Job execution was cancelled cooperatively.")

    def remaining_deadline_seconds(self, *, now: datetime | None = None) -> float:
        """Return non-negative seconds remaining until ``execution_deadline_at``."""
        current = (
            ensure_utc_datetime(now, field_name="now")
            if now is not None
            else datetime.now(UTC)
        )
        return max(0.0, (self.execution_deadline_at - current).total_seconds())

    def report_progress(self, percent: int, message: str | None = None) -> None:
        """Report bounded progress (0..100) with sanitized message to the worker runtime."""
        if isinstance(percent, bool) or not isinstance(percent, int):
            raise ValueError("percent must be an integer between 0 and 100.")
        if not (0 <= percent <= 100):
            raise ValueError("percent must be between 0 and 100.")
        sanitized_msg = sanitize_progress_message(message)
        if self._progress_reporter is not None:
            self._progress_reporter(percent, sanitized_msg)

    def __repr__(self) -> str:
        return (
            f"<ExecutionContext job_id={self.job_id!r} "
            f"channel_id={self.channel_id!r} "
            f"attempt_id={self.attempt_id!r} "
            f"attempt_number={self.attempt_number} "
            f"job_type={self.job_type!r}>"
        )
