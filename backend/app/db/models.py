"""Central import hub for SQLAlchemy ORM models discovered by Alembic.

Importing this module registers all implemented ORM tables on ``Base.metadata``
before Alembic autogeneration or metadata inspection runs.
"""

from app.db.base import Base
from app.models import (
    ApiUsage,
    AuditLog,
    AuthChallenge,
    AuthRateLimit,
    AuthRecoveryCode,
    AuthSession,
    AuthTotpCredential,
    Channel,
    ChannelScheduleSlot,
    ChannelSettings,
    ContentIdea,
    Job,
    JobAttempt,
    SocialAccount,
    Trend,
    TrendObservation,
    TrendSource,
    User,
    WorkerHeartbeat,
)

__all__ = [
    "ApiUsage",
    "AuditLog",
    "AuthChallenge",
    "AuthRateLimit",
    "AuthRecoveryCode",
    "AuthSession",
    "AuthTotpCredential",
    "Base",
    "Channel",
    "ChannelScheduleSlot",
    "ChannelSettings",
    "ContentIdea",
    "Job",
    "JobAttempt",
    "SocialAccount",
    "Trend",
    "TrendObservation",
    "TrendSource",
    "User",
    "WorkerHeartbeat",
]
