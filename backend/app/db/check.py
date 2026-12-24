"""Explicitly invoked CLI check to verify PostgreSQL connectivity via SELECT 1."""

import sys
from typing import TextIO

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings, get_settings
from app.db.session import DatabaseManager


def run_database_check(
    settings: Settings | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Execute a bounded SELECT 1 check and dispose resources cleanly.

    Returns 0 on success and 1 when unconfigured, invalid, or unreachable.
    Never prints raw database URLs, credentials, hostnames, or driver errors.
    """
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr

    try:
        resolved_settings = settings if settings is not None else get_settings()
    except ValidationError:
        print(
            "Database check failed: invalid configuration. "
            "Verify DATABASE_URL and DB_* settings.",
            file=err,
        )
        return 1

    manager = DatabaseManager(resolved_settings)
    if not manager.is_configured:
        print(
            "Database check skipped: DATABASE_URL is not configured.",
            file=err,
        )
        return 1

    try:
        manager.check_connection()
    except SQLAlchemyError as exc:
        print(
            f"Database connection check failed ({type(exc).__name__}). "
            "Verify DATABASE_URL, network access, and TLS settings.",
            file=err,
        )
        return 1
    finally:
        manager.dispose()

    print("Database connection check succeeded (SELECT 1).", file=out)
    return 0


def main() -> int:
    """CLI entry point for `python -m app.db.check`."""
    return run_database_check()


if __name__ == "__main__":
    raise SystemExit(main())
