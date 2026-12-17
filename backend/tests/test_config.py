"""Tests for centralized ViralFlow environment configuration and FastAPI integration."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import APP_VERSION
from app.core.config import (
    BACKEND_DIR,
    DEFAULT_ENV_FILE,
    AppEnvironment,
    LogLevel,
    Settings,
    get_settings,
)
from app.main import create_app

CONFIG_ENV_VARS = (
    "APP_ENV",
    "DEBUG",
    "LOG_LEVEL",
    "API_DOCS_ENABLED",
    "DATABASE_URL",
    "GEMINI_API_KEY",
)


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Isolate tests from host environment variables and cached Settings."""
    for name in CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_default_development_settings_without_env_file() -> None:
    """Defaults match safe development settings when no .env file is loaded."""
    settings = Settings(_env_file=None)
    assert settings.app_env is AppEnvironment.DEVELOPMENT
    assert settings.debug is False
    assert settings.log_level is LogLevel.INFO
    assert settings.api_docs_enabled is True
    assert settings.database_url is None
    assert settings.gemini_api_key is None


def test_app_starts_without_env_file_or_credentials() -> None:
    """FastAPI starts cleanly with no .env file and no external credentials."""
    settings = Settings(_env_file=None)
    with TestClient(create_app(settings=settings)) as client:
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json() == {
            "status": "healthy",
            "service": "viralflow-api",
            "version": APP_VERSION,
        }


def test_environment_variable_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """OS environment variables override configuration defaults."""
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    monkeypatch.setenv("API_DOCS_ENABLED", "false")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost:5432/testdb")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key-for-test")

    settings = Settings(_env_file=None)
    assert settings.app_env is AppEnvironment.TESTING
    assert settings.debug is True
    assert settings.log_level is LogLevel.WARNING
    assert settings.api_docs_enabled is False
    assert settings.database_url is not None
    assert (
        settings.database_url.get_secret_value()
        == "postgresql://user:pass@localhost:5432/testdb"
    )
    assert settings.gemini_api_key is not None
    assert settings.gemini_api_key.get_secret_value() == "fake-gemini-key-for-test"


def test_os_environment_overrides_dotenv_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Operating system environment variables take precedence over .env values."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "APP_ENV=development\n"
        "LOG_LEVEL=DEBUG\n"
        "API_DOCS_ENABLED=true\n"
        "GEMINI_API_KEY=dotenv-fake-key\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    monkeypatch.setenv("GEMINI_API_KEY", "os-env-fake-key")

    settings = Settings(_env_file=env_file)
    assert settings.app_env is AppEnvironment.DEVELOPMENT
    assert settings.log_level is LogLevel.ERROR
    assert settings.api_docs_enabled is True
    assert settings.gemini_api_key is not None
    assert settings.gemini_api_key.get_secret_value() == "os-env-fake-key"


@pytest.mark.parametrize(
    ("raw_env", "expected"),
    [
        ("development", AppEnvironment.DEVELOPMENT),
        ("DEVELOPMENT", AppEnvironment.DEVELOPMENT),
        ("testing", AppEnvironment.TESTING),
        ("production", AppEnvironment.PRODUCTION),
    ],
)
def test_valid_environments_accepted(
    raw_env: str,
    expected: AppEnvironment,
) -> None:
    """Supported environment names are accepted and normalized."""
    settings = Settings(app_env=raw_env, _env_file=None)
    assert settings.app_env is expected


@pytest.mark.parametrize("invalid_env", ["staging", "prod", "local", ""])
def test_invalid_app_env_is_rejected(invalid_env: str) -> None:
    """Unsupported APP_ENV values raise a Pydantic ValidationError."""
    with pytest.raises(ValidationError):
        Settings(app_env=invalid_env, _env_file=None)


@pytest.mark.parametrize(
    ("raw_level", "expected"),
    [
        ("DEBUG", LogLevel.DEBUG),
        ("info", LogLevel.INFO),
        ("WARNING", LogLevel.WARNING),
        ("error", LogLevel.ERROR),
        ("CRITICAL", LogLevel.CRITICAL),
    ],
)
def test_valid_log_levels_accepted(raw_level: str, expected: LogLevel) -> None:
    """Standard Python logging levels are accepted and normalized."""
    settings = Settings(log_level=raw_level, _env_file=None)
    assert settings.log_level is expected


@pytest.mark.parametrize("invalid_level", ["TRACE", "VERBOSE", "FATAL", ""])
def test_invalid_log_level_is_rejected(invalid_level: str) -> None:
    """Unsupported LOG_LEVEL values raise a Pydantic ValidationError."""
    with pytest.raises(ValidationError):
        Settings(log_level=invalid_level, _env_file=None)


