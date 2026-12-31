"""Unit tests for structured UTC JSON logging and secret redaction (VF-041)."""

from __future__ import annotations

import io
import json
import logging

from worker.logging import (
    configure_worker_logging,
    log_worker_event,
    redact_log_text,
)


def test_structured_logging_format_and_idempotent_handler_registration() -> None:
    """Repeated configure_worker_logging calls never duplicate stdout handlers."""
    buf1 = io.StringIO()
    logger1 = configure_worker_logging("INFO", stream=buf1)
    buf2 = io.StringIO()
    logger2 = configure_worker_logging("DEBUG", stream=buf2)

    assert logger1 is logger2
    assert len(logger2.handlers) == 1

    log_worker_event(
        logger2,
        logging.INFO,
        "worker.job_claimed",
        "Claimed background job.",
        worker_name="viralflow-worker-1",
        job_id="11111111-1111-4111-8111-111111111111",
        attempt_id="22222222-2222-4222-8222-222222222222",
        job_type="test_task",
        duration_ms=42,
        error_code=None,
    )

    lines = [line for line in buf2.getvalue().splitlines() if line.strip()]
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["timestamp"].endswith("Z")
    assert parsed["level"] == "INFO"
    assert parsed["event"] == "worker.job_claimed"
    assert parsed["worker_name"] == "viralflow-worker-1"
    assert parsed["job_id"] == "11111111-1111-4111-8111-111111111111"
    assert parsed["attempt_id"] == "22222222-2222-4222-8222-222222222222"
    assert parsed["job_type"] == "test_task"
    assert parsed["duration_ms"] == 42


def test_structured_logging_redacts_secrets_tokens_urls_and_payloads() -> None:
    """Credentials, tokens, lease_token, payloads, and runtime_metadata are never logged."""
    buf = io.StringIO()
    logger = configure_worker_logging("INFO", stream=buf)

    secret_msg = (
        "Failed connecting to postgresql+psycopg://admin:SuperSecret123@db.example/prod "
        "with Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig123456789 "
        "api_key=sk-live-secret999 lease_token=deadbeef-token"
    )
    log_worker_event(
        logger,
        logging.ERROR,
        "worker.error",
        secret_msg,
        worker_name="viralflow-worker",
        error_code="storage_error",
        extra={
            "database_url": "postgresql://u:hidden@host/db",
            "lease_token": "99999999-9999-4999-8999-999999999999",
            "input_payload": {"prompt": "private-input"},
            "result_payload": {"output": "private-output"},
            "runtime_metadata": {"host": "10.0.0.5"},
            "safe_counter": 7,
        },
    )

    output = buf.getvalue()
    for forbidden in (
        "SuperSecret123",
        "eyJhbGciOiJIUzI1NiJ9",
        "sk-live-secret999",
        "deadbeef-token",
        "hidden",
        "99999999-9999-4999-8999-999999999999",
        "private-input",
        "private-output",
        "10.0.0.5",
    ):
        assert forbidden not in output

    parsed = json.loads(output.strip())
    assert parsed["safe_counter"] == 7
    assert parsed["error_code"] == "storage_error"
    assert "[redacted-url]" in redact_log_text("https://user:pw@example.com/path")
