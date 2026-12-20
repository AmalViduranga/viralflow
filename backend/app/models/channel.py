"""SQLAlchemy ORM model for independent ViralFlow editorial channels."""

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
    from app.models.audit_log import AuditLog
    from app.models.channel_settings import ChannelSettings
    from app.models.social_account import SocialAccount
    from app.models.user import User


class ChannelStatus(StrEnum):
    """Allowed lifecycle states for an editorial channel."""

    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"
    ARCHIVED = "archived"


class Channel(Base):
    """Independent editorial brand owned by a private administrator.

    The initial launch brand is TwistLoop, and additional independent channels
    can be onboarded as separate rows without schema changes. Historical rows
    are preserved via ``status`` transitions rather than cascading deletes.

    Service-layer atomicity note: future channel creation services must create
    each ``Channel`` and its 1:1 ``ChannelSettings`` row within the same
    database transaction.

    Timestamp maintenance note: ``updated_at`` uses ``server_default=func.now()``
    for insert-time initialization and ``onupdate=func.now()`` for ORM-tracked
    updates. Future bulk SQL updates and direct SQL writers must explicitly set
    ``updated_at = now()`` because no database triggers are used.
    """

    __tablename__ = "channels"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    owner_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    slug: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=ChannelStatus.DRAFT.value,
        server_default=text("'draft'"),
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

    owner: Mapped[User] = relationship(
        "User",
        back_populates="channels",
    )
    settings: Mapped[ChannelSettings | None] = relationship(
        "ChannelSettings",
        back_populates="channel",
        uselist=False,
        passive_deletes="all",
    )
    social_accounts: Mapped[list[SocialAccount]] = relationship(
        "SocialAccount",
        back_populates="channel",
        passive_deletes="all",
    )
    audit_logs: Mapped[list[AuditLog]] = relationship(
        "AuditLog",
        back_populates="channel",
        passive_deletes="all",
    )

    __table_args__ = (
        UniqueConstraint("slug"),
        CheckConstraint(
            "status IN ('draft', 'active', 'paused', 'archived')",
            name="status",
        ),
        Index("ix_channels_owner_id_status", "owner_id", "status"),
    )

    def __repr__(self) -> str:
        """Return a concise representation of the channel."""
        return (
            f"<Channel id={self.id!r} slug={self.slug!r} "
            f"status={self.status!r}>"
        )
