"""Controlled development/testing mock job handlers for end-to-end verification (VF-045).

Security & operational guarantees:
- Strictly non-production: gated behind ``ENABLE_MOCK_HANDLERS=true`` and
  ``APP_ENV != production`` at configuration, registry, executor, and isolated
  subprocess layers.
- Zero external network calls, zero AI/TTS/FFmpeg/OAuth/publishing calls, zero
  database credentials, and zero secret reads.
- Strict Pydantic v2 input and output schemas (``extra="forbid"``, ``strict=True``)
  reusing authoritative backend payload definitions from ``app.jobs.policies``.
- Every successful output explicitly includes ``"simulated": true``.
- Temporary files written during verification stay strictly inside
  ``context.temp_dir`` and are bounded well below 4 KiB so ``AttemptWorkspaceManager``
  cleans them up deterministically on success, failure, cancellation, or timeout.
"""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.jobs.policies import MockNoopPayload, MockPipelineSimulationPayload
from worker.context import ExecutionContext
from worker.exceptions import (
    HandlerTimeoutError,
    PermanentHandlerError,
    RetryableHandlerError,
    WorkspacePathViolationError,
)
from worker.registry import JobHandler, JobHandlerRegistry

MOCK_PIPELINE_SCENARIOS: tuple[str, ...] = (
    "succeed",
    "transient_fail_then_succeed",
    "permanent_fail",
    "timeout",
    "slow_cancellable",
    "temp_file_check",
)

_CANCEL_POLL_SLICE_SECONDS = 0.025
_TEMP_FILE_MAX_BYTES = 4096


class MockNoopOutput(BaseModel):
    """Strict output schema for ``mock_noop``."""

    model_config = ConfigDict(extra="forbid", strict=True)

    simulated: Literal[True] = True
    job_type: Literal["mock_noop"] = "mock_noop"
    status: Literal["completed"] = "completed"
    attempt_number: int = Field(ge=1)
    label: str | None = Field(default=None, min_length=1, max_length=80)
    message: str = Field(min_length=1, max_length=200)


class MockPipelineSimulationOutput(BaseModel):
    """Strict output schema for ``mock_pipeline_simulation``."""

    model_config = ConfigDict(extra="forbid", strict=True)

    simulated: Literal[True] = True
    job_type: Literal["mock_pipeline_simulation"] = "mock_pipeline_simulation"
    scenario: Literal[
        "succeed",
        "transient_fail_then_succeed",
        "permanent_fail",
        "timeout",
        "slow_cancellable",
        "temp_file_check",
    ]
    attempt_number: int = Field(ge=1)
    label: str | None = Field(default=None, min_length=1, max_length=80)
    steps_completed: list[str]
    step_delay_ms: int = Field(ge=0, le=2000)
    temp_file_verified: bool = False
    temp_file_bytes: int | None = Field(default=None, ge=0, le=_TEMP_FILE_MAX_BYTES)
    summary: str = Field(min_length=1, max_length=240)


def _sleep_cancellable(delay_seconds: float, context: ExecutionContext) -> None:
    """Sleep in short slices while checking cooperative cancellation immediately."""
    context.check_cancelled()
    if delay_seconds <= 0.0:
        return
    deadline = time.monotonic() + delay_seconds
    while True:
        context.check_cancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return
        slice_sec = min(_CANCEL_POLL_SLICE_SECONDS, remaining)
        if context.cancel_event.wait(timeout=slice_sec):
            context.check_cancelled()


