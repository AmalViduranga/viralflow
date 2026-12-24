"""SQLAlchemy ORM model for per-channel ViralFlow configuration settings."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from enum import StrEnum
import re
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

PREDEFINED_NICHES: frozenset[str] = frozenset(
    {
        "comedy_memes",
        "mystery_horror",
        "trending_topics",
    }
)
MAX_CHANNEL_NICHES = 10
MAX_CUSTOM_NICHES = 5
NICHE_SLUG_MIN_LENGTH = 2
NICHE_SLUG_MAX_LENGTH = 48
CUSTOM_NICHE_LABEL_MIN_LENGTH = 2
CUSTOM_NICHE_LABEL_MAX_LENGTH = 60
CUSTOM_NICHE_DESCRIPTION_MAX_LENGTH = 200

_NICHE_SLUG_REGEX = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
_CONTROL_CHAR_REGEX = re.compile(r"[\x00-\x1f\x7f]")


class AutomationMode(StrEnum):
    """Allowed automation operating modes for a channel."""

    MANUAL = "manual"
    SEMI_AUTO = "semi_auto"
    FULL_AUTO = "full_auto"


def normalize_niche_slug(raw_slug: str) -> str:
    """Normalize and validate a predefined or custom niche slug.

    Converts whitespace and hyphens to underscores, lowercases ASCII, collapses
    repeated underscores, and enforces strict ``[a-z0-9_]`` boundaries (2–48 chars).
    """
    if _CONTROL_CHAR_REGEX.search(raw_slug):
        raise ValueError("Niche slug must not contain control characters.")
    cleaned = re.sub(r"[\s\-]+", "_", raw_slug.strip().lower())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not (NICHE_SLUG_MIN_LENGTH <= len(cleaned) <= NICHE_SLUG_MAX_LENGTH):
        raise ValueError(
            f"Niche slug must be between {NICHE_SLUG_MIN_LENGTH} and "
            f"{NICHE_SLUG_MAX_LENGTH} characters."
        )
    if not _NICHE_SLUG_REGEX.fullmatch(cleaned):
        raise ValueError(
            "Niche slug must contain only lowercase ASCII letters, digits, "
            "and single underscores."
        )
    return cleaned


def _sanitize_untrusted_text(raw: str, *, field_name: str, min_len: int, max_len: int) -> str:
    """Validate bounded single-line text; custom niche text is untrusted AI input."""
    if _CONTROL_CHAR_REGEX.search(raw):
        raise ValueError(f"{field_name} must not contain control characters.")
    cleaned = " ".join(raw.strip().split())
    if len(cleaned) < min_len or len(cleaned) > max_len:
        raise ValueError(
            f"{field_name} must be between {min_len} and {max_len} characters."
        )
    return cleaned


def normalize_and_validate_custom_niches(
    raw_custom_niches: Sequence[Mapping[str, Any]],
) -> list[dict[str, str]]:
    """Normalize, deduplicate, and bound channel-owned custom niche definitions.

    Custom niche labels and descriptions are stored strictly as channel-owned
    untrusted data and must never be interpolated as system-level AI instructions.
    """
    if len(raw_custom_niches) > MAX_CUSTOM_NICHES:
        raise ValueError(f"At most {MAX_CUSTOM_NICHES} custom niches are allowed per channel.")

    seen_slugs: set[str] = set()
    normalized: list[dict[str, str]] = []
    for entry in raw_custom_niches:
        raw_slug = entry.get("slug")
        raw_label = entry.get("label")
        raw_desc = entry.get("description", "")
        if not isinstance(raw_slug, str) or not isinstance(raw_label, str):
            raise ValueError("Custom niche entries require string 'slug' and 'label' fields.")
        if raw_desc is not None and not isinstance(raw_desc, str):
            raise ValueError("Custom niche 'description' must be a string when provided.")

        slug = normalize_niche_slug(raw_slug)
        if slug in PREDEFINED_NICHES:
            raise ValueError(
                f"Custom niche slug '{slug}' collides with a predefined ViralFlow niche."
            )
        if slug in seen_slugs:
            raise ValueError(f"Duplicate custom niche slug '{slug}'.")
        seen_slugs.add(slug)

        label = _sanitize_untrusted_text(
            raw_label,
            field_name="Custom niche label",
            min_len=CUSTOM_NICHE_LABEL_MIN_LENGTH,
            max_len=CUSTOM_NICHE_LABEL_MAX_LENGTH,
        )
        description = ""
        if raw_desc:
            description = _sanitize_untrusted_text(
                raw_desc,
                field_name="Custom niche description",
                min_len=1,
                max_len=CUSTOM_NICHE_DESCRIPTION_MAX_LENGTH,
            )

        item: dict[str, str] = {"slug": slug, "label": label}
        if description:
            item["description"] = description
        normalized.append(item)
    return normalized


def normalize_and_validate_channel_niches(
    categories: Sequence[str],
    custom_niches: Sequence[Mapping[str, Any]] = (),
) -> tuple[list[str], list[dict[str, str]]]:
    """Normalize and deduplicate predefined + channel-owned custom niche lists."""
    normalized_custom = normalize_and_validate_custom_niches(custom_niches)
    custom_slugs = {item["slug"] for item in normalized_custom}
    allowed_slugs = PREDEFINED_NICHES | custom_slugs

    deduped_categories: list[str] = []
    seen: set[str] = set()
    for raw in categories:
        if not isinstance(raw, str):
            raise ValueError("Channel categories must be strings.")
        slug = normalize_niche_slug(raw)
        if slug not in allowed_slugs:
            raise ValueError(
                f"Unknown niche slug '{slug}'. Select a predefined niche or define it in custom_niches."
            )
        if slug not in seen:
            seen.add(slug)
            deduped_categories.append(slug)

    if not deduped_categories:
        raise ValueError("At least one predefined or custom niche is required.")
    if len(deduped_categories) > MAX_CHANNEL_NICHES:
        raise ValueError(f"At most {MAX_CHANNEL_NICHES} niches are allowed per channel.")

    return deduped_categories, normalized_custom


class ChannelSettings(Base):
    """Per-channel editorial, audience, scheduling, automation, and retention settings.

    Uses ``channel_id`` as both primary key and foreign key to enforce a strict
    1:1 relationship with ``channels``. Service-layer code must create a
    ``Channel`` and its ``ChannelSettings`` row atomically in the same
    transaction.

    Safe defaults prevent unintended publishing on newly created channels:
    - ``automation_mode = 'manual'``
    - ``auto_generate = False``
    - ``auto_publish = False``
    - ``require_manual_review = True``
    - ``schedule_optimization_enabled = False``
    - ``daily_target = 2`` and ``daily_generation_limit = 3``

    Mutable PostgreSQL value update strategy:
    - ``categories`` and ``target_regions`` (``TEXT[]``) use
      ``MutableList.as_mutable(ARRAY(Text))`` so both in-place list mutations
      and full-list replacement are tracked by SQLAlchemy.
    - ``time_windows``, ``custom_niches``, ``content_preferences``, and
      ``media_preferences`` (``JSONB``) require callers to assign a new copy or
      call ``sqlalchemy.orm.attributes.flag_modified(...)`` after nested edits.
    - ``time_windows`` is retained for backward compatibility with legacy rows;
      normalized weekly schedules live in ``channel_schedule_slots``.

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
        default=list,
        server_default=text("'[]'::jsonb"),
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
        default=False,
        server_default=text("false"),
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
    target_regions: Mapped[list[str]] = mapped_column(
        MutableList.as_mutable(ARRAY(Text)),
        nullable=False,
        default=lambda: ["US"],
        server_default=text("'{US}'::text[]"),
    )
    custom_niches: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    automation_mode: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=AutomationMode.MANUAL.value,
        server_default=text("'manual'"),
    )
    auto_generate: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    require_manual_review: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    daily_generation_limit: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=3,
        server_default=text("3"),
    )
    min_duration_seconds: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=20,
        server_default=text("20"),
    )
    target_duration_seconds: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=35,
        server_default=text("35"),
    )
    max_duration_seconds: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=55,
        server_default=text("55"),
    )
    schedule_optimization_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    content_preferences: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    media_preferences: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )

    channel: Mapped[Channel] = relationship(
        "Channel",
        back_populates="settings",
    )

    __table_args__ = (
        CheckConstraint("daily_target > 0", name="daily_target_positive"),
        CheckConstraint("retention_hours >= 0", name="retention_hours_non_negative"),
        CheckConstraint("cardinality(categories) > 0", name="categories_non_empty"),
        CheckConstraint("cardinality(categories) <= 10", name="categories_max"),
        CheckConstraint(
            "cardinality(target_regions) > 0 AND cardinality(target_regions) <= 20",
            name="target_regions_bounds",
        ),
        CheckConstraint(
            "automation_mode IN ('manual', 'semi_auto', 'full_auto')",
            name="automation_mode",
        ),
        CheckConstraint(
            "daily_generation_limit >= daily_target AND daily_generation_limit <= 50",
            name="daily_generation_limit_bounds",
        ),
        CheckConstraint(
            "min_duration_seconds >= 5 "
            "AND min_duration_seconds <= target_duration_seconds "
            "AND target_duration_seconds <= max_duration_seconds "
            "AND max_duration_seconds <= 600",
            name="duration_bounds",
        ),
        CheckConstraint(
            "jsonb_typeof(custom_niches) = 'array'",
            name="custom_niches_is_array",
        ),
        CheckConstraint(
            "jsonb_typeof(content_preferences) = 'object'",
            name="content_preferences_is_object",
        ),
        CheckConstraint(
            "jsonb_typeof(media_preferences) = 'object'",
            name="media_preferences_is_object",
        ),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    def __repr__(self) -> str:
        """Return a concise representation of channel settings."""
        return (
            f"<ChannelSettings channel_id={self.channel_id!r} "
            f"language={self.language!r} timezone={self.timezone!r} "
            f"daily_target={self.daily_target!r} "
            f"automation_mode={self.automation_mode!r} "
            f"auto_publish={self.auto_publish!r} version={self.version!r}>"
        )
