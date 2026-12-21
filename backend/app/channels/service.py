"""Transactional domain service for ViralFlow channel CRUD and lifecycle APIs.

Design & consistency invariants:
- Callers (FastAPI routes) own database transactions (commit/rollback) so
  channel mutations, sanitized ``audit_logs`` writes, and successful session
  activity refreshes commit atomically or roll back completely.
- Every query and mutation scopes strictly by ``channels.owner_id == owner_id``;
  missing or foreign channels raise ``ChannelNotFoundError`` (HTTP 404).
- Mutations acquire row-level locks in consistent order (``channels`` first,
  then ``channel_settings`` when required), revalidate ownership/state, and
  enforce optimistic ``version`` checks (HTTP 409 ``version_conflict``).
- Never performs permanent deletes, never auto-creates ``social_accounts``,
  and never auto-enables publishing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
import uuid

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from app.channels.exceptions import (
    ChannelArchivedError,
    ChannelInvalidTransitionError,
    ChannelNotFoundError,
    ChannelSlugConflictError,
    ChannelSlugImmutableError,
    ChannelStorageUnavailableError,
    ChannelValidationError,
    ChannelVersionConflictError,
    DuplicateScheduleSlotError,
)
from app.channels.schemas import (
    ChannelLifecycleActionRequest,
    CreateChannelRequest,
    DEFAULT_SHORTS_DURATION_POLICY,
    MAX_SLOTS_PER_DAY,
    ReplaceChannelScheduleRequest,
    UpdateChannelRequest,
    UpdateChannelSettingsRequest,
    merge_content_preferences,
    merge_media_preferences,
    parse_local_time_hhmm,
    validate_automation_combination,
    validate_daily_quotas,
)
from app.models.audit_log import AuditLog
from app.models.channel import Channel, ChannelStatus
from app.models.channel_schedule_slot import ChannelScheduleSlot, ScheduleSlotSource
from app.models.channel_settings import (
    AutomationMode,
    ChannelSettings,
    normalize_and_validate_channel_niches,
    normalize_niche_slug,
)
from app.models.social_account import SocialAccount

LifecycleAction = Literal["activate", "pause", "resume", "archive", "reactivate"]

# Explicit allowed transition matrix:
# action -> (allowed_source_statuses, target_status, audit_action)
ALLOWED_LIFECYCLE_TRANSITIONS: dict[
    LifecycleAction, tuple[frozenset[str], str, str]
] = {
    "activate": (
        frozenset({ChannelStatus.DRAFT.value}),
        ChannelStatus.ACTIVE.value,
        "channel.activated",
    ),
    "pause": (
        frozenset({ChannelStatus.ACTIVE.value}),
        ChannelStatus.PAUSED.value,
        "channel.paused",
    ),
    "resume": (
        frozenset({ChannelStatus.PAUSED.value}),
        ChannelStatus.ACTIVE.value,
        "channel.resumed",
    ),
    "archive": (
        frozenset(
            {
                ChannelStatus.DRAFT.value,
                ChannelStatus.ACTIVE.value,
                ChannelStatus.PAUSED.value,
            }
        ),
        ChannelStatus.ARCHIVED.value,
        "channel.archived",
    ),
    "reactivate": (
        frozenset({ChannelStatus.ARCHIVED.value}),
        ChannelStatus.PAUSED.value,
        "channel.reactivated",
    ),
}

DEFAULT_LIST_LIMIT = 20
MAX_LIST_LIMIT = 50


@dataclass(frozen=True, slots=True)
class ChannelListResult:
    """Paginated owner-scoped channel listing with status counts."""

    items: list[Channel]
    total: int
    limit: int
    offset: int
    counts_by_status: dict[str, int]


@dataclass(frozen=True, slots=True)
class ChannelScheduleState:
    """Owner-scoped channel, settings, schedule slots, and social accounts bundle."""

    channel: Channel
    settings: ChannelSettings
    slots: list[ChannelScheduleSlot]
    social_accounts: list[SocialAccount]


def _resolve_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Timestamp must be timezone-aware UTC.")
    return now.astimezone(UTC)


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _is_slug_unique_violation(exc: IntegrityError) -> bool:
    """Detect PostgreSQL (23505) or SQLite unique constraint violations on channel slug."""
    orig = exc.orig
    sqlstate = getattr(orig, "sqlstate", None)
    diag = getattr(orig, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None) if diag is not None else None
    if sqlstate == "23505" and constraint_name in {
        "uq_channels_slug",
        "ux_channels_slug_lower",
    }:
        return True
    err_text = str(orig).lower()
    return (
        "uq_channels_slug" in err_text
        or "ux_channels_slug_lower" in err_text
        or "unique constraint failed: channels.slug" in err_text
    )


def _load_channel_with_relations(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> Channel | None:
    return (
        db.execute(
            select(Channel)
            .where(Channel.owner_id == owner_id, Channel.id == channel_id)
            .options(
                selectinload(Channel.settings),
                selectinload(Channel.social_accounts),
            )
        )
        .scalar_one_or_none()
    )


def _lock_owned_channel(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> Channel:
    """Lock an owner-scoped channel row (consistent lock root for all mutations)."""
    try:
        channel = (
            db.execute(
                select(Channel)
                .where(Channel.owner_id == owner_id, Channel.id == channel_id)
                .with_for_update()
            )
            .scalar_one_or_none()
        )
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None

    if channel is None:
        raise ChannelNotFoundError()
    return channel


def _lock_channel_settings(
    db: Session,
    *,
    channel_id: uuid.UUID,
) -> ChannelSettings | None:
    """Lock 1:1 channel_settings row strictly AFTER locking its parent channel."""
    try:
        return (
            db.execute(
                select(ChannelSettings)
                .where(ChannelSettings.channel_id == channel_id)
                .with_for_update()
            )
            .scalar_one_or_none()
        )
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None


def create_channel(
    db: Session,
    *,
    owner_id: uuid.UUID,
    payload: CreateChannelRequest,
    now: datetime | None = None,
) -> Channel:
    """Atomically create a draft channel, safe default settings, and audit record."""
    current_time = _resolve_now(now)
    normalized_slug = payload.slug  # already normalized by schema

    try:
        existing_id = db.execute(
            select(Channel.id).where(func.lower(Channel.slug) == normalized_slug)
        ).scalar_one_or_none()
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None

    if existing_id is not None:
        raise ChannelSlugConflictError()

    channel_id = uuid.uuid4()
    branding_dict = (
        payload.branding_config.to_storage_dict()
        if payload.branding_config is not None
        else {}
    )
    channel = Channel(
        id=channel_id,
        owner_id=owner_id,
        slug=normalized_slug,
        display_name=payload.display_name,
        description=payload.description,
        branding_config=branding_dict,
        status=ChannelStatus.DRAFT.value,
        activated_at=None,
        paused_at=None,
        archived_at=None,
        version=1,
        created_at=current_time,
        updated_at=current_time,
    )
    settings = ChannelSettings(
        channel_id=channel_id,
        language=payload.language,
        target_regions=list(payload.target_regions),
        timezone=payload.timezone,
        categories=list(payload.categories),
        custom_niches=[
            item.model_dump(exclude_none=True) for item in payload.custom_niches
        ],
        daily_target=2,
        daily_generation_limit=3,
        time_windows=[],
        retention_hours=24,
        min_duration_seconds=20,
        target_duration_seconds=35,
        max_duration_seconds=55,
        automation_mode=AutomationMode.MANUAL.value,
        auto_generate=False,
        auto_publish=False,
        require_manual_review=True,
        schedule_optimization_enabled=False,
        content_preferences={},
        media_preferences={},
        version=1,
        created_at=current_time,
        updated_at=current_time,
    )
    audit = AuditLog(
        id=uuid.uuid4(),
        actor_id=owner_id,
        channel_id=channel_id,
        action="channel.created",
        entity_type="channel",
        entity_id=channel_id,
        details={
            "slug": normalized_slug,
            "status": ChannelStatus.DRAFT.value,
            "categories": list(payload.categories),
            "custom_niche_count": len(payload.custom_niches),
        },
        created_at=current_time,
    )

    try:
        with db.begin_nested():
            db.add(channel)
            db.flush()
            db.add(settings)
            db.add(audit)
            db.flush()
    except IntegrityError as exc:
        if _is_slug_unique_violation(exc):
            raise ChannelSlugConflictError() from None
        raise ChannelStorageUnavailableError() from None
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None

    # Populate relationships cleanly without issuing N+1 queries.
    loaded = _load_channel_with_relations(db, owner_id=owner_id, channel_id=channel_id)
    if loaded is None:
        raise ChannelStorageUnavailableError()
    return loaded


def list_channels(
    db: Session,
    *,
    owner_id: uuid.UUID,
    statuses: tuple[str, ...] | None = None,
    include_archived: bool = False,
    niche: str | None = None,
    search: str | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
    offset: int = 0,
) -> ChannelListResult:
    """List owner-scoped channels with bounded pagination, filtering, and status counts."""
    bounded_limit = max(1, min(limit, MAX_LIST_LIMIT))
    bounded_offset = max(0, offset)

    normalized_niche: str | None = None
    if niche is not None and niche.strip():
        try:
            normalized_niche = normalize_niche_slug(niche)
        except ValueError as exc:
            raise ChannelValidationError(str(exc)) from None

    try:
        # 1. Owner-scoped status counts across all channels (single lightweight grouped query).
        count_rows = db.execute(
            select(Channel.status, func.count(Channel.id))
            .where(Channel.owner_id == owner_id)
            .group_by(Channel.status)
        ).all()
        counts_by_status = {
            ChannelStatus.DRAFT.value: 0,
            ChannelStatus.ACTIVE.value: 0,
            ChannelStatus.PAUSED.value: 0,
            ChannelStatus.ARCHIVED.value: 0,
        }
        for st, cnt in count_rows:
            if st in counts_by_status:
                counts_by_status[st] = int(cnt)

        # 2. Build filtered owner-scoped query.
        base_stmt = select(Channel).where(Channel.owner_id == owner_id)
        if statuses is not None:
            base_stmt = base_stmt.where(Channel.status.in_(statuses))
        elif not include_archived:
            base_stmt = base_stmt.where(Channel.status != ChannelStatus.ARCHIVED.value)

        if search is not None and search.strip():
            pattern = f"%{_escape_like(search.strip())}%"
            base_stmt = base_stmt.where(
                or_(
                    Channel.display_name.ilike(pattern, escape="\\"),
                    Channel.slug.ilike(pattern, escape="\\"),
                )
            )

        dialect_name = db.bind.dialect.name if db.bind is not None else "postgresql"
        if normalized_niche is not None and dialect_name == "postgresql":
            base_stmt = base_stmt.join(
                ChannelSettings, ChannelSettings.channel_id == Channel.id
            ).where(ChannelSettings.categories.any(normalized_niche))

        if normalized_niche is not None and dialect_name != "postgresql":
            # Portable SQLite fallback for offline tests where ARRAY.any() is unavailable.
            all_rows = (
                db.execute(
                    base_stmt.options(
                        selectinload(Channel.settings),
                        selectinload(Channel.social_accounts),
                    ).order_by(Channel.created_at.desc(), Channel.id.desc())
                )
                .scalars()
                .all()
            )
            matched = [
                ch
                for ch in all_rows
                if ch.settings is not None and normalized_niche in ch.settings.categories
            ]
            total = len(matched)
            items = matched[bounded_offset : bounded_offset + bounded_limit]
        else:
            total = int(
                db.execute(
                    select(func.count()).select_from(base_stmt.subquery())
                ).scalar_one()
            )
            items = list(
                db.execute(
                    base_stmt.options(
                        selectinload(Channel.settings),
                        selectinload(Channel.social_accounts),
                    )
                    .order_by(Channel.created_at.desc(), Channel.id.desc())
                    .limit(bounded_limit)
                    .offset(bounded_offset)
                )
                .scalars()
                .all()
            )
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None

    return ChannelListResult(
        items=items,
        total=total,
        limit=bounded_limit,
        offset=bounded_offset,
        counts_by_status=counts_by_status,
    )


def get_channel_detail(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> Channel:
    """Fetch a single owner-scoped channel with settings and destinations."""
    try:
        channel = _load_channel_with_relations(
            db, owner_id=owner_id, channel_id=channel_id
        )
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None

    if channel is None:
        raise ChannelNotFoundError()
    return channel


def update_channel(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
    payload: UpdateChannelRequest,
    now: datetime | None = None,
) -> Channel:
    """Update editable channel identity/branding with row lock, version check, and audit."""
    current_time = _resolve_now(now)
    channel = _lock_owned_channel(db, owner_id=owner_id, channel_id=channel_id)

    if channel.status == ChannelStatus.ARCHIVED.value:
        raise ChannelArchivedError()
    if channel.version != payload.version:
        raise ChannelVersionConflictError()

    changed_fields: list[str] = []

    if "slug" in payload.model_fields_set and payload.slug is not None:
        if payload.slug != channel.slug:
            if (
                channel.status != ChannelStatus.DRAFT.value
                or channel.activated_at is not None
            ):
                raise ChannelSlugImmutableError()
            try:
                collision = db.execute(
                    select(Channel.id).where(
                        func.lower(Channel.slug) == payload.slug,
                        Channel.id != channel.id,
                    )
                ).scalar_one_or_none()
            except SQLAlchemyError:
                raise ChannelStorageUnavailableError() from None
            if collision is not None:
                raise ChannelSlugConflictError()
            channel.slug = payload.slug
            changed_fields.append("slug")

    if "display_name" in payload.model_fields_set and payload.display_name is not None:
        if payload.display_name != channel.display_name:
            channel.display_name = payload.display_name
            changed_fields.append("display_name")

    if "description" in payload.model_fields_set:
        if payload.description != channel.description:
            channel.description = payload.description
            changed_fields.append("description")

    if "branding_config" in payload.model_fields_set:
        new_branding = (
            payload.branding_config.to_storage_dict()
            if payload.branding_config is not None
            else {}
        )
        if new_branding != dict(channel.branding_config):
            channel.branding_config = new_branding
            changed_fields.append("branding_config")

    channel.version += 1
    channel.updated_at = current_time

    audit = AuditLog(
        id=uuid.uuid4(),
        actor_id=owner_id,
        channel_id=channel.id,
        action="channel.updated",
        entity_type="channel",
        entity_id=channel.id,
        details={
            "changed_fields": changed_fields,
            "version": channel.version,
        },
        created_at=current_time,
    )

    try:
        with db.begin_nested():
            db.add(audit)
            db.flush()
    except IntegrityError as exc:
        if _is_slug_unique_violation(exc):
            raise ChannelSlugConflictError() from None
        raise ChannelStorageUnavailableError() from None
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None

    loaded = _load_channel_with_relations(db, owner_id=owner_id, channel_id=channel.id)
    if loaded is None:
        raise ChannelStorageUnavailableError()
    return loaded


def _load_channel_with_schedule_and_accounts(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> Channel | None:
    return (
        db.execute(
            select(Channel)
            .where(Channel.owner_id == owner_id, Channel.id == channel_id)
            .options(
                selectinload(Channel.settings),
                selectinload(Channel.schedule_slots),
                selectinload(Channel.social_accounts),
            )
        )
        .scalar_one_or_none()
    )


def _lock_channel_schedule_slots(
    db: Session,
    *,
    channel_id: uuid.UUID,
) -> list[ChannelScheduleSlot]:
    """Lock channel_schedule_slots strictly AFTER locking channels and channel_settings."""
    try:
        return list(
            db.execute(
                select(ChannelScheduleSlot)
                .where(ChannelScheduleSlot.channel_id == channel_id)
                .order_by(
                    ChannelScheduleSlot.day_of_week.asc(),
                    ChannelScheduleSlot.slot_time_local.asc(),
                    ChannelScheduleSlot.id.asc(),
                )
                .with_for_update()
            )
            .scalars()
            .all()
        )
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None


def get_channel_settings(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> ChannelScheduleState:
    """Fetch owner-scoped settings and readiness context for a single channel (404 if missing or foreign)."""
    try:
        channel = _load_channel_with_schedule_and_accounts(
            db, owner_id=owner_id, channel_id=channel_id
        )
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None

    if channel is None or channel.settings is None:
        raise ChannelNotFoundError()
    return ChannelScheduleState(
        channel=channel,
        settings=channel.settings,
        slots=list(channel.schedule_slots),
        social_accounts=list(channel.social_accounts),
    )


def update_channel_settings(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
    payload: UpdateChannelSettingsRequest,
    now: datetime | None = None,
) -> ChannelScheduleState:
    """Update owner-scoped content, audience, media, and automation settings atomically (VF-030 & VF-031).

    Enforces:
    - Consistent lock ordering: ``channels`` row first, then ``channel_settings``.
    - Archived channels cannot be edited (409 ``channel_archived``).
    - Optimistic settings concurrency check (409 ``version_conflict``).
    - Strict automation safety combinations and channel-local daily quota bounds.
    - Preservation of unrelated settings and legacy ``time_windows``.
    - Sanitized ``channel.settings_updated`` audit logging in the same transaction.
    """
    current_time = _resolve_now(now)
    fields_set = payload.model_fields_set

    # Consistent lock ordering: channels first, then channel_settings.
    channel = _lock_owned_channel(db, owner_id=owner_id, channel_id=channel_id)

    if channel.status == ChannelStatus.ARCHIVED.value:
        raise ChannelArchivedError()

    settings = _lock_channel_settings(db, channel_id=channel.id)
    if settings is None:
        raise ChannelStorageUnavailableError()

    if settings.version != payload.version:
        raise ChannelVersionConflictError()

    # Validate merged categories + custom_niches together so partial updates cannot
    # leave dangling category slugs after removing a custom niche.
    eff_categories = (
        list(payload.categories)
        if "categories" in fields_set and payload.categories is not None
        else list(settings.categories)
    )
    eff_custom_niches = (
        [item.model_dump(exclude_none=True) for item in payload.custom_niches]
        if "custom_niches" in fields_set and payload.custom_niches is not None
        else [dict(item) for item in settings.custom_niches]
    )
    if "categories" in fields_set or "custom_niches" in fields_set:
        try:
            norm_categories, norm_custom_niches = normalize_and_validate_channel_niches(
                eff_categories, eff_custom_niches
            )
        except ValueError as exc:
            raise ChannelValidationError(str(exc)) from None
    else:
        norm_categories = eff_categories
        norm_custom_niches = eff_custom_niches

    # Validate effective Shorts/Reels duration ordering using centralized policy.
    eff_min = (
        payload.min_duration_seconds
        if "min_duration_seconds" in fields_set
        and payload.min_duration_seconds is not None
        else settings.min_duration_seconds
    )
    eff_target = (
        payload.target_duration_seconds
        if "target_duration_seconds" in fields_set
        and payload.target_duration_seconds is not None
        else settings.target_duration_seconds
    )
    eff_max = (
        payload.max_duration_seconds
        if "max_duration_seconds" in fields_set
        and payload.max_duration_seconds is not None
        else settings.max_duration_seconds
    )
    if (
        "min_duration_seconds" in fields_set
        or "target_duration_seconds" in fields_set
        or "max_duration_seconds" in fields_set
    ):
        try:
            DEFAULT_SHORTS_DURATION_POLICY.validate_bounds(eff_min, eff_target, eff_max)
        except ValueError as exc:
            raise ChannelValidationError(str(exc)) from None

    # Validate effective automation mode + safety flags whenever any automation field changes.
    automation_fields = {
        "automation_mode",
        "auto_generate",
        "auto_publish",
        "require_manual_review",
    }
    eff_mode = (
        payload.automation_mode
        if "automation_mode" in fields_set and payload.automation_mode is not None
        else settings.automation_mode
    )
    eff_auto_generate = (
        payload.auto_generate
        if "auto_generate" in fields_set and payload.auto_generate is not None
        else settings.auto_generate
    )
    eff_auto_publish = (
        payload.auto_publish
        if "auto_publish" in fields_set and payload.auto_publish is not None
        else settings.auto_publish
    )
    eff_manual_review = (
        payload.require_manual_review
        if "require_manual_review" in fields_set
        and payload.require_manual_review is not None
        else settings.require_manual_review
    )
    if fields_set & automation_fields:
        try:
            validate_automation_combination(
                automation_mode=eff_mode,
                auto_generate=eff_auto_generate,
                auto_publish=eff_auto_publish,
                require_manual_review=eff_manual_review,
            )
        except ValueError as exc:
            raise ChannelValidationError(str(exc)) from None

    # Validate effective channel-local daily quotas whenever quota fields change.
    eff_daily_target = (
        payload.daily_target
        if "daily_target" in fields_set and payload.daily_target is not None
        else settings.daily_target
    )
    eff_daily_gen_limit = (
        payload.daily_generation_limit
        if "daily_generation_limit" in fields_set
        and payload.daily_generation_limit is not None
        else settings.daily_generation_limit
    )
    if "daily_target" in fields_set or "daily_generation_limit" in fields_set:
        try:
            validate_daily_quotas(
                daily_target=eff_daily_target,
                daily_generation_limit=eff_daily_gen_limit,
            )
        except ValueError as exc:
            raise ChannelValidationError(str(exc)) from None

    # Validate and merge versioned JSONB preference dictionaries while preserving
    # unrelated keys already stored on the channel.
    new_content_prefs = dict(settings.content_preferences)
    if "content_preferences" in fields_set and payload.content_preferences is not None:
        try:
            new_content_prefs = merge_content_preferences(
                new_content_prefs, payload.content_preferences
            )
        except ValueError as exc:
            raise ChannelValidationError(str(exc)) from None

    new_media_prefs = dict(settings.media_preferences)
    if "media_preferences" in fields_set and payload.media_preferences is not None:
        try:
            new_media_prefs = merge_media_preferences(
                new_media_prefs, payload.media_preferences
            )
        except ValueError as exc:
            raise ChannelValidationError(str(exc)) from None

    changed_fields: list[str] = []

    if "language" in fields_set and payload.language is not None:
        if payload.language != settings.language:
            settings.language = payload.language
            changed_fields.append("language")

    if "target_regions" in fields_set and payload.target_regions is not None:
        if list(payload.target_regions) != list(settings.target_regions):
            settings.target_regions = list(payload.target_regions)
            changed_fields.append("target_regions")

    if "timezone" in fields_set and payload.timezone is not None:
        if payload.timezone != settings.timezone:
            settings.timezone = payload.timezone
            changed_fields.append("timezone")

    if "categories" in fields_set and norm_categories != list(settings.categories):
        settings.categories = list(norm_categories)
        changed_fields.append("categories")

    if "custom_niches" in fields_set and norm_custom_niches != list(
        settings.custom_niches
    ):
        settings.custom_niches = list(norm_custom_niches)
        changed_fields.append("custom_niches")

    if "min_duration_seconds" in fields_set and eff_min != settings.min_duration_seconds:
        settings.min_duration_seconds = eff_min
        changed_fields.append("min_duration_seconds")

    if (
        "target_duration_seconds" in fields_set
        and eff_target != settings.target_duration_seconds
    ):
        settings.target_duration_seconds = eff_target
        changed_fields.append("target_duration_seconds")

    if "max_duration_seconds" in fields_set and eff_max != settings.max_duration_seconds:
        settings.max_duration_seconds = eff_max
        changed_fields.append("max_duration_seconds")

    if "content_preferences" in fields_set and new_content_prefs != dict(
        settings.content_preferences
    ):
        settings.content_preferences = new_content_prefs
        changed_fields.append("content_preferences")

    if "media_preferences" in fields_set and new_media_prefs != dict(
        settings.media_preferences
    ):
        settings.media_preferences = new_media_prefs
        changed_fields.append("media_preferences")

    if "automation_mode" in fields_set and eff_mode != settings.automation_mode:
        settings.automation_mode = eff_mode
        changed_fields.append("automation_mode")

    if "auto_generate" in fields_set and eff_auto_generate != settings.auto_generate:
        settings.auto_generate = eff_auto_generate
        changed_fields.append("auto_generate")

    if "auto_publish" in fields_set and eff_auto_publish != settings.auto_publish:
        settings.auto_publish = eff_auto_publish
        changed_fields.append("auto_publish")

    if (
        "require_manual_review" in fields_set
        and eff_manual_review != settings.require_manual_review
    ):
        settings.require_manual_review = eff_manual_review
        changed_fields.append("require_manual_review")

    if "daily_target" in fields_set and eff_daily_target != settings.daily_target:
        settings.daily_target = eff_daily_target
        changed_fields.append("daily_target")

    if (
        "daily_generation_limit" in fields_set
        and eff_daily_gen_limit != settings.daily_generation_limit
    ):
        settings.daily_generation_limit = eff_daily_gen_limit
        changed_fields.append("daily_generation_limit")

    if (
        "schedule_optimization_enabled" in fields_set
        and payload.schedule_optimization_enabled is not None
        and payload.schedule_optimization_enabled
        != settings.schedule_optimization_enabled
    ):
        settings.schedule_optimization_enabled = payload.schedule_optimization_enabled
        changed_fields.append("schedule_optimization_enabled")

    settings.version += 1
    settings.updated_at = current_time

    audit = AuditLog(
        id=uuid.uuid4(),
        actor_id=owner_id,
        channel_id=channel.id,
        action="channel.settings_updated",
        entity_type="channel_settings",
        entity_id=channel.id,
        details={
            "changed_fields": changed_fields,
            "version": settings.version,
            "automation_mode": settings.automation_mode,
            "auto_publish": settings.auto_publish,
        },
        created_at=current_time,
    )

    try:
        db.add(audit)
        db.flush()
        slots = list(
            db.execute(
                select(ChannelScheduleSlot)
                .where(ChannelScheduleSlot.channel_id == channel.id)
                .order_by(
                    ChannelScheduleSlot.day_of_week.asc(),
                    ChannelScheduleSlot.slot_time_local.asc(),
                    ChannelScheduleSlot.id.asc(),
                )
            )
            .scalars()
            .all()
        )
        accounts = list(
            db.execute(
                select(SocialAccount).where(SocialAccount.channel_id == channel.id)
            )
            .scalars()
            .all()
        )
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None

    return ChannelScheduleState(
        channel=channel,
        settings=settings,
        slots=slots,
        social_accounts=accounts,
    )


def get_channel_schedule(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> ChannelScheduleState:
    """Fetch owner-scoped channel schedule slots, timezone/quota settings, and readiness."""
    return get_channel_settings(db, owner_id=owner_id, channel_id=channel_id)


def replace_channel_schedule(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
    payload: ReplaceChannelScheduleRequest,
    now: datetime | None = None,
) -> ChannelScheduleState:
    """Atomically replace weekly ``channel_schedule_slots`` under strict lock ordering.

    Invariants:
    - Consistent lock ordering: ``channels`` -> ``channel_settings`` -> ``channel_schedule_slots``.
    - Participates in optimistic concurrency via ``channel_settings.version`` (409 ``version_conflict``).
    - Archived channels cannot be modified (409 ``channel_archived``).
    - Rejects duplicate ``(day_of_week, slot_time_local)`` pairs (422 ``duplicate_schedule_slot``)
      and enforces at most ``MAX_SLOTS_PER_DAY`` (10) slots per weekday.
    - All client-supplied slots are stamped ``source='manual'`` server-side so
      clients can never impersonate ``analytics_suggested`` slots.
    - Preserves legacy ``channel_settings.time_windows`` untouched.
    - Writes a sanitized ``channel.schedule_updated`` audit record in the same transaction.
    """
    current_time = _resolve_now(now)

    # Lock order: 1. channels, 2. channel_settings, 3. channel_schedule_slots.
    channel = _lock_owned_channel(db, owner_id=owner_id, channel_id=channel_id)

    if channel.status == ChannelStatus.ARCHIVED.value:
        raise ChannelArchivedError()

    settings = _lock_channel_settings(db, channel_id=channel.id)
    if settings is None:
        raise ChannelStorageUnavailableError()

    if settings.version != payload.version:
        raise ChannelVersionConflictError()

    _lock_channel_schedule_slots(db, channel_id=channel.id)

    # Validate duplicate (day_of_week, slot_time_local) pairs and per-day slot cap.
    seen_pairs: set[tuple[int, str]] = set()
    per_day_counts: dict[int, int] = {}
    parsed_entries: list[tuple[int, object, bool]] = []
    for entry in payload.slots:
        pair = (entry.day_of_week, entry.slot_time_local)
        if pair in seen_pairs:
            raise DuplicateScheduleSlotError(
                f"Duplicate schedule slot for day_of_week={entry.day_of_week} at {entry.slot_time_local}."
            )
        seen_pairs.add(pair)
        per_day_counts[entry.day_of_week] = per_day_counts.get(entry.day_of_week, 0) + 1
        if per_day_counts[entry.day_of_week] > MAX_SLOTS_PER_DAY:
            raise ChannelValidationError(
                f"At most {MAX_SLOTS_PER_DAY} schedule slots are allowed per day of week."
            )
        parsed_entries.append(
            (entry.day_of_week, parse_local_time_hhmm(entry.slot_time_local), entry.enabled)
        )

    parsed_entries.sort(key=lambda item: (item[0], item[1]))

    new_slots = [
        ChannelScheduleSlot(
            id=uuid.uuid4(),
            channel_id=channel.id,
            day_of_week=day_of_week,
            slot_time_local=slot_time,  # type: ignore[arg-type]
            enabled=enabled,
            source=ScheduleSlotSource.MANUAL.value,
            created_at=current_time,
            updated_at=current_time,
        )
        for day_of_week, slot_time, enabled in parsed_entries
    ]

    if (
        "schedule_optimization_enabled" in payload.model_fields_set
        and payload.schedule_optimization_enabled is not None
    ):
        settings.schedule_optimization_enabled = payload.schedule_optimization_enabled

    settings.version += 1
    settings.updated_at = current_time

    enabled_count = sum(1 for s in new_slots if s.enabled)
    audit = AuditLog(
        id=uuid.uuid4(),
        actor_id=owner_id,
        channel_id=channel.id,
        action="channel.schedule_updated",
        entity_type="channel_schedule",
        entity_id=channel.id,
        details={
            "slot_count": len(new_slots),
            "enabled_slot_count": enabled_count,
            "schedule_optimization_enabled": settings.schedule_optimization_enabled,
            "version": settings.version,
        },
        created_at=current_time,
    )

    try:
        db.execute(
            delete(ChannelScheduleSlot).where(
                ChannelScheduleSlot.channel_id == channel.id
            )
        )
        db.flush()
        if new_slots:
            db.add_all(new_slots)
        db.add(audit)
        db.flush()
        accounts = list(
            db.execute(
                select(SocialAccount).where(SocialAccount.channel_id == channel.id)
            )
            .scalars()
            .all()
        )
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None

    return ChannelScheduleState(
        channel=channel,
        settings=settings,
        slots=new_slots,
        social_accounts=accounts,
    )


def transition_channel_lifecycle(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
    action: LifecycleAction,
    payload: ChannelLifecycleActionRequest,
    now: datetime | None = None,
) -> Channel:
    """Execute an explicit, locked, optimistic-versioned channel lifecycle transition."""
    current_time = _resolve_now(now)
    allowed_sources, target_status, audit_action = ALLOWED_LIFECYCLE_TRANSITIONS[action]

    # Consistent lock ordering: channels row first, then channel_settings row.
    channel = _lock_owned_channel(db, owner_id=owner_id, channel_id=channel_id)

    if channel.version != payload.version:
        raise ChannelVersionConflictError()

    previous_status = channel.status
    if previous_status not in allowed_sources:
        raise ChannelInvalidTransitionError(
            f"Cannot {action} channel while in '{previous_status}' status."
        )

    settings = _lock_channel_settings(db, channel_id=channel.id)

    if action == "activate":
        if settings is None or not settings.categories or settings.daily_target < 1:
            raise ChannelValidationError(
                "Channel settings must include at least one niche and a positive daily target before activation."
            )
        channel.status = target_status
        # Preserve original first-activation timestamp across future transitions.
        if channel.activated_at is None:
            channel.activated_at = current_time
        channel.paused_at = None
        channel.archived_at = None

    elif action == "pause":
        channel.status = target_status
        channel.paused_at = current_time

    elif action == "resume":
        if settings is None or not settings.categories or settings.daily_target < 1:
            raise ChannelValidationError(
                "Channel settings must include at least one niche and a positive daily target before activation."
            )
        channel.status = target_status
        # Set first activation timestamp if channel transitioned draft -> archive
        # -> reactivate -> resume without an earlier activation, while preserving
        # any existing first-activation timestamp.
        if channel.activated_at is None:
            channel.activated_at = current_time
        channel.paused_at = None

    elif action == "archive":
        channel.status = target_status
        channel.archived_at = current_time
        # Atomically disable automation on archive so archived channels can never run,
        # incrementing settings.version whenever automation settings actually change.
        if settings is not None:
            automation_changed = (
                settings.automation_mode != AutomationMode.MANUAL.value
                or settings.auto_generate
                or settings.auto_publish
                or not settings.require_manual_review
            )
            if automation_changed:
                settings.automation_mode = AutomationMode.MANUAL.value
                settings.auto_generate = False
                settings.auto_publish = False
                settings.require_manual_review = True
                settings.version += 1
                settings.updated_at = current_time

    elif action == "reactivate":
        # Always return to paused (never directly active) and never enable publishing.
        channel.status = target_status
        channel.paused_at = current_time
        channel.archived_at = None

    channel.version += 1
    channel.updated_at = current_time

    audit_details: dict[str, object] = {
        "from_status": previous_status,
        "to_status": channel.status,
        "version": channel.version,
    }
    if payload.reason is not None:
        audit_details["reason"] = payload.reason

    audit = AuditLog(
        id=uuid.uuid4(),
        actor_id=owner_id,
        channel_id=channel.id,
        action=audit_action,
        entity_type="channel",
        entity_id=channel.id,
        details=audit_details,
        created_at=current_time,
    )

    try:
        db.add(audit)
        db.flush()
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None

    loaded = _load_channel_with_relations(db, owner_id=owner_id, channel_id=channel.id)
    if loaded is None:
        raise ChannelStorageUnavailableError()
    return loaded


def _load_channel_with_schedule_and_accounts(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> Channel | None:
    return (
        db.execute(
            select(Channel)
            .where(Channel.owner_id == owner_id, Channel.id == channel_id)
            .options(
                selectinload(Channel.settings),
                selectinload(Channel.schedule_slots),
                selectinload(Channel.social_accounts),
            )
        )
        .scalar_one_or_none()
    )


def _lock_channel_schedule_slots(
    db: Session,
    *,
    channel_id: uuid.UUID,
) -> list[ChannelScheduleSlot]:
    """Lock channel_schedule_slots strictly AFTER locking channels and channel_settings."""
    try:
        return list(
            db.execute(
                select(ChannelScheduleSlot)
                .where(ChannelScheduleSlot.channel_id == channel_id)
                .order_by(
                    ChannelScheduleSlot.day_of_week.asc(),
                    ChannelScheduleSlot.slot_time_local.asc(),
                    ChannelScheduleSlot.id.asc(),
                )
                .with_for_update()
            )
            .scalars()
            .all()
        )
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None


def get_channel_settings(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> ChannelScheduleState:
    """Fetch owner-scoped settings and readiness context for a single channel (404 if missing or foreign)."""
    try:
        channel = _load_channel_with_schedule_and_accounts(
            db, owner_id=owner_id, channel_id=channel_id
        )
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None

    if channel is None or channel.settings is None:
        raise ChannelNotFoundError()
    return ChannelScheduleState(
        channel=channel,
        settings=channel.settings,
        slots=list(channel.schedule_slots),
        social_accounts=list(channel.social_accounts),
    )


def update_channel_settings(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
    payload: UpdateChannelSettingsRequest,
    now: datetime | None = None,
) -> ChannelScheduleState:
    """Update owner-scoped content, audience, media, and automation settings atomically (VF-030 & VF-031).

    Enforces:
    - Consistent lock ordering: ``channels`` row first, then ``channel_settings``.
    - Archived channels cannot be edited (409 ``channel_archived``).
    - Optimistic settings concurrency check (409 ``version_conflict``).
    - Strict automation safety combinations and channel-local daily quota bounds.
    - Preservation of unrelated settings and legacy ``time_windows``.
    - Sanitized ``channel.settings_updated`` audit logging in the same transaction.
    """
    current_time = _resolve_now(now)
    fields_set = payload.model_fields_set

    # Consistent lock ordering: channels first, then channel_settings.
    channel = _lock_owned_channel(db, owner_id=owner_id, channel_id=channel_id)

    if channel.status == ChannelStatus.ARCHIVED.value:
        raise ChannelArchivedError()

    settings = _lock_channel_settings(db, channel_id=channel.id)
    if settings is None:
        raise ChannelStorageUnavailableError()

    if settings.version != payload.version:
        raise ChannelVersionConflictError()

    # Validate merged categories + custom_niches together so partial updates cannot
    # leave dangling category slugs after removing a custom niche.
    eff_categories = (
        list(payload.categories)
        if "categories" in fields_set and payload.categories is not None
        else list(settings.categories)
    )
    eff_custom_niches = (
        [item.model_dump(exclude_none=True) for item in payload.custom_niches]
        if "custom_niches" in fields_set and payload.custom_niches is not None
        else [dict(item) for item in settings.custom_niches]
    )
    if "categories" in fields_set or "custom_niches" in fields_set:
        try:
            norm_categories, norm_custom_niches = normalize_and_validate_channel_niches(
                eff_categories, eff_custom_niches
            )
        except ValueError as exc:
            raise ChannelValidationError(str(exc)) from None
    else:
        norm_categories = eff_categories
        norm_custom_niches = eff_custom_niches

    # Validate effective Shorts/Reels duration ordering using centralized policy.
    eff_min = (
        payload.min_duration_seconds
        if "min_duration_seconds" in fields_set
        and payload.min_duration_seconds is not None
        else settings.min_duration_seconds
    )
    eff_target = (
        payload.target_duration_seconds
        if "target_duration_seconds" in fields_set
        and payload.target_duration_seconds is not None
        else settings.target_duration_seconds
    )
    eff_max = (
        payload.max_duration_seconds
        if "max_duration_seconds" in fields_set
        and payload.max_duration_seconds is not None
        else settings.max_duration_seconds
    )
    if (
        "min_duration_seconds" in fields_set
        or "target_duration_seconds" in fields_set
        or "max_duration_seconds" in fields_set
    ):
        try:
            DEFAULT_SHORTS_DURATION_POLICY.validate_bounds(eff_min, eff_target, eff_max)
        except ValueError as exc:
            raise ChannelValidationError(str(exc)) from None

    # Validate effective automation mode + safety flags whenever any automation field changes.
    automation_fields = {
        "automation_mode",
        "auto_generate",
        "auto_publish",
        "require_manual_review",
    }
    eff_mode = (
        payload.automation_mode
        if "automation_mode" in fields_set and payload.automation_mode is not None
        else settings.automation_mode
    )
    eff_auto_generate = (
        payload.auto_generate
        if "auto_generate" in fields_set and payload.auto_generate is not None
        else settings.auto_generate
    )
    eff_auto_publish = (
        payload.auto_publish
        if "auto_publish" in fields_set and payload.auto_publish is not None
        else settings.auto_publish
    )
    eff_manual_review = (
        payload.require_manual_review
        if "require_manual_review" in fields_set
        and payload.require_manual_review is not None
        else settings.require_manual_review
    )
    if fields_set & automation_fields:
        try:
            validate_automation_combination(
                automation_mode=eff_mode,
                auto_generate=eff_auto_generate,
                auto_publish=eff_auto_publish,
                require_manual_review=eff_manual_review,
            )
        except ValueError as exc:
            raise ChannelValidationError(str(exc)) from None

    # Validate effective channel-local daily quotas whenever quota fields change.
    eff_daily_target = (
        payload.daily_target
        if "daily_target" in fields_set and payload.daily_target is not None
        else settings.daily_target
    )
    eff_daily_gen_limit = (
        payload.daily_generation_limit
        if "daily_generation_limit" in fields_set
        and payload.daily_generation_limit is not None
        else settings.daily_generation_limit
    )
    if "daily_target" in fields_set or "daily_generation_limit" in fields_set:
        try:
            validate_daily_quotas(
                daily_target=eff_daily_target,
                daily_generation_limit=eff_daily_gen_limit,
            )
        except ValueError as exc:
            raise ChannelValidationError(str(exc)) from None

    # Validate and merge versioned JSONB preference dictionaries while preserving
    # unrelated keys already stored on the channel.
    new_content_prefs = dict(settings.content_preferences)
    if "content_preferences" in fields_set and payload.content_preferences is not None:
        try:
            new_content_prefs = merge_content_preferences(
                new_content_prefs, payload.content_preferences
            )
        except ValueError as exc:
            raise ChannelValidationError(str(exc)) from None

    new_media_prefs = dict(settings.media_preferences)
    if "media_preferences" in fields_set and payload.media_preferences is not None:
        try:
            new_media_prefs = merge_media_preferences(
                new_media_prefs, payload.media_preferences
            )
        except ValueError as exc:
            raise ChannelValidationError(str(exc)) from None

    changed_fields: list[str] = []

    if "language" in fields_set and payload.language is not None:
        if payload.language != settings.language:
            settings.language = payload.language
            changed_fields.append("language")

    if "target_regions" in fields_set and payload.target_regions is not None:
        if list(payload.target_regions) != list(settings.target_regions):
            settings.target_regions = list(payload.target_regions)
            changed_fields.append("target_regions")

    if "timezone" in fields_set and payload.timezone is not None:
        if payload.timezone != settings.timezone:
            settings.timezone = payload.timezone
            changed_fields.append("timezone")

    if "categories" in fields_set and norm_categories != list(settings.categories):
        settings.categories = list(norm_categories)
        changed_fields.append("categories")

    if "custom_niches" in fields_set and norm_custom_niches != list(
        settings.custom_niches
    ):
        settings.custom_niches = list(norm_custom_niches)
        changed_fields.append("custom_niches")

    if "min_duration_seconds" in fields_set and eff_min != settings.min_duration_seconds:
        settings.min_duration_seconds = eff_min
        changed_fields.append("min_duration_seconds")

    if (
        "target_duration_seconds" in fields_set
        and eff_target != settings.target_duration_seconds
    ):
        settings.target_duration_seconds = eff_target
        changed_fields.append("target_duration_seconds")

    if "max_duration_seconds" in fields_set and eff_max != settings.max_duration_seconds:
        settings.max_duration_seconds = eff_max
        changed_fields.append("max_duration_seconds")

    if "content_preferences" in fields_set and new_content_prefs != dict(
        settings.content_preferences
    ):
        settings.content_preferences = new_content_prefs
        changed_fields.append("content_preferences")

    if "media_preferences" in fields_set and new_media_prefs != dict(
        settings.media_preferences
    ):
        settings.media_preferences = new_media_prefs
        changed_fields.append("media_preferences")

    if "automation_mode" in fields_set and eff_mode != settings.automation_mode:
        settings.automation_mode = eff_mode
        changed_fields.append("automation_mode")

    if "auto_generate" in fields_set and eff_auto_generate != settings.auto_generate:
        settings.auto_generate = eff_auto_generate
        changed_fields.append("auto_generate")

    if "auto_publish" in fields_set and eff_auto_publish != settings.auto_publish:
        settings.auto_publish = eff_auto_publish
        changed_fields.append("auto_publish")

    if (
        "require_manual_review" in fields_set
        and eff_manual_review != settings.require_manual_review
    ):
        settings.require_manual_review = eff_manual_review
        changed_fields.append("require_manual_review")

    if "daily_target" in fields_set and eff_daily_target != settings.daily_target:
        settings.daily_target = eff_daily_target
        changed_fields.append("daily_target")

    if (
        "daily_generation_limit" in fields_set
        and eff_daily_gen_limit != settings.daily_generation_limit
    ):
        settings.daily_generation_limit = eff_daily_gen_limit
        changed_fields.append("daily_generation_limit")

    if (
        "schedule_optimization_enabled" in fields_set
        and payload.schedule_optimization_enabled is not None
        and payload.schedule_optimization_enabled
        != settings.schedule_optimization_enabled
    ):
        settings.schedule_optimization_enabled = payload.schedule_optimization_enabled
        changed_fields.append("schedule_optimization_enabled")

    settings.version += 1
    settings.updated_at = current_time

    audit = AuditLog(
        id=uuid.uuid4(),
        actor_id=owner_id,
        channel_id=channel.id,
        action="channel.settings_updated",
        entity_type="channel_settings",
        entity_id=channel.id,
        details={
            "changed_fields": changed_fields,
            "version": settings.version,
            "automation_mode": settings.automation_mode,
            "auto_publish": settings.auto_publish,
        },
        created_at=current_time,
    )

    try:
        db.add(audit)
        db.flush()
        slots = list(
            db.execute(
                select(ChannelScheduleSlot)
                .where(ChannelScheduleSlot.channel_id == channel.id)
                .order_by(
                    ChannelScheduleSlot.day_of_week.asc(),
                    ChannelScheduleSlot.slot_time_local.asc(),
                    ChannelScheduleSlot.id.asc(),
                )
            )
            .scalars()
            .all()
        )
        accounts = list(
            db.execute(
                select(SocialAccount).where(SocialAccount.channel_id == channel.id)
            )
            .scalars()
            .all()
        )
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None

    return ChannelScheduleState(
        channel=channel,
        settings=settings,
        slots=slots,
        social_accounts=accounts,
    )


def get_channel_schedule(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> ChannelScheduleState:
    """Fetch owner-scoped channel schedule slots, timezone/quota settings, and readiness."""
    return get_channel_settings(db, owner_id=owner_id, channel_id=channel_id)


def replace_channel_schedule(
    db: Session,
    *,
    owner_id: uuid.UUID,
    channel_id: uuid.UUID,
    payload: ReplaceChannelScheduleRequest,
    now: datetime | None = None,
) -> ChannelScheduleState:
    """Atomically replace weekly ``channel_schedule_slots`` under strict lock ordering.

    Invariants:
    - Consistent lock ordering: ``channels`` -> ``channel_settings`` -> ``channel_schedule_slots``.
    - Participates in optimistic concurrency via ``channel_settings.version`` (409 ``version_conflict``).
    - Archived channels cannot be modified (409 ``channel_archived``).
    - Rejects duplicate ``(day_of_week, slot_time_local)`` pairs (422 ``duplicate_schedule_slot``)
      and enforces at most ``MAX_SLOTS_PER_DAY`` (10) slots per weekday.
    - All client-supplied slots are stamped ``source='manual'`` server-side so
      clients can never impersonate ``analytics_suggested`` slots.
    - Preserves legacy ``channel_settings.time_windows`` untouched.
    - Writes a sanitized ``channel.schedule_updated`` audit record in the same transaction.
    """
    current_time = _resolve_now(now)

    # Lock order: 1. channels, 2. channel_settings, 3. channel_schedule_slots.
    channel = _lock_owned_channel(db, owner_id=owner_id, channel_id=channel_id)

    if channel.status == ChannelStatus.ARCHIVED.value:
        raise ChannelArchivedError()

    settings = _lock_channel_settings(db, channel_id=channel.id)
    if settings is None:
        raise ChannelStorageUnavailableError()

    if settings.version != payload.version:
        raise ChannelVersionConflictError()

    _lock_channel_schedule_slots(db, channel_id=channel.id)

    # Validate duplicate (day_of_week, slot_time_local) pairs and per-day slot cap.
    seen_pairs: set[tuple[int, str]] = set()
    per_day_counts: dict[int, int] = {}
    parsed_entries: list[tuple[int, object, bool]] = []
    for entry in payload.slots:
        pair = (entry.day_of_week, entry.slot_time_local)
        if pair in seen_pairs:
            raise DuplicateScheduleSlotError(
                f"Duplicate schedule slot for day_of_week={entry.day_of_week} at {entry.slot_time_local}."
            )
        seen_pairs.add(pair)
        per_day_counts[entry.day_of_week] = per_day_counts.get(entry.day_of_week, 0) + 1
        if per_day_counts[entry.day_of_week] > MAX_SLOTS_PER_DAY:
            raise ChannelValidationError(
                f"At most {MAX_SLOTS_PER_DAY} schedule slots are allowed per day of week."
            )
        parsed_entries.append(
            (entry.day_of_week, parse_local_time_hhmm(entry.slot_time_local), entry.enabled)
        )

    parsed_entries.sort(key=lambda item: (item[0], item[1]))

    new_slots = [
        ChannelScheduleSlot(
            id=uuid.uuid4(),
            channel_id=channel.id,
            day_of_week=day_of_week,
            slot_time_local=slot_time,  # type: ignore[arg-type]
            enabled=enabled,
            source=ScheduleSlotSource.MANUAL.value,
            created_at=current_time,
            updated_at=current_time,
        )
        for day_of_week, slot_time, enabled in parsed_entries
    ]

    if (
        "schedule_optimization_enabled" in payload.model_fields_set
        and payload.schedule_optimization_enabled is not None
    ):
        settings.schedule_optimization_enabled = payload.schedule_optimization_enabled

    settings.version += 1
    settings.updated_at = current_time

    enabled_count = sum(1 for s in new_slots if s.enabled)
    audit = AuditLog(
        id=uuid.uuid4(),
        actor_id=owner_id,
        channel_id=channel.id,
        action="channel.schedule_updated",
        entity_type="channel_schedule",
        entity_id=channel.id,
        details={
            "slot_count": len(new_slots),
            "enabled_slot_count": enabled_count,
            "schedule_optimization_enabled": settings.schedule_optimization_enabled,
            "version": settings.version,
        },
        created_at=current_time,
    )

    try:
        db.execute(
            delete(ChannelScheduleSlot).where(
                ChannelScheduleSlot.channel_id == channel.id
            )
        )
        db.flush()
        if new_slots:
            db.add_all(new_slots)
        db.add(audit)
        db.flush()
        accounts = list(
            db.execute(
                select(SocialAccount).where(SocialAccount.channel_id == channel.id)
            )
            .scalars()
            .all()
        )
    except SQLAlchemyError:
        raise ChannelStorageUnavailableError() from None

    return ChannelScheduleState(
        channel=channel,
        settings=settings,
        slots=new_slots,
        social_accounts=accounts,
    )
