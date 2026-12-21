"""Strict Pydantic v2 request and response schemas for /api/v1/channels."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
import json
import math
import re
from typing import Any, Literal
import uuid
import zoneinfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.channels.platforms import (
    DESTINATION_DAILY_PUBLISH_LIMIT_MAX,
    DESTINATION_DAILY_PUBLISH_LIMIT_MIN,
    get_platform_display_name,
    normalize_and_resolve_platform,
    validate_and_merge_platform_config,
)
from app.models.channel import Channel, ChannelStatus, normalize_channel_slug
from app.models.channel_schedule_slot import ChannelScheduleSlot, ScheduleSlotSource
from app.models.channel_settings import (
    AutomationMode,
    ChannelSettings,
    MAX_CHANNEL_NICHES,
    MAX_CUSTOM_NICHES,
    PREDEFINED_NICHES,
    normalize_and_validate_channel_niches,
)
from app.models.social_account import SocialAccount, SocialAccountStatus

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_BCP47_RE = re.compile(r"^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
_ISO_REGION_RE = re.compile(r"^[A-Z]{2}$")
_LOCAL_TIME_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_VALID_TIMEZONES: frozenset[str] = frozenset(zoneinfo.available_timezones())

DEFAULT_INITIAL_CATEGORIES: tuple[str, ...] = ("comedy_memes",)


@dataclass(frozen=True, slots=True)
class VideoDurationPolicy:
    """Centralized, extensible video duration policy bounded within database limits."""

    min_seconds: int
    max_seconds: int
    db_min_seconds: int = 5
    db_max_seconds: int = 600

    def validate_bounds(
        self,
        min_duration: int,
        target_duration: int,
        max_duration: int,
    ) -> None:
        if not (
            self.min_seconds
            <= min_duration
            <= target_duration
            <= max_duration
            <= self.max_seconds
        ):
            raise ValueError(
                f"Duration bounds must satisfy {self.min_seconds} <= "
                f"min_duration_seconds <= target_duration_seconds <= "
                f"max_duration_seconds <= {self.max_seconds}."
            )


DEFAULT_SHORTS_DURATION_POLICY = VideoDurationPolicy(
    min_seconds=15,
    max_seconds=60,
    db_min_seconds=5,
    db_max_seconds=600,
)
SHORTS_MIN_DURATION_SECONDS = DEFAULT_SHORTS_DURATION_POLICY.min_seconds
SHORTS_MAX_DURATION_SECONDS = DEFAULT_SHORTS_DURATION_POLICY.max_seconds

DAILY_TARGET_MIN = 1
DAILY_TARGET_MAX = 10
DAILY_GENERATION_LIMIT_MAX = 15
MAX_SLOTS_PER_DAY = 10
MAX_TOTAL_SLOTS = 70
MAX_SCHEDULE_PREVIEW_INSTANTS = 7
QUOTA_TIMEZONE_BOUNDARY = "channel_local_day"

MAX_TOPIC_PREFERENCES = 20
MAX_EXCLUDED_TOPICS = 30
TOPIC_ITEM_MIN_LENGTH = 2
TOPIC_ITEM_MAX_LENGTH = 60
CTA_TEMPLATE_MAX_LENGTH = 140
MAX_PREFERENCES_JSON_BYTES = 4096

AutomationModeLiteral = Literal["manual", "semi_auto", "full_auto"]
DstAdjustmentLiteral = Literal[
    "none",
    "spring_forward_shifted",
    "fall_back_first_occurrence",
]
ScheduleSlotSourceLiteral = Literal["manual", "analytics_suggested"]

ContentStyle = Literal[
    "fast_paced",
    "storytelling",
    "documentary",
    "meme_punchline",
    "explainer",
    "commentary",
]
ContentTone = Literal[
    "humorous",
    "suspenseful",
    "informative",
    "conversational",
    "dramatic",
    "energetic",
]
HookStyle = Literal[
    "curiosity_question",
    "bold_statement",
    "shock_twist",
    "visual_cold_open",
    "listicle_countdown",
]
AudienceAgeGroup = Literal[
    "general",
    "teens_and_adults",
    "adults_18_plus",
]
ContentSafetyLevel = Literal["strict", "standard"]
AspectRatio = Literal["9:16"]
TtsVoiceProfile = Literal[
    "energetic_neutral",
    "calm_narrator",
    "dramatic_storyteller",
    "conversational_warm",
    "deadpan_comedy",
]
NarrationStyle = Literal["single_narrator", "fast_cuts", "dialogue_beats"]
MusicMood = Literal["none", "upbeat", "suspense", "ambient", "dramatic", "comedic"]
SubtitleStyle = Literal["bold_centered", "minimal_lower", "karaoke_highlight"]
VisualStyle = Literal[
    "kinetic_typography",
    "illustrated_cards",
    "hybrid_stock",
    "minimal_motion",
]
WatermarkPosition = Literal["top_left", "top_right", "bottom_left", "bottom_right"]

PREDEFINED_NICHE_CATALOG: tuple[dict[str, str], ...] = (
    {
        "slug": "comedy_memes",
        "label": "Comedy & Memes",
        "description": "Fast-paced original observational humor, relatable skits, and clean meme formats.",
    },
    {
        "slug": "mystery_horror",
        "label": "Mystery & Horror",
        "description": "Suspenseful unexplained mysteries, eerie storytelling, and urban legend twists.",
    },
    {
        "slug": "trending_topics",
        "label": "Trending Topics",
        "description": "Timely explainers, verified viral stories, and concise cultural commentary.",
    },
)


def _reject_bool_int(value: Any, *, field_name: str) -> Any:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer, not a boolean.")
    return value


def _reject_non_bool(value: Any, *, field_name: str) -> Any:
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a boolean.")
    return value


def validate_automation_combination(
    *,
    automation_mode: str,
    auto_generate: bool,
    auto_publish: bool,
    require_manual_review: bool,
) -> None:
    """Validate channel automation mode and safety flag combinations (VF-031)."""
    if automation_mode == AutomationMode.MANUAL.value:
        if auto_generate or auto_publish:
            raise ValueError(
                "Manual automation_mode cannot enable auto_generate or auto_publish."
            )
    elif automation_mode == AutomationMode.SEMI_AUTO.value:
        if auto_publish:
            raise ValueError(
                "semi_auto automation_mode cannot enable auto_publish; use full_auto for automated publishing."
            )
        if not require_manual_review:
            raise ValueError(
                "semi_auto automation_mode requires require_manual_review=true."
            )
    elif automation_mode == AutomationMode.FULL_AUTO.value:
        if auto_publish and not auto_generate:
            raise ValueError(
                "auto_publish cannot be enabled when auto_generate is false."
            )
        if auto_publish and require_manual_review:
            raise ValueError(
                "auto_publish cannot be enabled while require_manual_review is true."
            )
    else:
        raise ValueError("Unsupported automation_mode.")


def validate_daily_quotas(
    *,
    daily_target: int,
    daily_generation_limit: int,
) -> None:
    """Validate independent channel-local daily generation targets and caps."""
    if not (DAILY_TARGET_MIN <= daily_target <= DAILY_TARGET_MAX):
        raise ValueError(
            f"daily_target must be between {DAILY_TARGET_MIN} and {DAILY_TARGET_MAX}."
        )
    if not (daily_target <= daily_generation_limit <= DAILY_GENERATION_LIMIT_MAX):
        raise ValueError(
            f"daily_generation_limit must be between daily_target ({daily_target}) "
            f"and {DAILY_GENERATION_LIMIT_MAX}."
        )


def parse_local_time_hhmm(raw: str) -> time:
    """Validate and parse strict 24-hour ``HH:MM`` local wall-clock time."""
    if not isinstance(raw, str) or _CONTROL_CHAR_RE.search(raw):
        raise ValueError("slot_time_local must be a valid HH:MM string.")
    match = _LOCAL_TIME_HHMM_RE.fullmatch(raw)
    if match is None:
        raise ValueError(
            "slot_time_local must use strict 24-hour HH:MM format (00:00–23:59)."
        )
    return time(hour=int(match.group(1)), minute=int(match.group(2)))


def format_local_time_hhmm(value: time) -> str:
    """Format a ``datetime.time`` value to strict ``HH:MM``."""
    return f"{value.hour:02d}:{value.minute:02d}"


def _reject_bool_float(value: Any, *, field_name: str) -> Any:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a number, not a boolean.")
    if isinstance(value, (int, float)) and not math.isfinite(float(value)):
        raise ValueError(f"{field_name} must be a finite number.")
    return value


def _normalize_topic_list(
    values: list[str],
    *,
    field_name: str,
    max_items: int,
) -> list[str]:
    if len(values) > max_items:
        raise ValueError(f"{field_name} may contain at most {max_items} entries.")
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in values:
        cleaned = _clean_single_line(
            raw,
            field_name=field_name,
            min_len=TOPIC_ITEM_MIN_LENGTH,
            max_len=TOPIC_ITEM_MAX_LENGTH,
        ).lower()
        if cleaned not in seen:
            seen.add(cleaned)
            normalized.append(cleaned)
    return normalized


def _normalize_language_tag(value: str) -> str:
    cleaned = value.strip()
    if not _BCP47_RE.fullmatch(cleaned):
        raise ValueError("language must be a valid BCP-47 language tag (e.g. 'en').")
    return cleaned


def _normalize_target_regions(values: list[str]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in values:
        code = raw.strip().upper()
        if not _ISO_REGION_RE.fullmatch(code):
            raise ValueError(
                "target_regions entries must be 2-letter ISO 3166-1 alpha-2 country codes."
            )
        if code not in seen:
            seen.add(code)
            normalized.append(code)
    if not normalized:
        raise ValueError("At least one target region is required.")
    return normalized


def _normalize_timezone_name(value: str) -> str:
    cleaned = value.strip()
    if cleaned not in _VALID_TIMEZONES:
        raise ValueError("timezone must be a valid IANA timezone identifier.")
    return cleaned


def _clean_single_line(
    value: str,
    *,
    field_name: str,
    min_len: int,
    max_len: int,
) -> str:
    if _CONTROL_CHAR_RE.search(value):
        raise ValueError(f"{field_name} must not contain control characters.")
    cleaned = " ".join(value.strip().split())
    if len(cleaned) < min_len or len(cleaned) > max_len:
        raise ValueError(
            f"{field_name} must be between {min_len} and {max_len} characters."
        )
    return cleaned


def _clean_optional_multiline(
    value: str | None,
    *,
    field_name: str,
    max_len: int,
) -> str | None:
    if value is None:
        return None
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", value):
        raise ValueError(f"{field_name} must not contain control characters.")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} must be at most {max_len} characters.")
    return cleaned


class BrandingConfigInput(BaseModel):
    """Schema-validated channel visual branding metadata (no binaries)."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    tagline: str | None = Field(default=None, max_length=120)
    accent_color: str | None = Field(default=None, max_length=7)
    watermark_text: str | None = Field(default=None, max_length=40)
    brand_voice_summary: str | None = Field(default=None, max_length=280)

    @field_validator("tagline")
    @classmethod
    def _validate_tagline(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        return _clean_single_line(stripped, field_name="tagline", min_len=1, max_len=120)

    @field_validator("accent_color")
    @classmethod
    def _validate_accent_color(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        if not _HEX_COLOR_RE.fullmatch(stripped):
            raise ValueError("accent_color must be a valid #RRGGBB hex color.")
        return stripped.upper()

    @field_validator("watermark_text")
    @classmethod
    def _validate_watermark_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        return _clean_single_line(
            stripped, field_name="watermark_text", min_len=1, max_len=40
        )

    @field_validator("brand_voice_summary")
    @classmethod
    def _validate_brand_voice_summary(cls, value: str | None) -> str | None:
        return _clean_optional_multiline(
            value, field_name="brand_voice_summary", max_len=280
        )

    def to_storage_dict(self) -> dict[str, str]:
        """Serialize only populated fields to compact JSONB dictionary."""
        return {
            key: val
            for key, val in self.model_dump(exclude_none=True).items()
            if isinstance(val, str) and val
        }


class CustomNicheInput(BaseModel):
    """Channel-owned custom niche definition (untrusted text for future AI)."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    slug: str = Field(min_length=2, max_length=64)
    label: str = Field(min_length=2, max_length=60)
    description: str | None = Field(default=None, max_length=200)


class CreateChannelRequest(BaseModel):
    """Request payload for ``POST /api/v1/channels`` (mass-assignment protected)."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    display_name: str = Field(min_length=1, max_length=100)
    slug: str = Field(min_length=3, max_length=64)
    description: str | None = Field(default=None, max_length=500)
    categories: list[str] = Field(
        default_factory=lambda: list(DEFAULT_INITIAL_CATEGORIES),
        min_length=1,
        max_length=10,
    )
    custom_niches: list[CustomNicheInput] = Field(default_factory=list, max_length=5)
    language: str = Field(default="en", min_length=2, max_length=16)
    target_regions: list[str] = Field(
        default_factory=lambda: ["US"], min_length=1, max_length=20
    )
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    branding_config: BrandingConfigInput | None = None

    @field_validator("display_name")
    @classmethod
    def _validate_display_name(cls, value: str) -> str:
        return _clean_single_line(
            value, field_name="display_name", min_len=3, max_len=100
        )

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, value: str) -> str:
        return normalize_channel_slug(value)

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str | None) -> str | None:
        return _clean_optional_multiline(value, field_name="description", max_len=500)

    @field_validator("language")
    @classmethod
    def _validate_language(cls, value: str) -> str:
        cleaned = value.strip()
        if not _BCP47_RE.fullmatch(cleaned):
            raise ValueError("language must be a valid BCP-47 language tag (e.g. 'en').")
        return cleaned

    @field_validator("target_regions")
    @classmethod
    def _validate_target_regions(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in values:
            code = raw.strip().upper()
            if not _ISO_REGION_RE.fullmatch(code):
                raise ValueError(
                    "target_regions entries must be 2-letter ISO 3166-1 alpha-2 country codes."
                )
            if code not in seen:
                seen.add(code)
                normalized.append(code)
        if not normalized:
            raise ValueError("At least one target region is required.")
        return normalized

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned not in _VALID_TIMEZONES:
            raise ValueError("timezone must be a valid IANA timezone identifier.")
        return cleaned

    @model_validator(mode="after")
    def _validate_niches(self) -> CreateChannelRequest:
        norm_cats, norm_custom = normalize_and_validate_channel_niches(
            self.categories,
            [item.model_dump() for item in self.custom_niches],
        )
        self.categories = norm_cats
        self.custom_niches = [CustomNicheInput(**item) for item in norm_custom]
        return self


class UpdateChannelRequest(BaseModel):
    """Request payload for ``PATCH /api/v1/channels/{channel_id}``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    version: int = Field(ge=1)
    display_name: str | None = Field(default=None, min_length=1, max_length=100)
    slug: str | None = Field(default=None, min_length=3, max_length=64)
    description: str | None = Field(default=None, max_length=500)
    branding_config: BrandingConfigInput | None = None

    @field_validator("display_name")
    @classmethod
    def _validate_display_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _clean_single_line(
            value, field_name="display_name", min_len=3, max_len=100
        )

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return normalize_channel_slug(value)

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str | None) -> str | None:
        return _clean_optional_multiline(value, field_name="description", max_len=500)

    @model_validator(mode="after")
    def _require_at_least_one_editable_field(self) -> UpdateChannelRequest:
        editable = self.model_fields_set - {"version"}
        if not editable:
            raise ValueError("At least one editable channel field must be provided.")
        if "display_name" in self.model_fields_set and self.display_name is None:
            raise ValueError("display_name cannot be null.")
        if "slug" in self.model_fields_set and self.slug is None:
            raise ValueError("slug cannot be null.")
        return self


class ChannelLifecycleActionRequest(BaseModel):
    """Request payload for activate/pause/resume/archive/reactivate endpoints."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    version: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=200)

    @field_validator("reason")
    @classmethod
    def _validate_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        return _clean_single_line(stripped, field_name="reason", min_len=1, max_len=200)


class ContentPreferencesInput(BaseModel):
    """Provider-independent, schema-versioned editorial & audience preferences."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    schema_version: Literal[1] = 1
    style: ContentStyle | None = None
    tone: ContentTone | None = None
    topic_preferences: list[str] | None = Field(
        default=None, max_length=MAX_TOPIC_PREFERENCES
    )
    excluded_topics: list[str] | None = Field(
        default=None, max_length=MAX_EXCLUDED_TOPICS
    )
    hook_style: HookStyle | None = None
    cta_template: str | None = Field(default=None, max_length=CTA_TEMPLATE_MAX_LENGTH)
    audience_age_group: AudienceAgeGroup | None = None
    require_originality_check: bool | None = None
    ai_disclosure_required: bool | None = None
    content_safety_level: ContentSafetyLevel | None = None

    @field_validator("topic_preferences")
    @classmethod
    def _validate_topic_preferences(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return _normalize_topic_list(
            value, field_name="topic_preferences", max_items=MAX_TOPIC_PREFERENCES
        )

    @field_validator("excluded_topics")
    @classmethod
    def _validate_excluded_topics(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return _normalize_topic_list(
            value, field_name="excluded_topics", max_items=MAX_EXCLUDED_TOPICS
        )

    @field_validator("cta_template")
    @classmethod
    def _validate_cta_template(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        return _clean_single_line(
            stripped,
            field_name="cta_template",
            min_len=1,
            max_len=CTA_TEMPLATE_MAX_LENGTH,
        )

    @model_validator(mode="after")
    def _validate_disjoint_topics(self) -> ContentPreferencesInput:
        if self.topic_preferences and self.excluded_topics:
            overlap = sorted(set(self.topic_preferences) & set(self.excluded_topics))
            if overlap:
                raise ValueError(
                    "Topics cannot appear in both topic_preferences and excluded_topics."
                )
        return self


class MediaPreferencesInput(BaseModel):
    """Provider-independent, schema-versioned voice, subtitle, music & visual preferences."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    schema_version: Literal[1] = 1
    aspect_ratio: AspectRatio | None = None
    tts_voice_profile: TtsVoiceProfile | None = None
    tts_speaking_rate: float | None = Field(default=None, ge=0.75, le=1.35)
    narration_style: NarrationStyle | None = None
    music_mood: MusicMood | None = None
    music_volume_db: int | None = Field(default=None, ge=-30, le=-10)
    subtitles_enabled: bool | None = None
    subtitle_style: SubtitleStyle | None = None
    subtitle_highlight_keywords: bool | None = None
    visual_style: VisualStyle | None = None
    watermark_enabled: bool | None = None
    watermark_position: WatermarkPosition | None = None

    @field_validator("tts_speaking_rate", mode="before")
    @classmethod
    def _check_speaking_rate_type(cls, value: Any) -> Any:
        if value is None:
            return None
        return _reject_bool_float(value, field_name="tts_speaking_rate")

    @field_validator("tts_speaking_rate")
    @classmethod
    def _round_speaking_rate(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return round(float(value), 2)

    @field_validator("music_volume_db", mode="before")
    @classmethod
    def _check_music_volume_type(cls, value: Any) -> Any:
        if value is None:
            return None
        return _reject_bool_int(value, field_name="music_volume_db")


def _enforce_json_size_limit(payload: dict[str, Any], *, field_name: str) -> None:
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_PREFERENCES_JSON_BYTES:
        raise ValueError(
            f"{field_name} exceeds maximum serialized size of {MAX_PREFERENCES_JSON_BYTES} bytes."
        )


def merge_content_preferences(
    existing: dict[str, Any],
    patch: ContentPreferencesInput,
) -> dict[str, Any]:
    """Merge partial ``content_preferences`` updates while preserving unrelated keys."""
    merged: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
    merged["schema_version"] = 1
    patch_data = patch.model_dump()
    for field_name in patch.model_fields_set:
        if field_name == "schema_version":
            continue
        value = patch_data[field_name]
        if value is None:
            merged.pop(field_name, None)
        else:
            merged[field_name] = value

    try:
        validated = ContentPreferencesInput.model_validate(merged)
    except ValidationError as exc:
        first_msg = exc.errors()[0].get("msg", "Invalid content_preferences.")
        raise ValueError(first_msg) from None

    stored = validated.model_dump(exclude_none=True)
    stored["schema_version"] = 1
    _enforce_json_size_limit(stored, field_name="content_preferences")
    return stored


def merge_media_preferences(
    existing: dict[str, Any],
    patch: MediaPreferencesInput,
) -> dict[str, Any]:
    """Merge partial ``media_preferences`` updates while preserving unrelated keys."""
    merged: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
    merged["schema_version"] = 1
    patch_data = patch.model_dump()
    for field_name in patch.model_fields_set:
        if field_name == "schema_version":
            continue
        value = patch_data[field_name]
        if value is None:
            merged.pop(field_name, None)
        else:
            merged[field_name] = value

    try:
        validated = MediaPreferencesInput.model_validate(merged)
    except ValidationError as exc:
        first_msg = exc.errors()[0].get("msg", "Invalid media_preferences.")
        raise ValueError(first_msg) from None

    stored = validated.model_dump(exclude_none=True)
    stored["schema_version"] = 1
    _enforce_json_size_limit(stored, field_name="media_preferences")
    return stored


class UpdateChannelSettingsRequest(BaseModel):
    """Strict partial-update payload for ``PATCH /api/v1/channels/{channel_id}/settings`` (VF-030 & VF-031).

    Accepts audience, content niche/editorial preferences, duration bounds,
    provider-independent media preferences, and VF-031 automation & generation
    quota controls. Rejects unknown, protected, and provider-specific fields
    via ``extra="forbid"``.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    version: int = Field(ge=1)
    language: str | None = Field(default=None, min_length=2, max_length=16)
    target_regions: list[str] | None = Field(default=None, min_length=1, max_length=20)
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    categories: list[str] | None = Field(
        default=None, min_length=1, max_length=MAX_CHANNEL_NICHES
    )
    custom_niches: list[CustomNicheInput] | None = Field(
        default=None, max_length=MAX_CUSTOM_NICHES
    )
    min_duration_seconds: int | None = Field(
        default=None, ge=SHORTS_MIN_DURATION_SECONDS, le=SHORTS_MAX_DURATION_SECONDS
    )
    target_duration_seconds: int | None = Field(
        default=None, ge=SHORTS_MIN_DURATION_SECONDS, le=SHORTS_MAX_DURATION_SECONDS
    )
    max_duration_seconds: int | None = Field(
        default=None, ge=SHORTS_MIN_DURATION_SECONDS, le=SHORTS_MAX_DURATION_SECONDS
    )
    content_preferences: ContentPreferencesInput | None = None
    media_preferences: MediaPreferencesInput | None = None
    automation_mode: AutomationModeLiteral | None = None
    auto_generate: bool | None = None
    auto_publish: bool | None = None
    require_manual_review: bool | None = None
    daily_target: int | None = Field(
        default=None, ge=DAILY_TARGET_MIN, le=DAILY_TARGET_MAX
    )
    daily_generation_limit: int | None = Field(
        default=None, ge=DAILY_TARGET_MIN, le=DAILY_GENERATION_LIMIT_MAX
    )
    schedule_optimization_enabled: bool | None = None

    @field_validator(
        "version",
        "min_duration_seconds",
        "target_duration_seconds",
        "max_duration_seconds",
        "daily_target",
        "daily_generation_limit",
        mode="before",
    )
    @classmethod
    def _check_int_not_bool(cls, value: Any, info: Any) -> Any:
        if value is None:
            return None
        return _reject_bool_int(value, field_name=str(info.field_name))

    @field_validator(
        "auto_generate",
        "auto_publish",
        "require_manual_review",
        "schedule_optimization_enabled",
        mode="before",
    )
    @classmethod
    def _check_strict_bool(cls, value: Any, info: Any) -> Any:
        if value is None:
            return None
        return _reject_non_bool(value, field_name=str(info.field_name))

    @field_validator("language")
    @classmethod
    def _validate_language(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_language_tag(value)

    @field_validator("target_regions")
    @classmethod
    def _validate_target_regions(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        return _normalize_target_regions(values)

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_timezone_name(value)

    @model_validator(mode="after")
    def _validate_partial_settings_constraints(self) -> UpdateChannelSettingsRequest:
        editable = self.model_fields_set - {"version"}
        if not editable:
            raise ValueError("At least one editable channel setting field must be provided.")

        for non_nullable in (
            "language",
            "target_regions",
            "timezone",
            "categories",
            "custom_niches",
            "min_duration_seconds",
            "target_duration_seconds",
            "max_duration_seconds",
            "content_preferences",
            "media_preferences",
            "automation_mode",
            "auto_generate",
            "auto_publish",
            "require_manual_review",
            "daily_target",
            "daily_generation_limit",
            "schedule_optimization_enabled",
        ):
            if non_nullable in self.model_fields_set and getattr(self, non_nullable) is None:
                raise ValueError(f"{non_nullable} cannot be null.")

        if (
            self.min_duration_seconds is not None
            and self.target_duration_seconds is not None
            and self.min_duration_seconds > self.target_duration_seconds
        ):
            raise ValueError(
                "min_duration_seconds must be less than or equal to target_duration_seconds."
            )
        if (
            self.target_duration_seconds is not None
            and self.max_duration_seconds is not None
            and self.target_duration_seconds > self.max_duration_seconds
        ):
            raise ValueError(
                "target_duration_seconds must be less than or equal to max_duration_seconds."
            )
        if (
            self.min_duration_seconds is not None
            and self.max_duration_seconds is not None
            and self.min_duration_seconds > self.max_duration_seconds
        ):
            raise ValueError(
                "min_duration_seconds must be less than or equal to max_duration_seconds."
            )

        if (
            self.daily_target is not None
            and self.daily_generation_limit is not None
            and self.daily_target > self.daily_generation_limit
        ):
            raise ValueError(
                "daily_target must be less than or equal to daily_generation_limit."
            )

        if (
            self.automation_mode is not None
            and self.auto_generate is not None
            and self.auto_publish is not None
            and self.require_manual_review is not None
        ):
            validate_automation_combination(
                automation_mode=self.automation_mode,
                auto_generate=self.auto_generate,
                auto_publish=self.auto_publish,
                require_manual_review=self.require_manual_review,
            )

        if self.categories is not None and self.custom_niches is not None:
            norm_cats, norm_custom = normalize_and_validate_channel_niches(
                self.categories,
                [item.model_dump() for item in self.custom_niches],
            )
            self.categories = norm_cats
            self.custom_niches = [CustomNicheInput(**item) for item in norm_custom]

        return self


class ScheduleSlotInput(BaseModel):
    """Single manual weekly publishing slot input for ``PUT /schedule``.

    ``source`` is intentionally excluded (rejected by ``extra="forbid"``) so
    clients can never impersonate future ``analytics_suggested`` recommendations.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    day_of_week: int = Field(ge=0, le=6)
    slot_time_local: str = Field(min_length=5, max_length=5)
    enabled: bool = True

    @field_validator("day_of_week", mode="before")
    @classmethod
    def _check_day_int(cls, value: Any) -> Any:
        return _reject_bool_int(value, field_name="day_of_week")

    @field_validator("enabled", mode="before")
    @classmethod
    def _check_enabled_bool(cls, value: Any) -> Any:
        return _reject_non_bool(value, field_name="enabled")

    @field_validator("slot_time_local")
    @classmethod
    def _validate_slot_time(cls, value: str) -> str:
        parsed = parse_local_time_hhmm(value)
        return format_local_time_hhmm(parsed)


class ReplaceChannelScheduleRequest(BaseModel):
    """Atomic replacement payload for ``PUT /api/v1/channels/{channel_id}/schedule``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    version: int = Field(ge=1)
    slots: list[ScheduleSlotInput] = Field(max_length=MAX_TOTAL_SLOTS)
    schedule_optimization_enabled: bool | None = None

    @field_validator("version", mode="before")
    @classmethod
    def _check_version_int(cls, value: Any) -> Any:
        return _reject_bool_int(value, field_name="version")

    @field_validator("schedule_optimization_enabled", mode="before")
    @classmethod
    def _check_opt_bool(cls, value: Any) -> Any:
        if value is None:
            return None
        return _reject_non_bool(value, field_name="schedule_optimization_enabled")

    @model_validator(mode="after")
    def _validate_schedule_request(self) -> ReplaceChannelScheduleRequest:
        if (
            "schedule_optimization_enabled" in self.model_fields_set
            and self.schedule_optimization_enabled is None
        ):
            raise ValueError("schedule_optimization_enabled cannot be null.")
        return self


class CreateChannelDestinationRequest(BaseModel):
    """Pre-OAuth request payload for ``POST /api/v1/channels/{channel_id}/destinations``.

    Always creates a ``pending`` destination with zero credentials or external
    account IDs. Rejects protected, secret, and OAuth fields via ``extra="forbid"``.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    platform: str = Field(min_length=2, max_length=32)
    display_name: str = Field(min_length=2, max_length=100)
    external_handle: str | None = Field(default=None, max_length=100)
    daily_publish_limit: int | None = Field(
        default=None,
        ge=DESTINATION_DAILY_PUBLISH_LIMIT_MIN,
        le=DESTINATION_DAILY_PUBLISH_LIMIT_MAX,
    )
    platform_config: dict[str, Any] | None = None

    @field_validator("platform")
    @classmethod
    def _validate_platform(cls, value: str) -> str:
        return normalize_and_resolve_platform(value).slug

    @field_validator("display_name")
    @classmethod
    def _validate_display_name(cls, value: str) -> str:
        return _clean_single_line(
            value, field_name="display_name", min_len=2, max_len=100
        )

    @field_validator("external_handle")
    @classmethod
    def _validate_external_handle(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        return _clean_single_line(
            stripped, field_name="external_handle", min_len=1, max_len=100
        )

    @field_validator("daily_publish_limit", mode="before")
    @classmethod
    def _validate_limit_int(cls, value: Any) -> Any:
        if value is None:
            return None
        return _reject_bool_int(value, field_name="daily_publish_limit")

    @model_validator(mode="after")
    def _validate_platform_config_payload(self) -> CreateChannelDestinationRequest:
        if (
            "daily_publish_limit" in self.model_fields_set
            and self.daily_publish_limit is None
        ):
            raise ValueError("daily_publish_limit cannot be null.")
        if (
            "platform_config" in self.model_fields_set
            and self.platform_config is None
        ):
            raise ValueError("platform_config cannot be null.")
        stored_cfg, effective_limit = validate_and_merge_platform_config(
            platform_slug=self.platform,
            existing_config=None,
            patch_config=self.platform_config,
            top_level_daily_publish_limit=self.daily_publish_limit,
        )
        self.platform_config = stored_cfg
        self.daily_publish_limit = effective_limit
        return self


class UpdateChannelDestinationRequest(BaseModel):
    """Non-sensitive update payload for ``PATCH /api/v1/channels/{channel_id}/destinations/{destination_id}``.

    Rejects credential references, OAuth tokens, external account IDs,
    verification timestamps, and error codes via ``extra="forbid"``.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    version: int = Field(ge=1)
    display_name: str | None = Field(default=None, min_length=2, max_length=100)
    external_handle: str | None = Field(default=None, max_length=100)
    daily_publish_limit: int | None = Field(
        default=None,
        ge=DESTINATION_DAILY_PUBLISH_LIMIT_MIN,
        le=DESTINATION_DAILY_PUBLISH_LIMIT_MAX,
    )
    status: Literal["pending", "disabled", "active"] | None = None
    platform_config: dict[str, Any] | None = None

    @field_validator("version", "daily_publish_limit", mode="before")
    @classmethod
    def _validate_ints(cls, value: Any, info: Any) -> Any:
        if value is None:
            return None
        return _reject_bool_int(value, field_name=str(info.field_name))

    @field_validator("display_name")
    @classmethod
    def _validate_display_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _clean_single_line(
            value, field_name="display_name", min_len=2, max_len=100
        )

    @field_validator("external_handle")
    @classmethod
    def _validate_external_handle(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        return _clean_single_line(
            stripped, field_name="external_handle", min_len=1, max_len=100
        )

    @model_validator(mode="after")
    def _validate_non_empty_patch(self) -> UpdateChannelDestinationRequest:
        editable = self.model_fields_set - {"version"}
        if not editable:
            raise ValueError(
                "At least one editable destination field must be provided."
            )
        for non_nullable in (
            "display_name",
            "daily_publish_limit",
            "status",
            "platform_config",
        ):
            if non_nullable in self.model_fields_set and getattr(self, non_nullable) is None:
                raise ValueError(f"{non_nullable} cannot be null.")
        return self


class DisconnectChannelDestinationRequest(BaseModel):
    """Request payload for ``POST /api/v1/channels/{channel_id}/destinations/{destination_id}/disconnect``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    version: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=200)

    @field_validator("version", mode="before")
    @classmethod
    def _validate_version_int(cls, value: Any) -> Any:
        return _reject_bool_int(value, field_name="version")

    @field_validator("reason")
    @classmethod
    def _validate_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        return _clean_single_line(stripped, field_name="reason", min_len=1, max_len=200)


# ---------------------------------------------------------------------------
# Response DTOs (never expose credential_ref or internal secrets)
# ---------------------------------------------------------------------------


class DestinationSummaryResponse(BaseModel):
    """Compact summary of channel publishing destinations."""

    total: int
    active: int
    pending: int
    platforms: list[str]


class ChannelDestinationBriefResponse(BaseModel):
    """Sanitized destination metadata embedded in channel detail responses."""

    id: uuid.UUID
    platform: str
    display_name: str
    external_handle: str | None
    status: str
    oauth_connected: bool
    daily_publish_limit: int
    version: int


class ChannelSettingsSummaryResponse(BaseModel):
    """Per-channel settings embedded in channel detail responses."""

    language: str
    target_regions: list[str]
    timezone: str
    categories: list[str]
    custom_niches: list[dict[str, Any]]
    daily_target: int
    daily_generation_limit: int
    retention_hours: int
    min_duration_seconds: int
    target_duration_seconds: int
    max_duration_seconds: int
    automation_mode: str
    auto_generate: bool
    auto_publish: bool
    require_manual_review: bool
    schedule_optimization_enabled: bool
    content_preferences: dict[str, Any]
    media_preferences: dict[str, Any]
    version: int
    created_at: datetime
    updated_at: datetime


class ExecutionReadinessResponse(BaseModel):
    """Truthful 5-gate execution readiness summary separating preferences from runtime state."""

    channel_active: bool
    automation_configured: bool
    auto_publish_configured: bool
    active_schedule_slots: int
    configured_destinations: int
    pending_authorization_destinations: int
    connected_destinations: int
    publishing_eligible_destinations: int
    oauth_integrations_available: bool = False
    worker_pipeline_operational: bool = False
    can_auto_generate_now: bool = False
    can_auto_publish_now: bool = False
    blocking_reasons: list[str]


class ChannelDestinationResponse(BaseModel):
    """Redacted destination detail response (never exposes ``credential_ref``)."""

    id: uuid.UUID
    channel_id: uuid.UUID
    platform: str
    platform_label: str
    display_name: str
    external_handle: str | None
    external_account_id: str | None
    status: str
    oauth_connected: bool
    publishing_eligible: bool
    can_publish_now: bool = False
    daily_publish_limit: int
    token_expires_at: datetime | None
    last_verified_at: datetime | None
    last_error_code: str | None
    platform_config: dict[str, Any]
    version: int
    created_at: datetime
    updated_at: datetime


class ChannelDestinationListResponse(BaseModel):
    """Channel-scoped list of publishing destinations."""

    items: list[ChannelDestinationResponse]
    total: int


class DestinationDisconnectResponse(ChannelDestinationResponse):
    """Response for local destination disconnection without claiming provider revocation."""

    provider_disconnect_performed: bool = False
    disconnect_scope: Literal["local_configuration_only"] = "local_configuration_only"


class ChannelSettingsResponse(ChannelSettingsSummaryResponse):
    """Response payload for ``GET`` and ``PATCH /api/v1/channels/{channel_id}/settings``."""

    channel_id: uuid.UUID
    execution_readiness: ExecutionReadinessResponse


class ScheduleSlotResponse(BaseModel):
    """Serialized weekly channel schedule slot."""

    id: uuid.UUID
    day_of_week: int
    slot_time_local: str
    enabled: bool
    source: ScheduleSlotSourceLiteral
    created_at: datetime
    updated_at: datetime


class ScheduledSlotPreviewResponse(BaseModel):
    """Deterministic UTC projection of an upcoming enabled schedule slot."""

    day_of_week: int
    slot_time_local: str
    scheduled_utc: datetime
    local_resolved_iso: str
    dst_adjustment: DstAdjustmentLiteral


class ChannelScheduleResponse(BaseModel):
    """Response payload for ``GET`` and ``PUT /api/v1/channels/{channel_id}/schedule``."""

    channel_id: uuid.UUID
    timezone: str
    daily_target: int
    daily_generation_limit: int
    quota_timezone_boundary: str = QUOTA_TIMEZONE_BOUNDARY
    schedule_optimization_enabled: bool
    version: int
    slots: list[ScheduleSlotResponse]
    next_scheduled_utc: list[datetime]
    next_scheduled_previews: list[ScheduledSlotPreviewResponse]
    execution_readiness: ExecutionReadinessResponse
    updated_at: datetime


class NicheMetadataItemResponse(BaseModel):
    """Curated predefined content niche metadata entry."""

    slug: str
    label: str
    description: str
    predefined: bool = True


class NicheCatalogResponse(BaseModel):
    """Response payload for ``GET /api/v1/channels/metadata/niches``."""

    niches: list[NicheMetadataItemResponse]
    custom_niches_supported: bool = True
    max_channel_niches: int
    max_custom_niches: int


class ChannelListItemResponse(BaseModel):
    """Paginated channel list item."""

    id: uuid.UUID
    slug: str
    display_name: str
    description: str | None
    status: str
    version: int
    categories: list[str]
    language: str
    target_regions: list[str]
    timezone: str
    daily_target: int
    automation_mode: str
    auto_publish: bool
    destination_summary: DestinationSummaryResponse
    activated_at: datetime | None
    paused_at: datetime | None
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime


class PaginationMetaResponse(BaseModel):
    """Bounded pagination metadata."""

    total: int
    limit: int
    offset: int


class ChannelStatusCountsResponse(BaseModel):
    """Owner-scoped channel counts grouped by lifecycle status."""

    draft: int = 0
    active: int = 0
    paused: int = 0
    archived: int = 0


class ChannelListResponse(BaseModel):
    """Response payload for ``GET /api/v1/channels``."""

    items: list[ChannelListItemResponse]
    pagination: PaginationMetaResponse
    counts_by_status: ChannelStatusCountsResponse


class ChannelDetailResponse(BaseModel):
    """Response payload for create, detail, update, and lifecycle actions."""

    id: uuid.UUID
    slug: str
    display_name: str
    description: str | None
    status: str
    branding_config: dict[str, Any]
    version: int
    activated_at: datetime | None
    paused_at: datetime | None
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime
    settings: ChannelSettingsSummaryResponse | None
    destinations: list[ChannelDestinationBriefResponse]


def build_destination_summary(
    accounts: list[SocialAccount],
) -> DestinationSummaryResponse:
    """Compute a deterministic destination summary without exposing secrets."""
    active_count = sum(1 for a in accounts if a.status == SocialAccountStatus.ACTIVE.value)
    pending_count = sum(1 for a in accounts if a.status == SocialAccountStatus.PENDING.value)
    platforms = sorted({a.platform for a in accounts})
    return DestinationSummaryResponse(
        total=len(accounts),
        active=active_count,
        pending=pending_count,
        platforms=platforms,
    )


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def serialize_channel_settings(
    settings: ChannelSettings,
) -> ChannelSettingsSummaryResponse:
    """Serialize ``ChannelSettings`` ORM row to response DTO."""
    created_at = _as_utc(settings.created_at)
    updated_at = _as_utc(settings.updated_at)
    assert created_at is not None and updated_at is not None
    return ChannelSettingsSummaryResponse(
        language=settings.language,
        target_regions=list(settings.target_regions),
        timezone=settings.timezone,
        categories=list(settings.categories),
        custom_niches=list(settings.custom_niches),
        daily_target=settings.daily_target,
        daily_generation_limit=settings.daily_generation_limit,
        retention_hours=settings.retention_hours,
        min_duration_seconds=settings.min_duration_seconds,
        target_duration_seconds=settings.target_duration_seconds,
        max_duration_seconds=settings.max_duration_seconds,
        automation_mode=settings.automation_mode,
        auto_generate=settings.auto_generate,
        auto_publish=settings.auto_publish,
        require_manual_review=settings.require_manual_review,
        schedule_optimization_enabled=settings.schedule_optimization_enabled,
        content_preferences=dict(settings.content_preferences),
        media_preferences=dict(settings.media_preferences),
        version=settings.version,
        created_at=created_at,
        updated_at=updated_at,
    )


def _is_verified_connected_destination(account: SocialAccount) -> bool:
    """Return True strictly when a destination is active with verified server-side credentials."""
    return bool(
        account.status == SocialAccountStatus.ACTIVE.value
        and account.credential_ref
        and account.credential_ref.strip()
        and account.external_account_id
        and account.external_account_id.strip()
    )


def serialize_channel_destination(
    account: SocialAccount,
) -> ChannelDestinationResponse:
    """Serialize ``SocialAccount`` to a redacted DTO (never exposing ``credential_ref``)."""
    created_at = _as_utc(account.created_at)
    updated_at = _as_utc(account.updated_at)
    assert created_at is not None and updated_at is not None
    oauth_connected = _is_verified_connected_destination(account)
    cfg = dict(account.platform_config) if isinstance(account.platform_config, dict) else {}
    publishing_eligible = bool(oauth_connected and cfg.get("auto_publish", False))
    return ChannelDestinationResponse(
        id=account.id,
        channel_id=account.channel_id,
        platform=account.platform,
        platform_label=get_platform_display_name(account.platform),
        display_name=account.display_name,
        external_handle=account.external_handle,
        external_account_id=account.external_account_id,
        status=account.status,
        oauth_connected=oauth_connected,
        publishing_eligible=publishing_eligible,
        can_publish_now=False,
        daily_publish_limit=account.daily_publish_limit,
        token_expires_at=_as_utc(account.token_expires_at),
        last_verified_at=_as_utc(account.last_verified_at),
        last_error_code=account.last_error_code,
        platform_config=cfg,
        version=account.version,
        created_at=created_at,
        updated_at=updated_at,
    )


def serialize_destination_disconnect(
    account: SocialAccount,
) -> DestinationDisconnectResponse:
    """Serialize local disconnect result without claiming external provider revocation."""
    base = serialize_channel_destination(account)
    return DestinationDisconnectResponse(
        **base.model_dump(),
        provider_disconnect_performed=False,
        disconnect_scope="local_configuration_only",
    )


def evaluate_execution_readiness(
    *,
    channel: Channel,
    settings: ChannelSettings,
    slots: list[ChannelScheduleSlot],
    social_accounts: list[SocialAccount],
) -> ExecutionReadinessResponse:
    """Evaluate the 5-gate publishing safety invariant honestly without claiming live workers."""
    channel_active = channel.status == ChannelStatus.ACTIVE.value
    automation_configured = bool(settings.auto_generate)
    auto_publish_configured = bool(
        settings.automation_mode == AutomationMode.FULL_AUTO.value
        and settings.auto_publish
        and not settings.require_manual_review
    )
    active_schedule_slots = sum(1 for s in slots if s.enabled)
    configured_destinations = sum(
        1
        for a in social_accounts
        if a.status
        not in {
            SocialAccountStatus.DISCONNECTED.value,
            SocialAccountStatus.REVOKED.value,
        }
    )
    pending_authorization_destinations = sum(
        1 for a in social_accounts if a.status == SocialAccountStatus.PENDING.value
    )
    connected_destinations = sum(
        1 for a in social_accounts if _is_verified_connected_destination(a)
    )
    publishing_eligible_destinations = sum(
        1
        for a in social_accounts
        if _is_verified_connected_destination(a)
        and isinstance(a.platform_config, dict)
        and bool(a.platform_config.get("auto_publish", False))
    )

    blocking_reasons: list[str] = []
    if channel.status == ChannelStatus.ARCHIVED.value:
        blocking_reasons.append("channel_archived")
    elif not channel_active:
        blocking_reasons.append("channel_not_active")
    if not automation_configured:
        blocking_reasons.append("auto_generate_disabled")
    if not auto_publish_configured:
        blocking_reasons.append("auto_publish_disabled_or_manual_review_required")
    if active_schedule_slots == 0:
        blocking_reasons.append("no_enabled_schedule_slots")
    if configured_destinations == 0:
        blocking_reasons.append("no_configured_destinations")
        blocking_reasons.append("no_connected_destinations")
    elif connected_destinations == 0:
        if pending_authorization_destinations > 0:
            blocking_reasons.append("destinations_pending_oauth_authorization")
        blocking_reasons.append("no_connected_destinations")
    elif publishing_eligible_destinations == 0:
        blocking_reasons.append("no_destination_auto_publish_enabled")
    if connected_destinations == 0:
        blocking_reasons.append("oauth_integrations_not_configured")
    # Milestone 04 is configuration-only; AI, scheduling, and publishing workers are not deployed.
    blocking_reasons.append("worker_pipeline_not_deployed")

    return ExecutionReadinessResponse(
        channel_active=channel_active,
        automation_configured=automation_configured,
        auto_publish_configured=auto_publish_configured,
        active_schedule_slots=active_schedule_slots,
        configured_destinations=configured_destinations,
        pending_authorization_destinations=pending_authorization_destinations,
        connected_destinations=connected_destinations,
        publishing_eligible_destinations=publishing_eligible_destinations,
        oauth_integrations_available=False,
        worker_pipeline_operational=False,
        can_auto_generate_now=False,
        can_auto_publish_now=False,
        blocking_reasons=blocking_reasons,
    )


def project_upcoming_schedule_slots(
    *,
    slots: list[ChannelScheduleSlot],
    timezone_name: str,
    now: datetime,
    max_results: int = MAX_SCHEDULE_PREVIEW_INSTANTS,
    channel_status: str = ChannelStatus.ACTIVE.value,
) -> list[ScheduledSlotPreviewResponse]:
    """Deterministically project upcoming enabled weekly slots into UTC across DST transitions.

    DST & Ambiguity Policy:
    - Non-existent spring-forward wall-clock times (e.g. ``America/New_York``
      ``02:30`` on spring-forward Sunday) shift forward to the next valid UTC
      instant (``fold=0``, ``dst_adjustment="spring_forward_shifted"``).
    - Ambiguous fall-back repeated wall-clock times (e.g. ``01:30`` on fall-back
      Sunday) resolve strictly to the first occurrence (``fold=0``,
      ``dst_adjustment="fall_back_first_occurrence"``) so a single slot never
      produces duplicate publications.
    - Identical projected UTC instants are deduplicated.
    - Archived channels or channels with no enabled slots always yield ``[]``.
    """
    if channel_status == ChannelStatus.ARCHIVED.value or max_results <= 0:
        return []
    enabled_slots = sorted(
        (s for s in slots if s.enabled),
        key=lambda s: (s.day_of_week, s.slot_time_local),
    )
    if not enabled_slots:
        return []

    now_utc = _as_utc(now)
    assert now_utc is not None
    tz = zoneinfo.ZoneInfo(timezone_name)
    now_local = now_utc.astimezone(tz)
    base_date = now_local.date()

    slots_by_weekday: dict[int, list[ChannelScheduleSlot]] = {}
    for slot in enabled_slots:
        slots_by_weekday.setdefault(slot.day_of_week, []).append(slot)

    candidates: list[ScheduledSlotPreviewResponse] = []
    # Scan up to 15 local days so even a single weekly slot yields >= 1 occurrence
    # and up to 7 slots across multiple weeks are cleanly bounded.
    max_scan_days = max(15, 7 * ((max_results // len(enabled_slots)) + 2))
    for day_offset in range(0, max_scan_days):
        target_date = base_date + timedelta(days=day_offset)
        day_slots = slots_by_weekday.get(target_date.weekday())
        if not day_slots:
            continue
        for slot in day_slots:
            naive_local = datetime(
                target_date.year,
                target_date.month,
                target_date.day,
                slot.slot_time_local.hour,
                slot.slot_time_local.minute,
            )
            dt_fold0 = naive_local.replace(tzinfo=tz, fold=0)
            dt_fold1 = naive_local.replace(tzinfo=tz, fold=1)
            utc_instant = dt_fold0.astimezone(UTC)
            resolved_local = utc_instant.astimezone(tz)

            if resolved_local.replace(tzinfo=None) != naive_local:
                dst_adj: DstAdjustmentLiteral = "spring_forward_shifted"
            elif dt_fold0.utcoffset() != dt_fold1.utcoffset():
                dst_adj = "fall_back_first_occurrence"
            else:
                dst_adj = "none"

            if utc_instant <= now_utc:
                continue

            candidates.append(
                ScheduledSlotPreviewResponse(
                    day_of_week=slot.day_of_week,
                    slot_time_local=format_local_time_hhmm(slot.slot_time_local),
                    scheduled_utc=utc_instant,
                    local_resolved_iso=resolved_local.isoformat(),
                    dst_adjustment=dst_adj,
                )
            )

    candidates.sort(key=lambda item: (item.scheduled_utc, item.day_of_week, item.slot_time_local))
    deduped: list[ScheduledSlotPreviewResponse] = []
    seen_utc: set[datetime] = set()
    for item in candidates:
        if item.scheduled_utc in seen_utc:
            continue
        seen_utc.add(item.scheduled_utc)
        deduped.append(item)
        if len(deduped) >= max_results:
            break
    return deduped


def serialize_channel_settings_response(
    settings: ChannelSettings,
    *,
    channel: Channel | None = None,
    slots: list[ChannelScheduleSlot] | None = None,
    social_accounts: list[SocialAccount] | None = None,
) -> ChannelSettingsResponse:
    """Serialize ``ChannelSettings`` ORM row with ``channel_id`` and execution readiness."""
    summary = serialize_channel_settings(settings)
    resolved_channel = channel if channel is not None else settings.channel
    resolved_slots = (
        list(slots)
        if slots is not None
        else list(resolved_channel.schedule_slots)
        if resolved_channel is not None
        else []
    )
    resolved_accounts = (
        list(social_accounts)
        if social_accounts is not None
        else list(resolved_channel.social_accounts)
        if resolved_channel is not None
        else []
    )
    assert resolved_channel is not None
    readiness = evaluate_execution_readiness(
        channel=resolved_channel,
        settings=settings,
        slots=resolved_slots,
        social_accounts=resolved_accounts,
    )
    return ChannelSettingsResponse(
        channel_id=settings.channel_id,
        execution_readiness=readiness,
        **summary.model_dump(),
    )


def serialize_channel_schedule_response(
    *,
    channel: Channel,
    settings: ChannelSettings,
    slots: list[ChannelScheduleSlot],
    social_accounts: list[SocialAccount],
    now: datetime,
) -> ChannelScheduleResponse:
    """Serialize weekly schedule slots, deterministic UTC previews, and execution readiness."""
    ordered_slots = sorted(
        slots,
        key=lambda s: (s.day_of_week, s.slot_time_local, str(s.id)),
    )
    slot_dtos = []
    for s in ordered_slots:
        s_created = _as_utc(s.created_at)
        s_updated = _as_utc(s.updated_at)
        assert s_created is not None and s_updated is not None
        slot_dtos.append(
            ScheduleSlotResponse(
                id=s.id,
                day_of_week=s.day_of_week,
                slot_time_local=format_local_time_hhmm(s.slot_time_local),
                enabled=s.enabled,
                source=(
                    ScheduleSlotSource.ANALYTICS_SUGGESTED.value
                    if s.source == ScheduleSlotSource.ANALYTICS_SUGGESTED.value
                    else ScheduleSlotSource.MANUAL.value
                ),
                created_at=s_created,
                updated_at=s_updated,
            )
        )

    previews = project_upcoming_schedule_slots(
        slots=ordered_slots,
        timezone_name=settings.timezone,
        now=now,
        channel_status=channel.status,
    )
    readiness = evaluate_execution_readiness(
        channel=channel,
        settings=settings,
        slots=ordered_slots,
        social_accounts=social_accounts,
    )
    updated_at = _as_utc(settings.updated_at)
    assert updated_at is not None
    return ChannelScheduleResponse(
        channel_id=channel.id,
        timezone=settings.timezone,
        daily_target=settings.daily_target,
        daily_generation_limit=settings.daily_generation_limit,
        quota_timezone_boundary=QUOTA_TIMEZONE_BOUNDARY,
        schedule_optimization_enabled=settings.schedule_optimization_enabled,
        version=settings.version,
        slots=slot_dtos,
        next_scheduled_utc=[p.scheduled_utc for p in previews],
        next_scheduled_previews=previews,
        execution_readiness=readiness,
        updated_at=updated_at,
    )


def build_niche_catalog_response() -> NicheCatalogResponse:
    """Return the versioned predefined content niche metadata catalog."""
    catalog_slugs = {item["slug"] for item in PREDEFINED_NICHE_CATALOG}
    assert catalog_slugs == PREDEFINED_NICHES
    return NicheCatalogResponse(
        niches=[
            NicheMetadataItemResponse(
                slug=item["slug"],
                label=item["label"],
                description=item["description"],
                predefined=True,
            )
            for item in PREDEFINED_NICHE_CATALOG
        ],
        custom_niches_supported=True,
        max_channel_niches=MAX_CHANNEL_NICHES,
        max_custom_niches=MAX_CUSTOM_NICHES,
    )


def serialize_channel_detail(channel: Channel) -> ChannelDetailResponse:
    """Serialize ``Channel`` with settings and redacted destination summaries."""
    created_at = _as_utc(channel.created_at)
    updated_at = _as_utc(channel.updated_at)
    assert created_at is not None and updated_at is not None
    destinations = [
        ChannelDestinationBriefResponse(
            id=acct.id,
            platform=acct.platform,
            display_name=acct.display_name,
            external_handle=acct.external_handle,
            status=acct.status,
            oauth_connected=_is_verified_connected_destination(acct),
            daily_publish_limit=acct.daily_publish_limit,
            version=acct.version,
        )
        for acct in sorted(
            channel.social_accounts,
            key=lambda a: (a.platform, _as_utc(a.created_at) or created_at, str(a.id)),
        )
    ]
    return ChannelDetailResponse(
        id=channel.id,
        slug=channel.slug,
        display_name=channel.display_name,
        description=channel.description,
        status=channel.status,
        branding_config=dict(channel.branding_config),
        version=channel.version,
        activated_at=_as_utc(channel.activated_at),
        paused_at=_as_utc(channel.paused_at),
        archived_at=_as_utc(channel.archived_at),
        created_at=created_at,
        updated_at=updated_at,
        settings=(
            serialize_channel_settings(channel.settings)
            if channel.settings is not None
            else None
        ),
        destinations=destinations,
    )


def serialize_channel_list_item(channel: Channel) -> ChannelListItemResponse:
    """Serialize ``Channel`` ORM row to compact list item DTO."""
    settings = channel.settings
    created_at = _as_utc(channel.created_at)
    updated_at = _as_utc(channel.updated_at)
    assert created_at is not None and updated_at is not None
    return ChannelListItemResponse(
        id=channel.id,
        slug=channel.slug,
        display_name=channel.display_name,
        description=channel.description,
        status=channel.status,
        version=channel.version,
        categories=list(settings.categories) if settings is not None else [],
        language=settings.language if settings is not None else "en",
        target_regions=list(settings.target_regions) if settings is not None else ["US"],
        timezone=settings.timezone if settings is not None else "UTC",
        daily_target=settings.daily_target if settings is not None else 2,
        automation_mode=(
            settings.automation_mode if settings is not None else "manual"
        ),
        auto_publish=settings.auto_publish if settings is not None else False,
        destination_summary=build_destination_summary(list(channel.social_accounts)),
        activated_at=_as_utc(channel.activated_at),
        paused_at=_as_utc(channel.paused_at),
        archived_at=_as_utc(channel.archived_at),
        created_at=created_at,
        updated_at=updated_at,
    )


def parse_status_filter(raw_status: str | None) -> tuple[str, ...] | None:
    """Parse optional comma-separated lifecycle status query parameter."""
    if raw_status is None or not raw_status.strip():
        return None
    allowed = {s.value for s in ChannelStatus}
    parsed: list[str] = []
    seen: set[str] = set()
    for part in raw_status.split(","):
        cleaned = part.strip().lower()
        if not cleaned:
            continue
        if cleaned not in allowed:
            raise ValueError(
                f"Invalid channel status filter '{cleaned}'. "
                f"Allowed values: {', '.join(sorted(allowed))}."
            )
        if cleaned not in seen:
            seen.add(cleaned)
            parsed.append(cleaned)
    return tuple(parsed) if parsed else None
