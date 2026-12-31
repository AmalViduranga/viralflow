"""Database foundation package for ViralFlow.

Keeps ``Base`` and URL helpers strictly FastAPI-independent so standalone
consumers (such as ``ai-worker``) can import ``app.db.base``, ``app.db.url``,
``app.models.*``, and ``app.jobs.*`` without importing ``fastapi`` or backend
HTTP/authentication settings. FastAPI session helpers remain lazily accessible
via ``from app.db import DatabaseManager, get_db, get_db_manager``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.db.base import Base
from app.db.url import normalize_database_url

if TYPE_CHECKING:
    from app.db.session import (
        DatabaseManager,
        DatabaseNotConfiguredError,
        get_db,
        get_db_manager,
    )

_SESSION_EXPORTS: frozenset[str] = frozenset(
    {"DatabaseManager", "DatabaseNotConfiguredError", "get_db", "get_db_manager"}
)


def __getattr__(name: str) -> Any:
    if name in _SESSION_EXPORTS:
        from app.db import session as _session

        return getattr(_session, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "Base",
    "DatabaseManager",
    "DatabaseNotConfiguredError",
    "get_db",
    "get_db_manager",
    "normalize_database_url",
]
