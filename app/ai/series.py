"""Сериал «Своя в городе»: общее для сценария серии — номер, прошлые серии, подпись.

Сценарий пишет команда агентов AI-студии (app/ai/studio.py), снимает — app/services/series_video.py,
дубли проверяет QC (app/ai/qc.py).
"""

import html
import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ChannelPost

SERIES_TITLE = "Своя в городе"
LINE_LIMIT = 70
# Сколько прошлых серий AI видит, чтобы продолжить сюжет
HISTORY = 5


def parse_script(post: ChannelPost) -> dict[str, Any]:
    try:
        return json.loads(post.script or "{}")
    except json.JSONDecodeError:
        return {}


def caption_footer(number: int) -> str:
    return f"\n\n🎬 «{SERIES_TITLE}» · серия {number}\n🤖 Видео создано с помощью AI"


async def previous_episodes(session: AsyncSession, post: ChannelPost) -> list[dict[str, Any]]:
    """Сценарии последних опубликованных серий — от старых к новым."""
    posts = await session.scalars(
        select(ChannelPost)
        .where(ChannelPost.kind == "episode", ChannelPost.status == "published", ChannelPost.id != post.id)
        .order_by(ChannelPost.published_at.desc())
        .limit(HISTORY)
    )
    return [script for p in reversed(list(posts)) if (script := parse_script(p))]


async def episode_number(session: AsyncSession, post: ChannelPost) -> int:
    published = await session.scalar(
        select(func.count()).select_from(ChannelPost)
        .where(ChannelPost.kind == "episode", ChannelPost.status == "published", ChannelPost.id != post.id)
    )
    return (published or 0) + 1


def episode_caption(script: dict[str, Any]) -> str:
    """Подпись к серии или рекламному ролику в HTML-разметке Telegram (как у постов в канал)."""
    caption = html.escape(script["caption"].strip(), quote=False)
    if script.get("format") == "product_demo" or not script.get("number"):
        # Рекламный ролик — не серия: без номера и названия сериала
        return caption + "\n\n🤖 Видео создано с помощью AI"
    return caption + caption_footer(script["number"])
