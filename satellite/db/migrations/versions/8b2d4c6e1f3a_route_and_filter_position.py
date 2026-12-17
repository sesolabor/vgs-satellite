"""Store the position of each route and filter.

Revision ID: 8b2d4c6e1f3a
Revises: 3f0c1b2a9d4e
Create Date: 2026-12-17 22:00:00.000000

"""
from collections import defaultdict

from alembic import op
import sqlalchemy as sa

from satellite.db import has_table


# revision identifiers, used by Alembic.
revision = '8b2d4c6e1f3a'
down_revision = '3f0c1b2a9d4e'
branch_labels = None
depends_on = None


ROUTES = 'rule_chains'
FILTERS = 'rule_entries'


def upgrade():
    bind = op.get_bind()
    # Keep the order the app showed before: by creation time, and rows created
    # at the same time in the order they are stored.
    tiebreaker = 'rowid' if bind.dialect.name == 'sqlite' else 'ctid'

    # An earlier migration in the same upgrade may have dropped a table. The
    # app recreates it, with the column, after migrations are applied.
    if has_table(bind, ROUTES):
        op.add_column(ROUTES, sa.Column('position', sa.Integer(), nullable=True))
        rows = bind.execute(
            f'SELECT id FROM {ROUTES} ORDER BY created_at, {tiebreaker}'
        )
        _set_positions(
            bind,
            ROUTES,
            [
                {'id': route_id, 'position': position}
                for position, (route_id,) in enumerate(rows)
            ],
        )

    if has_table(bind, FILTERS):
        op.add_column(FILTERS, sa.Column('position', sa.Integer(), nullable=True))
        rows = bind.execute(
            f'SELECT id, route_id FROM {FILTERS} '
            f'ORDER BY route_id, created_at, {tiebreaker}'
        )
        next_positions = defaultdict(int)
        positions = []
        for filter_id, route_id in rows:
            positions.append({'id': filter_id, 'position': next_positions[route_id]})
            next_positions[route_id] += 1
        _set_positions(bind, FILTERS, positions)


def downgrade():
    # Not batch mode: on SQLite it copies and drops rule_chains, and dropping
    # it deletes every filter through the foreign key. Dropping a column needs
    # SQLite 3.35 or later.
    for table in [FILTERS, ROUTES]:
        op.drop_column(table, 'position')


def _set_positions(bind, table: str, positions: list):
    if positions:
        bind.execute(
            sa.text(f'UPDATE {table} SET position = :position WHERE id = :id'),
            positions,
        )
