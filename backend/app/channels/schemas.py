"""Strict Pydantic v2 request and response schemas for /api/v1/channels."""

from __future__ import annotations

from datetime import UTC, datetime
import json
import math
import re
from typing import Any, Literal
import uuid
import zoneinfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.models.channel import Channel, ChannelStatus, normalize_channel_slug
from app.models.channel_settings import (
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
_VALID_TIMEZONES: frozenset[str] = frozenset(zoneinfo.available_timezones())

DEFAULT_INITIAL_CATEGORIES: tuple[str, ...] = ("comedy_memes",)

SHORTS_MIN_DURATION_SECONDS = 15
SHORTS_MAX_DURATION_SECONDS = 60
MAX_TOPIC_PREFERENCES = 20
MAX_EXCLUDED_TOPICS = 30
TOPIC_ITEM_MIN_LENGTH = 2
TOPIC_ITEM_MAX_LENGTH = 60
CTA_TEMPLATE_MAX_LENGTH = 140
MAX_PREFERENCES_JSON_BYTES = 4096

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
    """Strict partial-update payload for ``PATCH /api/v1/channels/{channel_id}/settings`` (VF-030).

    Accepts audience, content niche/editorial preferences, duration bounds, and
    provider-independent media preferences only. Rejects unknown, protected,
    provider-specific, and VF-031 scheduling/automation fields via ``extra="forbid"``.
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

    @field_validator(
        "version",
        "min_duration_seconds",
        "target_duration_seconds",
        "max_duration_seconds",
        mode="before",
    )
    @classmethod
    def _check_int_not_bool(cls, value: Any, info: Any) -> Any:
        if value is None:
            return None
        return _reject_bool_int(value, field_name=str(info.field_name))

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

        if self.categories is not None and self.custom_niches is not None:
            norm_cats, norm_custom = normalize_and_validate_channel_niches(
                self.categories,
                [item.model_dump() for item in self.custom_niches],
            )
            self.categories = norm_cats
            self.custom_niches = [CustomNicheInput(**item) for item in norm_custom]

        return self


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


class ChannelSettingsResponse(ChannelSettingsSummaryResponse):
    """Response payload for ``GET`` and ``PATCH /api/v1/channels/{channel_id}/settings``."""

    channel_id: uuid.UUID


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


def serialize_channel_settings_response(
    settings: ChannelSettings,
) -> ChannelSettingsResponse:
    """Serialize ``ChannelSettings`` ORM row with ``channel_id`` for settings routes."""
    summary = serialize_channel_settings(settings)
    return ChannelSettingsResponse(
        channel_id=settings.channel_id,
        **summary.model_dump(),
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
            oauth_connected=(
                acct.status == SocialAccountStatus.ACTIVE.value
                and bool(acct.credential_ref)
            ),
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
