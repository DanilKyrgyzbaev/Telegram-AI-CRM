"""AI studio: studio_jobs (durable queue for episode script and shooting jobs)

Revision ID: a1c3e5f7b9d1
Revises: f0b2d4e6a8c0
Create Date: 2026-12-13 20:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = 'a1c3e5f7b9d1'
down_revision = 'f0b2d4e6a8c0'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'studio_jobs',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('post_id', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=16), nullable=False),
        sa.Column('status', sa.String(length=16), server_default='queued', nullable=False),
        sa.Column('stage', sa.String(length=16), server_default='', nullable=False),
        sa.Column('request', sa.Text(), server_default='', nullable=False),
        sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
        sa.Column('max_attempts', sa.Integer(), server_default='3', nullable=False),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('run_after', sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column('heartbeat_at', sa.DateTime(), nullable=True),
        sa.Column('worker', sa.String(length=64), server_default='', nullable=False),
        sa.Column('created_at', sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column('started_at', sa.DateTime(), nullable=True),
        sa.Column('finished_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['post_id'], ['channel_posts.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    # На одну серию — не больше одной активной задачи: два исполнителя не оплатят одну съёмку дважды
    op.create_index('uq_studio_jobs_active_post', 'studio_jobs', ['post_id'], unique=True,
                    postgresql_where=sa.text("status IN ('queued', 'running')"))
    op.create_index('ix_studio_jobs_queue', 'studio_jobs', ['status', 'run_after'])


def downgrade() -> None:
    op.drop_index('ix_studio_jobs_queue', table_name='studio_jobs')
    op.drop_index('uq_studio_jobs_active_post', table_name='studio_jobs')
    op.drop_table('studio_jobs')
