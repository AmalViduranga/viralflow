"""Unit tests for worker-owned lazy DatabaseManager and connection lifecycle (VF-041)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, text

from worker.config import WorkerSettings
from worker.database import (
    FORBIDDEN_WORKER_TABLES,
    LEAST_PRIVILEGE_PERMISSION_MATRIX,
    WorkerDatabaseManager,
)
from worker.exceptions import WorkerDatabaseNotConfiguredError


def test_database_manager_is_strictly_lazy_and_fails_when_unconfigured() -> None:
    """Constructing WorkerDatabaseManager never creates an engine or opens connections."""
    unconfigured = WorkerSettings(_env_file=None)
    mgr = WorkerDatabaseManager(unconfigured)
    assert mgr.is_configured is False
    assert mgr.has_engine is False

    with pytest.raises(WorkerDatabaseNotConfiguredError):
        mgr.get_engine()

    configured = WorkerSettings(
        _env_file=None,
        database_url="postgresql+psycopg://w:pw@127.0.0.1:5432/viralflow",
    )
    mgr_cfg = WorkerDatabaseManager(configured)
    assert mgr_cfg.is_configured is True
    assert mgr_cfg.has_engine is False


def test_database_manager_applies_conservative_pool_budget_and_disposes_cleanly() -> None:
    """Engine creation honors pool_size=2, max_overflow=0, hide_parameters=True, and disposes."""
    settings = WorkerSettings(
        _env_file=None,
        database_url="postgresql+psycopg://w:pw@127.0.0.1:5432/viralflow",
    )
    mgr = WorkerDatabaseManager(settings)
    fake_engine = MagicMock()

    with patch("worker.database.create_engine", return_value=fake_engine) as mock_create:
        engine1 = mgr.get_engine()
        engine2 = mgr.get_engine()
        assert engine1 is fake_engine and engine2 is fake_engine
        mock_create.assert_called_once()
        _, kwargs = mock_create.call_args
        assert kwargs["pool_size"] == 2
        assert kwargs["max_overflow"] == 0
        assert kwargs["pool_pre_ping"] is True
        assert kwargs["hide_parameters"] is True
        assert kwargs["connect_args"] == {"connect_timeout": 10}
        assert mgr.has_engine is True

        mgr.dispose()
        fake_engine.dispose.assert_called_once()
        assert mgr.has_engine is False


def test_session_scope_isolates_sessions_rolls_back_on_error_and_closes() -> None:
    """session_scope yields distinct sessions, rolls back on exception, and always closes."""
    sqlite_engine = create_engine("sqlite:///:memory:")
    with sqlite_engine.begin() as conn:
        conn.execute(text("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL)"))

    settings = WorkerSettings(
        _env_file=None,
        database_url="postgresql+psycopg://w:pw@127.0.0.1:5432/viralflow",
    )
    mgr = WorkerDatabaseManager(settings)
    try:
        with patch.object(mgr, "get_engine", return_value=sqlite_engine):
            # Successful explicit commit persists data.
            with mgr.session_scope() as s1:
                s1.execute(text("INSERT INTO items (id, name) VALUES (1, 'committed')"))
                s1.commit()

            # Unhandled exception rolls back uncommitted write cleanly.
            with pytest.raises(RuntimeError, match="boom"):
                with mgr.session_scope() as s2:
                    assert s2 is not s1
                    s2.execute(text("INSERT INTO items (id, name) VALUES (2, 'rolled-back')"))
                    raise RuntimeError("boom")

            # Verify only row 1 survived.
            with mgr.session_scope() as s3:
                rows = s3.execute(text("SELECT id, name FROM items ORDER BY id")).all()
                assert rows == [(1, "committed")]
    finally:
        sqlite_engine.dispose()


def test_least_privilege_permission_matrix_excludes_auth_and_credential_tables() -> None:
    """Documented worker permission matrix strictly excludes auth/user/social credentials."""
    assert "channels(id, owner_id, status, version)" in LEAST_PRIVILEGE_PERMISSION_MATRIX
    assert LEAST_PRIVILEGE_PERMISSION_MATRIX["audit_logs"] == ("INSERT",)
    for forbidden in FORBIDDEN_WORKER_TABLES:
        assert all(forbidden not in table for table in LEAST_PRIVILEGE_PERMISSION_MATRIX)
        for perms in LEAST_PRIVILEGE_PERMISSION_MATRIX.values():
            assert "DELETE" not in perms
