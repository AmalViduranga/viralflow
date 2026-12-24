"""Extensible publishing platform registry, allowlisted config schemas, and adapter foundation.

Milestone 04 (VF-032) pre-OAuth design:
- Supports initial short-form publishing platforms:
  - ``youtube`` — YouTube Shorts
  - ``facebook`` — Facebook Reels
- New platforms can be onboarded by registering an entry in ``PLATFORM_REGISTRY``
  without modifying channel schemas, routes, or database migrations (the
  ``social_accounts.platform`` column already validates lowercase slugs).
- Every platform configuration schema uses ``extra="forbid"`` and
  ``hide_input_in_errors=True`` so OAuth tokens, refresh tokens, client secrets,
  API keys, and ``credential_ref`` values are strictly rejected and never echoed.
- Provider adapters expose a clean interface for future official YouTube Data API
  and Meta Graph API OAuth integrations without storing credentials or making
  external network requests in Milestone 04.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.models.social_account import SocialPlatform

DESTINATION_DAILY_PUBLISH_LIMIT_MIN = 1
DESTINATION_DAILY_PUBLISH_LIMIT_MAX = 10
DESTINATION_DEFAULT_DAILY_PUBLISH_LIMIT = 2
MAX_PLATFORM_CONFIG_JSON_BYTES = 2048

YouTubePrivacyLiteral = Literal["private", "unlisted", "public"]
FacebookPrivacyLiteral = Literal["private", "public"]
YouTubeCategoryIdLiteral = Literal["22", "23", "24", "27", "28"]


def _reject_bool_int(value: Any, *, field_name: str) -> Any:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer, not a boolean.")
    return value


def _reject_non_bool(value: Any, *, field_name: str) -> Any:
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a boolean.")
    return value


class BasePlatformConfigInput(BaseModel):
    """Allowlisted non-secret publishing preferences shared across platforms."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    schema_version: Literal[1] = 1
    auto_publish: bool | None = None
    daily_publish_limit: int | None = Field(
        default=None,
        ge=DESTINATION_DAILY_PUBLISH_LIMIT_MIN,
        le=DESTINATION_DAILY_PUBLISH_LIMIT_MAX,
    )

    @field_validator("auto_publish", mode="before")
    @classmethod
    def _validate_auto_publish_bool(cls, value: Any) -> Any:
        if value is None:
            return None
        return _reject_non_bool(value, field_name="auto_publish")

    @field_validator("daily_publish_limit", mode="before")
    @classmethod
    def _validate_limit_int(cls, value: Any) -> Any:
        if value is None:
            return None
        return _reject_bool_int(value, field_name="daily_publish_limit")


class YouTubePlatformConfigInput(BasePlatformConfigInput):
    """Allowlisted non-secret publishing preferences for YouTube Shorts."""

    default_privacy: YouTubePrivacyLiteral | None = None
    made_for_kids: bool | None = None
    notify_subscribers: bool | None = None
    allow_comments: bool | None = None
    default_category_id: YouTubeCategoryIdLiteral | None = None

    @field_validator(
        "made_for_kids",
        "notify_subscribers",
        "allow_comments",
        mode="before",
    )
    @classmethod
    def _validate_youtube_bools(cls, value: Any, info: Any) -> Any:
        if value is None:
            return None
        return _reject_non_bool(value, field_name=str(info.field_name))


class FacebookPlatformConfigInput(BasePlatformConfigInput):
    """Allowlisted non-secret publishing preferences for Facebook Reels."""

    default_privacy: FacebookPrivacyLiteral | None = None
    allow_comments: bool | None = None
    allow_remix: bool | None = None
    crosspost_to_feed: bool | None = None

    @field_validator(
        "allow_comments",
        "allow_remix",
        "crosspost_to_feed",
        mode="before",
    )
    @classmethod
    def _validate_facebook_bools(cls, value: Any, info: Any) -> Any:
        if value is None:
            return None
        return _reject_non_bool(value, field_name=str(info.field_name))


class PublishingPlatformAdapter(Protocol):
    """Future provider-adapter contract for official platform OAuth & publishing."""

    @property
    def platform_slug(self) -> str: ...

    def is_oauth_configured(self) -> bool: ...

    def build_default_config(self, *, daily_publish_limit: int) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class PreOAuthPlatformAdapter:
    """Milestone 04 placeholder adapter explicitly reporting OAuth unavailable."""

    platform_slug: str
    default_privacy: str = "private"

    def is_oauth_configured(self) -> bool:
        return False

    def build_default_config(self, *, daily_publish_limit: int) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "auto_publish": False,
            "default_privacy": self.default_privacy,
            "daily_publish_limit": daily_publish_limit,
        }


@dataclass(frozen=True, slots=True)
class PlatformDefinition:
    """Registry descriptor defining validation and adapter boundaries for one platform."""

    slug: str
    display_name: str
    config_model: type[BasePlatformConfigInput]
    adapter: PublishingPlatformAdapter
    default_privacy: str = "private"
    default_daily_publish_limit: int = DESTINATION_DEFAULT_DAILY_PUBLISH_LIMIT
    max_daily_publish_limit: int = DESTINATION_DAILY_PUBLISH_LIMIT_MAX
    oauth_integration_available: bool = False


