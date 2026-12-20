"""Reusable channel-ownership authorization helpers and FastAPI dependencies.

Matches ``docs/architecture/authentication-threat-model.md`` (Threat T16) and
``AGENTS.md`` Section 6 (Multi-Channel Architecture):
- Enforces strict database-level ``channels.owner_id == current_user.id``
  scoping for every channel read or control-plane mutation.
- Requires an authenticated active administrator with active MFA enrollment
  (via ``require_authenticated_admin``) and adds session-bound CSRF + Origin
  enforcement for mutating channel operations.
- Returns controlled ``404 channel_not_found`` for missing or non-owned
  channels to prevent cross-channel existence enumeration, and fails closed
  (``503 auth_unavailable``) on database outages.
- Does not register any channel CRUD routes; future channel/video/schedule
  routers compose these dependencies directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated
import uuid

from fastapi import Depends
from sqlalchemy import Select, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.routes.auth import (
    _raise_for_auth_exception,
    get_auth_db,
    require_authenticated_admin,
    require_authenticated_admin_non_extending,
    verify_session_csrf,
)
from app.auth.exceptions import (
    AuthenticationError,
    AuthStorageUnavailableError,
    ChannelNotFoundError,
)
from app.auth.sessions import ValidatedSession
from app.models.channel import Channel


@dataclass(frozen=True, slots=True)
class AuthorizedChannelContext:
    """Authenticated administrator context paired with an ownership-verified channel."""

    admin: ValidatedSession
    channel: Channel

    @property
    def user_id(self) -> uuid.UUID:
        return self.admin.user_id

    @property
    def channel_id(self) -> uuid.UUID:
        return self.channel.id


def scoped_channels_query(*, owner_id: uuid.UUID) -> Select[tuple[Channel]]:
    """Build a strictly owner-scoped base query over ``channels``."""
    return select(Channel).where(Channel.owner_id == owner_id)


def get_owned_channel(
    db: Session,
    *,
    channel_id: uuid.UUID,
    owner_id: uuid.UUID,
) -> Channel:
    """Fetch a channel scoped strictly to ``owner_id``; fail closed on DB errors."""
    try:
        channel = db.execute(
            scoped_channels_query(owner_id=owner_id).where(Channel.id == channel_id)
        ).scalar_one_or_none()
    except SQLAlchemyError:
        raise AuthStorageUnavailableError() from None

    if channel is None:
        raise ChannelNotFoundError()
    return channel


def require_owned_channel(
    channel_id: uuid.UUID,
    validated: Annotated[ValidatedSession, Depends(require_authenticated_admin)],
    db: Annotated[Session, Depends(get_auth_db)],
) -> AuthorizedChannelContext:
    """FastAPI dependency enforcing authenticated MFA session + channel ownership (reads)."""
    try:
        channel = get_owned_channel(
            db,
            channel_id=channel_id,
            owner_id=validated.user_id,
        )
    except AuthenticationError as exc:
        _raise_for_auth_exception(exc)

    return AuthorizedChannelContext(admin=validated, channel=channel)


def require_owned_channel_mutation(
    channel_id: uuid.UUID,
    validated: Annotated[
        ValidatedSession, Depends(require_authenticated_admin_non_extending)
    ],
    _session_csrf: Annotated[None, Depends(verify_session_csrf)],
    db: Annotated[Session, Depends(get_auth_db)],
) -> AuthorizedChannelContext:
    """FastAPI dependency enforcing MFA session + Origin/session CSRF + channel ownership."""
    try:
        channel = get_owned_channel(
            db,
            channel_id=channel_id,
            owner_id=validated.user_id,
        )
    except AuthenticationError as exc:
        _raise_for_auth_exception(exc)

    return AuthorizedChannelContext(admin=validated, channel=channel)
