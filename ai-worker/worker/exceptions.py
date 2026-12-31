"""Typed domain and runtime exceptions for the ViralFlow AI worker (VF-041)."""

from __future__ import annotations


class WorkerError(Exception):
    """Base exception for AI worker runtime, registry, and workspace errors."""

    error_code: str = "worker_error"
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        self.message = message
        if error_code is not None:
            self.error_code = error_code
        if retryable is not None:
            self.retryable = retryable
        super().__init__(message)


class WorkerConfigurationError(WorkerError):
    """Raised when worker environment settings fail validation."""

    error_code = "worker_configuration_error"
    retryable = False


class WorkerDatabaseNotConfiguredError(WorkerError):
    """Raised when a worker database operation is attempted without DATABASE_URL."""

    error_code = "worker_database_not_configured"
    retryable = False


class WorkerDatabaseClosedError(WorkerError):
    """Raised when a database operation is attempted after permanent worker DB shutdown."""

    error_code = "worker_database_closed"
    retryable = False


class HandlerTimeoutError(WorkerError):
    """Raised when a job handler exceeds its authoritative execution deadline."""

    error_code = "handler_timeout"
    retryable = True


class UnsupportedJobTypeError(WorkerError):
    """Raised when a job_type is absent from the worker's allowlisted handler registry."""

    error_code = "unsupported_job_type"
    retryable = False


class DuplicateHandlerRegistrationError(WorkerError):
    """Raised when attempting to register two handlers for the same job_type."""

    error_code = "duplicate_handler_registration"
    retryable = False


class MockHandlersDisabledError(WorkerError):
    """Raised when mock_* handlers are registered or dispatched while disabled or in production."""

    error_code = "mock_disabled_in_production"
    retryable = False


class HandlerInputValidationError(WorkerError):
    """Raised when a job's input payload fails strict handler schema or security validation."""

    error_code = "invalid_job_input"
    retryable = False


class HandlerOutputValidationError(WorkerError):
    """Raised when a handler's output payload fails strict schema or size-limit validation."""

    error_code = "invalid_job_output"
    retryable = False


class RetryableHandlerError(WorkerError):
    """Transient handler error eligible for bounded automatic retry."""

    error_code = "transient_handler_error"
    retryable = True


class PermanentHandlerError(WorkerError):
    """Non-retryable handler error transitioning the job directly to failed."""

    error_code = "permanent_handler_error"
    retryable = False


class HandlerCancelledError(WorkerError):
    """Raised inside a handler when cooperative cancellation is observed."""

    error_code = "handler_cancelled"
    retryable = False


class WorkerWorkspaceError(WorkerError):
    """Base error for per-attempt temporary workspace operations."""

    error_code = "worker_workspace_error"
    retryable = False


class WorkspacePathViolationError(WorkerWorkspaceError):
    """Raised when a workspace path attempts traversal, absolute injection, or symlink escape."""

    error_code = "workspace_path_violation"
    retryable = False


class InsufficientDiskSpaceError(WorkerWorkspaceError):
    """Raised when available disk space under WORKER_TEMP_DIR is below WORKER_MIN_FREE_DISK_MIB."""

    error_code = "insufficient_disk_space"
    retryable = True
