"""SQLAlchemy ORM model for PostgreSQL-backed authentication rate limits."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class AuthRateLimitScope(StrEnum):
    """Allowed rate-limit bucket scopes for authentication endpoints."""

    LOGIN_ACCOUNT = "login_account"
    LOGIN_IP = "login_ip"
    MFA_VERIFY = "mfa_verify"
    RECOVERY_VERIFY = "recovery_verify"


class AuthRateLimit(Base):
    """PostgreSQL-backed progressive throttling bucket for authentication endpoints.

    Privacy & enumeration note: intentionally defines no foreign key to ``users``
    so unknown-email throttling never leaks account existence. ``bucket_key``
    stores only a keyed HMAC-SHA256 digest of the normalized email or trusted
    client IP and is intentionally excluded from ``__repr__``.

    Timestamp maintenance note: ``updated_at`` uses ``server_default=func.now()``
    for insert-time initialization and ``onupdate=func.now()`` for ORM-tracked
    updates. Future ``INSERT ... ON CONFLICT DO UPDATE`` writers must explicitly
    set ``updated_at = now()``.
    """

    __tablename__ = "auth_rate_limits"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    scope: Mapped[str] = mapped_column(Text, nullable=False)
    bucket_key: Mapped[str] = mapped_column(Text, nullable=False)
    failure_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    window_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    blocked_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "scope",
            "bucket_key",
            name="uq_auth_rate_limits_scope_bucket_key",
        ),
        CheckConstraint(
            "scope IN ('login_account', 'login_ip', 'mfa_verify', 'recovery_verify')",
            name="scope",
        ),
        CheckConstraint(
            "failure_count >= 0",
            name="failure_count_non_negative",
        ),
        CheckConstraint(
            "blocked_until IS NULL OR blocked_until >= last_attempt_at",
            name="blocked_until_gte_last_attempt",
        ),
        CheckConstraint(
            "last_attempt_at >= window_started_at",
            name="last_attempt_gte_window_start",
        ),
        Index("ix_auth_rate_limits_blocked_until", "blocked_until"),
        Index("ix_auth_rate_limits_last_attempt_at", "last_attempt_at"),
    )

    def __repr__(self) -> str:
        """Return a safe representation that never exposes hashed bucket keys."""
        return (
            f"<AuthRateLimit id={self.id!r} scope={self.scope!r} "
            f"failure_count={self.failure_count!r} blocked={self.blocked_until is not None!r}>"
        )
