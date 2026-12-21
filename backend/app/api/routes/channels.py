"""Versioned HTTP channel CRUD, lifecycle, settings, schedule & destination endpoints (/api/v1/channels).

Implements VF-029, VF-030, VF-031 & VF-032 matching ``docs/api/channels-api.md``:
- ``GET   /api/v1/channels/metadata/niches``
- ``POST  /api/v1/channels``
- ``GET   /api/v1/channels``
- ``GET   /api/v1/channels/{channel_id}``
- ``PATCH /api/v1/channels/{channel_id}``
- ``POST  /api/v1/channels/{channel_id}/activate``
- ``POST  /api/v1/channels/{channel_id}/pause``
- ``POST  /api/v1/channels/{channel_id}/resume``
- ``POST  /api/v1/channels/{channel_id}/archive``
- ``POST  /api/v1/channels/{channel_id}/reactivate``
- ``GET   /api/v1/channels/{channel_id}/settings``
- ``PATCH /api/v1/channels/{channel_id}/settings``
- ``GET   /api/v1/channels/{channel_id}/schedule``
- ``PUT   /api/v1/channels/{channel_id}/schedule``
- ``GET   /api/v1/channels/{channel_id}/destinations``
- ``GET   /api/v1/channels/{channel_id}/destinations/{destination_id}``
- ``POST  /api/v1/channels/{channel_id}/destinations``
- ``PATCH /api/v1/channels/{channel_id}/destinations/{destination_id}``
- ``POST  /api/v1/channels/{channel_id}/destinations/{destination_id}/disconnect``

Security & consistency controls:
- Reuses existing MFA session authentication, Origin/Sec-Fetch-Site validation,
  session-bound CSRF protection, and owner-scoped channel authorization
  (``404 channel_not_found`` for missing or foreign channels).
- No permanent DELETE endpoint exists; channels archive non-destructively.
- Interactive reads extend idle session activity while background polls
  (``X-ViralFlow-Background-Poll: 1``) remain non-extending.
- Interactive mutations validate non-extending before CSRF/domain checks and
  atomically refresh idle session activity (preserving 24-hour absolute expiry)
  ONLY when the channel mutation succeeds, right before transaction commit.
- Every response includes ``Cache-Control: no-store`` and ``Pragma: no-cache``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, NoReturn
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.routes.auth import (
    NO_STORE_HEADERS,
    _apply_no_store_headers,
    _raise_for_auth_exception,
    get_auth_clock,
    get_auth_db,
    get_cookie_config,
    get_mfa_session_guard,
    get_session_service,
    require_authenticated_admin,
    require_authenticated_admin_non_extending,
    verify_session_csrf,
)
from app.auth.authorization import (
    AuthorizedChannelContext,
    require_owned_channel,
    require_owned_channel_mutation,
)
from app.auth.cookies import AuthCookieConfig, read_session_cookie
from app.auth.exceptions import AuthenticationError
from app.auth.sessions import SessionService, ValidatedSession
from app.channels.exceptions import ChannelError
from app.channels.schemas import (
    ChannelDestinationListResponse,
    ChannelDestinationResponse,
    ChannelDetailResponse,
    ChannelLifecycleActionRequest,
    ChannelListResponse,
    ChannelScheduleResponse,
    ChannelSettingsResponse,
    ChannelStatusCountsResponse,
    CreateChannelDestinationRequest,
    CreateChannelRequest,
    DestinationDisconnectResponse,
    DisconnectChannelDestinationRequest,
    NicheCatalogResponse,
    PaginationMetaResponse,
    ReplaceChannelScheduleRequest,
    UpdateChannelDestinationRequest,
    UpdateChannelRequest,
    UpdateChannelSettingsRequest,
    build_niche_catalog_response,
    parse_status_filter,
    serialize_channel_destination,
    serialize_channel_detail,
    serialize_channel_list_item,
    serialize_channel_schedule_response,
    serialize_channel_settings_response,
    serialize_destination_disconnect,
)
from app.channels.service import (
    DEFAULT_LIST_LIMIT,
    LifecycleAction,
    MAX_LIST_LIMIT,
    create_channel,
    create_channel_destination,
    disconnect_channel_destination,
    get_channel_destination,
    get_channel_detail,
    get_channel_schedule,
    get_channel_settings,
    list_channel_destinations,
    list_channels,
    replace_channel_schedule,
    transition_channel_lifecycle,
    update_channel,
    update_channel_destination,
    update_channel_settings,
)

CHANNELS_ROUTER_PREFIX = "/api/v1/channels"

router = APIRouter(prefix=CHANNELS_ROUTER_PREFIX, tags=["channels"])


def _channel_http_error(
    status_code: int,
    *,
    code: str,
    message: str,
) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message},
        headers=dict(NO_STORE_HEADERS),
    )


def _raise_for_channel_error(exc: ChannelError) -> NoReturn:
    raise _channel_http_error(
        exc.status_code,
        code=exc.code,
        message=exc.message,
    ) from None


def _refresh_idle_and_commit(
    request: Request,
    db: Session,
    session_service: SessionService,
    cookie_config: AuthCookieConfig,
    mfa_guard: Callable[[Session, ValidatedSession], None],
    now: datetime | None,
) -> None:
    """Revalidate session + MFA, refresh idle activity atomically, and commit."""
    raw_token = read_session_cookie(request, cookie_config)
    try:
        refreshed = session_service.validate_session(
            db,
            raw_token=raw_token,
            allow_idle_extension=True,
            background_poll_opt_out=False,
            now=now,
        )
    except AuthenticationError as exc:
        db.rollback()
        _raise_for_auth_exception(exc)

    try:
        mfa_guard(db, refreshed)
    except Exception:
        db.rollback()
        raise

    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise _channel_http_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            code="service_unavailable",
            message="Channel service is temporarily unavailable.",
        ) from None


@router.get(
    "/metadata/niches",
    response_model=NicheCatalogResponse,
    status_code=status.HTTP_200_OK,
)
def list_niche_metadata_endpoint(
    response: Response,
    _validated: Annotated[ValidatedSession, Depends(require_authenticated_admin)],
) -> NicheCatalogResponse:
    """Return the curated predefined content niche catalog and custom niche limits."""
    _apply_no_store_headers(response)
    return build_niche_catalog_response()


@router.post(
    "",
    response_model=ChannelDetailResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_channel_endpoint(
    payload: CreateChannelRequest,
    request: Request,
    response: Response,
    validated: Annotated[
        ValidatedSession, Depends(require_authenticated_admin_non_extending)
    ],
    _session_csrf: Annotated[None, Depends(verify_session_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ChannelDetailResponse:
    """Create a new draft editorial channel with safe default settings."""
    now = clock()
    try:
        channel = create_channel(
            db,
            owner_id=validated.user_id,
            payload=payload,
            now=now,
        )
    except ChannelError as exc:
        db.rollback()
        _raise_for_channel_error(exc)

    detail = serialize_channel_detail(channel)
    _refresh_idle_and_commit(
        request, db, session_service, cookie_config, mfa_guard, now
    )
    _apply_no_store_headers(response)
    return detail


@router.get(
    "",
    response_model=ChannelListResponse,
    status_code=status.HTTP_200_OK,
)
def list_channels_endpoint(
    response: Response,
    validated: Annotated[ValidatedSession, Depends(require_authenticated_admin)],
    db: Annotated[Session, Depends(get_auth_db)],
    status_filter: Annotated[
        str | None,
        Query(alias="status", max_length=64),
    ] = None,
    include_archived: Annotated[bool, Query()] = False,
    niche: Annotated[str | None, Query(max_length=64)] = None,
    search: Annotated[str | None, Query(max_length=80)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = DEFAULT_LIST_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ChannelListResponse:
    """List owner-scoped channels with bounded pagination, filters, and status counts."""
    try:
        parsed_statuses = parse_status_filter(status_filter)
    except ValueError as exc:
        raise _channel_http_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="validation_error",
            message=str(exc),
        ) from None

    try:
        result = list_channels(
            db,
            owner_id=validated.user_id,
            statuses=parsed_statuses,
            include_archived=include_archived,
            niche=niche,
            search=search,
            limit=limit,
            offset=offset,
        )
    except ChannelError as exc:
        _raise_for_channel_error(exc)

    _apply_no_store_headers(response)
    return ChannelListResponse(
        items=[serialize_channel_list_item(ch) for ch in result.items],
        pagination=PaginationMetaResponse(
            total=result.total,
            limit=result.limit,
            offset=result.offset,
        ),
        counts_by_status=ChannelStatusCountsResponse(**result.counts_by_status),
    )


@router.get(
    "/{channel_id}",
    response_model=ChannelDetailResponse,
    status_code=status.HTTP_200_OK,
)
def get_channel_endpoint(
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel)],
    db: Annotated[Session, Depends(get_auth_db)],
) -> ChannelDetailResponse:
    """Retrieve a single owner-scoped channel with settings and destinations."""
    try:
        channel = get_channel_detail(
            db,
            owner_id=ctx.user_id,
            channel_id=ctx.channel_id,
        )
    except ChannelError as exc:
        _raise_for_channel_error(exc)

    _apply_no_store_headers(response)
    return serialize_channel_detail(channel)


@router.patch(
    "/{channel_id}",
    response_model=ChannelDetailResponse,
    status_code=status.HTTP_200_OK,
)
def update_channel_endpoint(
    payload: UpdateChannelRequest,
    request: Request,
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel_mutation)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ChannelDetailResponse:
    """Update editable channel details (slug editable only before first activation)."""
    now = clock()
    try:
        channel = update_channel(
            db,
            owner_id=ctx.user_id,
            channel_id=ctx.channel_id,
            payload=payload,
            now=now,
        )
    except ChannelError as exc:
        db.rollback()
        _raise_for_channel_error(exc)

    detail = serialize_channel_detail(channel)
    _refresh_idle_and_commit(
        request, db, session_service, cookie_config, mfa_guard, now
    )
    _apply_no_store_headers(response)
    return detail


def _execute_lifecycle_action(
    *,
    action: LifecycleAction,
    payload: ChannelLifecycleActionRequest,
    request: Request,
    response: Response,
    ctx: AuthorizedChannelContext,
    db: Session,
    session_service: SessionService,
    cookie_config: AuthCookieConfig,
    mfa_guard: Callable[[Session, ValidatedSession], None],
    clock: Callable[[], datetime | None],
) -> ChannelDetailResponse:
    now = clock()
    try:
        channel = transition_channel_lifecycle(
            db,
            owner_id=ctx.user_id,
            channel_id=ctx.channel_id,
            action=action,
            payload=payload,
            now=now,
        )
    except ChannelError as exc:
        db.rollback()
        _raise_for_channel_error(exc)

    detail = serialize_channel_detail(channel)
    _refresh_idle_and_commit(
        request, db, session_service, cookie_config, mfa_guard, now
    )
    _apply_no_store_headers(response)
    return detail


@router.post(
    "/{channel_id}/activate",
    response_model=ChannelDetailResponse,
    status_code=status.HTTP_200_OK,
)
def activate_channel_endpoint(
    payload: ChannelLifecycleActionRequest,
    request: Request,
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel_mutation)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ChannelDetailResponse:
    """Transition a draft channel to active status."""
    return _execute_lifecycle_action(
        action="activate",
        payload=payload,
        request=request,
        response=response,
        ctx=ctx,
        db=db,
        session_service=session_service,
        cookie_config=cookie_config,
        mfa_guard=mfa_guard,
        clock=clock,
    )


@router.post(
    "/{channel_id}/pause",
    response_model=ChannelDetailResponse,
    status_code=status.HTTP_200_OK,
)
def pause_channel_endpoint(
    payload: ChannelLifecycleActionRequest,
    request: Request,
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel_mutation)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ChannelDetailResponse:
    """Transition an active channel to paused status."""
    return _execute_lifecycle_action(
        action="pause",
        payload=payload,
        request=request,
        response=response,
        ctx=ctx,
        db=db,
        session_service=session_service,
        cookie_config=cookie_config,
        mfa_guard=mfa_guard,
        clock=clock,
    )


@router.post(
    "/{channel_id}/resume",
    response_model=ChannelDetailResponse,
    status_code=status.HTTP_200_OK,
)
def resume_channel_endpoint(
    payload: ChannelLifecycleActionRequest,
    request: Request,
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel_mutation)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ChannelDetailResponse:
    """Transition a paused channel back to active status."""
    return _execute_lifecycle_action(
        action="resume",
        payload=payload,
        request=request,
        response=response,
        ctx=ctx,
        db=db,
        session_service=session_service,
        cookie_config=cookie_config,
        mfa_guard=mfa_guard,
        clock=clock,
    )


@router.post(
    "/{channel_id}/archive",
    response_model=ChannelDetailResponse,
    status_code=status.HTTP_200_OK,
)
def archive_channel_endpoint(
    payload: ChannelLifecycleActionRequest,
    request: Request,
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel_mutation)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ChannelDetailResponse:
    """Archive a draft, active, or paused channel and disable automation atomically."""
    return _execute_lifecycle_action(
        action="archive",
        payload=payload,
        request=request,
        response=response,
        ctx=ctx,
        db=db,
        session_service=session_service,
        cookie_config=cookie_config,
        mfa_guard=mfa_guard,
        clock=clock,
    )


@router.post(
    "/{channel_id}/reactivate",
    response_model=ChannelDetailResponse,
    status_code=status.HTTP_200_OK,
)
def reactivate_channel_endpoint(
    payload: ChannelLifecycleActionRequest,
    request: Request,
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel_mutation)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ChannelDetailResponse:
    """Reactivate an archived channel safely into paused status (never directly active)."""
    return _execute_lifecycle_action(
        action="reactivate",
        payload=payload,
        request=request,
        response=response,
        ctx=ctx,
        db=db,
        session_service=session_service,
        cookie_config=cookie_config,
        mfa_guard=mfa_guard,
        clock=clock,
    )


@router.get(
    "/{channel_id}/settings",
    response_model=ChannelSettingsResponse,
    status_code=status.HTTP_200_OK,
)
def get_channel_settings_endpoint(
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel)],
    db: Annotated[Session, Depends(get_auth_db)],
) -> ChannelSettingsResponse:
    """Retrieve owner-scoped content, audience, media, and automation settings."""
    try:
        state = get_channel_settings(
            db,
            owner_id=ctx.user_id,
            channel_id=ctx.channel_id,
        )
    except ChannelError as exc:
        _raise_for_channel_error(exc)

    _apply_no_store_headers(response)
    return serialize_channel_settings_response(
        state.settings,
        channel=state.channel,
        slots=state.slots,
        social_accounts=state.social_accounts,
    )


@router.patch(
    "/{channel_id}/settings",
    response_model=ChannelSettingsResponse,
    status_code=status.HTTP_200_OK,
)
def update_channel_settings_endpoint(
    payload: UpdateChannelSettingsRequest,
    request: Request,
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel_mutation)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ChannelSettingsResponse:
    """Update owner-scoped content, audience, duration, media, and automation settings (VF-030 & VF-031)."""
    now = clock()
    try:
        state = update_channel_settings(
            db,
            owner_id=ctx.user_id,
            channel_id=ctx.channel_id,
            payload=payload,
            now=now,
        )
    except ChannelError as exc:
        db.rollback()
        _raise_for_channel_error(exc)

    dto = serialize_channel_settings_response(
        state.settings,
        channel=state.channel,
        slots=state.slots,
        social_accounts=state.social_accounts,
    )
    _refresh_idle_and_commit(
        request, db, session_service, cookie_config, mfa_guard, now
    )
    _apply_no_store_headers(response)
    return dto


@router.get(
    "/{channel_id}/schedule",
    response_model=ChannelScheduleResponse,
    status_code=status.HTTP_200_OK,
)
def get_channel_schedule_endpoint(
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel)],
    db: Annotated[Session, Depends(get_auth_db)],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ChannelScheduleResponse:
    """Retrieve owner-scoped weekly publishing slots, quota caps, and UTC preview (VF-031)."""
    try:
        state = get_channel_schedule(
            db,
            owner_id=ctx.user_id,
            channel_id=ctx.channel_id,
        )
    except ChannelError as exc:
        _raise_for_channel_error(exc)

    preview_now = clock() or datetime.now(UTC)
    _apply_no_store_headers(response)
    return serialize_channel_schedule_response(
        channel=state.channel,
        settings=state.settings,
        slots=state.slots,
        social_accounts=state.social_accounts,
        now=preview_now,
    )


@router.put(
    "/{channel_id}/schedule",
    response_model=ChannelScheduleResponse,
    status_code=status.HTTP_200_OK,
)
def replace_channel_schedule_endpoint(
    payload: ReplaceChannelScheduleRequest,
    request: Request,
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel_mutation)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ChannelScheduleResponse:
    """Atomically replace weekly channel_schedule_slots under optimistic settings lock (VF-031)."""
    now = clock()
    try:
        state = replace_channel_schedule(
            db,
            owner_id=ctx.user_id,
            channel_id=ctx.channel_id,
            payload=payload,
            now=now,
        )
    except ChannelError as exc:
        db.rollback()
        _raise_for_channel_error(exc)

    preview_now = now or datetime.now(UTC)
    dto = serialize_channel_schedule_response(
        channel=state.channel,
        settings=state.settings,
        slots=state.slots,
        social_accounts=state.social_accounts,
        now=preview_now,
    )
    _refresh_idle_and_commit(
        request, db, session_service, cookie_config, mfa_guard, now
    )
    _apply_no_store_headers(response)
    return dto


@router.get(
    "/{channel_id}/destinations",
    response_model=ChannelDestinationListResponse,
    status_code=status.HTTP_200_OK,
)
def list_channel_destinations_endpoint(
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel)],
    db: Annotated[Session, Depends(get_auth_db)],
    include_disconnected: Annotated[bool, Query()] = True,
) -> ChannelDestinationListResponse:
    """List channel-scoped publishing destinations with redacted metadata (VF-032)."""
    try:
        accounts = list_channel_destinations(
            db,
            owner_id=ctx.user_id,
            channel_id=ctx.channel_id,
            include_disconnected=include_disconnected,
        )
    except ChannelError as exc:
        _raise_for_channel_error(exc)

    _apply_no_store_headers(response)
    items = [serialize_channel_destination(acct) for acct in accounts]
    return ChannelDestinationListResponse(items=items, total=len(items))


@router.get(
    "/{channel_id}/destinations/{destination_id}",
    response_model=ChannelDestinationResponse,
    status_code=status.HTTP_200_OK,
)
def get_channel_destination_endpoint(
    destination_id: uuid.UUID,
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel)],
    db: Annotated[Session, Depends(get_auth_db)],
) -> ChannelDestinationResponse:
    """Retrieve redacted metadata for a single channel-scoped publishing destination."""
    try:
        account = get_channel_destination(
            db,
            owner_id=ctx.user_id,
            channel_id=ctx.channel_id,
            destination_id=destination_id,
        )
    except ChannelError as exc:
        _raise_for_channel_error(exc)

    _apply_no_store_headers(response)
    return serialize_channel_destination(account)


@router.post(
    "/{channel_id}/destinations",
    response_model=ChannelDestinationResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_channel_destination_endpoint(
    payload: CreateChannelDestinationRequest,
    request: Request,
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel_mutation)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ChannelDestinationResponse:
    """Register a pre-OAuth publishing destination strictly in ``pending`` status."""
    now = clock()
    try:
        account = create_channel_destination(
            db,
            owner_id=ctx.user_id,
            channel_id=ctx.channel_id,
            payload=payload,
            now=now,
        )
    except ChannelError as exc:
        db.rollback()
        _raise_for_channel_error(exc)

    dto = serialize_channel_destination(account)
    _refresh_idle_and_commit(
        request, db, session_service, cookie_config, mfa_guard, now
    )
    _apply_no_store_headers(response)
    return dto


@router.patch(
    "/{channel_id}/destinations/{destination_id}",
    response_model=ChannelDestinationResponse,
    status_code=status.HTTP_200_OK,
)
def update_channel_destination_endpoint(
    destination_id: uuid.UUID,
    payload: UpdateChannelDestinationRequest,
    request: Request,
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel_mutation)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> ChannelDestinationResponse:
    """Update non-sensitive destination preferences or pre-OAuth disabled status."""
    now = clock()
    try:
        account = update_channel_destination(
            db,
            owner_id=ctx.user_id,
            channel_id=ctx.channel_id,
            destination_id=destination_id,
            payload=payload,
            now=now,
        )
    except ChannelError as exc:
        db.rollback()
        _raise_for_channel_error(exc)

    dto = serialize_channel_destination(account)
    _refresh_idle_and_commit(
        request, db, session_service, cookie_config, mfa_guard, now
    )
    _apply_no_store_headers(response)
    return dto


@router.post(
    "/{channel_id}/destinations/{destination_id}/disconnect",
    response_model=DestinationDisconnectResponse,
    status_code=status.HTTP_200_OK,
)
def disconnect_channel_destination_endpoint(
    destination_id: uuid.UUID,
    payload: DisconnectChannelDestinationRequest,
    request: Request,
    response: Response,
    ctx: Annotated[AuthorizedChannelContext, Depends(require_owned_channel_mutation)],
    db: Annotated[Session, Depends(get_auth_db)],
    session_service: Annotated[SessionService, Depends(get_session_service)],
    cookie_config: Annotated[AuthCookieConfig, Depends(get_cookie_config)],
    mfa_guard: Annotated[
        Callable[[Session, ValidatedSession], None],
        Depends(get_mfa_session_guard),
    ],
    clock: Annotated[Callable[[], datetime | None], Depends(get_auth_clock)],
) -> DestinationDisconnectResponse:
    """Locally disconnect a destination while preserving historical identity and links."""
    now = clock()
    try:
        account = disconnect_channel_destination(
            db,
            owner_id=ctx.user_id,
            channel_id=ctx.channel_id,
            destination_id=destination_id,
            payload=payload,
            now=now,
        )
    except ChannelError as exc:
        db.rollback()
        _raise_for_channel_error(exc)

    dto = serialize_destination_disconnect(account)
    _refresh_idle_and_commit(
        request, db, session_service, cookie_config, mfa_guard, now
    )
    _apply_no_store_headers(response)
    return dto
