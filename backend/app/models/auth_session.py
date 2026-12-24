"""SQLAlchemy ORM model for server-side administrator browser sessions."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.user import User


class AuthSessionRevokeReason(StrEnum):
    """Allowed reasons recorded when an administrator session is revoked."""

    LOGOUT = "logout"
    LOGOUT_ALL = "logout_all"
    REMOTE_REVOKE = "remote_revoke"
    PASSWORD_CHANGE = "password_change"
    PASSWORD_RESET = "password_reset"
    MFA_RECOVERY = "mfa_recovery"
    SESSION_ROTATED = "session_rotated"
    SESSION_LIMIT_EXCEEDED = "session_limit_exceeded"
    ADMIN_REVOKE_ALL = "admin_revoke_all"
    ADMIN_DISABLED = "admin_disabled"


class AuthSession(Base):
    """Server-side, multi-device browser session for the private administrator.

    Security note: ``token_digest`` stores only the SHA-256 hex digest of the
    opaque session cookie token (never the raw bearer token), and ``csrf_token``
    stores the per-session synchronizer CSRF secret. Both sensitive fields and
    ``ip_prefix`` are intentionally excluded from ``__repr__``.

    Session policy note: approved lifetimes are a 30-minute idle timeout and a
    24-hour absolute lifetime (``idle_expires_at <= absolute_expires_at``), with
    a maximum of 10 concurrent active sessions enforced transactionally in the
    future authentication service layer.
    """

    __tablename__ = "auth_sessions"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    token_digest: Mapped[str] = mapped_column(Text, nullable=False)
    csrf_token: Mapped[str] = mapped_column(Text, nullable=False)
    device_label: Mapped[str] = mapped_column(Text, nullable=False)
    ip_prefix: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    last_activity_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    idle_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    absolute_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    revoke_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    user: Mapped[User] = relationship(
        "User",
        back_populates="auth_sessions",
    )

    __table_args__ = (
        UniqueConstraint("token_digest"),
        CheckConstraint(
            "last_activity_at >= created_at",
            name="last_activity_at_gte_created_at",
        ),
        CheckConstraint(
            "idle_expires_at > created_at AND idle_expires_at <= absolute_expires_at",
            name="idle_expires_at_bounds",
        ),
        CheckConstraint(
            "absolute_expires_at > created_at",
            name="absolute_expires_at_gt_created_at",
        ),
        CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at",
            name="revoked_at_gte_created_at",
        ),
        CheckConstraint(
            "revoke_reason IS NULL OR revoke_reason IN ("
            "'logout', 'logout_all', 'remote_revoke', 'password_change', "
            "'password_reset', 'mfa_recovery', 'session_rotated', "
            "'session_limit_exceeded', 'admin_revoke_all', 'admin_disabled'"
            ")",
            name="revoke_reason",
        ),
        CheckConstraint(
            "revoked_at IS NULL OR revoke_reason IS NOT NULL",
            name="revoked_requires_reason",
        ),
        Index(
            "ix_auth_sessions_user_id_revoked_at_absolute_expires_at",
            "user_id",
            "revoked_at",
            "absolute_expires_at",
        ),
        Index("ix_auth_sessions_absolute_expires_at", "absolute_expires_at"),
        Index("ix_auth_sessions_idle_expires_at", "idle_expires_at"),
    )

    def __repr__(self) -> str:
        """Return a safe representation that never exposes digests or CSRF secrets."""
        return (
            f"<AuthSession id={self.id!r} user_id={self.user_id!r} "
            f"device_label={self.device_label!r} revoked={self.revoked_at is not None!r}>"
        )
