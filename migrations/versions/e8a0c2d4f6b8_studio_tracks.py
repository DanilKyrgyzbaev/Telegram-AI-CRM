"""AI studio: studio_tracks (music library)

Revision ID: e8a0c2d4f6b8
Revises: d5e7f9a1b3c6
Create Date: 2026-12-13 12:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = 'e8a0c2d4f6b8'
down_revision = 'd5e7f9a1b3c6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'studio_tracks',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('title', sa.String(length=128), nullable=False),
        sa.Column('mood', sa.Text(), server_default='', nullable=False),
        sa.Column('source', sa.String(length=8), server_default='upload', nullable=False),
        sa.Column('prompt', sa.Text(), server_default='', nullable=False),
        sa.Column('duration', sa.Float(), server_default='0', nullable=False),
        sa.Column('is_active', sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column('created_at', sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    op.drop_table('studio_tracks')
