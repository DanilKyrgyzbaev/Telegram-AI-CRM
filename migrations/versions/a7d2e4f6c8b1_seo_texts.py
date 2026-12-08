"""SEO texts: product description for the site and category texts

Revision ID: a7d2e4f6c8b1
Revises: f1c3a5e7b9d2
Create Date: 2026-12-08 21:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = 'a7d2e4f6c8b1'
down_revision = 'f1c3a5e7b9d2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('products', sa.Column('seo_text', sa.Text(), server_default='', nullable=False))
    op.create_table(
        'category_texts',
        sa.Column('category', sa.String(length=64), nullable=False),
        sa.Column('title', sa.String(length=160), server_default='', nullable=False),
        sa.Column('text', sa.Text(), server_default='', nullable=False),
        sa.PrimaryKeyConstraint('category'),
    )


def downgrade() -> None:
    op.drop_table('category_texts')
    op.drop_column('products', 'seo_text')
