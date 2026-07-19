"""crawl_jobs: add indexes on started_at and status

Revision ID: 0017
Revises: 0016
Create Date: 2026-07-18

"""
from alembic import op
import sqlalchemy as sa

revision = '0017'
down_revision = '0016'
branch_labels = None
depends_on = None


def upgrade():
    op.create_index(
        'ix_crawl_jobs_started_at',
        'crawl_jobs',
        [sa.text('started_at DESC')],
    )
    op.create_index(
        'ix_crawl_jobs_status',
        'crawl_jobs',
        ['status'],
    )


def downgrade():
    op.drop_index('ix_crawl_jobs_status', table_name='crawl_jobs')
    op.drop_index('ix_crawl_jobs_started_at', table_name='crawl_jobs')
