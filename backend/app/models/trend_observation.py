"""SQLAlchemy ORM model for bounded historical trend observations (VF-048)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class TrendObservation(Base):
    """Time-series observation snapshot for permitted non-YouTube trends.

    Cross-table compliance guarantee:
    - Enforces ``derived_scoring_permitted = true`` paired with composite
      ``fk_trend_observations_trend_derived_eligible (trend_id,
      derived_scoring_permitted) -> trends(id, derived_scoring_permitted) ON
      DELETE RESTRICT``. Because every ``youtube_most_popular`` trend is locked
      to ``derived_scoring_permitted = false``, PostgreSQL structurally blocks
      YouTube observations with SQLSTATE ``23503``.
    - Missing popularity metrics remain SQL ``NULL`` (unknown); never fabricated.
    """

    __tablename__ = "trend_observations"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    trend_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
    )
    derived_scoring_permitted: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    observation_bucket: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    rank_position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    popularity_value: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 4),
        nullable=True,
    )
    popularity_unit: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["trend_id", "derived_scoring_permitted"],
            ["trends.id", "trends.derived_scoring_permitted"],
            name="fk_trend_observations_trend_derived_eligible",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "trend_id",
            "observation_bucket",
            name="uq_trend_observations_trend_bucket",
        ),
        CheckConstraint(
            "derived_scoring_permitted = true",
            name="derived_scoring_permitted_true",
        ),
        CheckConstraint(
            "observed_at >= observation_bucket",
            name="observed_ge_bucket",
        ),
        CheckConstraint(
            "rank_position IS NULL OR rank_position >= 1",
            name="rank_position_positive",
        ),
        CheckConstraint(
            "popularity_value IS NULL OR popularity_value >= 0",
            name="popularity_value_non_negative",
        ),
        CheckConstraint(
            "(popularity_value IS NULL AND popularity_unit IS NULL) OR ("
            "popularity_value IS NOT NULL "
            "AND popularity_unit IS NOT NULL "
            "AND char_length(btrim(popularity_unit)) >= 1 "
            "AND char_length(popularity_unit) <= 64"
            ")",
            name="popularity_unit_consistency",
        ),
        Index(
            "ix_trend_observations_trend_observed",
            "trend_id",
            observed_at.desc(),
        ),
    )

    def __repr__(self) -> str:
        """Return a concise representation of the trend observation."""
        return (
            f"<TrendObservation id={self.id!r} trend_id={self.trend_id!r} "
            f"observation_bucket={self.observation_bucket!r}>"
        )
