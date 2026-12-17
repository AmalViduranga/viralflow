"""Centralized, validated environment configuration for the ViralFlow backend."""

from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_ENV_FILE = BACKEND_DIR / ".env"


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


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance for the current process."""
    return Settings()
