"""Command-line entrypoint for the standalone ViralFlow AI Worker (VF-041).

Supported in VF-041:
- ``python -m worker --help``
- ``python -m worker --check-config`` (validates settings cleanly without opening a DB connection)

Prepared interface (runtime execution loop deferred to VF-042):
- ``--once``
- ``--idle-exit-seconds N`` (default 120s for Neon-safe development profile)
- ``--daemon``
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import logging
import sys

from pydantic import ValidationError

from worker import __version__
from worker.config import WorkerSettings
from worker.database import WorkerDatabaseManager
from worker.logging import configure_worker_logging, log_worker_event, redact_log_text


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for ``python -m worker``."""
    parser = argparse.ArgumentParser(
        prog="python -m worker",
        description=(
            "ViralFlow standalone AI worker runtime. "
            "Use --check-config to validate environment configuration without "
            "opening a database connection."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"viralflow-ai-worker {__version__}",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate WorkerSettings without connecting to PostgreSQL and exit.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--once",
        action="store_true",
        help="(VF-042) Process at most one eligible job and exit cleanly (Neon-safe dev mode).",
    )
    mode_group.add_argument(
        "--idle-exit-seconds",
        type=int,
        default=None,
        metavar="SECONDS",
        help="(VF-042) Exit cleanly after SECONDS with an empty queue (default 120s in dev).",
    )
    mode_group.add_argument(
        "--daemon",
        action="store_true",
        help="(VF-042) Run continuously with adaptive polling backoff (production profile).",
    )
    return parser


def _format_sanitized_validation_error(exc: ValidationError) -> str:
    """Format Pydantic validation errors without exposing secret input values."""
    parts: list[str] = []
    for err in exc.errors(include_url=False, include_input=False):
        loc = ".".join(str(segment) for segment in err.get("loc", ())) or "config"
        msg = redact_log_text(str(err.get("msg", "Invalid configuration value.")))
        parts.append(f"{loc}: {msg}")
    return "; ".join(parts) if parts else "Worker configuration validation failed."


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ViralFlow AI Worker CLI."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.idle_exit_seconds is not None and not (0 <= args.idle_exit_seconds <= 86400):
        print(
            "ERROR: --idle-exit-seconds must be between 0 and 86400.",
            file=sys.stderr,
        )
        return 2

    try:
        settings = WorkerSettings()
    except ValidationError as exc:
        print(
            f"ERROR: Invalid worker configuration: {_format_sanitized_validation_error(exc)}",
            file=sys.stderr,
        )
        return 2
    except Exception as exc:
        print(
            f"ERROR: Failed to load worker configuration ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 2

    logger = configure_worker_logging(settings.log_level.value)

    if args.check_config:
        # Construct lazy manager solely to verify zero eager DB connection occurs.
        db_manager = WorkerDatabaseManager(settings)
        assert db_manager.has_engine is False
        log_worker_event(
            logger,
            logging.INFO,
            "worker.config_valid",
            "Worker configuration validated successfully without opening a database connection.",
            worker_name=settings.worker_name,
            extra={
                "app_env": settings.app_env.value,
                "database_configured": db_manager.is_configured,
                "max_concurrency": settings.worker_max_concurrency,
                "db_pool_size": settings.worker_db_pool_size,
                "db_max_overflow": settings.worker_db_max_overflow,
                "idle_exit_seconds": (
                    args.idle_exit_seconds
                    if args.idle_exit_seconds is not None
                    else settings.worker_idle_exit_seconds
                ),
                "mock_handlers_allowed": settings.mock_handlers_allowed,
            },
        )
        return 0

    # Execution loop, polling backoff, and heartbeat threads are implemented in VF-042.
    log_worker_event(
        logger,
        logging.WARNING,
        "worker.runtime_not_implemented",
        (
            "Worker polling loop and job execution runner are deferred to VF-042. "
            "Use 'python -m worker --check-config' to validate configuration."
        ),
        worker_name=settings.worker_name,
    )
    print(
        "Worker execution loop (--once / --idle-exit-seconds / --daemon) is not "
        "implemented yet (planned for VF-042). Run 'python -m worker --check-config' "
        "to validate worker configuration.",
        file=sys.stderr,
    )
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
