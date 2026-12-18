"""SQLAlchemy ORM model for channel-scoped social publishing destinations."""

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
    from app.models.channel import Channel


class SocialPlatform(StrEnum):
    """Supported short-form video publishing platforms."""

    YOUTUBE = "youtube"
    FACEBOOK = "facebook"


class SocialAccountStatus(StrEnum):
    """Allowed connection lifecycle states for a social publishing destination."""

    ACTIVE = "active"
    DISCONNECTED = "disconnected"
    REVOKED = "revoked"
    DISABLED = "disabled"


class SocialAccount(Base):
    """Authorized platform publishing destination connected to a channel.

    Security note: ``credential_ref`` stores only an opaque server-side secret
    reference (never raw OAuth access tokens, refresh tokens, API keys, or
    plaintext credentials) and is intentionally excluded from ``__repr__``.

    Isolation note: exposes explicit composite unique constraint
    ``uq_social_accounts_channel_id_id`` on ``(channel_id, id)`` so future
    ``publications`` rows can enforce channel-scoped composite foreign keys.

    Timestamp maintenance note: ``updated_at`` uses ``server_default=func.now()``
    for insert-time initialization and ``onupdate=func.now()`` for ORM-tracked
    updates. Future bulk SQL updates and direct SQL writers must explicitly set
    ``updated_at = now()`` because no database triggers are used.
    """

    __tablename__ = "social_accounts"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("channels.id", ondelete="RESTRICT"),
        nullable=False,
    )
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    external_account_id: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    credential_ref: Mapped[str] = mapped_column(Text, nullable=False)
    token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=SocialAccountStatus.ACTIVE.value,
        server_default=text("'active'"),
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

    channel: Mapped[Channel] = relationship(
        "Channel",
        back_populates="social_accounts",
    )

    __table_args__ = (
        UniqueConstraint(
            "platform",
            "external_account_id",
            name="uq_social_accounts_platform_external_account_id",
        ),
        UniqueConstraint(
            "channel_id",
            "id",
            name="uq_social_accounts_channel_id_id",
        ),
        CheckConstraint(
            "platform IN ('youtube', 'facebook')",
            name="platform",
        ),
        CheckConstraint(
            "status IN ('active', 'disconnected', 'revoked', 'disabled')",
            name="status",
        ),
        Index(
            "ux_social_accounts_channel_id_platform_active",
            "channel_id",
            "platform",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index("ix_social_accounts_channel_id_status", "channel_id", "status"),
    )

    def __repr__(self) -> str:
        """Return a safe representation that never exposes credential references."""
        return (
            f"<SocialAccount id={self.id!r} channel_id={self.channel_id!r} "
            f"platform={self.platform!r} status={self.status!r}>"
        )
