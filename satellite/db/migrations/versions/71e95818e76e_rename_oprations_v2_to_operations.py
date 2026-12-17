"""Rename oprations_v2 to operations.

Revision ID: 71e95818e76e
Revises: e5af5cb8c05c
Create Date: 2021-01-15 12:35:22.826630

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '71e95818e76e'
down_revision = 'e5af5cb8c05c'
branch_labels = None
depends_on = None


def upgrade():
    # The previous migration drops the table. The app recreates it after
    # migrations are applied.
    if 'rule_entries' not in sa.inspect(op.get_bind()).get_table_names():
        return
    with op.batch_alter_table('rule_entries') as batch_op:
        batch_op.add_column(sa.Column('operations', sa.JSON(), nullable=True))
        batch_op.drop_column('operations_v2')


def downgrade():
    with op.batch_alter_table('rule_entries') as batch_op:
        batch_op.add_column(sa.Column('operations_v2', sa.JSON(), nullable=True))
        batch_op.drop_column('operations')
