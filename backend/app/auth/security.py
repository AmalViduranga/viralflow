"""CSRF, Origin/Sec-Fetch-Site, and trusted reverse-proxy security helpers.

Matches ``docs/architecture/authentication-design.md`` Section 10 and
``docs/api/authentication-api.md`` Section 1:
- Pre-authentication CSRF: HMAC-SHA256 signed double-submit token using runtime
  ``AUTH_CSRF_SECRET`` with 256-bit CSPRNG nonce and server-verified bounded TTL.
- Authenticated CSRF: per-session 256-bit CSPRNG synchronizer token stored in
  ``auth_sessions.csrf_token`` and matched in constant time against ``X-CSRF-Token``.
- Origin & Fetch Metadata defense: exact allowlist matching against
  ``TRUSTED_ORIGINS`` (Origin header with Referer origin fallback) plus
  ``Sec-Fetch-Site: cross-site`` rejection for state-changing requests.
- Trusted reverse-proxy handling: right-to-left ``X-Forwarded-For`` parsing
  ONLY when the direct socket peer belongs to configured ``TRUSTED_PROXIES``;
  forwarded headers from untrusted peers are completely ignored.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
import hashlib
import hmac
import ipaddress
import json
import secrets
from urllib.parse import urlsplit

from starlette.requests import Request

from app.auth.exceptions import (
    CsrfConfigurationError,
    CsrfFailedError,
    OriginNotAllowedError,
)
from app.auth.tokens import verify_session_csrf_token

CSRF_HEADER_NAME = "X-CSRF-Token"
AUTH_CSRF_SECRET_MIN_BYTES = 32
AUTH_PRE_AUTH_CSRF_DEFAULT_TTL_SECONDS = 3600
AUTH_PRE_AUTH_CSRF_MIN_TTL_SECONDS = 300
AUTH_PRE_AUTH_CSRF_MAX_TTL_SECONDS = 86400

_PRE_AUTH_CSRF_NONCE_BYTES = 32
_PRE_AUTH_CSRF_DOMAIN = b"viralflow:pre-auth-csrf:v1:"
_PRE_AUTH_CSRF_FUTURE_SKEW_SECONDS = 60
_PRE_AUTH_CSRF_MAX_LENGTH = 256
_MAX_FORWARDED_HEADER_LENGTH = 1024
_MAX_ORIGIN_HEADER_LENGTH = 512

AUDIT_ACTION_CSRF_REJECTED = "auth.csrf_rejected"

DEV_DEFAULT_TRUSTED_ORIGINS: tuple[str, ...] = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
)

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def normalize_origin(
    raw_origin: str,
    *,
    require_https: bool = False,
) -> str:
    """Validate and normalize a single exact origin (``scheme://host[:port]``)."""
    if not isinstance(raw_origin, str):
        raise ValueError("Origin must be a string.")
    cleaned = raw_origin.strip()
    if not cleaned or len(cleaned) > _MAX_ORIGIN_HEADER_LENGTH:
        raise ValueError("Origin must be a non-empty string within length limits.")
    if cleaned == "*" or cleaned.lower() == "null":
        raise ValueError("Wildcard '*' and 'null' origins are not permitted.")

    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        raise ValueError("Origin is not a valid URL.") from None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("Origin scheme must be 'http' or 'https'.")
    if require_https and scheme != "https":
        raise ValueError("Production TRUSTED_ORIGINS must use 'https://' origins only.")
    if parsed.username or parsed.password:
        raise ValueError("Origin must not contain embedded credentials.")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("Origin must not include a path, query string, or fragment.")
    if not parsed.hostname:
        raise ValueError("Origin must include a valid hostname.")

    host = parsed.hostname.lower()
    # Bracket IPv6 literal hosts cleanly.
    formatted_host = f"[{host}]" if ":" in host else host
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("Origin contains an invalid port.") from None

    default_port = 443 if scheme == "https" else 80
    if port is not None and port != default_port:
        return f"{scheme}://{formatted_host}:{port}"
    return f"{scheme}://{formatted_host}"


def parse_trusted_origins(
    raw_value: str | Sequence[str] | None,
    *,
    require_https: bool = False,
) -> tuple[str, ...]:
    """Parse ``TRUSTED_ORIGINS`` from comma-separated string or JSON list."""
    if raw_value is None:
        return ()

    items: list[str]
    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        if not stripped:
            return ()
        if stripped.startswith("["):
            try:
                loaded = json.loads(stripped)
            except json.JSONDecodeError:
                raise ValueError("TRUSTED_ORIGINS JSON list is invalid.") from None
            if not isinstance(loaded, list) or not all(
                isinstance(entry, str) for entry in loaded
            ):
                raise ValueError("TRUSTED_ORIGINS JSON must be a list of origin strings.")
            items = [entry.strip() for entry in loaded if entry.strip()]
        else:
            items = [part.strip() for part in stripped.split(",") if part.strip()]
    else:
        items = [str(entry).strip() for entry in raw_value if str(entry).strip()]

    normalized: list[str] = []
    seen: set[str] = set()
    for item in items:
        origin = normalize_origin(item, require_https=require_https)
        if origin not in seen:
            seen.add(origin)
            normalized.append(origin)
    return tuple(normalized)


def parse_trusted_proxies(
    raw_value: str | Sequence[str] | None,
) -> tuple[IPNetwork, ...]:
    """Parse ``TRUSTED_PROXIES`` IP/CIDR entries, rejecting wildcard 0.0.0.0/0 or ::/0."""
    if raw_value is None:
        return ()

    items: list[str]
    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        if not stripped:
            return ()
        if stripped.startswith("["):
            try:
                loaded = json.loads(stripped)
            except json.JSONDecodeError:
                raise ValueError("TRUSTED_PROXIES JSON list is invalid.") from None
            if not isinstance(loaded, list) or not all(
                isinstance(entry, str) for entry in loaded
            ):
                raise ValueError("TRUSTED_PROXIES JSON must be a list of IP/CIDR strings.")
            items = [entry.strip() for entry in loaded if entry.strip()]
        else:
            items = [part.strip() for part in stripped.split(",") if part.strip()]
    else:
        items = [str(entry).strip() for entry in raw_value if str(entry).strip()]

    networks: list[IPNetwork] = []
    seen: set[IPNetwork] = set()
    for item in items:
        if item == "*":
            raise ValueError("Wildcard '*' is not allowed in TRUSTED_PROXIES.")
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError:
            raise ValueError(
                f"Invalid IP address or CIDR in TRUSTED_PROXIES: '{item}'."
            ) from None
        if net.prefixlen == 0:
            raise ValueError(
                "Catch-all CIDR (0.0.0.0/0 or ::/0) is not permitted in TRUSTED_PROXIES."
            )
        if net not in seen:
            seen.add(net)
            networks.append(net)
    return tuple(networks)


def _validate_csrf_secret(secret: bytes) -> bytes:
    if not isinstance(secret, bytes) or len(secret) < AUTH_CSRF_SECRET_MIN_BYTES:
        raise CsrfConfigurationError(
            "Pre-authentication CSRF signing secret is not configured."
        )
    return secret


def _sign_pre_auth_csrf(nonce: str, issued_at: int, secret: bytes) -> str:
    payload = _PRE_AUTH_CSRF_DOMAIN + f"{nonce}.{issued_at}".encode("ascii")
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def issue_pre_auth_csrf_token(
    *,
    secret: bytes,
    now: datetime | None = None,
) -> str:
    """Issue a signed pre-authentication CSRF token (256-bit nonce + iat + HMAC-SHA256)."""
    validated_secret = _validate_csrf_secret(secret)
    current_time = datetime.now(UTC) if now is None else now.astimezone(UTC)
    issued_at = int(current_time.timestamp())
    nonce = secrets.token_urlsafe(_PRE_AUTH_CSRF_NONCE_BYTES)
    signature = _sign_pre_auth_csrf(nonce, issued_at, validated_secret)
    return f"{nonce}.{issued_at}.{signature}"


def verify_pre_auth_csrf_token(
    *,
    cookie_token: str | None,
    header_token: str | None,
    secret: bytes,
    ttl_seconds: int = AUTH_PRE_AUTH_CSRF_DEFAULT_TTL_SECONDS,
    now: datetime | None = None,
) -> None:
    """Verify HMAC-SHA256 signed pre-auth CSRF double-submit cookie & header."""
    validated_secret = _validate_csrf_secret(secret)
    if (
        not isinstance(cookie_token, str)
        or not isinstance(header_token, str)
        or not cookie_token
        or not header_token
        or len(cookie_token) > _PRE_AUTH_CSRF_MAX_LENGTH
        or len(header_token) > _PRE_AUTH_CSRF_MAX_LENGTH
        or not cookie_token.isascii()
        or not header_token.isascii()
    ):
        raise CsrfFailedError()

    # Constant-time equality on ASCII bytes (avoids TypeError on non-ASCII strings).
    if not hmac.compare_digest(
        cookie_token.encode("ascii"),
        header_token.encode("ascii"),
    ):
        raise CsrfFailedError()

    parts = cookie_token.split(".")
    if len(parts) != 3:
        raise CsrfFailedError()
    nonce, raw_iat, supplied_sig = parts
    if not nonce or len(nonce) < 32 or not raw_iat.isdigit() or len(supplied_sig) != 64:
        raise CsrfFailedError()

    try:
        issued_at = int(raw_iat)
    except ValueError:
        raise CsrfFailedError() from None

    expected_sig = _sign_pre_auth_csrf(nonce, issued_at, validated_secret)
    if not hmac.compare_digest(
        expected_sig.encode("ascii"),
        supplied_sig.encode("ascii"),
    ):
        raise CsrfFailedError()

    current_time = datetime.now(UTC) if now is None else now.astimezone(UTC)
    current_unix = int(current_time.timestamp())
    if current_unix - issued_at >= ttl_seconds:
        raise CsrfFailedError()
    if issued_at - current_unix > _PRE_AUTH_CSRF_FUTURE_SKEW_SECONDS:
        raise CsrfFailedError()


def verify_session_csrf_header(
    *,
    header_token: str | None,
    expected_session_csrf_token: str,
) -> None:
    """Verify ``X-CSRF-Token`` in constant time against ``auth_sessions.csrf_token``."""
    if (
        not isinstance(header_token, str)
        or not header_token
        or not header_token.isascii()
    ):
        raise CsrfFailedError()
    if not verify_session_csrf_token(header_token, expected_session_csrf_token):
        raise CsrfFailedError()


def _extract_origin_from_referer(referer: str) -> str | None:
    if not isinstance(referer, str) or not referer.strip():
        return None
    if len(referer) > 2048:
        return None
    try:
        parsed = urlsplit(referer.strip())
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    formatted_host = f"[{host}]" if ":" in host else host
    try:
        port = parsed.port
    except ValueError:
        return None
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    if port is not None and port != default_port:
        return f"{parsed.scheme.lower()}://{formatted_host}:{port}"
    return f"{parsed.scheme.lower()}://{formatted_host}"


def validate_request_origin(
    request: Request,
    *,
    trusted_origins: Iterable[str],
) -> None:
    """Enforce ``Sec-Fetch-Site`` and ``Origin`` (or ``Referer``) against ``TRUSTED_ORIGINS``."""
    allowed = frozenset(trusted_origins)
    if not allowed:
        raise OriginNotAllowedError()

    sec_fetch_site = request.headers.get("Sec-Fetch-Site")
    if sec_fetch_site is not None:
        normalized_sfs = sec_fetch_site.strip().lower()
        if normalized_sfs == "cross-site":
            raise OriginNotAllowedError()

    raw_origin = request.headers.get("Origin")
    if raw_origin is not None:
        try:
            normalized = normalize_origin(raw_origin, require_https=False)
        except ValueError:
            raise OriginNotAllowedError() from None
        if normalized not in allowed:
            raise OriginNotAllowedError()
        return

    raw_referer = request.headers.get("Referer")
    if raw_referer is not None:
        referer_origin = _extract_origin_from_referer(raw_referer)
        if referer_origin is None or referer_origin not in allowed:
            raise OriginNotAllowedError()
        return

    # State-changing browser requests must provide Origin or Referer matching TRUSTED_ORIGINS.
    raise OriginNotAllowedError()


def _is_trusted_proxy_ip(
    ip_addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
    trusted_proxies: Sequence[IPNetwork],
) -> bool:
    return any(ip_addr in network for network in trusted_proxies)


def resolve_client_ip(
    request: Request,
    *,
    trusted_proxies: Sequence[IPNetwork],
) -> str | None:
    """Resolve client IP, parsing ``X-Forwarded-For`` ONLY from trusted proxies.

    Ignores ``X-Forwarded-For`` and ``X-Real-IP`` completely when the direct
    socket peer is not in ``trusted_proxies``. For trusted proxies (e.g., Caddy
    on AWS EC2/Docker), walks ``X-Forwarded-For`` right-to-left skipping known
    proxy hops to resist client-spoofed leftmost entries.
    """
    if request.client is None or not request.client.host:
        return None
    direct_host = request.client.host.strip()
    try:
        peer_ip = ipaddress.ip_address(direct_host)
    except ValueError:
        return None

    if not trusted_proxies or not _is_trusted_proxy_ip(peer_ip, trusted_proxies):
        return str(peer_ip)

    xff = request.headers.get("X-Forwarded-For")
    if isinstance(xff, str) and xff.strip() and len(xff) <= _MAX_FORWARDED_HEADER_LENGTH:
        hops = [part.strip() for part in xff.split(",") if part.strip()]
        # Walk right-to-left: Caddy appends the real peer at the right end.
        for hop in reversed(hops):
            try:
                candidate = ipaddress.ip_address(hop)
            except ValueError:
                return str(peer_ip)
            if not _is_trusted_proxy_ip(candidate, trusted_proxies):
                return str(candidate)
        # All hops were trusted proxies; fall back to leftmost valid hop.
        if hops:
            try:
                return str(ipaddress.ip_address(hops[0]))
            except ValueError:
                return str(peer_ip)

    x_real_ip = request.headers.get("X-Real-IP")
    if isinstance(x_real_ip, str) and x_real_ip.strip():
        try:
            return str(ipaddress.ip_address(x_real_ip.strip()))
        except ValueError:
            return str(peer_ip)

    return str(peer_ip)


def resolve_client_proto(
    request: Request,
    *,
    trusted_proxies: Sequence[IPNetwork],
) -> str:
    """Resolve effective request scheme, ignoring ``X-Forwarded-Proto`` from untrusted peers."""
    direct_scheme = (
        request.url.scheme or str(request.scope.get("scheme", "http"))
    ).lower()
    if request.client is None or not request.client.host or not trusted_proxies:
        return direct_scheme
    try:
        peer_ip = ipaddress.ip_address(request.client.host.strip())
    except ValueError:
        return direct_scheme
    if not _is_trusted_proxy_ip(peer_ip, trusted_proxies):
        return direct_scheme

    forwarded_proto = request.headers.get("X-Forwarded-Proto")
    if isinstance(forwarded_proto, str):
        first = forwarded_proto.split(",", 1)[0].strip().lower()
        if first in ("http", "https"):
            return first
    return direct_scheme
