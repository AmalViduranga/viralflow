"""SQLAlchemy ORM model for normalized weekly per-channel publishing schedule slots."""

from __future__ import annotations

from datetime import datetime, time
from enum import StrEnum
from typing import TYPE_CHECKING
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    Text,
    Time,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.channel import Channel


class ScheduleSlotSource(StrEnum):
    """Origin of a weekly publishing schedule slot."""

    MANUAL = "manual"
    ANALYTICS_SUGGESTED = "analytics_suggested"


class ChannelScheduleSlot(Base):
    """Normalized weekly local-time publishing slot scoped to one channel.

    Timezone & DST note:
    - ``day_of_week`` follows ISO/Python weekday numbering (``0 = Monday``
      through ``6 = Sunday``).
    - ``slot_time_local`` stores local wall-clock ``TIME WITHOUT TIME ZONE``
      interpreted strictly in the channel's IANA ``channel_settings.timezone``.
    - Future scheduling services project upcoming slots into UTC
      ``TIMESTAMPTZ`` instants using Python ``zoneinfo.ZoneInfo``: non-existent
      spring-forward local times shift forward to the next valid instant
      (``fold=0``), and ambiguous fall-back times resolve deterministically to
      the first occurrence (``fold=0``).
    """

    __tablename__ = "channel_schedule_slots"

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
    day_of_week: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    slot_time_local: Mapped[time] = mapped_column(
        Time(timezone=False),
        nullable=False,
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    source: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=ScheduleSlotSource.MANUAL.value,
        server_default=text("'manual'"),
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
        back_populates="schedule_slots",
    )

    __table_args__ = (
        UniqueConstraint(
            "channel_id",
            "day_of_week",
            "slot_time_local",
            name="uq_channel_schedule_slots_channel_day_time",
        ),
        CheckConstraint(
            "day_of_week >= 0 AND day_of_week <= 6",
            name="day_of_week",
        ),
        CheckConstraint(
            "source IN ('manual', 'analytics_suggested')",
            name="source",
        ),
        Index(
            "ix_channel_schedule_slots_channel_enabled",
            "channel_id",
            "enabled",
            "day_of_week",
            "slot_time_local",
        ),
    )

    def __repr__(self) -> str:
        """Return a concise representation of the schedule slot."""
        return (
            f"<ChannelScheduleSlot id={self.id!r} channel_id={self.channel_id!r} "
            f"day_of_week={self.day_of_week!r} slot_time_local={self.slot_time_local!r} "
            f"enabled={self.enabled!r} source={self.source!r}>"
        )
