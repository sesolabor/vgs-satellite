import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime, Enum, Index, String

from satellite.aliases import AliasGeneratorType
from .base import Base


class Alias(Base):
    __tablename__ = 'aliases'
    __table_args__ = (
        # Postgres B-tree index entries are limited to ~2.7KB, while some
        # aliases are as long as the redacted value. Hash index entries are not.
        Index('ix_aliases_public_alias', 'public_alias', postgresql_using='hash'),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    created_at = Column(DateTime, default=lambda: datetime.utcnow())
    value = Column(String)
    alias_generator = Column(
        Enum(AliasGeneratorType, create_constraint=False, native_enum=False)
    )
    public_alias = Column(String)
    expires_at = Column(DateTime)
