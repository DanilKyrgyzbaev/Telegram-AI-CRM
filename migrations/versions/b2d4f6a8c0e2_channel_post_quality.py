"""AI studio: channel_posts.quality (quality mode of an episode or ad)

Revision ID: b2d4f6a8c0e2
Revises: a1c3e5f7b9d1
Create Date: 2026-12-13 23:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = 'b2d4f6a8c0e2'
down_revision = 'a1c3e5f7b9d1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('channel_posts', sa.Column('quality', sa.String(length=16), server_default='standard', nullable=False))


def downgrade() -> None:
    op.drop_column('channel_posts', 'quality')
