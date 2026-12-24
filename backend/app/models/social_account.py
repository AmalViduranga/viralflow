"""SQLAlchemy ORM model for channel-scoped social publishing destinations."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.channel import Channel


class SocialPlatform(StrEnum):
    """Initial supported short-form video publishing platforms.

    The database column accepts any validated lowercase platform slug
    (``^[a-z][a-z0-9_]{1,31}$``) so future platforms can be onboarded via the
    application registry without destructive schema changes.
    """

    YOUTUBE = "youtube"
    FACEBOOK = "facebook"


class SocialAccountStatus(StrEnum):
    """Allowed connection lifecycle states for a social publishing destination."""

    PENDING = "pending"
    ACTIVE = "active"
    DISCONNECTED = "disconnected"
    REVOKED = "revoked"
    DISABLED = "disabled"
    ERROR = "error"


class SocialAccount(Base):
    """Authorized or pending platform publishing destination connected to a channel.

    Security notes:
    - ``credential_ref`` stores only an opaque server-side secret reference
      (never raw OAuth access tokens, refresh tokens, API keys, or plaintext
      credentials) and is intentionally excluded from ``__repr__``.
    - ``platform_config`` stores only non-secret destination preferences
      (such as default privacy or destination auto-publish toggles). Raw OAuth
      tokens, client secrets, or private credentials must NEVER be stored in
      ``platform_config``.
    - Database constraint ``ck_social_accounts_active_requires_credentials``
      enforces that ``status = 'active'`` rows always have both non-empty
      ``credential_ref`` and non-empty ``external_account_id``, while pre-OAuth
      ``pending`` or disconnected rows may omit them.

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
    external_account_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    credential_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=SocialAccountStatus.PENDING.value,
        server_default=text("'pending'"),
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
    external_handle: Mapped[str | None] = mapped_column(Text, nullable=True)
    platform_config: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    daily_publish_limit: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=2,
        server_default=text("2"),
    )
    last_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )

    channel: Mapped[Channel] = relationship(
        "Channel",
        back_populates="social_accounts",
    )

    __table_args__ = (
        UniqueConstraint(
            "channel_id",
            "id",
            name="uq_social_accounts_channel_id_id",
        ),
        CheckConstraint(
            "platform ~ '^[a-z][a-z0-9_]{1,31}$'",
            name="platform",
        ),
        CheckConstraint(
            "status IN ('pending', 'active', 'disconnected', 'revoked', 'disabled', 'error')",
            name="status",
        ),
        CheckConstraint(
            "status <> 'active' OR ("
            "credential_ref IS NOT NULL AND char_length(btrim(credential_ref)) > 0 "
            "AND external_account_id IS NOT NULL AND char_length(btrim(external_account_id)) > 0"
            ")",
            name="active_requires_credentials",
        ),
        CheckConstraint(
            "daily_publish_limit >= 1 AND daily_publish_limit <= 25",
            name="daily_publish_limit_bounds",
        ),
        CheckConstraint(
            "jsonb_typeof(platform_config) = 'object'",
            name="platform_config_is_object",
        ),
        CheckConstraint("version >= 1", name="version_positive"),
        Index(
            "ux_social_accounts_platform_external_account_id",
            "platform",
            "external_account_id",
            unique=True,
            postgresql_where=text("external_account_id IS NOT NULL"),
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
        """Return a safe representation that never exposes credential references or config."""
        return (
            f"<SocialAccount id={self.id!r} channel_id={self.channel_id!r} "
            f"platform={self.platform!r} status={self.status!r} version={self.version!r}>"
        )
