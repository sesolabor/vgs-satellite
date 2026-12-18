import uuid
from datetime import datetime
from typing import List

from sqlalchemy import Column, DateTime, Enum, ForeignKey, Integer, JSON, String
from sqlalchemy.ext.orderinglist import ordering_list
from sqlalchemy.orm import relationship

from satellite.aliases import AliasGeneratorType, AliasStoreType
from satellite.routes import Operation, Phase, RouteType
from satellite.transformers import TransformerType
from .base import Base


def position_order(model) -> list:
    """The order of routes, or of a route's filters.

    Two instances editing at once can give two rows the same position, and an
    instance running a version from before positions stores none. Those rows
    keep the order they were created in. "IS NULL" works where "NULLS LAST"
    needs SQLite 3.30.
    """
    return [model.position.is_(None), model.position, model.created_at, model.id]


class Route(Base):
    __tablename__ = 'rule_chains'

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    created_at = Column(DateTime, default=lambda: datetime.utcnow())
    # Routes are matched in this order. The routes manager sets it.
    position = Column(Integer)
    protocol = Column(String)
    source_endpoint = Column(String)
    destination_override_endpoint = Column(String)
    host_endpoint = Column(String)
    port = Column(Integer)
    tags = Column(JSON)
    rule_entries_list = relationship(
        'RuleEntry',
        back_populates='rule_chain',
        cascade='all, delete, delete-orphan',
        passive_deletes=True,
        # Filters keep the order of the list they were saved from.
        order_by=lambda: position_order(RuleEntry),
        collection_class=ordering_list('position'),
    )

    @property
    def route_type(self) -> RouteType:
        return RouteType.OUTBOUND if self.is_outbound() else RouteType.INBOUND

    def is_outbound(self) -> bool:
        return self.destination_override_endpoint == '*'


class RuleEntry(Base):
    __tablename__ = 'rule_entries'

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    created_at = Column(DateTime, default=lambda: datetime.utcnow())
    # Set from the filter's index in Route.rule_entries_list.
    position = Column(Integer)
    route_id = Column(String, ForeignKey('rule_chains.id', ondelete='CASCADE'))
    rule_chain = relationship('Route', back_populates='rule_entries_list')
    phase = Column(Enum(Phase, create_constraint=False, native_enum=False))
    operation = Column(Enum(Operation, create_constraint=False, native_enum=False))
    token_manager = Column(
        Enum(AliasStoreType, create_constraint=False, native_enum=False)
    )
    public_token_generator = Column(
        Enum(AliasGeneratorType, create_constraint=False, native_enum=False)
    )
    transformer = Column(
        Enum(TransformerType, create_constraint=False, native_enum=False)
    )
    transformer_config = Column(JSON)
    transformer_config_map = Column(JSON)
    targets = Column(JSON)
    classifiers = Column(JSON)
    expression_snapshot = Column(JSON)
    operations = Column(JSON)

    @property
    def has_operations(self) -> bool:
        return bool(self.operations)

    @property
    def operations_config(self) -> List[dict]:
        return self.operations
