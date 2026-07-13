"""crawler_targets: add frontier_state column (persisted BFS frontier for incremental crawl)

Revision ID: 0015
Revises: 0014
Create Date: 2026-07-12

"""
from alembic import op
import sqlalchemy as sa

revision = '0015'
down_revision = '0014'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'crawler_targets',
        sa.Column('frontier_state', sa.Text(), nullable=True),
    )


def downgrade():
    op.drop_column('crawler_targets', 'frontier_state')
