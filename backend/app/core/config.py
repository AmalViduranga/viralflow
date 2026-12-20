"""Centralized, validated environment configuration for the ViralFlow backend."""

from enum import StrEnum
from functools import lru_cache
import ipaddress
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
VALID_LIBPQ_SSL_MODES: frozenset[str] = frozenset(
    {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}
)
SECURE_REMOTE_SSL_MODES: frozenset[str] = frozenset(
    {"require", "verify-ca", "verify-full"}
)

ARGON2_DEFAULT_MEMORY_COST_KIB = 19456
ARGON2_DEFAULT_TIME_COST = 2
ARGON2_DEFAULT_PARALLELISM = 1
ARGON2_DEFAULT_MAX_CONCURRENCY = 2
ARGON2_MIN_MEMORY_COST_KIB = 19456
ARGON2_OWASP_T1_MIN_MEMORY_COST_KIB = 47104
ARGON2_MAX_MEMORY_COST_KIB = 131072
ARGON2_MAX_CONCURRENT_MEMORY_KIB = 262144
ARGON2_MIN_TIME_COST = 1
ARGON2_MAX_TIME_COST = 10
ARGON2_MIN_PARALLELISM = 1
ARGON2_MAX_PARALLELISM = 4
ARGON2_MIN_CONCURRENCY = 1
ARGON2_MAX_CONCURRENCY = 8

AUTH_SESSION_DEFAULT_IDLE_TIMEOUT_SECONDS = 1800
AUTH_SESSION_MIN_IDLE_TIMEOUT_SECONDS = 60
AUTH_SESSION_MAX_IDLE_TIMEOUT_SECONDS = 86400
AUTH_SESSION_DEFAULT_ABSOLUTE_LIFETIME_SECONDS = 86400
AUTH_SESSION_MIN_ABSOLUTE_LIFETIME_SECONDS = 300
AUTH_SESSION_MAX_ABSOLUTE_LIFETIME_SECONDS = 604800
AUTH_SESSION_DEFAULT_ACTIVITY_UPDATE_INTERVAL_SECONDS = 60
AUTH_SESSION_MIN_ACTIVITY_UPDATE_INTERVAL_SECONDS = 1
AUTH_SESSION_MAX_ACTIVITY_UPDATE_INTERVAL_SECONDS = 3600
AUTH_SESSION_DEFAULT_MAX_ACTIVE = 10
AUTH_SESSION_MIN_MAX_ACTIVE = 1
AUTH_SESSION_MAX_ACTIVE_CAP = 50
AUTH_CHALLENGE_DEFAULT_TTL_SECONDS = 300
AUTH_CHALLENGE_MIN_TTL_SECONDS = 60
AUTH_CHALLENGE_MAX_TTL_SECONDS = 900
AUTH_SESSION_DEFAULT_RETENTION_DAYS = 7
AUTH_SESSION_MIN_RETENTION_DAYS = 1
AUTH_SESSION_MAX_RETENTION_DAYS = 90
AUTH_HASH_PEPPER_MIN_BYTES = 32
AUTH_CSRF_SECRET_MIN_BYTES = 32
AUTH_PRE_AUTH_CSRF_DEFAULT_TTL_SECONDS = 3600
AUTH_PRE_AUTH_CSRF_MIN_TTL_SECONDS = 300
AUTH_PRE_AUTH_CSRF_MAX_TTL_SECONDS = 86400
TOTP_DEFAULT_ISSUER = "ViralFlow"
TOTP_ISSUER_MAX_LENGTH = 64


def _get_single_query_param(url: URL, key: str) -> str | None:
    """Return a single query parameter value, rejecting duplicate definitions."""
    if key not in url.query:
        return None
    raw_value = url.query[key]
    if isinstance(raw_value, tuple):
        raise ValueError(
            f"DATABASE_URL must not specify duplicate '{key}' query parameters."
        )
    return raw_value.strip()


def _is_loopback_host(host: str) -> bool:
    """Return True only for localhost or IPv4/IPv6 loopback addresses."""
    candidate = host.strip().lower()
    if candidate == "localhost":
        return True
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def _is_remote_database_target(url: URL) -> bool:
    """Determine whether any effective host or hostaddr target is non-loopback."""
    query_host = _get_single_query_param(url, "host")
    query_hostaddr = _get_single_query_param(url, "hostaddr")

    effective_hosts: list[str] = []
    if url.host:
        effective_hosts.extend(part.strip() for part in url.host.split(",") if part.strip())
    if query_host:
        for part in query_host.split(","):
            cleaned = part.strip()
            if not cleaned:
                continue
            # Unix domain socket directory paths (e.g., /var/run/postgresql) are local.
            if cleaned.startswith("/"):
                continue
            effective_hosts.append(cleaned)
    if query_hostaddr:
        effective_hosts.extend(
            part.strip() for part in query_hostaddr.split(",") if part.strip()
        )

    if not effective_hosts:
        # Local Unix domain socket connection (no TCP host or hostaddr specified).
        return False

    return any(not _is_loopback_host(host) for host in effective_hosts)


