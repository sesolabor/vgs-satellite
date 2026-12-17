"""Store the position of each route and filter.

Revision ID: 8b2d4c6e1f3a
Revises: 3f0c1b2a9d4e
Create Date: 2026-12-17 22:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

from satellite.db import fill_missing_positions, has_table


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

    for table in [ROUTES, FILTERS]:
        # An earlier migration in the same upgrade may have dropped a table.
        # The app recreates it, with the column, after migrations are applied.
        if not has_table(bind, table):
            continue
        # SQLite commits each statement on its own, so a run stopped before
        # the revision is recorded may have added the column already.
        # get_columns() finds the table the way has_table() does.
        columns = [column['name'] for column in sa.inspect(bind).get_columns(table)]
        if 'position' not in columns:
            op.add_column(table, sa.Column('position', sa.Integer(), nullable=True))
        fill_missing_positions(bind, table, tiebreaker)


def downgrade():
    # Not batch mode: on SQLite it copies and drops rule_chains, and dropping
    # it deletes every filter through the foreign key. Dropping a column needs
    # SQLite 3.35 or later.
    for table in [FILTERS, ROUTES]:
        op.drop_column(table, 'position')
