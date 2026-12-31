"""Command-line entrypoint for the standalone ViralFlow AI Worker (VF-041 / VF-042).

Supported execution modes:
- ``python -m worker --help``
- ``python -m worker --version``
- ``python -m worker --check-config`` (validates settings cleanly without opening a DB connection)
- ``python -m worker --once`` (Neon-safe: process at most one eligible job and exit cleanly)
- ``python -m worker --idle-exit-seconds N`` (Neon-safe default in dev: exit after N seconds idle)
- ``python -m worker --daemon`` (continuous adaptive polling for production)

Deterministic exit codes:
- ``0``: Clean completion (``--check-config``, ``--once``, ``--idle-exit-seconds``, or graceful signal shutdown)
- ``1``: Unexpected fatal runtime error
- ``2``: Invalid CLI flags, invalid configuration, or missing ``DATABASE_URL``
- ``4``: Non-cooperative hung in-process handler containment exit (triggers supervisor restart)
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
from worker.handlers import register_mock_handlers
from worker.logging import configure_worker_logging, log_worker_event, redact_log_text
from worker.registry import JobHandlerRegistry
from worker.runner import EXIT_CONFIG_ERROR, EXIT_ERROR, EXIT_OK, WorkerRunner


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
        help="Process at most one eligible job and exit cleanly (Neon-safe dev mode).",
    )
    mode_group.add_argument(
        "--idle-exit-seconds",
        type=int,
        default=None,
        metavar="SECONDS",
        help="Exit cleanly after SECONDS with an empty queue (default 120s in dev).",
    )
    mode_group.add_argument(
        "--daemon",
        action="store_true",
        help="Run continuously with adaptive polling backoff (production profile).",
    )
    return parser


def _format_sanitized_validation_error(exc: ValidationError) -> str:
    """Format Pydantic validation errors without exposing secret input values."""
    parts: list[str] = []
    for err in exc.errors(include_url=False, include_input=False):
        loc = ".".join(str(segment) for segment in err.get("loc", ())) or "config"
        msg = redact_log_text(err.get("msg", "Invalid configuration value."))
        parts.append(f"{loc}: {msg}")
    return "; ".join(parts) if parts else "Worker configuration validation failed."


def build_default_registry(settings: WorkerSettings) -> JobHandlerRegistry:
    """Construct the worker's allowlisted handler registry (mock handlers gated to non-prod)."""
    registry = JobHandlerRegistry(
        app_env=settings.app_env,
        enable_mock_handlers=settings.mock_handlers_allowed,
    )
    if settings.mock_handlers_allowed:
        register_mock_handlers(registry)
    return registry


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ViralFlow AI Worker CLI."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.idle_exit_seconds is not None and not (0 <= args.idle_exit_seconds <= 86400):
        print(
            "ERROR: --idle-exit-seconds must be between 0 and 86400.",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR

    try:
        settings = WorkerSettings()
    except ValidationError as exc:
        print(
            f"ERROR: Invalid worker configuration: {_format_sanitized_validation_error(exc)}",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR
    except Exception as exc:
        print(
            f"ERROR: Failed to load worker configuration ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR

    logger = configure_worker_logging(settings.log_level.value)
    resolved_mode, resolved_idle_exit = settings.resolve_run_mode(
        once=bool(args.once),
        idle_exit_seconds=args.idle_exit_seconds,
        daemon=bool(args.daemon),
    )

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
                "run_mode": resolved_mode.value,
                "idle_exit_seconds": resolved_idle_exit,
                "recovery_interval_seconds": settings.worker_recovery_interval_seconds,
                "mock_handlers_allowed": settings.mock_handlers_allowed,
            },
        )
        return EXIT_OK

    if settings.database_url is None:
        print(
            "ERROR: DATABASE_URL must be configured to run the worker execution loop.",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR

    try:
        registry = build_default_registry(settings)
        runner = WorkerRunner(
            settings=settings,
            registry=registry,
            run_mode=resolved_mode,
            idle_exit_seconds=resolved_idle_exit,
            logger=logger,
        )
        return runner.run()
    except Exception as exc:
        log_worker_event(
            logger,
            logging.ERROR,
            "worker.fatal_runtime_error",
            f"Worker terminated with unexpected error ({type(exc).__name__}).",
            worker_name=settings.worker_name,
        )
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
