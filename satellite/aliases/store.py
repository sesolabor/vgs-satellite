from datetime import datetime, timedelta
from typing import List, Optional

from sqlalchemy.orm.query import Query

from satellite.db import get_session, rollback_on_error
from satellite.db.models import Alias
from . import AliasGeneratorType


class AliasStore:
    def __init__(self, ttl: int = None):
        self._ttl = ttl

    @property
    def is_persistent(self):
        return self._ttl is None

    @rollback_on_error
    def get_by_value(
        self, value: str, generator_type: AliasGeneratorType = None
    ) -> List[Alias]:
        query = self._query().filter(Alias.value == value)
        if generator_type is not None:
            query = query.filter(Alias.alias_generator == generator_type)
        return query.order_by('created_at').all()

    @rollback_on_error
    def get_by_alias(self, alias: str) -> Optional[Alias]:
        return self._query().filter(Alias.public_alias == alias).first()

    def _query(self) -> Query:
        query = get_session().query(Alias)
        if self.is_persistent:
            return query.filter(Alias.expires_at.is_(None))
        return query.filter(Alias.expires_at >= datetime.utcnow())

    @rollback_on_error
    def save(self, alias: Alias):
        session = get_session()
        if not self.is_persistent:
            alias.expires_at = datetime.utcnow() + timedelta(seconds=self._ttl)
        session.add(alias)
        session.commit()

    @staticmethod
    @rollback_on_error
    def cleanup() -> int:
        session = get_session()
        result = (
            session.query(Alias).filter(Alias.expires_at < datetime.utcnow()).delete()
        )
        session.commit()
        return result