def test_blank_optional_secrets_from_dotenv_become_none(tmp_path: Path) -> None:
    """Blank optional secret entries (as in .env.example) normalize to None."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "APP_ENV=development\n"
        "DATABASE_URL=\n"
        "GEMINI_API_KEY=   \n",
        encoding="utf-8",
    )

    settings = Settings(_env_file=env_file)
    assert settings.database_url is None
    assert settings.gemini_api_key is None


def test_env_example_loads_cleanly_as_dotenv() -> None:
    """The tracked backend/.env.example template loads without validation errors."""
    example_file = BACKEND_DIR / ".env.example"
    assert example_file.is_file()

    settings = Settings(_env_file=example_file)
    assert settings.app_env is AppEnvironment.DEVELOPMENT
    assert settings.debug is False
    assert settings.log_level is LogLevel.INFO
    assert settings.api_docs_enabled is True
    assert settings.database_url is None
    assert settings.gemini_api_key is None


def test_sensitive_values_are_masked_in_representations() -> None:
    """Secret fields are masked in repr, str, dict dump, and JSON dump."""
    fake_db_url = "postgresql://fakeuser:supersecretpass@localhost:5432/fakedb"
    fake_api_key = "fake-secret-gemini-token-98765"

    settings = Settings(
        database_url=fake_db_url,
        gemini_api_key=fake_api_key,
        _env_file=None,
    )

    for rendered in (
        repr(settings),
        str(settings),
        str(settings.model_dump()),
        settings.model_dump_json(),
    ):
        assert fake_db_url not in rendered
        assert "supersecretpass" not in rendered
        assert fake_api_key not in rendered


def test_production_rejects_debug_mode() -> None:
    """Production configuration fails fast when DEBUG is enabled."""
    with pytest.raises(ValidationError, match="DEBUG must not be enabled"):
        Settings(app_env=AppEnvironment.PRODUCTION, debug=True, _env_file=None)


def test_production_disables_docs_by_default_and_keeps_health() -> None:
    """Production disables /docs, /redoc, and /openapi.json while keeping /health."""
    settings = Settings(app_env=AppEnvironment.PRODUCTION, _env_file=None)
    assert settings.api_docs_enabled is False

    with TestClient(create_app(settings=settings)) as client:
        health_response = client.get("/health")
        assert health_response.status_code == 200
        assert health_response.json() == {
            "status": "healthy",
            "service": "viralflow-api",
            "version": APP_VERSION,
        }
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 404


def test_development_enables_docs_by_default() -> None:
    """Development enables /health, /docs, /redoc, and /openapi.json by default."""
    settings = Settings(app_env=AppEnvironment.DEVELOPMENT, _env_file=None)
    assert settings.api_docs_enabled is True

    with TestClient(create_app(settings=settings)) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/docs").status_code == 200
        assert client.get("/redoc").status_code == 200
        assert client.get("/openapi.json").status_code == 200


def test_explicit_api_docs_disabled_in_development() -> None:
    """Explicitly setting API_DOCS_ENABLED=false disables all three docs routes."""
    settings = Settings(
        app_env=AppEnvironment.DEVELOPMENT,
        api_docs_enabled=False,
        _env_file=None,
    )

    with TestClient(create_app(settings=settings)) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 404


def test_get_settings_caches_and_can_be_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_settings caches its result and reloads cleanly after cache_clear."""
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    first = get_settings()
    second = get_settings()
    assert first is second
    assert first.log_level is LogLevel.INFO

    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    assert get_settings() is first

    get_settings.cache_clear()
    reloaded = get_settings()
    assert reloaded is not first
    assert reloaded.log_level is LogLevel.ERROR


def test_create_app_instances_are_independent() -> None:
    """Passing explicit Settings yields independent FastAPI application instances."""
    dev_app = create_app(
        settings=Settings(app_env=AppEnvironment.DEVELOPMENT, _env_file=None)
    )
    prod_app = create_app(
        settings=Settings(app_env=AppEnvironment.PRODUCTION, _env_file=None)
    )

    assert dev_app is not prod_app
    assert dev_app.docs_url == "/docs"
    assert prod_app.docs_url is None
    assert prod_app.redoc_url is None
    assert prod_app.openapi_url is None


def test_default_env_file_resolves_consistently_across_cwds(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """DEFAULT_ENV_FILE always points to backend/.env regardless of working directory."""
    expected = (Path(__file__).resolve().parents[1] / ".env").resolve()
    monkeypatch.chdir(tmp_path)

    assert DEFAULT_ENV_FILE.resolve() == expected
    assert Settings.model_config["env_file"] == DEFAULT_ENV_FILE
