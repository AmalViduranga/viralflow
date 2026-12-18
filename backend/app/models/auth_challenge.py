"""SQLAlchemy ORM model for short-lived pre-authentication MFA challenges."""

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
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.auth_totp_credential import AuthTotpCredential
    from app.models.user import User


class AuthChallengePurpose(StrEnum):
    """Allowed purposes for a pre-authentication MFA challenge."""

    MFA_VERIFY = "mfa_verify"
    MFA_ENROLL = "mfa_enroll"


class AuthChallenge(Base):
    """Short-lived pre-authentication challenge issued after password verification.

    Security note: kept strictly separate from ``auth_sessions`` so a
    password-only challenge can never authorize protected routes. ``token_digest``
    stores only the SHA-256 digest of the challenge cookie and is intentionally
    excluded from ``__repr__``.

    Isolation note: exposes composite unique constraint
    ``uq_auth_challenges_user_id_id`` on ``(user_id, id)`` so pending TOTP
    enrollments bind strictly to their originating enrollment challenge.
    """

    __tablename__ = "auth_challenges"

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
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=5,
        server_default=text("5"),
    )
    device_label: Mapped[str] = mapped_column(Text, nullable=False)
    ip_prefix: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    consumed_at: Mapped[datetime | None] = mapped_column(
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
        back_populates="auth_challenges",
    )
    pending_totp_credential: Mapped[AuthTotpCredential | None] = relationship(
        "AuthTotpCredential",
        back_populates="enrollment_challenge",
        primaryjoin=(
            "and_("
            "AuthChallenge.user_id == AuthTotpCredential.user_id, "
            "AuthChallenge.id == foreign(AuthTotpCredential.enrollment_challenge_id)"
            ")"
        ),
        uselist=False,
        passive_deletes="all",
    )

    __table_args__ = (
        UniqueConstraint("token_digest"),
        UniqueConstraint(
            "user_id",
            "id",
            name="uq_auth_challenges_user_id_id",
        ),
        CheckConstraint(
            "purpose IN ('mfa_verify', 'mfa_enroll')",
            name="purpose",
        ),
        CheckConstraint(
            "attempt_count >= 0 AND attempt_count <= max_attempts",
            name="attempt_count_bounds",
        ),
        CheckConstraint(
            "max_attempts > 0",
            name="max_attempts_positive",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="expires_at_gt_created_at",
        ),
        CheckConstraint(
            "consumed_at IS NULL OR consumed_at >= created_at",
            name="consumed_at_gte_created_at",
        ),
        CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at",
            name="revoked_at_gte_created_at",
        ),
        CheckConstraint(
            "NOT (consumed_at IS NOT NULL AND revoked_at IS NOT NULL)",
            name="consumed_and_revoked_mutually_exclusive",
        ),
        Index("ix_auth_challenges_user_id_expires_at", "user_id", "expires_at"),
        Index("ix_auth_challenges_expires_at", "expires_at"),
    )

    def __repr__(self) -> str:
        """Return a safe representation that never exposes challenge digests."""
        return (
            f"<AuthChallenge id={self.id!r} user_id={self.user_id!r} "
            f"purpose={self.purpose!r} consumed={self.consumed_at is not None!r} "
            f"revoked={self.revoked_at is not None!r}>"
        )
