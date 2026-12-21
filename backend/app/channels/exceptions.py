"""Domain exceptions for ViralFlow channel management operations."""

from __future__ import annotations

from typing import Any


class ChannelError(Exception):
    """Base domain exception mapped to sanitized HTTP responses."""

    status_code: int = 400
    code: str = "channel_error"
    default_message: str = "Channel request failed."

    def __init__(
        self,
        message: str | None = None,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.message = message or self.default_message
        self.details = details or {}
        super().__init__(self.message)


class ChannelNotFoundError(ChannelError):
    """Raised when a channel does not exist or is not owned by the caller."""

    status_code = 404
    code = "channel_not_found"
    default_message = "Channel not found."


class ChannelSlugConflictError(ChannelError):
    """Raised when a normalized channel slug already exists."""

    status_code = 409
    code = "slug_already_exists"
    default_message = "A channel with this slug already exists."


class ChannelVersionConflictError(ChannelError):
    """Raised when an optimistic concurrency version does not match current state."""

    status_code = 409
    code = "version_conflict"
    default_message = "Channel was modified concurrently. Refresh and retry."


class ChannelInvalidTransitionError(ChannelError):
    """Raised when a requested channel lifecycle transition is disallowed."""

    status_code = 409
    code = "invalid_state_transition"
    default_message = "Requested channel lifecycle transition is not allowed."


class ChannelSlugImmutableError(ChannelError):
    """Raised when attempting to modify a slug after first channel activation."""

    status_code = 409
    code = "slug_immutable_after_activation"
    default_message = "Channel slug cannot be changed after first activation."


class ChannelArchivedError(ChannelError):
    """Raised when attempting to edit an archived channel prior to reactivation."""

    status_code = 409
    code = "channel_archived"
    default_message = "Archived channels must be reactivated before editing."


class ChannelValidationError(ChannelError):
    """Raised when a channel domain invariant or activation prerequisite fails."""

    status_code = 422
    code = "validation_error"
    default_message = "Channel validation failed."


class DuplicateScheduleSlotError(ChannelError):
    """Raised when a schedule update contains duplicate (day_of_week, slot_time_local) slots."""

    status_code = 422
    code = "duplicate_schedule_slot"
    default_message = "Duplicate schedule slot detected for the same weekday and local time."


class DestinationNotFoundError(ChannelError):
    """Raised when a destination does not exist or does not belong to the channel."""

    status_code = 404
    code = "destination_not_found"
    default_message = "Publishing destination not found."


class DestinationPlatformConflictError(ChannelError):
    """Raised when a non-disconnected destination already exists for (channel, platform)."""

    status_code = 409
    code = "destination_platform_exists"
    default_message = "An active or pending destination already exists for this platform on the channel."


class OAuthConnectionRequiredError(ChannelError):
    """Raised when a client attempts to activate a destination without verified server-side OAuth."""

    status_code = 422
    code = "oauth_connection_required"
    default_message = "Active destination status requires an OAuth-verified platform connection."


class ChannelStorageUnavailableError(ChannelError):
    """Raised when database storage is unavailable (fail closed, HTTP 503)."""

    status_code = 503
    code = "service_unavailable"
    default_message = "Channel service is temporarily unavailable."
