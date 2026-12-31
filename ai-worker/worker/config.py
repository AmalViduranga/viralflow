"""Standalone, validated environment configuration for ViralFlow AI Worker (VF-041).

Strictly isolated from ``backend/app/core/config.py``: requires ZERO FastAPI,
Uvicorn, Argon2, CSRF, CORS, or TOTP/MFA settings, reusing only the pure
PostgreSQL URL & TLS validator from ``app.db.url``.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
import re
import tempfile
import uuid

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

from app.db.url import normalize_database_url
from app.jobs.contracts import QueuePolicyConfig
from app.jobs.policies import validate_worker_identity

WORKER_ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_WORKER_ENV_FILE = WORKER_ROOT_DIR / ".env"
DEFAULT_WORKER_TEMP_DIR = Path(tempfile.gettempdir()) / "viralflow-worker"

_WORKER_ID_SLUG_REGEX = re.compile(r"[^a-zA-Z0-9._-]+")
_CONTROL_CHARS_REGEX = re.compile(r"[\x00-\x1f\x7f]")


class WorkerAppEnvironment(StrEnum):
    """Allowed runtime environments for the standalone AI worker."""

    DEVELOPMENT = "development"
    TESTING = "testing"
    PRODUCTION = "production"


class WorkerLogLevel(StrEnum):
    """Supported structured console log levels."""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class WorkerRunMode(StrEnum):
    """Supported worker execution lifecycle modes."""

    IDLE_EXIT = "idle_exit"
    ONCE = "once"
    DAEMON = "daemon"


class WorkerSettings(BaseSettings):
    """Validated AI worker settings loaded from environment variables and optional dotenv."""

    model_config = SettingsConfigDict(
        env_file=DEFAULT_WORKER_ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    app_env: WorkerAppEnvironment = Field(default=WorkerAppEnvironment.DEVELOPMENT)
    log_level: WorkerLogLevel = Field(default=WorkerLogLevel.INFO)
    database_url: SecretStr | None = Field(default=None)

    worker_name: str = Field(default="viralflow-worker", min_length=1, max_length=80)
    worker_max_concurrency: int = Field(default=1, ge=1, le=4)

    # Conservative default connection budget: max 2 DB connections per worker process.
    worker_db_pool_size: int = Field(default=2, ge=1, le=4)
    worker_db_max_overflow: int = Field(default=0, ge=0, le=2)
    worker_db_pool_timeout: int = Field(default=10, ge=1, le=120)
    worker_db_connect_timeout: int = Field(default=10, ge=1, le=60)
    worker_db_statement_timeout: int = Field(default=15, ge=1, le=60)

    worker_poll_min_seconds: int = Field(default=2, ge=1, le=300)
    worker_poll_max_seconds: int = Field(default=30, ge=1, le=600)
    worker_lease_seconds: int = Field(default=90, ge=15, le=900)
    worker_heartbeat_interval_seconds: int = Field(default=25, ge=5, le=300)
    worker_lease_safety_margin_seconds: int = Field(default=10, ge=2, le=120)
    worker_recovery_interval_seconds: int = Field(default=60, ge=5, le=3600)
    worker_shutdown_grace_seconds: int = Field(default=30, ge=5, le=300)
    worker_idle_exit_seconds: int = Field(default=120, ge=0, le=86400)
    worker_run_mode: WorkerRunMode | None = Field(default=None)

    worker_temp_dir: Path = Field(default=DEFAULT_WORKER_TEMP_DIR)
    worker_min_free_disk_mib: int = Field(default=512, ge=64, le=102_400)

    enable_mock_handlers: bool = Field(default=False)

    @field_validator("app_env", mode="before")
    @classmethod
    def _normalize_app_env(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("worker_run_mode", mode="before")
    @classmethod
    def _normalize_worker_run_mode(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            cleaned = value.strip().lower()
            return cleaned or None
        return value

    @field_validator("database_url", mode="before")
    @classmethod
    def _blank_database_url_to_none(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, SecretStr):
            raw = value.get_secret_value().strip()
            return SecretStr(raw) if raw else None
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @field_validator("database_url")
    @classmethod
    def _validate_database_url(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        normalize_database_url(value.get_secret_value())
        return value

    @field_validator("worker_name")
    @classmethod
    def _validate_worker_name(cls, value: str) -> str:
        if _CONTROL_CHARS_REGEX.search(value):
            raise ValueError("WORKER_NAME must not contain control characters.")
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 80:
            raise ValueError("WORKER_NAME must be between 1 and 80 characters.")
        # Reuse shared queue identity validation with a synthetic worker_id.
        _, validated_name = validate_worker_identity(
            worker_id="viralflow-worker-check",
            worker_name=cleaned,
        )
        return validated_name

    @field_validator("worker_temp_dir", mode="before")
    @classmethod
    def _validate_worker_temp_dir(cls, value: object) -> object:
        if value is None:
            return DEFAULT_WORKER_TEMP_DIR
        if isinstance(value, str):
            cleaned = value.strip()
            if not cleaned:
                return DEFAULT_WORKER_TEMP_DIR
            if "\x00" in cleaned or _CONTROL_CHARS_REGEX.search(cleaned):
                raise ValueError("WORKER_TEMP_DIR must not contain control characters.")
            return Path(cleaned)
        return value

    @model_validator(mode="after")
    def _validate_cross_field_invariants(self) -> WorkerSettings:
        if self.app_env is WorkerAppEnvironment.PRODUCTION and self.enable_mock_handlers:
            raise ValueError(
                "ENABLE_MOCK_HANDLERS cannot be enabled when APP_ENV is 'production'."
            )
        if self.worker_poll_min_seconds > self.worker_poll_max_seconds:
            raise ValueError(
                "WORKER_POLL_MIN_SECONDS must be <= WORKER_POLL_MAX_SECONDS."
            )
        # Ensure at least two full heartbeat intervals fit comfortably inside one lease.
        if self.worker_heartbeat_interval_seconds * 2 >= self.worker_lease_seconds:
            raise ValueError(
                "WORKER_HEARTBEAT_INTERVAL_SECONDS must be strictly less than half of "
                "WORKER_LEASE_SECONDS to allow timely renewal before lease expiry."
            )
        if self.worker_lease_safety_margin_seconds * 2 >= self.worker_lease_seconds:
            raise ValueError(
                "WORKER_LEASE_SAFETY_MARGIN_SECONDS must be strictly less than half of "
                "WORKER_LEASE_SECONDS."
            )
        return self

    def resolve_run_mode(
        self,
        *,
        once: bool = False,
        idle_exit_seconds: int | None = None,
        daemon: bool = False,
    ) -> tuple[WorkerRunMode, int]:
        """Resolve effective ``(run_mode, idle_exit_seconds)`` from CLI flags and profile."""
        if once:
            return WorkerRunMode.ONCE, 0
        if daemon:
            return WorkerRunMode.DAEMON, 0
        if idle_exit_seconds is not None:
            return WorkerRunMode.IDLE_EXIT, idle_exit_seconds
        if self.worker_run_mode is not None:
            if self.worker_run_mode is WorkerRunMode.IDLE_EXIT:
                return WorkerRunMode.IDLE_EXIT, self.worker_idle_exit_seconds
            return self.worker_run_mode, 0
        if self.is_production:
            return WorkerRunMode.DAEMON, 0
        # Neon-safe development/testing default: bounded idle exit (120s default).
        return WorkerRunMode.IDLE_EXIT, self.worker_idle_exit_seconds

    @property
    def is_production(self) -> bool:
        return self.app_env is WorkerAppEnvironment.PRODUCTION

    @property
    def mock_handlers_allowed(self) -> bool:
        """Return True strictly when non-production AND explicitly enabled."""
        return not self.is_production and self.enable_mock_handlers

    def get_database_url(self) -> URL | None:
        """Return the validated, normalized Psycopg 3 SQLAlchemy URL if configured."""
        if self.database_url is None:
            return None
        validated = normalize_database_url(self.database_url.get_secret_value())
        return URL.create(
            drivername=validated.drivername,
            username=validated.username,
            password=validated.password,
            host=validated.host,
            port=validated.port,
            database=validated.database,
            query=validated.query,
        )

    def build_worker_id(self, *, instance_suffix: str | None = None) -> str:
        """Generate a valid process-unique ``worker_id`` (<= 128 chars, no whitespace)."""
        slug = _WORKER_ID_SLUG_REGEX.sub("-", self.worker_name).strip("-") or "worker"
        suffix = (instance_suffix or uuid.uuid4().hex[:12]).strip()
        prefix_max = 128 - len(suffix) - 1
        candidate = f"{slug[:prefix_max]}-{suffix}"
        validated_id, _ = validate_worker_identity(
            worker_id=candidate,
            worker_name=self.worker_name,
        )
        return validated_id

    def to_queue_policy_config(self) -> QueuePolicyConfig:
        """Build the matching shared ``QueuePolicyConfig`` for ``JobQueueRepository``."""
        return QueuePolicyConfig(
            default_lease_seconds=self.worker_lease_seconds,
            app_env=self.app_env.value,
            enable_mock_jobs=self.mock_handlers_allowed,
        )

    def __repr__(self) -> str:
        """Redacted representation omitting DATABASE_URL credentials."""
        return (
            f"WorkerSettings(app_env={self.app_env.value!r}, "
            f"worker_name={self.worker_name!r}, "
            f"database_configured={self.database_url is not None}, "
            f"max_concurrency={self.worker_max_concurrency}, "
            f"pool_size={self.worker_db_pool_size}, "
            f"max_overflow={self.worker_db_max_overflow}, "
            f"enable_mock_handlers={self.enable_mock_handlers})"
        )
