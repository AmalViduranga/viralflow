"""SQLAlchemy ORM model for per-channel ViralFlow configuration settings."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID as PG_UUID
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.channel import Channel


class ChannelSettings(Base):
    """Per-channel editorial, scheduling, publishing, and retention settings.

    Uses ``channel_id`` as both primary key and foreign key to enforce a strict
    1:1 relationship with ``channels``. Future service-layer code must create
    a ``Channel`` and its corresponding ``ChannelSettings`` row atomically in
    the same transaction.

    Mutable PostgreSQL value update strategy:
    - ``categories`` (``TEXT[]``) uses ``MutableList.as_mutable(ARRAY(Text))``
      so both in-place list mutations (e.g. ``append``, ``remove``, item
      assignment) and full-list replacement are tracked by SQLAlchemy.
    - ``time_windows`` (``JSONB``) intentionally avoids forcing a top-level
      dict-only mutable wrapper so no undocumented JSON root shape is assumed.
      Callers updating ``time_windows`` must assign a new copy (for example,
      ``settings.time_windows = copy_with_changes``) or call
      ``sqlalchemy.orm.attributes.flag_modified(settings, "time_windows")``
      after in-place nested mutations.
    - Neither ``categories`` nor ``time_windows`` defines a shared mutable
      Python default; callers must supply explicit validated values.

    Timestamp maintenance note: ``updated_at`` uses ``server_default=func.now()``
    for insert-time initialization and ``onupdate=func.now()`` for ORM-tracked
    updates. Future bulk SQL updates and direct SQL writers must explicitly set
    ``updated_at = now()`` because no database triggers are used.
    """

    __tablename__ = "channel_settings"

    channel_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("channels.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    language: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="en",
        server_default=text("'en'"),
    )
    timezone: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="Asia/Colombo",
        server_default=text("'Asia/Colombo'"),
    )
    categories: Mapped[list[str]] = mapped_column(
        MutableList.as_mutable(ARRAY(Text)),
        nullable=False,
    )
    daily_target: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=2,
        server_default=text("2"),
    )
    time_windows: Mapped[dict[str, Any] | list[Any]] = mapped_column(
        JSONB,
        nullable=False,
    )
    retention_hours: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=24,
        server_default=text("24"),
    )
    auto_publish: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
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
        back_populates="settings",
    )

    __table_args__ = (
        CheckConstraint("daily_target > 0", name="daily_target_positive"),
        CheckConstraint("retention_hours >= 0", name="retention_hours_non_negative"),
        CheckConstraint("cardinality(categories) > 0", name="categories_non_empty"),
    )

    def __repr__(self) -> str:
        """Return a concise representation of channel settings."""
        return (
            f"<ChannelSettings channel_id={self.channel_id!r} "
            f"language={self.language!r} timezone={self.timezone!r} "
            f"daily_target={self.daily_target!r} "
            f"auto_publish={self.auto_publish!r}>"
        )
