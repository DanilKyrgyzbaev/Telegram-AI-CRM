"""AI studio: studio_messages (owner chat history shared by bot and admin)

Revision ID: f0b2d4e6a8c0
Revises: e8a0c2d4f6b8
Create Date: 2026-12-13 15:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = 'f0b2d4e6a8c0'
down_revision = 'e8a0c2d4f6b8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'studio_messages',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('role', sa.String(length=12), nullable=False),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('source', sa.String(length=12), server_default='telegram', nullable=False),
        sa.Column('created_at', sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    op.drop_table('studio_messages')
