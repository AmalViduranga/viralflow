"""Tests for standard-library console logging in the ViralFlow backend."""

import io
import logging
import re
import sys
from collections.abc import Iterator

import pytest

from app.core.config import AppEnvironment, LogLevel, Settings
from app.core.logging import APP_LOGGER_NAME, CONSOLE_HANDLER_NAME, configure_logging
from app.main import create_app


@pytest.fixture(autouse=True)
def restore_app_logger() -> Iterator[None]:
    """Always restore the application logger level and open stream after each test."""
    try:
        yield
    finally:
        safe_stream = sys.__stdout__ if sys.__stdout__ is not None else sys.stdout
        configure_logging(LogLevel.INFO, stream=safe_stream)


def test_configure_logging_formats_utc_timestamp_level_name_and_message() -> None:
    """Console formatter outputs UTC timestamp, severity, logger name, and message."""
    buffer = io.StringIO()
    logger = configure_logging(LogLevel.INFO, stream=buffer)
    logger.info("Configuration loaded")

    output = buffer.getvalue().strip()
    assert re.match(
        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z \| INFO \| viralflow \| Configuration loaded$",
        output,
    )


def test_configure_logging_respects_configured_level() -> None:
    """Messages below the configured log level are filtered out."""
    buffer = io.StringIO()
    logger = configure_logging(LogLevel.WARNING, stream=buffer)
    logger.debug("debug hidden")
    logger.info("info hidden")
    logger.warning("warning visible")

    output = buffer.getvalue()
    assert "debug hidden" not in output
    assert "info hidden" not in output
    assert "warning visible" in output


def test_configure_logging_is_idempotent_with_no_duplicate_handlers() -> None:
    """Repeated configure_logging and create_app calls never duplicate handlers."""
    logger = logging.getLogger(APP_LOGGER_NAME)
    configure_logging(LogLevel.INFO)
    initial_handler_count = len(logger.handlers)

    configure_logging(LogLevel.DEBUG)
    configure_logging(LogLevel.INFO)
    create_app(settings=Settings(app_env=AppEnvironment.DEVELOPMENT, _env_file=None))
    create_app(settings=Settings(app_env=AppEnvironment.PRODUCTION, _env_file=None))

    viralflow_handlers = [
        handler
        for handler in logger.handlers
        if handler.get_name() == CONSOLE_HANDLER_NAME
    ]
    assert len(viralflow_handlers) == 1
    assert len(logger.handlers) == initial_handler_count
    assert logger.propagate is False

    buffer = io.StringIO()
    configure_logging(LogLevel.INFO, stream=buffer)
    logger.info("single emission check")
    assert len(buffer.getvalue().strip().splitlines()) == 1


def test_configure_logging_rejects_invalid_level() -> None:
    """Invalid log level strings raise ValueError."""
    with pytest.raises(ValueError):
        configure_logging("INVALID_LEVEL")


def test_configure_logging_does_not_reset_unrelated_loggers() -> None:
    """Configuring ViralFlow logging leaves unrelated third-party loggers intact."""
    third_party = logging.getLogger("uvicorn.access")
    original_level = third_party.level
    original_handlers = list(third_party.handlers)

    configure_logging(LogLevel.DEBUG)

    assert third_party.level == original_level
    assert list(third_party.handlers) == original_handlers


def test_app_initialization_logs_do_not_expose_secrets(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Application startup logs emit safe metadata and never expose secrets."""
    fake_db_url = "postgresql://fakeuser:verysecretpw@localhost:5432/viralflow"
    fake_gemini_key = "fake-gemini-api-key-do-not-log"

    settings = Settings(
        app_env=AppEnvironment.DEVELOPMENT,
        log_level=LogLevel.DEBUG,
        database_url=fake_db_url,
        gemini_api_key=fake_gemini_key,
        _env_file=None,
    )
    create_app(settings=settings)

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "Initialized ViralFlow API" in combined
    assert fake_db_url not in combined
    assert "verysecretpw" not in combined
    assert fake_gemini_key not in combined
