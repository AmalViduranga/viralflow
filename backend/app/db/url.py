"""FastAPI- and Settings-independent PostgreSQL URL and TLS validation helpers.

Shared cleanly between ``backend/app/core/config.py`` and
``ai-worker/worker/config.py`` without pulling FastAPI, Uvicorn, or
authentication settings into the standalone AI worker runtime.
"""

from __future__ import annotations

import ipaddress

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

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
        effective_hosts.extend(
            part.strip() for part in url.host.split(",") if part.strip()
        )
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

    if raw_sslmode is not None and (
        not sslmode or sslmode not in VALID_LIBPQ_SSL_MODES
    ):
        raise ValueError("DATABASE_URL contains an unsupported 'sslmode' value.")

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


__all__ = [
    "PSYCOPG_DRIVER",
    "SECURE_REMOTE_SSL_MODES",
    "SUPPORTED_DATABASE_DRIVERS",
    "VALID_LIBPQ_SSL_MODES",
    "normalize_database_url",
]
