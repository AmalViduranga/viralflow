"""SQLAlchemy ORM model for independent ViralFlow editorial channels."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
import re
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
    from app.models.audit_log import AuditLog
    from app.models.channel_schedule_slot import ChannelScheduleSlot
    from app.models.channel_settings import ChannelSettings
    from app.models.job import Job
    from app.models.social_account import SocialAccount
    from app.models.user import User

CHANNEL_SLUG_REGEX = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
CHANNEL_SLUG_MIN_LENGTH = 3
CHANNEL_SLUG_MAX_LENGTH = 64


def normalize_channel_slug(raw_slug: str) -> str:
    """Normalize and validate a URL-safe lowercase channel slug.

    Trims whitespace, lowercases, and validates strict ASCII alphanumeric +
    single internal hyphen rules (3–64 characters). Raises ``ValueError`` if
    invalid.
    """
    normalized = raw_slug.strip().lower()
    if not (CHANNEL_SLUG_MIN_LENGTH <= len(normalized) <= CHANNEL_SLUG_MAX_LENGTH):
        raise ValueError(
            f"Channel slug must be between {CHANNEL_SLUG_MIN_LENGTH} and "
            f"{CHANNEL_SLUG_MAX_LENGTH} characters."
        )
    if not CHANNEL_SLUG_REGEX.fullmatch(normalized):
        raise ValueError(
            "Channel slug must contain only lowercase ASCII letters, digits, "
            "and single internal hyphens."
        )
    return normalized


class ChannelStatus(StrEnum):
    """Allowed lifecycle states for an editorial channel."""

    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"
    ARCHIVED = "archived"


class Channel(Base):
    """Independent editorial brand owned by a private administrator.

    No hardcoded channel count limit or hardcoded brand name is enforced.
    Historical rows are preserved via lifecycle ``status`` transitions rather
    than cascading deletes (``ON DELETE RESTRICT``).

    Slug immutability rule: ``slug`` is editable only while ``status == 'draft'``
    and ``activated_at IS NULL``. Once activated (including ``paused`` and
    ``archived`` states), ``slug`` is immutable while ``display_name`` remains
    editable.

    Service-layer atomicity note: channel creation services must create each
    ``Channel`` and its 1:1 ``ChannelSettings`` row within the same database
    transaction, and concurrent mutations must check and increment ``version``.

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
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    branding_config: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    activated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    paused_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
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
    schedule_slots: Mapped[list[ChannelScheduleSlot]] = relationship(
        "ChannelScheduleSlot",
        back_populates="channel",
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
    jobs: Mapped[list[Job]] = relationship(
        "Job",
        back_populates="channel",
        foreign_keys="[Job.channel_id]",
        passive_deletes="all",
    )

    __table_args__ = (
        UniqueConstraint("slug"),
        UniqueConstraint("owner_id", "id", name="uq_channels_owner_id_id"),
        CheckConstraint(
            "status IN ('draft', 'active', 'paused', 'archived')",
            name="status",
        ),
        CheckConstraint(
            "slug ~ '^[a-z0-9]+(?:-[a-z0-9]+)*$' AND char_length(slug) >= 3 AND char_length(slug) <= 64",
            name="slug_format",
        ),
        CheckConstraint(
            "char_length(btrim(display_name)) >= 1 AND char_length(display_name) <= 100",
            name="display_name_length",
        ),
        CheckConstraint(
            "description IS NULL OR char_length(description) <= 500",
            name="description_length",
        ),
        CheckConstraint(
            "jsonb_typeof(branding_config) = 'object'",
            name="branding_config_is_object",
        ),
        CheckConstraint(
            "status <> 'active' OR activated_at IS NOT NULL",
            name="active_requires_activated_at",
        ),
        CheckConstraint(
            "version >= 1",
            name="version_positive",
        ),
        Index("ix_channels_owner_id_status", "owner_id", "status"),
        Index("ux_channels_slug_lower", func.lower(slug), unique=True),
    )

    def __repr__(self) -> str:
        """Return a concise representation of the channel."""
        return (
            f"<Channel id={self.id!r} slug={self.slug!r} "
            f"status={self.status!r} version={self.version!r}>"
        )
