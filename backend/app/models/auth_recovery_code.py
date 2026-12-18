"""SQLAlchemy ORM model for single-use offline MFA recovery codes."""

from __future__ import annotations

from datetime import datetime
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


class AuthRecoveryCode(Base):
    """Single-use offline MFA recovery code digest grouped by generation batch.

    Security note: ``code_digest`` stores only a keyed cryptographic digest of
    the normalized recovery code (never plaintext recovery codes) and is
    intentionally excluded from ``__repr__``.
    """

    __tablename__ = "auth_recovery_codes"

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
    batch_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
    )
    code_digest: Mapped[str] = mapped_column(Text, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    user: Mapped[User] = relationship(
        "User",
        back_populates="auth_recovery_codes",
    )

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "code_digest",
            name="uq_auth_recovery_codes_user_id_code_digest",
        ),
        CheckConstraint(
            "used_at IS NULL OR used_at >= created_at",
            name="used_at_gte_created_at",
        ),
        CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at",
            name="revoked_at_gte_created_at",
        ),
        CheckConstraint(
            "NOT (used_at IS NOT NULL AND revoked_at IS NOT NULL)",
            name="used_and_revoked_mutually_exclusive",
        ),
        Index("ix_auth_recovery_codes_user_id_batch_id", "user_id", "batch_id"),
        Index(
            "ix_auth_recovery_codes_user_id_unused",
            "user_id",
            postgresql_where=text("used_at IS NULL AND revoked_at IS NULL"),
        ),
    )

    def __repr__(self) -> str:
        """Return a safe representation that never exposes recovery code digests."""
        return (
            f"<AuthRecoveryCode id={self.id!r} user_id={self.user_id!r} "
            f"batch_id={self.batch_id!r} used={self.used_at is not None!r} "
            f"revoked={self.revoked_at is not None!r}>"
        )
