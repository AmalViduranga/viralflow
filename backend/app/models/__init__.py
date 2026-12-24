"""Core, authentication, and channel SQLAlchemy 2.x ORM models for ViralFlow."""

from app.models.audit_log import AuditLog
from app.models.auth_challenge import AuthChallenge, AuthChallengePurpose
from app.models.auth_rate_limit import AuthRateLimit, AuthRateLimitScope
from app.models.auth_recovery_code import AuthRecoveryCode
from app.models.auth_session import AuthSession, AuthSessionRevokeReason
from app.models.auth_totp_credential import (
    AuthTotpCredential,
    TotpAlgorithm,
    TotpCredentialStatus,
)
from app.models.channel import Channel, ChannelStatus, normalize_channel_slug
from app.models.channel_schedule_slot import ChannelScheduleSlot, ScheduleSlotSource
from app.models.channel_settings import (
    PREDEFINED_NICHES,
    AutomationMode,
    ChannelSettings,
    normalize_and_validate_channel_niches,
    normalize_and_validate_custom_niches,
    normalize_niche_slug,
)
from app.models.social_account import (
    SocialAccount,
    SocialAccountStatus,
    SocialPlatform,
)
from app.models.user import User

__all__ = [
    "AuditLog",
    "AuthChallenge",
    "AuthChallengePurpose",
    "AuthRateLimit",
    "AuthRateLimitScope",
    "AuthRecoveryCode",
    "AuthSession",
    "AuthSessionRevokeReason",
    "AuthTotpCredential",
    "AutomationMode",
    "Channel",
    "ChannelScheduleSlot",
    "ChannelSettings",
    "ChannelStatus",
    "PREDEFINED_NICHES",
    "ScheduleSlotSource",
    "SocialAccount",
    "SocialAccountStatus",
    "SocialPlatform",
    "TotpAlgorithm",
    "TotpCredentialStatus",
    "User",
    "normalize_and_validate_channel_niches",
    "normalize_and_validate_custom_niches",
    "normalize_channel_slug",
    "normalize_niche_slug",
]