def _write_verified_temp_artifact(
    context: ExecutionContext,
    *,
    filename: str,
    scenario: str,
) -> int:
    """Write a bounded synthetic file (< 4 KiB) strictly inside ``context.temp_dir``."""
    base_dir = context.temp_dir.resolve()
    target = (base_dir / filename).resolve()
    if not target.is_relative_to(base_dir) or target == base_dir:
        raise WorkspacePathViolationError(
            "Mock temporary artifact path escaped attempt workspace."
        )
    content = (
        f"viralflow-simulated-artifact\n"
        f"job_id={context.job_id}\n"
        f"attempt_id={context.attempt_id}\n"
        f"attempt_number={context.attempt_number}\n"
        f"scenario={scenario}\n"
        f"simulated=true\n"
    ).encode("utf-8")
    if len(content) >= _TEMP_FILE_MAX_BYTES:
        raise PermanentHandlerError(
            "Synthetic mock artifact exceeded 4 KiB safety limit.",
            error_code="mock_temp_artifact_too_large",
        )
    target.write_bytes(content)
    read_back = target.read_bytes()
    if read_back != content:
        raise PermanentHandlerError(
            "Synthetic mock artifact verification mismatch.",
            error_code="mock_temp_artifact_corrupt",
        )
    return len(read_back)


class MockNoopHandler:
    """Deterministic zero-cost no-op verification handler (``mock_noop``)."""

    job_type: str = "mock_noop"
    is_simulated: bool = True
    handler_factory_id: str = "mock_noop"
    input_model: type[BaseModel] = MockNoopPayload
    output_model: type[BaseModel] = MockNoopOutput

    def execute(
        self,
        payload: BaseModel,
        context: ExecutionContext,
    ) -> MockNoopOutput:
        assert isinstance(payload, MockNoopPayload)
        context.check_cancelled()
        context.report_progress(0, "Starting simulated no-op verification")
        context.check_cancelled()
        context.report_progress(100, "Simulated no-op verification completed")
        return MockNoopOutput(
            simulated=True,
            attempt_number=context.attempt_number,
            label=payload.label,
            message="Simulated no-op job completed without external API calls.",
        )


