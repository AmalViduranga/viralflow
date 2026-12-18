"""SQLAlchemy ORM model for private ViralFlow administrator accounts."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
import uuid

from sqlalchemy import Boolean, DateTime, Index, Text, func, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.audit_log import AuditLog
    from app.models.auth_challenge import AuthChallenge
    from app.models.auth_recovery_code import AuthRecoveryCode
    from app.models.auth_session import AuthSession
    from app.models.auth_totp_credential import AuthTotpCredential
    from app.models.channel import Channel


class User(Base):
    """Private administrator account owning one or more independent channels.

    Timestamp maintenance note: ``updated_at`` uses ``server_default=func.now()``
    for insert-time initialization and ``onupdate=func.now()`` for ORM-tracked
    updates. Future bulk SQL updates and direct SQL writers must explicitly set
    ``updated_at = now()`` because no database triggers are used.
    """

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    email: Mapped[str] = mapped_column(Text, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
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

    channels: Mapped[list[Channel]] = relationship(
        "Channel",
        back_populates="owner",
        passive_deletes="all",
    )
    auth_sessions: Mapped[list[AuthSession]] = relationship(
        "AuthSession",
        back_populates="user",
        passive_deletes="all",
    )
    auth_challenges: Mapped[list[AuthChallenge]] = relationship(
        "AuthChallenge",
        back_populates="user",
        passive_deletes="all",
    )
    auth_totp_credentials: Mapped[list[AuthTotpCredential]] = relationship(
        "AuthTotpCredential",
        back_populates="user",
        foreign_keys="[AuthTotpCredential.user_id]",
        passive_deletes="all",
    )
    auth_recovery_codes: Mapped[list[AuthRecoveryCode]] = relationship(
        "AuthRecoveryCode",
        back_populates="user",
        passive_deletes="all",
    )
    audit_logs: Mapped[list[AuditLog]] = relationship(
        "AuditLog",
        back_populates="actor",
        passive_deletes="all",
    )

    __table_args__ = (
        Index("ux_users_email_lower", func.lower(email), unique=True),
        Index("ux_users_single_admin", text("(true)"), unique=True),
    )

    def __repr__(self) -> str:
        """Return a safe representation that never exposes password hashes."""
        return (
            f"<User id={self.id!r} email={self.email!r} "
            f"is_active={self.is_active!r}>"
        )
