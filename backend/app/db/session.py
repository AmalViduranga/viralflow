"""Lazy SQLAlchemy 2.x engine, session factory, and FastAPI DB dependencies."""

from collections.abc import Iterator
from contextlib import contextmanager
import threading
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings


class DatabaseNotConfiguredError(RuntimeError):
    """Raised when a database operation is requested without DATABASE_URL set."""


class DatabaseManager:
    """Application-scoped, lazily initialized SQLAlchemy engine and session manager."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._engine: Engine | None = None
        self._session_factory: sessionmaker[Session] | None = None

    @property
    def is_configured(self) -> bool:
        """Return True when DATABASE_URL is configured."""
        return self._settings.database_url is not None

    @property
    def has_engine(self) -> bool:
        """Return True if an engine has already been lazily created."""
        return self._engine is not None

    def get_engine(self) -> Engine:
        """Lazily create and return the reusable SQLAlchemy engine."""
        if not self.is_configured:
            raise DatabaseNotConfiguredError("DATABASE_URL is not configured.")

        if self._engine is None:
            with self._lock:
                if self._engine is None:
                    db_url = self._settings.get_database_url()
                    if db_url is None:
                        raise DatabaseNotConfiguredError(
                            "DATABASE_URL is not configured."
                        )
                    self._engine = create_engine(
                        db_url,
                        pool_size=self._settings.db_pool_size,
                        max_overflow=self._settings.db_max_overflow,
                        pool_timeout=self._settings.db_pool_timeout,
                        pool_pre_ping=True,
                        echo=self._settings.db_echo,
                        hide_parameters=True,
                        connect_args={
                            "connect_timeout": self._settings.db_connect_timeout,
                        },
                    )
        return self._engine

    def get_session_factory(self) -> sessionmaker[Session]:
        """Lazily create and return the SQLAlchemy session factory."""
        engine = self.get_engine()
        if self._session_factory is None:
            with self._lock:
                if self._session_factory is None:
                    self._session_factory = sessionmaker(
                        bind=engine,
                        class_=Session,
                        autoflush=False,
                        expire_on_commit=False,
                    )
        return self._session_factory

    @contextmanager
    def session_scope(self) -> Iterator[Session]:
        """Provide a request-scoped session with explicit transaction ownership."""
        session = self.get_session_factory()()
        try:
            yield session
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def check_connection(self) -> None:
        """Execute a bounded SELECT 1 check and release the connection promptly.

        Applies a transaction-local PostgreSQL statement_timeout via set_config
        so the timeout applies only to this connectivity probe and never leaks
        onto pooled connections, future migrations, or business transactions.
        """
        engine = self.get_engine()
        timeout_ms = str(self._settings.db_statement_timeout * 1000)
        with engine.connect() as connection:
            with connection.begin():
                connection.execute(
                    text("SELECT set_config('statement_timeout', :timeout_ms, true)"),
                    {"timeout_ms": timeout_ms},
                )
                connection.execute(text("SELECT 1"))

    def dispose(self) -> None:
        """Dispose the active SQLAlchemy engine and reset lazy state."""
        with self._lock:
            if self._engine is not None:
                self._engine.dispose()
                self._engine = None
            self._session_factory = None


def get_db_manager(request: Request) -> DatabaseManager:
    """Resolve the DatabaseManager bound to the active FastAPI application."""
    manager: DatabaseManager = request.app.state.db_manager
    return manager


def get_db(
    db_manager: Annotated[DatabaseManager, Depends(get_db_manager)],
) -> Iterator[Session]:
    """FastAPI dependency yielding a request-scoped SQLAlchemy Session."""
    with db_manager.session_scope() as session:
        yield session