class MockPipelineSimulationHandler:
    """Deterministic multi-stage pipeline simulator covering all 6 VF-045 scenarios."""

    job_type: str = "mock_pipeline_simulation"
    is_simulated: bool = True
    handler_factory_id: str = "mock_pipeline_simulation"
    input_model: type[BaseModel] = MockPipelineSimulationPayload
    output_model: type[BaseModel] = MockPipelineSimulationOutput

    def execute(
        self,
        payload: BaseModel,
        context: ExecutionContext,
    ) -> MockPipelineSimulationOutput:
        assert isinstance(payload, MockPipelineSimulationPayload)
        scenario = payload.scenario
        step_delay = payload.step_delay_ms / 1000.0

        context.check_cancelled()
        context.report_progress(0, f"Initializing simulated pipeline ({scenario})")

        if scenario == "succeed":
            return self._run_succeed(payload, context, step_delay)
        if scenario == "transient_fail_then_succeed":
            return self._run_transient_fail_then_succeed(payload, context, step_delay)
        if scenario == "permanent_fail":
            return self._run_permanent_fail(context, step_delay)
        if scenario == "timeout":
            self._run_timeout(context)
            raise HandlerTimeoutError(
                "Simulated execution timeout exceeded deadline.",
                error_code="handler_timeout",
            )
        if scenario == "slow_cancellable":
            return self._run_slow_cancellable(payload, context, step_delay)
        if scenario == "temp_file_check":
            return self._run_temp_file_check(payload, context, step_delay)

        raise PermanentHandlerError(
            f"Unsupported mock pipeline scenario '{scenario}'.",
            error_code="invalid_mock_scenario",
        )

    def _run_succeed(
        self,
        payload: MockPipelineSimulationPayload,
        context: ExecutionContext,
        step_delay: float,
    ) -> MockPipelineSimulationOutput:
        steps: list[str] = ["initialized"]
        _sleep_cancellable(step_delay, context)
        context.report_progress(25, "Simulating script preparation stage")
        steps.append("script_stage")

        _sleep_cancellable(step_delay, context)
        context.report_progress(50, "Simulating voice synthesis stage")
        steps.append("voice_stage")

        _sleep_cancellable(step_delay, context)
        context.report_progress(75, "Simulating render assembly stage")
        steps.append("render_stage")

        _sleep_cancellable(step_delay, context)
        context.report_progress(100, "Simulated pipeline completed")
        steps.append("completed")

        return MockPipelineSimulationOutput(
            simulated=True,
            scenario="succeed",
            attempt_number=context.attempt_number,
            label=payload.label,
            steps_completed=steps,
            step_delay_ms=payload.step_delay_ms,
            temp_file_verified=False,
            temp_file_bytes=None,
            summary="Simulated pipeline succeeded without AI, TTS, FFmpeg, or publishing calls.",
        )

    def _run_transient_fail_then_succeed(
        self,
        payload: MockPipelineSimulationPayload,
        context: ExecutionContext,
        step_delay: float,
    ) -> MockPipelineSimulationOutput:
        steps: list[str] = ["initialized"]
        _sleep_cancellable(step_delay, context)
        context.report_progress(25, "Simulating stage 1")
        steps.append("stage_1")

        _sleep_cancellable(step_delay, context)
        context.report_progress(50, "Simulating stage 2")
        steps.append("stage_2")

        if context.attempt_number == 1:
            # Write a tiny temp file before failing to prove cleanup on transient failure too.
            _write_verified_temp_artifact(
                context,
                filename="transient_attempt_1.txt",
                scenario="transient_fail_then_succeed",
            )
            raise RetryableHandlerError(
                "Simulated transient failure on attempt 1; eligible for automatic retry.",
                error_code="mock_transient_failure",
            )

        _sleep_cancellable(step_delay, context)
        context.report_progress(75, "Simulating retry recovery stage")
        steps.append("retry_recovery")

        _sleep_cancellable(step_delay, context)
        context.report_progress(100, "Simulated pipeline completed after automatic retry")
        steps.append("completed")

        return MockPipelineSimulationOutput(
            simulated=True,
            scenario="transient_fail_then_succeed",
            attempt_number=context.attempt_number,
            label=payload.label,
            steps_completed=steps,
            step_delay_ms=payload.step_delay_ms,
            temp_file_verified=False,
            temp_file_bytes=None,
            summary=(
                f"Simulated pipeline succeeded on attempt {context.attempt_number} "
                "after transient retry."
            ),
        )

    def _run_permanent_fail(
        self,
        context: ExecutionContext,
        step_delay: float,
    ) -> MockPipelineSimulationOutput:
        _sleep_cancellable(step_delay, context)
        context.report_progress(25, "Simulating non-retryable validation failure")
        _write_verified_temp_artifact(
            context,
            filename="permanent_fail_marker.txt",
            scenario="permanent_fail",
        )
        raise PermanentHandlerError(
            "Simulated permanent non-retryable failure.",
            error_code="mock_permanent_failure",
        )

    def _run_timeout(self, context: ExecutionContext) -> None:
        context.report_progress(25, "Simulating hung execution past deadline")
        # Write a bounded temp artifact so timeout cleanup is also verified deterministically.
        _write_verified_temp_artifact(
            context,
            filename="timeout_marker.txt",
            scenario="timeout",
        )

        # In isolated subprocess mode, intentionally block past execution_deadline_at
        # (ignoring cooperative cancel) so JobExecutor exercises hard timeout and OS
        # process termination even while heartbeats remain active.
        if os.environ.get("VIRALFLOW_ISOLATED_HANDLER") == "1":
            remaining = context.remaining_deadline_seconds()
            hang_seconds = min(max(remaining + 10.0, 12.0), 320.0)
            hang_until = time.monotonic() + hang_seconds
            while time.monotonic() < hang_until:
                time.sleep(0.05)
            return

        # Direct in-process test mode: wait only until the execution deadline passes,
        # then raise HandlerTimeoutError cleanly without leaking a stuck test thread.
        while True:
            rem = context.remaining_deadline_seconds()
            if rem <= 0.0:
                return
            if context.cancel_event.wait(timeout=min(0.05, rem)):
                return

    def _run_slow_cancellable(
        self,
        payload: MockPipelineSimulationPayload,
        context: ExecutionContext,
        step_delay: float,
    ) -> MockPipelineSimulationOutput:
        _write_verified_temp_artifact(
            context,
            filename="slow_cancellable_marker.txt",
            scenario="slow_cancellable",
        )
        steps: list[str] = ["initialized"]
        # Ten cooperative checkpoints (25%, 50%, 75%, 100%) giving operators and
        # automated tests an ample window to cancel cleanly while remaining fast
        # when step_delay_ms is small.
        stages: tuple[tuple[int, str, str], ...] = (
            (10, "stage_01", "Simulating cancellable stage 1 of 10"),
            (20, "stage_02", "Simulating cancellable stage 2 of 10"),
            (25, "stage_03", "Simulating cancellable stage 3 of 10"),
            (35, "stage_04", "Simulating cancellable stage 4 of 10"),
            (50, "stage_05", "Simulating cancellable stage 5 of 10"),
            (60, "stage_06", "Simulating cancellable stage 6 of 10"),
            (75, "stage_07", "Simulating cancellable stage 7 of 10"),
            (85, "stage_08", "Simulating cancellable stage 8 of 10"),
            (95, "stage_09", "Simulating cancellable stage 9 of 10"),
            (100, "stage_10", "Simulated cancellable pipeline completed"),
        )
        for percent, stage_key, message in stages:
            _sleep_cancellable(step_delay, context)
            context.check_cancelled()
            context.report_progress(percent, message)
            steps.append(stage_key)

        return MockPipelineSimulationOutput(
            simulated=True,
            scenario="slow_cancellable",
            attempt_number=context.attempt_number,
            label=payload.label,
            steps_completed=steps,
            step_delay_ms=payload.step_delay_ms,
            temp_file_verified=True,
            temp_file_bytes=None,
            summary="Simulated slow cancellable pipeline ran to completion without cancellation.",
        )

    def _run_temp_file_check(
        self,
        payload: MockPipelineSimulationPayload,
        context: ExecutionContext,
        step_delay: float,
    ) -> MockPipelineSimulationOutput:
        steps: list[str] = ["initialized"]
        _sleep_cancellable(step_delay, context)
        context.report_progress(25, "Writing bounded temporary artifact in attempt workspace")
        written_bytes = _write_verified_temp_artifact(
            context,
            filename="mock_temp_artifact.txt",
            scenario="temp_file_check",
        )
        steps.append("temp_file_written")

        _sleep_cancellable(step_delay, context)
        context.report_progress(50, "Verified temporary workspace isolation")
        steps.append("temp_file_verified")

        _sleep_cancellable(step_delay, context)
        context.report_progress(75, "Finalizing simulated workspace check")
        steps.append("cleanup_delegated_to_worker")

        _sleep_cancellable(step_delay, context)
        context.report_progress(100, "Temporary workspace verification completed")
        steps.append("completed")

        # Leave artifact inside attempt_dir so AttemptWorkspaceManager verifies
        # deterministic post-attempt deletion of files and parent directories.
        assert (Path(context.temp_dir) / "mock_temp_artifact.txt").is_file()

        return MockPipelineSimulationOutput(
            simulated=True,
            scenario="temp_file_check",
            attempt_number=context.attempt_number,
            label=payload.label,
            steps_completed=steps,
            step_delay_ms=payload.step_delay_ms,
            temp_file_verified=True,
            temp_file_bytes=written_bytes,
            summary=(
                f"Wrote and verified {written_bytes}-byte synthetic artifact inside "
                "isolated attempt workspace."
            ),
        )


MOCK_HANDLER_FACTORIES: dict[str, Callable[[], JobHandler]] = {
    "mock_noop": MockNoopHandler,
    "mock_pipeline_simulation": MockPipelineSimulationHandler,
}


def register_mock_handlers(registry: JobHandlerRegistry) -> None:
    """Register allowlisted VF-045 mock handlers on a non-production registry."""
    registry.register(MockNoopHandler())
    registry.register(MockPipelineSimulationHandler())