def _validate_database_tls(url: URL) -> None:
    """Enforce secure TLS modes for remote TCP connections and valid libpq combinations."""
    raw_sslmode = _get_single_query_param(url, "sslmode")
    sslmode = raw_sslmode.lower() if raw_sslmode else None

    if raw_sslmode is not None and (not sslmode or sslmode not in VALID_LIBPQ_SSL_MODES):
        raise ValueError(
            "DATABASE_URL contains an unsupported 'sslmode' value."
        )

    raw_sslrootcert = _get_single_query_param(url, "sslrootcert")
    sslrootcert = raw_sslrootcert.lower() if raw_sslrootcert else None

    if sslrootcert == "system" and sslmode != "verify-full":
        raise ValueError(
            "DATABASE_URL cannot combine 'sslrootcert=system' with this 'sslmode'; "
            "PostgreSQL/libpq requires 'sslmode=verify-full' when 'sslrootcert=system' is set."
        )
    if sslrootcert is not None and sslmode == "disable":
        raise ValueError(
            "DATABASE_URL cannot combine 'sslrootcert' with 'sslmode=disable'."
        )

    raw_channel_binding = _get_single_query_param(url, "channel_binding")
    channel_binding = raw_channel_binding.lower() if raw_channel_binding else None
    if channel_binding == "require" and sslmode == "disable":
        raise ValueError(
            "DATABASE_URL cannot combine 'channel_binding=require' with 'sslmode=disable'."
        )

    if _is_remote_database_target(url) and sslmode not in SECURE_REMOTE_SSL_MODES:
        raise ValueError(
            "Remote PostgreSQL connections must specify a secure 'sslmode' "
            "('require', 'verify-ca', or 'verify-full')."
        )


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

    _validate_database_tls(parsed)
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
    db_statement_timeout: int = Field(default=5, ge=1, le=60)
    db_echo: bool = Field(default=False)
    argon2_memory_cost_kib: int = Field(
        default=ARGON2_DEFAULT_MEMORY_COST_KIB,
        ge=ARGON2_MIN_MEMORY_COST_KIB,
        le=ARGON2_MAX_MEMORY_COST_KIB,
    )
    argon2_time_cost: int = Field(
        default=ARGON2_DEFAULT_TIME_COST,
        ge=ARGON2_MIN_TIME_COST,
        le=ARGON2_MAX_TIME_COST,
    )
    argon2_parallelism: int = Field(
        default=ARGON2_DEFAULT_PARALLELISM,
        ge=ARGON2_MIN_PARALLELISM,
        le=ARGON2_MAX_PARALLELISM,
    )
    argon2_max_concurrency: int = Field(
        default=ARGON2_DEFAULT_MAX_CONCURRENCY,
        ge=ARGON2_MIN_CONCURRENCY,
        le=ARGON2_MAX_CONCURRENCY,
    )
    auth_session_idle_timeout_seconds: int = Field(
        default=AUTH_SESSION_DEFAULT_IDLE_TIMEOUT_SECONDS,
        ge=AUTH_SESSION_MIN_IDLE_TIMEOUT_SECONDS,
        le=AUTH_SESSION_MAX_IDLE_TIMEOUT_SECONDS,
    )
    auth_session_absolute_lifetime_seconds: int = Field(
        default=AUTH_SESSION_DEFAULT_ABSOLUTE_LIFETIME_SECONDS,
        ge=AUTH_SESSION_MIN_ABSOLUTE_LIFETIME_SECONDS,
        le=AUTH_SESSION_MAX_ABSOLUTE_LIFETIME_SECONDS,
    )
    auth_session_activity_update_interval_seconds: int = Field(
        default=AUTH_SESSION_DEFAULT_ACTIVITY_UPDATE_INTERVAL_SECONDS,
        ge=AUTH_SESSION_MIN_ACTIVITY_UPDATE_INTERVAL_SECONDS,
        le=AUTH_SESSION_MAX_ACTIVITY_UPDATE_INTERVAL_SECONDS,
    )
    auth_session_max_active: int = Field(
        default=AUTH_SESSION_DEFAULT_MAX_ACTIVE,
        ge=AUTH_SESSION_MIN_MAX_ACTIVE,
        le=AUTH_SESSION_MAX_ACTIVE_CAP,
    )
    auth_challenge_ttl_seconds: int = Field(
        default=AUTH_CHALLENGE_DEFAULT_TTL_SECONDS,
        ge=AUTH_CHALLENGE_MIN_TTL_SECONDS,
        le=AUTH_CHALLENGE_MAX_TTL_SECONDS,
    )
    auth_session_retention_days: int = Field(
        default=AUTH_SESSION_DEFAULT_RETENTION_DAYS,
        ge=AUTH_SESSION_MIN_RETENTION_DAYS,
        le=AUTH_SESSION_MAX_RETENTION_DAYS,
    )
    auth_cookie_secure: bool = Field(default=True)
    auth_csrf_secret: SecretStr | None = Field(default=None)
    auth_pre_auth_csrf_ttl_seconds: int = Field(
        default=AUTH_PRE_AUTH_CSRF_DEFAULT_TTL_SECONDS,
        ge=AUTH_PRE_AUTH_CSRF_MIN_TTL_SECONDS,
        le=AUTH_PRE_AUTH_CSRF_MAX_TTL_SECONDS,
    )
    trusted_origins: str = Field(default="")
    trusted_proxies: str = Field(default="")
    totp_encryption_keys: SecretStr | None = Field(default=None)
    totp_active_key_version: str | None = Field(default=None)
    totp_issuer: str = Field(default=TOTP_DEFAULT_ISSUER)
    auth_hash_pepper: SecretStr | None = Field(default=None)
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

    @field_validator(
        "database_url",
        "auth_csrf_secret",
        "totp_encryption_keys",
        "auth_hash_pepper",
        "gemini_api_key",
        mode="before",
    )
    @classmethod
    def _blank_secret_to_none(cls, value: object) -> object:
        """Treat blank optional secret strings from .env files as unset."""
        if isinstance(value, str) and not value.strip():
            return None
        if isinstance(value, SecretStr) and not value.get_secret_value().strip():
            return None
        return value

    @field_validator("auth_csrf_secret", mode="after")
    @classmethod
    def _validate_auth_csrf_secret(
        cls, value: SecretStr | None
    ) -> SecretStr | None:
        """Enforce >= 256-bit length when AUTH_CSRF_SECRET is provided."""
        if value is None:
            return None
        if len(value.get_secret_value().encode("utf-8")) < AUTH_CSRF_SECRET_MIN_BYTES:
            raise ValueError(
                f"AUTH_CSRF_SECRET must be at least {AUTH_CSRF_SECRET_MIN_BYTES} bytes."
            )
        return value

    @field_validator("totp_active_key_version", mode="before")
    @classmethod
    def _blank_key_version_to_none(cls, value: object) -> object:
        """Normalize blank TOTP_ACTIVE_KEY_VERSION to None and strip whitespace."""
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("totp_issuer", mode="after")
    @classmethod
    def _validate_totp_issuer(cls, value: str) -> str:
        """Ensure TOTP_ISSUER is safe for Google Authenticator otpauth:// URIs."""
        cleaned = value.strip()
        if not cleaned or len(cleaned) > TOTP_ISSUER_MAX_LENGTH:
            raise ValueError(
                f"TOTP_ISSUER must be between 1 and {TOTP_ISSUER_MAX_LENGTH} characters."
            )
        if ":" in cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise ValueError(
                "TOTP_ISSUER must contain only printable characters and must not include ':'."
            )
        return cleaned

    @field_validator("auth_hash_pepper", mode="after")
    @classmethod
    def _validate_auth_hash_pepper(
        cls, value: SecretStr | None
    ) -> SecretStr | None:
        """Enforce >= 256-bit length when AUTH_HASH_PEPPER is provided."""
        if value is None:
            return None
        secret_val = value.get_secret_value()
        if len(secret_val.encode("utf-8")) < AUTH_HASH_PEPPER_MIN_BYTES:
            raise ValueError(
                f"AUTH_HASH_PEPPER must be at least {AUTH_HASH_PEPPER_MIN_BYTES} bytes."
            )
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

    @model_validator(mode="after")
    def _validate_argon2_resource_bounds(self) -> "Settings":
        """Enforce OWASP strength floor and 2 GiB host memory ceiling for Argon2id."""
        if (
            self.argon2_time_cost == 1
            and self.argon2_memory_cost_kib < ARGON2_OWASP_T1_MIN_MEMORY_COST_KIB
        ):
            raise ValueError(
                "ARGON2_TIME_COST=1 requires ARGON2_MEMORY_COST_KIB >= "
                f"{ARGON2_OWASP_T1_MIN_MEMORY_COST_KIB} (46 MiB) per OWASP Argon2id guidance."
            )
        if self.argon2_memory_cost_kib < 8 * self.argon2_parallelism:
            raise ValueError(
                "ARGON2_MEMORY_COST_KIB must be at least 8 * ARGON2_PARALLELISM."
            )
        if (
            self.argon2_memory_cost_kib * self.argon2_max_concurrency
            > ARGON2_MAX_CONCURRENT_MEMORY_KIB
        ):
            raise ValueError(
                "Total concurrent Argon2id memory "
                "(ARGON2_MEMORY_COST_KIB * ARGON2_MAX_CONCURRENCY) "
                f"must not exceed {ARGON2_MAX_CONCURRENT_MEMORY_KIB} KiB (256 MiB)."
            )
        return self

    @model_validator(mode="after")
    def _validate_auth_session_settings(self) -> "Settings":
        """Enforce coherent session lifetimes, activity throttling, and cookie TLS rules."""
        if (
            self.auth_session_idle_timeout_seconds
            > self.auth_session_absolute_lifetime_seconds
        ):
            raise ValueError(
                "AUTH_SESSION_IDLE_TIMEOUT_SECONDS must not exceed "
                "AUTH_SESSION_ABSOLUTE_LIFETIME_SECONDS."
            )
        if (
            self.auth_session_activity_update_interval_seconds
            > self.auth_session_idle_timeout_seconds // 2
        ):
            raise ValueError(
                "AUTH_SESSION_ACTIVITY_UPDATE_INTERVAL_SECONDS must not exceed half of "
                "AUTH_SESSION_IDLE_TIMEOUT_SECONDS so interactive sessions can refresh safely."
            )
        if not self.auth_cookie_secure and self.app_env is not AppEnvironment.DEVELOPMENT:
            raise ValueError(
                "AUTH_COOKIE_SECURE=false is permitted only when APP_ENV is 'development' "
                "for local HTTP development."
            )
        return self

    @model_validator(mode="after")
    def _validate_mfa_keyring_settings(self) -> "Settings":
        """Validate TOTP AEAD encryption keyring and active key version consistency."""
        from app.auth.mfa_crypto import parse_totp_encryption_keys, validate_key_version

        if self.totp_encryption_keys is None:
            if self.totp_active_key_version is not None:
                raise ValueError(
                    "TOTP_ACTIVE_KEY_VERSION requires TOTP_ENCRYPTION_KEYS to be configured."
                )
            return self

        parsed_keys = parse_totp_encryption_keys(
            self.totp_encryption_keys.get_secret_value()
        )
        if self.totp_active_key_version is None:
            raise ValueError(
                "TOTP_ACTIVE_KEY_VERSION must be set when TOTP_ENCRYPTION_KEYS is configured."
            )
        active_version = validate_key_version(self.totp_active_key_version)
        if active_version not in parsed_keys:
            raise ValueError(
                f"TOTP_ACTIVE_KEY_VERSION '{active_version}' is not present in TOTP_ENCRYPTION_KEYS."
            )
        return self

    @model_validator(mode="after")
    def _validate_origins_and_proxies(self) -> "Settings":
        """Validate TRUSTED_ORIGINS (HTTPS-only in production) and TRUSTED_PROXIES."""
        from app.auth.security import parse_trusted_origins, parse_trusted_proxies

        parse_trusted_origins(
            self.trusted_origins,
            require_https=(self.app_env is AppEnvironment.PRODUCTION),
        )
        parse_trusted_proxies(self.trusted_proxies)
        return self

    @property
    def trusted_origins_list(self) -> tuple[str, ...]:
        """Return effective normalized trusted origins (safe local defaults in dev only)."""
        from app.auth.security import DEV_DEFAULT_TRUSTED_ORIGINS, parse_trusted_origins

        parsed = parse_trusted_origins(
            self.trusted_origins,
            require_https=(self.app_env is AppEnvironment.PRODUCTION),
        )
        if parsed:
            return parsed
        if self.app_env is AppEnvironment.DEVELOPMENT:
            return DEV_DEFAULT_TRUSTED_ORIGINS
        return ()

    @property
    def trusted_proxy_networks(
        self,
    ) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        """Return parsed trusted reverse-proxy IP/CIDR networks."""
        from app.auth.security import parse_trusted_proxies

        return parse_trusted_proxies(self.trusted_proxies)

    def get_database_url(self) -> URL | None:
        """Return the normalized SQLAlchemy URL object when DATABASE_URL is set."""
        if self.database_url is None:
            return None
        return make_url(self.database_url.get_secret_value())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance for the current process."""
    return Settings()
