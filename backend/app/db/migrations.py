"""Migration-specific SQLAlchemy URL and NullPool engine helpers for Alembic."""

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import URL
from sqlalchemy.pool import NullPool

from app.core.config import PSYCOPG_DRIVER, Settings, get_settings
from app.db.session import DatabaseNotConfiguredError

# Dialect-only URL used for offline SQL generation (alembic upgrade ... --sql).
# Contains no host, credentials, or live connection parameters.
OFFLINE_POSTGRESQL_URL = URL.create(drivername=PSYCOPG_DRIVER)


def _resolve_settings(settings: Settings | None) -> Settings:
    """Validate an optional Settings override or load centralized Settings."""
    if settings is None:
        return get_settings()
    if not isinstance(settings, Settings):
        raise TypeError("settings must be a Settings instance.")
    return settings


def get_migration_database_url(settings: Settings | None = None) -> URL:
    """Resolve and validate the PostgreSQL URL required for online migrations.

    Reuses the centralized Pydantic Settings validation and PostgreSQL/Psycopg 3
    TLS rules. Never falls back to an insecure or dummy connection string.
    """
    resolved_settings = _resolve_settings(settings)
    db_url = resolved_settings.get_database_url()
    if db_url is None:
        raise DatabaseNotConfiguredError(
            "DATABASE_URL must be configured to run online database migrations."
        )
    return db_url


def create_migration_engine(settings: Settings | None = None) -> Engine:
    """Create a dedicated, short-lived NullPool engine for online Alembic migrations.

    Passes the validated SQLAlchemy URL object directly to ``create_engine`` to
    avoid ConfigParser percent-interpolation issues or credential double-encoding.
    Preserves ``connect_timeout`` and ``hide_parameters=True`` while intentionally
    omitting the readiness probe's short ``DB_STATEMENT_TIMEOUT`` so schema
    migrations are not prematurely canceled.
    """
    resolved_settings = _resolve_settings(settings)
    db_url = get_migration_database_url(resolved_settings)
    return create_engine(
        db_url,
        poolclass=NullPool,
        echo=resolved_settings.db_echo,
        hide_parameters=True,
        connect_args={
            "connect_timeout": resolved_settings.db_connect_timeout,
        },
    )
