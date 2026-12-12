"""AI studio: studio_actors (cast of the series)

Revision ID: d5e7f9a1b3c6
Revises: c4f6a8b0d2e5
Create Date: 2026-12-12 12:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = 'd5e7f9a1b3c6'
down_revision = 'c4f6a8b0d2e5'
branch_labels = None
depends_on = None

# Герои сериала «Своя в городе», которые раньше были прописаны в коде (app/ai/series.py)
CAST = [
    {
        "slug": "anya", "name": "Аня", "role": "main",
        "appearance": "a 22-year-old woman with a shoulder-length chestnut bob with bangs, light freckles, "
                      "grey-green eyes, natural no-makeup look, slim build",
        "personality": "22 года: переехала в большой город, ищет работу дизайнером, снимает квартиру с подругой Лизой. "
                       "Добрая, немного неуклюжая, вечно опаздывает, остроумная.",
        "voice": "young woman, warm light mezzo-soprano, quick lively speech with a smile, a bit of self-irony",
    },
    {
        "slug": "max", "name": "Макс", "role": "main",
        "appearance": "a tall man about 25 with short dark hair and light stubble",
        "personality": "Около 25: сосед с 7 этажа, всегда с кофе, немного загадочный, явно симпатизирует Ане.",
        "voice": "young man, calm low baritone, unhurried speech, slightly teasing tone",
    },
    {
        "slug": "liza", "name": "Лиза", "role": "main",
        "appearance": "a 23-year-old woman with long straight black hair in a high ponytail, dark eyes, "
                      "bright red lipstick, confident look",
        "personality": "23 года: соседка по квартире и лучшая подруга Ани, прямолинейная, даёт советы.",
        "voice": "young woman, clear confident alto, fast direct speech, ironic intonation",
    },
]


def upgrade() -> None:
    actors = op.create_table(
        'studio_actors',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('slug', sa.String(length=32), nullable=False),
        sa.Column('name', sa.String(length=64), nullable=False),
        sa.Column('role', sa.String(length=16), server_default='secondary', nullable=False),
        sa.Column('appearance', sa.Text(), server_default='', nullable=False),
        sa.Column('personality', sa.Text(), server_default='', nullable=False),
        sa.Column('voice', sa.Text(), server_default='', nullable=False),
        sa.Column('portrait_at', sa.DateTime(), nullable=True),
        sa.Column('is_active', sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column('created_by', sa.String(length=8), server_default='owner', nullable=False),
        sa.Column('created_at', sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('slug'),
    )
    op.bulk_insert(actors, CAST)


def downgrade() -> None:
    op.drop_table('studio_actors')
