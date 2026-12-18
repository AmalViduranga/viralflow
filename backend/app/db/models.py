"""Central import hub for SQLAlchemy ORM models discovered by Alembic.

Importing this module registers all implemented ORM tables on ``Base.metadata``
before Alembic autogeneration or metadata inspection runs.
"""

from app.db.base import Base
from app.models import (
    Channel,
    ChannelSettings,
    SocialAccount,
    User,
)

__all__ = [
    "Base",
    "Channel",
    "ChannelSettings",
    "SocialAccount",
    "User",
]
