"""Strict closed allowlist JobHandler protocol and JobHandlerRegistry (VF-041).

Security guarantees:
- Only explicitly registered Python ``JobHandler`` instances can be dispatched.
- Zero ``eval``, ``exec``, ``importlib`` dynamic loading from payloads, or
  ``shell=True`` subprocess execution.
- Strict Pydantic v2 input AND output schemas (``extra="forbid"`` required on both).
- Enforces existing compact UTF-8 and PostgreSQL JSONB byte limits on both
  inputs (16,384 B / 24,576 B) and outputs (32,768 B / 49,152 B).
- Hard-blocks ``mock_*`` and ``is_simulated=True`` handlers in ``APP_ENV=production``
  or whenever ``enable_mock_handlers=False`` at registration, resolution,
  supported-type listing, AND execution layers.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ValidationError

from app.jobs.exceptions import JobPayloadTooLargeError, JobValidationError
from app.jobs.policies import is_mock_job_type, validate_and_canonicalize_json_object
from app.models.job import (
    JOB_INPUT_PAYLOAD_APP_MAX_BYTES,
    JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES,
    JOB_RESULT_PAYLOAD_APP_MAX_BYTES,
    JOB_RESULT_PAYLOAD_DB_TEXT_MAX_BYTES,
    JOB_TYPE_REGEX,
)
from worker.config import WorkerAppEnvironment
from worker.context import ExecutionContext
from worker.exceptions import (
    DuplicateHandlerRegistrationError,
    HandlerInputValidationError,
    HandlerOutputValidationError,
    MockHandlersDisabledError,
    UnsupportedJobTypeError,
)


@runtime_checkable
class JobHandler(Protocol):
    """Protocol implemented by all allowlisted ViralFlow background job handlers."""

    @property
    def job_type(self) -> str: ...

    @property
    def input_model(self) -> type[BaseModel]: ...

    @property
    def output_model(self) -> type[BaseModel]: ...

    @property
    def is_simulated(self) -> bool: ...

    def execute(
        self,
        payload: Any,
        context: ExecutionContext,
    ) -> BaseModel:
        """Execute job work outside any DB transaction and return a typed output model."""
        ...


def _assert_strict_pydantic_model(model: type[BaseModel], *, role: str) -> None:
    if not isinstance(model, type) or not issubclass(model, BaseModel):
        raise TypeError(f"Handler {role} must be a Pydantic BaseModel subclass.")
    extra_mode = model.model_config.get("extra")
    if extra_mode != "forbid":
        raise ValueError(
            f"Handler {role} '{model.__name__}' must configure extra='forbid' "
            "to prevent unvalidated fields."
        )


class JobHandlerRegistry:
    """Closed, fail-closed registry mapping allowlisted ``job_type`` slugs to handlers."""

    def __init__(
        self,
        *,
        app_env: WorkerAppEnvironment | str = WorkerAppEnvironment.DEVELOPMENT,
        enable_mock_handlers: bool = False,
    ) -> None:
        normalized_env = (
            app_env
            if isinstance(app_env, WorkerAppEnvironment)
            else WorkerAppEnvironment(str(app_env).strip().lower())
        )
        if normalized_env is WorkerAppEnvironment.PRODUCTION and enable_mock_handlers:
            raise MockHandlersDisabledError(
                "Mock handlers cannot be enabled when APP_ENV is 'production'."
            )
        self._app_env = normalized_env
        self._enable_mock_handlers = enable_mock_handlers
        self._handlers: dict[str, JobHandler] = {}

    @property
    def mock_handlers_allowed(self) -> bool:
        return (
            self._app_env is not WorkerAppEnvironment.PRODUCTION
            and self._enable_mock_handlers
        )

    def register(self, handler: JobHandler) -> None:
        """Register an allowlisted handler after strict format, schema, and mock-policy checks."""
        if not isinstance(handler, JobHandler):
            raise TypeError("Handler must implement the JobHandler protocol.")

        job_type = handler.job_type
        if not isinstance(job_type, str) or not JOB_TYPE_REGEX.fullmatch(job_type):
            raise ValueError(f"Invalid handler job_type format: {job_type!r}.")

        if (is_mock_job_type(job_type) or handler.is_simulated) and not self.mock_handlers_allowed:
            raise MockHandlersDisabledError(
                f"Simulated/mock handler '{job_type}' cannot be registered when "
                "mock handlers are disabled or in production."
            )

        _assert_strict_pydantic_model(handler.input_model, role="input_model")
        _assert_strict_pydantic_model(handler.output_model, role="output_model")

        if job_type in self._handlers:
            raise DuplicateHandlerRegistrationError(
                f"Handler for job_type '{job_type}' is already registered."
            )

        self._handlers[job_type] = handler

    def is_registered(self, job_type: str) -> bool:
        return job_type in self._handlers

    def supported_job_types(self) -> tuple[str, ...]:
        """Return allowlisted job types eligible for claiming (never includes mock_* in prod)."""
        return tuple(
            jt
            for jt, handler in sorted(self._handlers.items())
            if (not is_mock_job_type(jt) and not handler.is_simulated)
            or self.mock_handlers_allowed
        )

    def resolve(self, job_type: str) -> JobHandler:
        """Resolve an allowlisted handler or fail closed with a sanitized error."""
        if not isinstance(job_type, str) or not JOB_TYPE_REGEX.fullmatch(job_type):
            raise UnsupportedJobTypeError("Requested job type is not supported.")

        if is_mock_job_type(job_type) and not self.mock_handlers_allowed:
            raise MockHandlersDisabledError(
                "Mock job types are disabled in this environment."
            )

        handler = self._handlers.get(job_type)
        if handler is None:
            raise UnsupportedJobTypeError(
                f"Job type '{job_type}' is not supported by this worker."
            )

        if handler.is_simulated and not self.mock_handlers_allowed:
            raise MockHandlersDisabledError(
                "Simulated job types are disabled in this environment."
            )

        return handler

    def validate_input(self, job_type: str, raw_payload: Any) -> BaseModel:
        """Validate raw job input against size/security caps and handler's strict Pydantic model."""
        handler = self.resolve(job_type)
        try:
            canonical = validate_and_canonicalize_json_object(
                raw_payload,
                app_max_bytes=JOB_INPUT_PAYLOAD_APP_MAX_BYTES,
                db_text_max_bytes=JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES,
                field_name="input_payload",
            )
        except (JobPayloadTooLargeError, JobValidationError) as exc:
            raise HandlerInputValidationError(exc.message) from None

        try:
            return handler.input_model.model_validate(canonical)
        except ValidationError:
            raise HandlerInputValidationError(
                f"Input payload failed strict schema validation for job_type '{job_type}'."
            ) from None

    def validate_output(self, job_type: str, raw_output: Any) -> dict[str, Any]:
        """Validate handler output against strict output model and PostgreSQL result size bounds."""
        handler = self.resolve(job_type)
        if isinstance(raw_output, handler.output_model):
            parsed = raw_output
        elif isinstance(raw_output, BaseModel):
            raise HandlerOutputValidationError(
                f"Handler '{job_type}' returned unexpected output model type."
            )
        else:
            try:
                parsed = handler.output_model.model_validate(raw_output)
            except ValidationError:
                raise HandlerOutputValidationError(
                    f"Output payload failed strict schema validation for job_type '{job_type}'."
                ) from None

        dumped = parsed.model_dump(mode="json")
        try:
            return validate_and_canonicalize_json_object(
                dumped,
                app_max_bytes=JOB_RESULT_PAYLOAD_APP_MAX_BYTES,
                db_text_max_bytes=JOB_RESULT_PAYLOAD_DB_TEXT_MAX_BYTES,
                field_name="result_payload",
            )
        except (JobPayloadTooLargeError, JobValidationError) as exc:
            raise HandlerOutputValidationError(exc.message) from None

    def execute_handler(
        self,
        job_type: str,
        raw_payload: Any,
        context: ExecutionContext,
    ) -> dict[str, Any]:
        """Validate input, invoke allowlisted handler, and validate bounded output."""
        handler = self.resolve(job_type)
        validated_input = self.validate_input(job_type, raw_payload)
        raw_output = handler.execute(validated_input, context)
        return self.validate_output(job_type, raw_output)
