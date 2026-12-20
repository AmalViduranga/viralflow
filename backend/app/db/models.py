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
    ChannelSettings,
    SocialAccount,
    User,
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
    "ChannelSettings",
    "SocialAccount",
    "User",
]
