"""SQLAlchemy ORM model for append-only security and operational audit logs."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import DateTime, ForeignKey, Index, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.channel import Channel
    from app.models.user import User


class AuditLog(Base):
    """Sanitized, append-only operational and security audit trail.

    Supports both authenticated administrator security events (``actor_id`` set,
    ``channel_id`` nullable) and autonomous background worker or unauthenticated
    security events (``actor_id IS NULL``).

    Security note: ``details`` must store only allow-listed sanitized structured
    metadata (never passwords, session cookies, CSRF tokens, TOTP secrets, or
    recovery codes) and is intentionally excluded from ``__repr__``.
    """

    __tablename__ = "audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    channel_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("channels.id", ondelete="RESTRICT"),
        nullable=True,
    )
    action: Mapped[str] = mapped_column(Text, nullable=False)
    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=True,
    )
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    actor: Mapped[User | None] = relationship(
        "User",
        back_populates="audit_logs",
    )
    channel: Mapped[Channel | None] = relationship(
        "Channel",
        back_populates="audit_logs",
    )

    __table_args__ = (
        Index("ix_audit_logs_channel_id_created_at", "channel_id", "created_at"),
        Index("ix_audit_logs_actor_id_created_at", "actor_id", "created_at"),
        Index("ix_audit_logs_entity_type_entity_id", "entity_type", "entity_id"),
    )

    def __repr__(self) -> str:
        """Return a safe representation that omits the JSONB details payload."""
        return (
            f"<AuditLog id={self.id!r} action={self.action!r} "
            f"entity_type={self.entity_type!r} actor_id={self.actor_id!r}>"
        )
