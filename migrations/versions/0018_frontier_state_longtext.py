"""crawler_targets: widen frontier_state from TEXT to LONGTEXT

Revision ID: 0018
Revises: 0017
Create Date: 2026-08-27

0015 created frontier_state as TEXT, which MariaDB caps at 65,535 bytes. A real
BFS frontier does not fit: even a few hundred queued URLs overflow it, so every
attempt to persist a frontier for a large target either errored or truncated,
leaving frontier_state NULL and making crawl_incremental permanently unusable.
The application now caps the frontier at nutch._MAX_FRONTIER_URLS entries
(~2MB of JSON), which needs a column wider than TEXT.

SQLite (test fixture) has no separate TEXT size classes, so this is a no-op
there and the migration is skipped on non-MySQL dialects.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = '0018'
down_revision = '0017'
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "mysql":
        return
    op.alter_column(
        'crawler_targets',
        'frontier_state',
        existing_type=sa.Text(),
        type_=mysql.LONGTEXT(),
        existing_nullable=True,
    )


def downgrade():
    if op.get_bind().dialect.name != "mysql":
        return
    op.alter_column(
        'crawler_targets',
        'frontier_state',
        existing_type=mysql.LONGTEXT(),
        type_=sa.Text(),
        existing_nullable=True,
    )
