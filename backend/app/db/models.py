"""Central import hub for SQLAlchemy ORM models discovered by Alembic.

Importing this module registers all implemented ORM tables on ``Base.metadata``
before Alembic autogeneration or metadata inspection runs.
"""

from app.db.base import Base
from app.models import (
    AuditLog,
    AuthChallenge,
    AuthRateLimit,
    AuthRecoveryCode,
    AuthSession,
    AuthTotpCredential,
    Channel,
    ChannelScheduleSlot,
    ChannelSettings,
    Job,
    JobAttempt,
    SocialAccount,
    User,
    WorkerHeartbeat,
)

__all__ = [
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
    "Job",
    "JobAttempt",
    "SocialAccount",
    "User",
    "WorkerHeartbeat",
]
