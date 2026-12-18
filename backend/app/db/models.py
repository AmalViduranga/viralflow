"""Central import hub for SQLAlchemy ORM models discovered by Alembic.

Future tasks will import concrete model modules here so that all ORM tables
register with ``Base.metadata`` before Alembic autogeneration inspects
metadata. No business models are implemented yet.
"""

from app.db.base import Base

__all__ = ["Base"]
