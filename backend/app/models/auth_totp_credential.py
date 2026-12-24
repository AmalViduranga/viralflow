"""SQLAlchemy ORM model for RFC 6238 TOTP MFA credentials."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING
import uuid

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.auth_challenge import AuthChallenge
    from app.models.user import User


class TotpAlgorithm(StrEnum):
    """Supported HMAC digest algorithms for RFC 6238 TOTP."""

    SHA1 = "SHA1"
    SHA256 = "SHA256"
    SHA512 = "SHA512"


class TotpCredentialStatus(StrEnum):
    """Allowed lifecycle states for a TOTP MFA credential."""

    PENDING = "pending"
    ACTIVE = "active"
    DISABLED = "disabled"


class AuthTotpCredential(Base):
    """Encrypted RFC 6238 TOTP credential state for the private administrator.

    Security note: ``secret_ciphertext`` stores only AES-256-GCM ciphertext
    encrypted with an external versioned key referenced by ``key_version``
    (never plaintext TOTP seeds) and is intentionally excluded from ``__repr__``.

    Binding note: while ``status = 'pending'``, ``enrollment_challenge_id`` is
    required and references ``auth_challenges(user_id, id)`` via a composite
    foreign key so an unrelated or expired challenge can never confirm a pending
    enrollment. Transitioning to ``active`` or ``disabled`` clears
    ``enrollment_challenge_id`` to ``NULL``.

    Timestamp maintenance note: ``updated_at`` uses ``server_default=func.now()``
    for insert-time initialization and ``onupdate=func.now()`` for ORM-tracked
    updates. Future bulk SQL updates must explicitly set ``updated_at = now()``.
    """

    __tablename__ = "auth_totp_credentials"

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
    enrollment_challenge_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=True,
    )
    secret_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    key_version: Mapped[str] = mapped_column(Text, nullable=False)
    algorithm: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=TotpAlgorithm.SHA1.value,
        server_default=text("'SHA1'"),
    )
    digits: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=6,
        server_default=text("6"),
    )
    period_seconds: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=30,
        server_default=text("30"),
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=TotpCredentialStatus.PENDING.value,
        server_default=text("'pending'"),
    )
    last_used_step: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    disabled_at: Mapped[datetime | None] = mapped_column(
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

    user: Mapped[User] = relationship(
        "User",
        back_populates="auth_totp_credentials",
        foreign_keys=[user_id],
    )
    enrollment_challenge: Mapped[AuthChallenge | None] = relationship(
        "AuthChallenge",
        back_populates="pending_totp_credential",
        primaryjoin=(
            "and_("
            "AuthTotpCredential.user_id == AuthChallenge.user_id, "
            "foreign(AuthTotpCredential.enrollment_challenge_id) == AuthChallenge.id"
            ")"
        ),
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "enrollment_challenge_id"],
            ["auth_challenges.user_id", "auth_challenges.id"],
            name="fk_auth_totp_credentials_enrollment_challenge",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "algorithm IN ('SHA1', 'SHA256', 'SHA512')",
            name="algorithm",
        ),
        CheckConstraint(
            "digits IN (6, 8)",
            name="digits",
        ),
        CheckConstraint(
            "period_seconds = 30",
            name="period_seconds",
        ),
        CheckConstraint(
            "status IN ('pending', 'active', 'disabled')",
            name="status",
        ),
        CheckConstraint(
            "last_used_step IS NULL OR last_used_step >= 0",
            name="last_used_step_non_negative",
        ),
        CheckConstraint(
            "status <> 'active' OR confirmed_at IS NOT NULL",
            name="active_requires_confirmed_at",
        ),
        CheckConstraint(
            "status <> 'disabled' OR disabled_at IS NOT NULL",
            name="disabled_requires_disabled_at",
        ),
        CheckConstraint(
            "(status = 'pending' AND enrollment_challenge_id IS NOT NULL) "
            "OR (status <> 'pending' AND enrollment_challenge_id IS NULL)",
            name="pending_requires_challenge",
        ),
        Index(
            "ux_auth_totp_credentials_user_active",
            "user_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index(
            "ux_auth_totp_credentials_user_pending",
            "user_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "ux_auth_totp_credentials_enrollment_challenge",
            "enrollment_challenge_id",
            unique=True,
            postgresql_where=text("enrollment_challenge_id IS NOT NULL"),
        ),
        Index("ix_auth_totp_credentials_user_id_status", "user_id", "status"),
    )

    def __repr__(self) -> str:
        """Return a safe representation that never exposes TOTP ciphertexts."""
        return (
            f"<AuthTotpCredential id={self.id!r} user_id={self.user_id!r} "
            f"status={self.status!r} key_version={self.key_version!r}>"
        )
