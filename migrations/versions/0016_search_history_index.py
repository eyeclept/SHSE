"""search_history: add composite index on (user_id, timestamp)

Revision ID: 0016
Revises: 0015
Create Date: 2026-07-13

"""
from alembic import op
import sqlalchemy as sa

revision = '0016'
down_revision = '0015'
branch_labels = None
depends_on = None


def upgrade():
    op.create_index(
        'ix_search_history_user_id_timestamp',
        'search_history',
        ['user_id', sa.text('timestamp DESC')],
    )


def downgrade():
    op.drop_index('ix_search_history_user_id_timestamp', table_name='search_history')
