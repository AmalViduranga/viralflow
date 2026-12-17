"""Standard-library console logging configuration for the ViralFlow backend."""

import logging
import sys
import time
from typing import TextIO

from app.core.config import LogLevel

APP_LOGGER_NAME = "viralflow"
CONSOLE_HANDLER_NAME = "viralflow-console"
_LOG_FORMAT = "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
_LOG_DATE_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _build_formatter() -> logging.Formatter:
    """Create a UTC console log formatter with timestamp, level, logger, and message."""
    formatter = logging.Formatter(fmt=_LOG_FORMAT, datefmt=_LOG_DATE_FORMAT)
    formatter.converter = time.gmtime
    return formatter


def configure_logging(
    level: LogLevel | str = LogLevel.INFO,
    *,
    stream: TextIO | None = None,
) -> logging.Logger:
    """Configure and return the dedicated ViralFlow console logger idempotently."""
    validated_level = LogLevel(level.strip().upper() if isinstance(level, str) else level)
    numeric_level = getattr(logging, validated_level.value)

    logger = logging.getLogger(APP_LOGGER_NAME)
    logger.setLevel(numeric_level)
    logger.propagate = False

    target_stream = stream if stream is not None else sys.stdout
    formatter = _build_formatter()

    existing_handler: logging.StreamHandler[TextIO] | None = None
    for handler in logger.handlers:
        if (
            isinstance(handler, logging.StreamHandler)
            and handler.get_name() == CONSOLE_HANDLER_NAME
        ):
            existing_handler = handler
            break

    if existing_handler is not None:
        existing_handler.setLevel(numeric_level)
        existing_handler.setFormatter(formatter)
        if getattr(existing_handler.stream, "closed", False):
            existing_handler.stream = target_stream
        else:
            existing_handler.setStream(target_stream)
    else:
        console_handler: logging.StreamHandler[TextIO] = logging.StreamHandler(
            target_stream
        )
        console_handler.set_name(CONSOLE_HANDLER_NAME)
        console_handler.setLevel(numeric_level)
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)

    return logger