PLATFORM_REGISTRY: dict[str, PlatformDefinition] = {
    SocialPlatform.YOUTUBE.value: PlatformDefinition(
        slug=SocialPlatform.YOUTUBE.value,
        display_name="YouTube Shorts",
        config_model=YouTubePlatformConfigInput,
        adapter=PreOAuthPlatformAdapter(
            platform_slug=SocialPlatform.YOUTUBE.value,
            default_privacy="private",
        ),
        default_privacy="private",
    ),
    SocialPlatform.FACEBOOK.value: PlatformDefinition(
        slug=SocialPlatform.FACEBOOK.value,
        display_name="Facebook Reels",
        config_model=FacebookPlatformConfigInput,
        adapter=PreOAuthPlatformAdapter(
            platform_slug=SocialPlatform.FACEBOOK.value,
            default_privacy="private",
        ),
        default_privacy="private",
    ),
}


def normalize_and_resolve_platform(raw_platform: str) -> PlatformDefinition:
    """Normalize a platform slug and resolve it against the enabled platform registry."""
    if not isinstance(raw_platform, str):
        raise ValueError("platform must be a string.")
    normalized = raw_platform.strip().lower()
    definition = PLATFORM_REGISTRY.get(normalized)
    if definition is None:
        supported = ", ".join(sorted(PLATFORM_REGISTRY.keys()))
        raise ValueError(
            f"Unsupported platform '{normalized}'. Supported platforms: {supported}."
        )
    return definition


def get_platform_display_name(platform_slug: str) -> str:
    """Return human-readable platform label for registered or legacy platform slugs."""
    definition = PLATFORM_REGISTRY.get(platform_slug)
    return definition.display_name if definition is not None else platform_slug


def _enforce_platform_config_size(stored: dict[str, Any]) -> None:
    encoded = json.dumps(stored, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_PLATFORM_CONFIG_JSON_BYTES:
        raise ValueError(
            f"platform_config exceeds maximum size of {MAX_PLATFORM_CONFIG_JSON_BYTES} bytes."
        )


def validate_and_merge_platform_config(
    *,
    platform_slug: str,
    existing_config: dict[str, Any] | None,
    patch_config: dict[str, Any] | None,
    top_level_daily_publish_limit: int | None = None,
    existing_daily_publish_limit: int | None = None,
) -> tuple[dict[str, Any], int]:
    """Validate allowlisted ``platform_config`` against its platform schema and sync limits.

    Rejects unknown/secret keys (``extra="forbid"``), preserves unrelated valid
    stored preferences on partial updates, keeps ``daily_publish_limit``
    synchronized between the relational column and JSONB config, and enforces
    safe defaults (``auto_publish=False``, ``default_privacy="private"``).
    """
    definition = normalize_and_resolve_platform(platform_slug)
    model_cls = definition.config_model

    if patch_config is not None:
        if not isinstance(patch_config, dict):
            raise ValueError("platform_config must be a JSON object.")
        try:
            validated_patch = model_cls.model_validate(patch_config)
        except ValidationError as exc:
            first_err = exc.errors()[0]
            loc = ".".join(str(part) for part in first_err.get("loc", ()))
            msg = first_err.get("msg", "Invalid platform_config.")
            raise ValueError(f"platform_config.{loc}: {msg}" if loc else msg) from None
        patch_fields = validated_patch.model_fields_set
        patch_dump = validated_patch.model_dump()
        for non_nullable in (
            "auto_publish",
            "default_privacy",
            "daily_publish_limit",
            "made_for_kids",
            "notify_subscribers",
            "allow_comments",
            "allow_remix",
            "crosspost_to_feed",
        ):
            if non_nullable in patch_fields and patch_dump.get(non_nullable) is None:
                raise ValueError(f"platform_config.{non_nullable} cannot be null.")
    else:
        patch_fields = set()
        patch_dump = {}

    patch_limit = (
        patch_dump.get("daily_publish_limit")
        if "daily_publish_limit" in patch_fields
        else None
    )
    if (
        top_level_daily_publish_limit is not None
        and patch_limit is not None
        and top_level_daily_publish_limit != patch_limit
    ):
        raise ValueError(
            "daily_publish_limit and platform_config.daily_publish_limit must match when both are provided."
        )

    effective_limit = (
        top_level_daily_publish_limit
        if top_level_daily_publish_limit is not None
        else patch_limit
        if patch_limit is not None
        else existing_daily_publish_limit
        if existing_daily_publish_limit is not None
        else definition.default_daily_publish_limit
    )
    if not (
        DESTINATION_DAILY_PUBLISH_LIMIT_MIN
        <= effective_limit
        <= definition.max_daily_publish_limit
    ):
        raise ValueError(
            f"daily_publish_limit must be between {DESTINATION_DAILY_PUBLISH_LIMIT_MIN} "
            f"and {definition.max_daily_publish_limit}."
        )

    merged: dict[str, Any] = definition.adapter.build_default_config(
        daily_publish_limit=effective_limit
    )
    if isinstance(existing_config, dict):
        for k, v in existing_config.items():
            if k in model_cls.model_fields and v is not None:
                merged[k] = v

    for field_name in patch_fields:
        if field_name == "schema_version":
            continue
        val = patch_dump[field_name]
        if val is None:
            merged.pop(field_name, None)
        else:
            merged[field_name] = val

    merged["schema_version"] = 1
    merged["daily_publish_limit"] = effective_limit
    if "auto_publish" not in merged:
        merged["auto_publish"] = False
    if "default_privacy" not in merged:
        merged["default_privacy"] = definition.default_privacy

    try:
        validated_final = model_cls.model_validate(merged)
    except ValidationError as exc:
        first_msg = exc.errors()[0].get("msg", "Invalid platform_config.")
        raise ValueError(first_msg) from None

    stored = validated_final.model_dump(exclude_none=True)
    stored["schema_version"] = 1
    _enforce_platform_config_size(stored)
    return stored, effective_limit
