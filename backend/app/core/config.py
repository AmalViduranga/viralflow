"""Centralized, validated environment configuration for the ViralFlow backend."""

from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_ENV_FILE = BACKEND_DIR / ".env"

SUPPORTED_DATABASE_DRIVERS: frozenset[str] = frozenset(
    {"postgresql", "postgresql+psycopg"}
)
PSYCOPG_DRIVER = "postgresql+psycopg"


def normalize_database_url(raw_url: str) -> URL:
    """Validate and normalize a PostgreSQL URL to the Psycopg 3 SQLAlchemy dialect."""
    try:
        parsed = make_url(raw_url)
    except ArgumentError as exc:
        raise ValueError(
            "DATABASE_URL is not a valid PostgreSQL connection URL."
        ) from exc

    if parsed.drivername not in SUPPORTED_DATABASE_DRIVERS:
        raise ValueError(
            "Unsupported DATABASE_URL scheme. Supported schemes are "
            "'postgresql://' and 'postgresql+psycopg://'."
        )

    if not parsed.host and not parsed.database:
        raise ValueError(
            "DATABASE_URL must specify a valid PostgreSQL host or database name."
        )

    return parsed.set(drivername=PSYCOPG_DRIVER)


class AppEnvironment(StrEnum):
    """Supported runtime environments for the ViralFlow backend."""

    DEVELOPMENT = "development"
    TESTING = "testing"
    PRODUCTION = "production"


class LogLevel(StrEnum):
    """Supported standard Python logging levels."""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class Settings(BaseSettings):
    """Application settings loaded from environment variables and optional dotenv."""

    model_config = SettingsConfigDict(
        env_file=DEFAULT_ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    app_env: AppEnvironment = Field(default=AppEnvironment.DEVELOPMENT)
    debug: bool = Field(default=False)
    log_level: LogLevel = Field(default=LogLevel.INFO)
    api_docs_enabled: bool = Field(default=True)
    database_url: SecretStr | None = Field(default=None)
    db_pool_size: int = Field(default=2, ge=1, le=20)
    db_max_overflow: int = Field(default=1, ge=0, le=20)
    db_pool_timeout: int = Field(default=10, ge=1, le=120)
    db_connect_timeout: int = Field(default=10, ge=1, le=60)
    db_echo: bool = Field(default=False)
    gemini_api_key: SecretStr | None = Field(default=None)

    @field_validator("app_env", mode="before")
    @classmethod
    def _normalize_app_env(cls, value: object) -> object:
        """Normalize environment name casing and surrounding whitespace."""
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: object) -> object:
        """Normalize logging level casing and surrounding whitespace."""
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("database_url", "gemini_api_key", mode="before")
    @classmethod
    def _blank_secret_to_none(cls, value: object) -> object:
        """Treat blank optional secret strings from .env files as unset."""
        if isinstance(value, str) and not value.strip():
            return None
        if isinstance(value, SecretStr) and not value.get_secret_value().strip():
            return None
        return value

    @field_validator("database_url", mode="after")
    @classmethod
    def _validate_and_normalize_database_url(
        cls,
        value: SecretStr | None,
    ) -> SecretStr | None:
        """Ensure configured DATABASE_URL uses PostgreSQL and Psycopg 3 dialect."""
        if value is None:
            return None
        normalized = normalize_database_url(value.get_secret_value().strip())
        return SecretStr(normalized.render_as_string(hide_password=False))

    @model_validator(mode="after")
    def _apply_production_safeguards(self) -> "Settings":
        """Enforce safe production defaults and forbid production debug mode."""
        if self.app_env is AppEnvironment.PRODUCTION:
            if self.debug:
                raise ValueError(
                    "DEBUG must not be enabled when APP_ENV is 'production'."
                )
            if "api_docs_enabled" not in self.model_fields_set:
                object.__setattr__(self, "api_docs_enabled", False)
        return self

    def get_database_url(self) -> URL | None:
        """Return the normalized SQLAlchemy URL object when DATABASE_URL is set."""
        if self.database_url is None:
            return None
        return make_url(self.database_url.get_secret_value())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance for the current process."""
    return Settings()
