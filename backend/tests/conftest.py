"""Shared pytest configuration and environment isolation fixtures for backend tests."""

import os
from collections.abc import Iterator

import pytest

from app.auth.passwords import reset_process_argon2_guard
from app.core.config import get_settings

CONFIG_ENV_VARS: tuple[str, ...] = (
    "APP_ENV",
    "DEBUG",
    "LOG_LEVEL",
    "API_DOCS_ENABLED",
    "DATABASE_URL",
    "DB_POOL_SIZE",
    "DB_MAX_OVERFLOW",
    "DB_POOL_TIMEOUT",
    "DB_CONNECT_TIMEOUT",
    "DB_STATEMENT_TIMEOUT",
    "DB_ECHO",
    "ARGON2_MEMORY_COST_KIB",
    "ARGON2_TIME_COST",
    "ARGON2_PARALLELISM",
    "ARGON2_MAX_CONCURRENCY",
    "AUTH_SESSION_IDLE_TIMEOUT_SECONDS",
    "AUTH_SESSION_ABSOLUTE_LIFETIME_SECONDS",
    "AUTH_SESSION_ACTIVITY_UPDATE_INTERVAL_SECONDS",
    "AUTH_SESSION_MAX_ACTIVE",
    "AUTH_CHALLENGE_TTL_SECONDS",
    "AUTH_SESSION_RETENTION_DAYS",
    "AUTH_COOKIE_SECURE",
    "GEMINI_API_KEY",
)

# Applied only during pytest collection (before test modules import app.main) so
# inherited host variables or a developer's local backend/.env cannot break
# collection. Per-test fixtures then clear all CONFIG_ENV_VARS before each test.
_SAFE_COLLECTION_ENV: dict[str, str] = {
    "APP_ENV": "development",
    "DEBUG": "false",
    "LOG_LEVEL": "INFO",
    "API_DOCS_ENABLED": "true",
    "DATABASE_URL": "",
    "DB_POOL_SIZE": "2",
    "DB_MAX_OVERFLOW": "1",
    "DB_POOL_TIMEOUT": "10",
    "DB_CONNECT_TIMEOUT": "10",
    "DB_STATEMENT_TIMEOUT": "5",
    "DB_ECHO": "false",
    "ARGON2_MEMORY_COST_KIB": "19456",
    "ARGON2_TIME_COST": "2",
    "ARGON2_PARALLELISM": "1",
    "ARGON2_MAX_CONCURRENCY": "2",
    "AUTH_SESSION_IDLE_TIMEOUT_SECONDS": "1800",
    "AUTH_SESSION_ABSOLUTE_LIFETIME_SECONDS": "86400",
    "AUTH_SESSION_ACTIVITY_UPDATE_INTERVAL_SECONDS": "60",
    "AUTH_SESSION_MAX_ACTIVE": "10",
    "AUTH_CHALLENGE_TTL_SECONDS": "300",
    "AUTH_SESSION_RETENTION_DAYS": "7",
    "AUTH_COOKIE_SECURE": "true",
    "GEMINI_API_KEY": "",
}

_ORIGINAL_ENV: dict[str, str | None] = {}


def pytest_configure(config: pytest.Config) -> None:
    """Isolate the pytest process environment before any test module is imported."""
    del config
    _ORIGINAL_ENV.clear()
    for name in CONFIG_ENV_VARS:
        _ORIGINAL_ENV[name] = os.environ.get(name)
        os.environ[name] = _SAFE_COLLECTION_ENV[name]
    get_settings.cache_clear()


def pytest_unconfigure(config: pytest.Config) -> None:
    """Restore original process environment variables when pytest finishes."""
    del config
    for name, original_value in _ORIGINAL_ENV.items():
        if original_value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = original_value
    _ORIGINAL_ENV.clear()
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def isolate_test_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Ensure every test runs without inherited config env vars or stale caches."""
    for name in CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    reset_process_argon2_guard()
    yield
    get_settings.cache_clear()
    reset_process_argon2_guard()
