"""Index Alias.public_alias.

Revision ID: 3f0c1b2a9d4e
Revises: fe38630490f9
Create Date: 2026-12-17 18:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '3f0c1b2a9d4e'
down_revision = 'fe38630490f9'
branch_labels = None
depends_on = None


INDEX_NAME = 'ix_aliases_public_alias'


def upgrade():
    # An earlier migration in the same upgrade may have dropped the table. The
    # app recreates it, with the index, after migrations are applied.
    if 'aliases' in sa.inspect(op.get_bind()).get_table_names():
        op.create_index(
            INDEX_NAME, 'aliases', ['public_alias'], postgresql_using='hash'
        )


def downgrade():
    op.drop_index(INDEX_NAME, table_name='aliases')
