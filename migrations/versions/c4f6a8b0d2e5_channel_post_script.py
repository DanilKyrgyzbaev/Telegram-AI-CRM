"""AI series episodes: channel_posts.script

Revision ID: c4f6a8b0d2e5
Revises: b3e5f7a9c1d4
Create Date: 2026-12-10 12:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = 'c4f6a8b0d2e5'
down_revision = 'b3e5f7a9c1d4'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('channel_posts', sa.Column('script', sa.Text(), server_default='', nullable=False))


def downgrade() -> None:
    op.drop_column('channel_posts', 'script')
