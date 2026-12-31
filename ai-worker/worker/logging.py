"""Structured UTC JSON console logging with strict secret redaction for AI Worker (VF-041)."""

from __future__ import annotations

from datetime import UTC, datetime
import json
import logging
import re
import sys
from typing import Any

_WORKER_HANDLER_ATTR = "_viralflow_worker_stdout_handler"

# Fields strictly forbidden from ever appearing in structured log output.
FORBIDDEN_LOG_FIELDS: frozenset[str] = frozenset(
    {
        "database_url",
        "dsn",
        "password",
        "passwd",
        "pwd",
        "secret",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "token",
        "lease_token",
        "authorization",
        "cookie",
        "set_cookie",
        "credential",
        "credential_ref",
        "private_key",
        "input_payload",
        "result_payload",
        "runtime_metadata",
    }
)

ALLOWED_STRUCTURED_FIELDS: tuple[str, ...] = (
    "event",
    "worker_name",
    "job_id",
    "attempt_id",
    "channel_id",
    "job_type",
    "duration_ms",
    "error_code",
)

_URI_CREDENTIALS_REGEX = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+.-]{1,24}://)([^\s/@]+@)?([^\s\"'<>]+)",
    re.IGNORECASE,
)
_BEARER_REGEX = re.compile(
    r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}",
    re.IGNORECASE,
)
_JWT_REGEX = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)
_SENSITIVE_KV_REGEX = re.compile(
    r"(?i)\b("
    r"password|passwd|pwd|secret|token|access_token|refresh_token|"
    r"api[_-]?key|authorization|cookie|credential|private[_-]?key|"
    r"database[_-]?url|dsn|lease[_-]?token"
    r")(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)"
)


def redact_log_text(raw: str) -> str:
    """Scrub URLs with credentials, Bearer/JWT tokens, and secret key-value pairs."""
    cleaned = _URI_CREDENTIALS_REGEX.sub(r"\1[redacted-url]", raw)
    cleaned = _BEARER_REGEX.sub(r"\1 [redacted]", cleaned)
    cleaned = _JWT_REGEX.sub("[redacted-jwt]", cleaned)
    cleaned = _SENSITIVE_KV_REGEX.sub(r"\1\2[redacted]", cleaned)
    return cleaned


def _sanitize_structured_value(key: str, value: Any) -> Any:
    normalized_key = key.strip().lower().replace("-", "_")
    if normalized_key in FORBIDDEN_LOG_FIELDS or any(
        tok in normalized_key
        for tok in ("secret", "password", "token", "credential", "api_key", "payload")
    ):
        return "[redacted]"
    if isinstance(value, str):
        return redact_log_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_log_text(str(value))


class StructuredWorkerFormatter(logging.Formatter):
    """Deterministic single-line UTC JSON formatter with strict secret redaction."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=UTC).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        )
        payload: dict[str, Any] = {
            "timestamp": ts,
            "level": record.levelname,
            "logger": record.name,
            "message": redact_log_text(record.getMessage()),
        }

        for field_name in ALLOWED_STRUCTURED_FIELDS:
            val = getattr(record, field_name, None)
            if val is not None:
                payload[field_name] = _sanitize_structured_value(field_name, val)

        extra_fields = getattr(record, "worker_extra", None)
        if isinstance(extra_fields, dict):
            for k, v in sorted(extra_fields.items()):
                if not isinstance(k, str):
                    continue
                norm = k.strip().lower().replace("-", "_")
                if norm in FORBIDDEN_LOG_FIELDS or any(
                    tok in norm
                    for tok in (
                        "secret",
                        "password",
                        "token",
                        "credential",
                        "api_key",
                        "payload",
                        "runtime_metadata",
                    )
                ):
                    continue
                payload[k] = _sanitize_structured_value(k, v)

        if record.exc_info and record.exc_info[0] is not None:
            # Never emit raw stack traces or unredacted exception values into stdout logs.
            payload["exception_type"] = record.exc_info[0].__name__

        return json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )


def configure_worker_logging(
    level: str = "INFO",
    *,
    stream: Any | None = None,
) -> logging.Logger:
    """Idempotently configure structured UTC console logging on the ``worker`` logger."""
    logger = logging.getLogger("worker")
    numeric_level = getattr(logging, level.strip().upper(), logging.INFO)
    logger.setLevel(numeric_level)
    logger.propagate = False

    target_stream = stream if stream is not None else sys.stdout
    existing_handler: logging.StreamHandler[Any] | None = None
    for handler in logger.handlers:
        if isinstance(handler, logging.StreamHandler) and getattr(
            handler, _WORKER_HANDLER_ATTR, False
        ):
            existing_handler = handler
            break

    if existing_handler is None:
        handler = logging.StreamHandler(target_stream)
        setattr(handler, _WORKER_HANDLER_ATTR, True)
        handler.setFormatter(StructuredWorkerFormatter())
        handler.setLevel(numeric_level)
        logger.addHandler(handler)
    else:
        existing_handler.setStream(target_stream)
        existing_handler.setLevel(numeric_level)

    return logger


def log_worker_event(
    logger: logging.Logger,
    level: int,
    event: str,
    message: str,
    *,
    worker_name: str | None = None,
    job_id: str | None = None,
    attempt_id: str | None = None,
    channel_id: str | None = None,
    job_type: str | None = None,
    duration_ms: int | None = None,
    error_code: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Emit a structured sanitized log record with standard ViralFlow worker fields."""
    record_extra: dict[str, Any] = {"event": event}
    if worker_name is not None:
        record_extra["worker_name"] = worker_name
    if job_id is not None:
        record_extra["job_id"] = job_id
    if attempt_id is not None:
        record_extra["attempt_id"] = attempt_id
    if channel_id is not None:
        record_extra["channel_id"] = channel_id
    if job_type is not None:
        record_extra["job_type"] = job_type
    if duration_ms is not None:
        record_extra["duration_ms"] = duration_ms
    if error_code is not None:
        record_extra["error_code"] = error_code
    if extra is not None:
        record_extra["worker_extra"] = extra
    logger.log(level, message, extra=record_extra)
