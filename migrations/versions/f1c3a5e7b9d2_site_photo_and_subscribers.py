"""product site photo and website subscribers

Revision ID: f1c3a5e7b9d2
Revises: e5b9c2d7f3a1
Create Date: 2026-12-08 18:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = 'f1c3a5e7b9d2'
down_revision = 'e5b9c2d7f3a1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('products', sa.Column('site_photo', sa.Integer(), server_default='0', nullable=False))
    op.add_column('products', sa.Column('site_photo_clean', sa.Boolean(), server_default='false', nullable=False))
    op.create_table(
        'subscribers',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('email', sa.String(length=255), nullable=False),
        sa.Column('gender', sa.String(length=8), server_default='none', nullable=False),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('email'),
    )


def downgrade() -> None:
    op.drop_table('subscribers')
    op.drop_column('products', 'site_photo_clean')
    op.drop_column('products', 'site_photo')
