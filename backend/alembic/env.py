"""Alembic migration environment for the ViralFlow backend.

Reuses the centralized Pydantic Settings validation, PostgreSQL + Psycopg 3
URL normalization, remote TLS enforcement, and shared SQLAlchemy Base.metadata
without importing or initializing the FastAPI application.
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy.engine import Connection

from app.core.config import Settings
from app.db import models as _models  # noqa: F401 - register ORM models on Base.metadata
from app.db.base import Base
from app.db.migrations import OFFLINE_POSTGRESQL_URL, create_migration_engine

config = context.config

if config.config_file_name is not None and config.attributes.get(
    "configure_logger", True
):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _get_injected_settings() -> Settings | None:
    """Return an explicitly injected Settings instance, or None if omitted.

    Raises a static TypeError when the 'settings' key is explicitly supplied
    with an invalid value (including explicit None) so online migrations never
    silently fall back to default environment credentials.
    """
    if "settings" not in config.attributes:
        return None
    injected = config.attributes["settings"]
    if not isinstance(injected, Settings):
        raise TypeError(
            "Alembic config.attributes['settings'] must be a Settings instance."
        )
    return injected


def run_migrations_offline() -> None:
    """Generate migration SQL in offline mode without connecting to PostgreSQL."""
    context.configure(
        url=OFFLINE_POSTGRESQL_URL,
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        compare_server_default=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def _run_migrations_with_connection(connection: Connection) -> None:
    """Configure the Alembic context for an active connection and run migrations."""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in online mode using a dedicated NullPool SQLAlchemy engine."""
    existing_connection = config.attributes.get("connection")
    if existing_connection is not None:
        _run_migrations_with_connection(existing_connection)
        return

    connectable = create_migration_engine(_get_injected_settings())
    try:
        with connectable.connect() as connection:
            _run_migrations_with_connection(connection)
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
