"""Core, authentication, channel, and background job SQLAlchemy 2.x ORM models."""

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
from app.models.job import (
    ACTIVE_JOB_STATUSES,
    JOB_INPUT_PAYLOAD_APP_MAX_BYTES,
    JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES,
    JOB_RESULT_PAYLOAD_APP_MAX_BYTES,
    JOB_RESULT_PAYLOAD_DB_TEXT_MAX_BYTES,
    JOB_TYPE_REGEX,
    TERMINAL_JOB_STATUSES,
    Job,
    JobStatus,
)
from app.models.job_attempt import (
    JOB_ATTEMPT_RESULT_SUMMARY_APP_MAX_BYTES,
    JOB_ATTEMPT_RESULT_SUMMARY_DB_TEXT_MAX_BYTES,
    JobAttempt,
    JobAttemptStatus,
)
from app.models.social_account import (
    SocialAccount,
    SocialAccountStatus,
    SocialPlatform,
)
from app.models.user import User
from app.models.worker_heartbeat import (
    WORKER_RUNTIME_METADATA_APP_MAX_BYTES,
    WORKER_RUNTIME_METADATA_DB_TEXT_MAX_BYTES,
    WorkerHeartbeat,
    WorkerStatus,
)

__all__ = [
    "ACTIVE_JOB_STATUSES",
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
    "JOB_ATTEMPT_RESULT_SUMMARY_APP_MAX_BYTES",
    "JOB_ATTEMPT_RESULT_SUMMARY_DB_TEXT_MAX_BYTES",
    "JOB_INPUT_PAYLOAD_APP_MAX_BYTES",
    "JOB_INPUT_PAYLOAD_DB_TEXT_MAX_BYTES",
    "JOB_RESULT_PAYLOAD_APP_MAX_BYTES",
    "JOB_RESULT_PAYLOAD_DB_TEXT_MAX_BYTES",
    "JOB_TYPE_REGEX",
    "Job",
    "JobAttempt",
    "JobAttemptStatus",
    "JobStatus",
    "PREDEFINED_NICHES",
    "ScheduleSlotSource",
    "SocialAccount",
    "SocialAccountStatus",
    "SocialPlatform",
    "TERMINAL_JOB_STATUSES",
    "TotpAlgorithm",
    "TotpCredentialStatus",
    "User",
    "WORKER_RUNTIME_METADATA_APP_MAX_BYTES",
    "WORKER_RUNTIME_METADATA_DB_TEXT_MAX_BYTES",
    "WorkerHeartbeat",
    "WorkerStatus",
    "normalize_and_validate_channel_niches",
    "normalize_and_validate_custom_niches",
    "normalize_channel_slug",
    "normalize_niche_slug",
]
