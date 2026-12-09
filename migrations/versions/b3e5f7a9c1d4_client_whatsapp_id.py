"""Clients from WhatsApp: whatsapp_id

Revision ID: b3e5f7a9c1d4
Revises: a7d2e4f6c8b1
Create Date: 2026-12-09 12:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = 'b3e5f7a9c1d4'
down_revision = 'a7d2e4f6c8b1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('clients', sa.Column('whatsapp_id', sa.String(length=32), nullable=True))
    op.create_index(op.f('ix_clients_whatsapp_id'), 'clients', ['whatsapp_id'], unique=True)


def downgrade() -> None:
    op.drop_index(op.f('ix_clients_whatsapp_id'), table_name='clients')
    op.drop_column('clients', 'whatsapp_id')
