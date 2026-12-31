"""Unit tests for JobHandlerRegistry, ExecutionContext, and production mock lockout (VF-041)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
import threading
import uuid

from pydantic import BaseModel, ConfigDict, Field
import pytest

from worker.config import WorkerAppEnvironment
from worker.context import ExecutionContext
from worker.exceptions import (
    DuplicateHandlerRegistrationError,
    HandlerCancelledError,
    HandlerInputValidationError,
    HandlerOutputValidationError,
    MockHandlersDisabledError,
    PermanentHandlerError,
    RetryableHandlerError,
    UnsupportedJobTypeError,
)
from worker.registry import JobHandlerRegistry


class _EchoInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    topic: str = Field(min_length=1, max_length=100)
    repeat: int = Field(default=1, ge=1, le=5)


class _EchoOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    result: str
    count: int


class _LooseModel(BaseModel):
    topic: str


class _TestEchoHandler:
    job_type = "test_echo_job"
    input_model = _EchoInput
    output_model = _EchoOutput
    is_simulated = False

    def execute(self, payload: _EchoInput, context: ExecutionContext) -> _EchoOutput:
        context.check_cancelled()
        context.report_progress(50, "Running echo")
        return _EchoOutput(result=payload.topic * payload.repeat, count=payload.repeat)


class _TestMockHandler:
    job_type = "mock_test_only"
    input_model = _EchoInput
    output_model = _EchoOutput
    is_simulated = True

    def execute(self, payload: _EchoInput, context: ExecutionContext) -> _EchoOutput:
        return _EchoOutput(result=payload.topic, count=1)


class _OversizedOutputHandler:
    job_type = "test_oversized_out"
    input_model = _EchoInput
    output_model = _EchoOutput
    is_simulated = False

    def execute(self, payload: _EchoInput, context: ExecutionContext) -> _EchoOutput:
        return _EchoOutput(result="x" * 40_000, count=1)


class _RetryableFailHandler:
    job_type = "test_retryable_fail"
    input_model = _EchoInput
    output_model = _EchoOutput
    is_simulated = False

    def execute(self, payload: _EchoInput, context: ExecutionContext) -> _EchoOutput:
        raise RetryableHandlerError("Upstream 503", error_code="upstream_503")


class _PermanentFailHandler:
    job_type = "test_permanent_fail"
    input_model = _EchoInput
    output_model = _EchoOutput
    is_simulated = False

    def execute(self, payload: _EchoInput, context: ExecutionContext) -> _EchoOutput:
        raise PermanentHandlerError("Unsupported media codec", error_code="bad_codec")


def _make_context(
    tmp_path: Path,
    *,
    cancel_event: threading.Event | None = None,
    progress_sink: list[tuple[int, str | None]] | None = None,
) -> ExecutionContext:
    sink = progress_sink if progress_sink is not None else []
    return ExecutionContext(
        job_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        attempt_id=uuid.uuid4(),
        attempt_number=1,
        job_type="test_echo_job",
        temp_dir=tmp_path,
        cancel_event=cancel_event or threading.Event(),
        execution_deadline_at=datetime.now(UTC) + timedelta(seconds=60),
        _progress_reporter=lambda pct, msg: sink.append((pct, msg)),
    )


def test_registry_registration_duplicates_and_strict_schema_requirements() -> None:
    """Registry enforces valid slugs, extra='forbid' schemas, and unique job_types."""
    reg = JobHandlerRegistry(app_env=WorkerAppEnvironment.DEVELOPMENT, enable_mock_handlers=False)
    reg.register(_TestEchoHandler())
    assert reg.is_registered("test_echo_job")
    assert reg.supported_job_types() == ("test_echo_job",)

    with pytest.raises(DuplicateHandlerRegistrationError):
        reg.register(_TestEchoHandler())

    # Model without extra='forbid' must be rejected at registration.
    class _BadModelHandler:
        job_type = "test_bad_schema"
        input_model = _LooseModel
        output_model = _EchoOutput
        is_simulated = False

        def execute(self, payload: _LooseModel, context: ExecutionContext) -> _EchoOutput:
            return _EchoOutput(result=payload.topic, count=1)

    with pytest.raises(ValueError, match="extra='forbid'"):
        reg.register(_BadModelHandler())

    # Unregistered / malformed job types fail closed with unsupported_job_type.
    with pytest.raises(UnsupportedJobTypeError) as exc_info:
        reg.resolve("nonexistent_job")
    assert exc_info.value.error_code == "unsupported_job_type"
    assert exc_info.value.retryable is False

    with pytest.raises(UnsupportedJobTypeError):
        reg.resolve("INVALID; DROP TABLE jobs;")


def test_registry_input_output_validation_size_caps_and_error_classification(
    tmp_path: Path,
) -> None:
    """Validates inputs before execution, bounds outputs, and preserves error retryability."""
    reg = JobHandlerRegistry(app_env=WorkerAppEnvironment.DEVELOPMENT, enable_mock_handlers=False)
    reg.register(_TestEchoHandler())
    reg.register(_OversizedOutputHandler())
    reg.register(_RetryableFailHandler())
    reg.register(_PermanentFailHandler())

    progress_events: list[tuple[int, str | None]] = []
    ctx = _make_context(tmp_path, progress_sink=progress_events)
    assert not hasattr(ctx, "lease_token")
    assert not hasattr(ctx, "session")

    result = reg.execute_handler("test_echo_job", {"topic": "hi", "repeat": 2}, ctx)
    assert result == {"count": 2, "result": "hihi"}
    assert progress_events == [(50, "Running echo")]

    # Extra unknown field or forbidden secret key rejected before handler executes.
    with pytest.raises(HandlerInputValidationError) as exc_in:
        reg.execute_handler("test_echo_job", {"topic": "hi", "extra_field": 1}, ctx)
    assert exc_in.value.error_code == "invalid_job_input"

    with pytest.raises(HandlerInputValidationError):
        reg.execute_handler("test_echo_job", {"topic": "hi", "api_key": "secret"}, ctx)

    # Oversized output (> 32,768 B) rejected before persistence.
    with pytest.raises(HandlerOutputValidationError) as exc_out:
        reg.execute_handler("test_oversized_out", {"topic": "hi"}, ctx)
    assert exc_out.value.error_code == "invalid_job_output"

    # Retryable vs permanent handler exceptions preserve classification.
    with pytest.raises(RetryableHandlerError) as exc_retry:
        reg.execute_handler("test_retryable_fail", {"topic": "hi"}, ctx)
    assert exc_retry.value.retryable is True and exc_retry.value.error_code == "upstream_503"

    with pytest.raises(PermanentHandlerError) as exc_perm:
        reg.execute_handler("test_permanent_fail", {"topic": "hi"}, ctx)
    assert exc_perm.value.retryable is False and exc_perm.value.error_code == "bad_codec"


def test_production_blocks_mock_registration_resolution_and_previously_queued_mock_jobs(
    tmp_path: Path,
) -> None:
    """Production hard-rejects mock_* registration, listing, and execution."""
    with pytest.raises(MockHandlersDisabledError):
        JobHandlerRegistry(app_env=WorkerAppEnvironment.PRODUCTION, enable_mock_handlers=True)

    prod_reg = JobHandlerRegistry(
        app_env=WorkerAppEnvironment.PRODUCTION, enable_mock_handlers=False
    )
    prod_reg.register(_TestEchoHandler())

    with pytest.raises(MockHandlersDisabledError) as exc_reg:
        prod_reg.register(_TestMockHandler())
    assert exc_reg.value.error_code == "mock_disabled_in_production"

    # Attempting to execute a previously queued mock_* job in production fails closed!
    ctx = _make_context(tmp_path)
    with pytest.raises(MockHandlersDisabledError):
        prod_reg.execute_handler("mock_noop", {}, ctx)

    # Dev with enable_mock_handlers=True allows registering test-only mock handler.
    dev_reg = JobHandlerRegistry(
        app_env=WorkerAppEnvironment.DEVELOPMENT, enable_mock_handlers=True
    )
    dev_reg.register(_TestMockHandler())
    assert "mock_test_only" in dev_reg.supported_job_types()


def test_registry_normalizes_app_env_strings_and_enums_while_preserving_prod_guards(
    tmp_path: Path,
) -> None:
    """Validates lowercase, mixed-case, whitespace-padded string and enum app_env inputs."""
    # Valid lowercase string.
    dev_str_reg = JobHandlerRegistry(app_env="development", enable_mock_handlers=True)
    assert dev_str_reg.mock_handlers_allowed is True
    dev_str_reg.register(_TestMockHandler())
    assert "mock_test_only" in dev_str_reg.supported_job_types()

    # Mixed-case & whitespace-padded non-production string.
    testing_str_reg = JobHandlerRegistry(app_env="  TeStInG \t", enable_mock_handlers=True)
    assert testing_str_reg.mock_handlers_allowed is True
    testing_str_reg.register(_TestMockHandler())

    # Enum input with mocks disabled stays fail-closed.
    enum_reg = JobHandlerRegistry(
        app_env=WorkerAppEnvironment.DEVELOPMENT, enable_mock_handlers=False
    )
    assert enum_reg.mock_handlers_allowed is False
    with pytest.raises(MockHandlersDisabledError):
        enum_reg.register(_TestMockHandler())

    # Whitespace-padded mixed-case production string enforces hard mock lockout.
    with pytest.raises(MockHandlersDisabledError):
        JobHandlerRegistry(app_env="  PrOdUcTiOn  ", enable_mock_handlers=True)

    prod_str_reg = JobHandlerRegistry(app_env="  PRODUCTION\n", enable_mock_handlers=False)
    assert prod_str_reg.mock_handlers_allowed is False
    with pytest.raises(MockHandlersDisabledError):
        prod_str_reg.register(_TestMockHandler())
    with pytest.raises(MockHandlersDisabledError):
        prod_str_reg.execute_handler("mock_noop", {}, _make_context(tmp_path))

    # Unknown environment string fails fast with ValueError.
    with pytest.raises(ValueError):
        JobHandlerRegistry(app_env="staging", enable_mock_handlers=False)


def test_execution_context_cancellation_progress_and_deadline_contracts(
    tmp_path: Path,
) -> None:
    """ExecutionContext enforces progress bounds, cancellation signaling, and deadline math."""
    cancel = threading.Event()
    progress_sink: list[tuple[int, str | None]] = []
    ctx = _make_context(tmp_path, cancel_event=cancel, progress_sink=progress_sink)

    assert ctx.is_cancelled() is False
    assert ctx.remaining_deadline_seconds() > 0

    ctx.report_progress(100, "Completed")
    assert progress_sink == [(100, "Completed")]

    with pytest.raises(ValueError):
        ctx.report_progress(101)
    with pytest.raises(ValueError):
        ctx.report_progress(True)  # type: ignore[arg-type]

    cancel.set()
    assert ctx.is_cancelled() is True
    with pytest.raises(HandlerCancelledError):
        ctx.check_cancelled()
