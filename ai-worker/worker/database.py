"""Worker-owned lazy SQLAlchemy 2.x + Psycopg 3 database manager (VF-041).

Design & Least-Privilege Guarantees:
- Strictly lazy: importing this module or running ``python -m worker --check-config``
  never creates a SQLAlchemy engine or opens a PostgreSQL connection.
- Conservative default connection budget: ``pool_size=2, max_overflow=0``
  (max 2 connections per worker process; combined with 1 FastAPI process max 3
  = 5 max application connections total).
- Never holds a database transaction open across job execution and never shares
  a ``Session`` across concurrent tasks.
- Designed for the least-privilege ``viralflow_worker`` PostgreSQL permission
  matrix (documented in ``LEAST_PRIVILEGE_PERMISSION_MATRIX``; never provisioned
  against Neon automatically).
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
import threading
from typing import Any

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from worker.config import WorkerSettings
from worker.exceptions import (
    WorkerDatabaseClosedError,
    WorkerDatabaseNotConfiguredError,
)

# Authoritative least-privilege worker DB permission matrix (ADR-0004 / Issue #46).
LEAST_PRIVILEGE_PERMISSION_MATRIX: dict[str, tuple[str, ...]] = {
    "channels(id, owner_id, status, version)": ("SELECT",),
    "channel_settings": ("SELECT",),
    "jobs": ("SELECT", "INSERT", "UPDATE"),
    "job_attempts": ("SELECT", "INSERT", "UPDATE"),
    "worker_heartbeats": ("SELECT", "INSERT", "UPDATE"),
    "audit_logs": ("INSERT",),
}

FORBIDDEN_WORKER_TABLES: tuple[str, ...] = (
    "users",
    "auth_sessions",
    "auth_challenges",
    "auth_totp_credentials",
    "auth_recovery_codes",
    "auth_rate_limits",
    "social_accounts",
)


class WorkerDatabaseManager:
    """Lazily initialized SQLAlchemy engine and session manager owned by ``ai-worker``."""

    def __init__(self, settings: WorkerSettings) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._engine: Engine | None = None
        self._session_factory: sessionmaker[Session] | None = None
        self._closed = False

    @property
    def is_configured(self) -> bool:
        """Return True when DATABASE_URL is configured."""
        return self._settings.database_url is not None

    @property
    def has_engine(self) -> bool:
        """Return True iff an underlying SQLAlchemy engine has been created."""
        return self._engine is not None

    @property
    def is_closed(self) -> bool:
        """Return True once permanent shutdown disposal has completed."""
        return self._closed

    def get_engine(self) -> Engine:
        """Lazily construct and return the worker's bounded SQLAlchemy engine."""
        if self._closed:
            raise WorkerDatabaseClosedError(
                "Worker database manager has been permanently closed."
            )
        if not self.is_configured:
            raise WorkerDatabaseNotConfiguredError("DATABASE_URL is not configured.")

        if self._engine is None:
            with self._lock:
                if self._closed:
                    raise WorkerDatabaseClosedError(
                        "Worker database manager has been permanently closed."
                    )
                if self._engine is None:
                    db_url = self._settings.get_database_url()
                    if db_url is None:
                        raise WorkerDatabaseNotConfiguredError(
                            "DATABASE_URL is not configured."
                        )
                    self._engine = create_engine(
                        db_url,
                        pool_size=self._settings.worker_db_pool_size,
                        max_overflow=self._settings.worker_db_max_overflow,
                        pool_timeout=self._settings.worker_db_pool_timeout,
                        pool_pre_ping=True,
                        hide_parameters=True,
                        connect_args={
                            "connect_timeout": self._settings.worker_db_connect_timeout,
                        },
                    )
        return self._engine

    def get_session_factory(self) -> sessionmaker[Session]:
        """Lazily create and return the worker's ``Session`` factory."""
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
    def session_scope(
        self,
        *,
        statement_timeout_seconds: int | None = None,
    ) -> Generator[Any]:
        """Yield a short-lived ``Session`` with explicit rollback on error and guaranteed close.

        Callers own ``session.commit()`` explicitly; never hold this context open
        during job handler execution. On PostgreSQL, applies a bounded
        transaction-local ``statement_timeout`` so blocked heartbeat or queue
        calls cannot hang local abort supervision indefinitely.
        """
        if self._closed:
            raise WorkerDatabaseClosedError(
                "Worker database manager has been permanently closed."
            )
        session = self.get_session_factory()()
        try:
            bind = session.get_bind()
            if bind is not None and bind.dialect.name == "postgresql":
                timeout_s = (
                    statement_timeout_seconds
                    if statement_timeout_seconds is not None
                    else self._settings.worker_db_statement_timeout
                )
                timeout_ms = str(max(1, timeout_s) * 1000)
                session.execute(
                    text("SELECT set_config('statement_timeout', :timeout_ms, true)"),
                    {"timeout_ms": timeout_ms},
                )
            yield session
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def check_connection(self) -> None:
        """Execute a bounded ``SELECT 1`` probe using a transaction-local statement timeout."""
        engine = self.get_engine()
        timeout_ms = str(self._settings.worker_db_statement_timeout * 1000)
        with engine.connect() as conn:
            with conn.begin():
                conn.execute(
                    text("SELECT set_config('statement_timeout', :timeout_ms, true)"),
                    {"timeout_ms": timeout_ms},
                )
                conn.execute(text("SELECT 1"))

    def dispose(self) -> None:
        """Deterministically dispose the engine and reset lazy state."""
        with self._lock:
            if self._engine is not None:
                self._engine.dispose()
                self._engine = None
            self._session_factory = None

    def close(self) -> None:
        """Permanently close and dispose the manager so zero DB calls occur afterward."""
        with self._lock:
            self._closed = True
            engine = self._engine
            self._engine = None
            self._session_factory = None
        if engine is not None:
            engine.dispose()
