"""Сериал: общее для сценария серии — название и начало текущего сериала, номер, прошлые серии, подпись.

Владелец может начать новый сериал (services/studio.start_series): тогда номера серий и «прошлые серии» для
сценариста считаются заново, с даты начала, а старые серии остаются в канале как были.

Сценарий пишет команда агентов AI-студии (app/ai/studio.py), снимает — app/services/series_video.py,
дубли проверяет QC (app/ai/qc.py).
"""

import html
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AppSetting, ChannelPost

# Первый сериал студии — пока владелец не начал новый
SERIES_TITLE = "Своя в городе"
SERIES_KEY = "studio_series"
LINE_LIMIT = 70
# Сколько прошлых серий AI видит, чтобы продолжить сюжет
HISTORY = 5


@dataclass
class Series:
    title: str
    since: datetime | None  # с этого момента (UTC) считаются серии сериала; None — с самого начала


async def current_series(session: AsyncSession) -> Series:
    stored = await session.get(AppSetting, SERIES_KEY)
    try:
        data = json.loads(stored.value) if stored else {}
        since = datetime.fromisoformat(data["since"]) if data.get("since") else None
    except (ValueError, TypeError, KeyError):
        data, since = {}, None
    return Series(title=data.get("title") or SERIES_TITLE, since=since)


async def set_series(session: AsyncSession, title: str, since: datetime) -> None:
    value = json.dumps({"title": title, "since": since.isoformat()}, ensure_ascii=False)
    stored = await session.get(AppSetting, SERIES_KEY)
    if stored is None:
        session.add(AppSetting(key=SERIES_KEY, value=value))
    else:
        stored.value = value


def series_title(script: dict[str, Any]) -> str:
    """Название сериала, в котором снята серия (у старых сценариев его нет — это первый сериал)."""
    return str(script.get("series") or SERIES_TITLE)


def _this_series(series: Series):
    """Условие «серия вышла в текущем сериале»."""
    published = ChannelPost.kind == "episode", ChannelPost.status == "published"
    return (*published, ChannelPost.published_at >= series.since) if series.since else published


def parse_script(post: ChannelPost) -> dict[str, Any]:
    try:
        return json.loads(post.script or "{}")
    except json.JSONDecodeError:
        return {}


def caption_footer(number: int, title: str = SERIES_TITLE) -> str:
    return f"\n\n🎬 «{title}» · серия {number}\n🤖 Видео создано с помощью AI"


async def previous_episodes(session: AsyncSession, post: ChannelPost) -> list[dict[str, Any]]:
    """Сценарии последних опубликованных серий текущего сериала — от старых к новым."""
    series = await current_series(session)
    posts = await session.scalars(
        select(ChannelPost)
        .where(*_this_series(series), ChannelPost.id != post.id)
        .order_by(ChannelPost.published_at.desc())
        .limit(HISTORY)
    )
    return [script for p in reversed(list(posts)) if (script := parse_script(p))]


async def episode_number(session: AsyncSession, post: ChannelPost) -> int:
    series = await current_series(session)
    published = await session.scalar(
        select(func.count()).select_from(ChannelPost).where(*_this_series(series), ChannelPost.id != post.id)
    )
    return (published or 0) + 1


def episode_caption(script: dict[str, Any]) -> str:
    """Подпись к серии или рекламному ролику в HTML-разметке Telegram (как у постов в канал)."""
    caption = html.escape(script["caption"].strip(), quote=False)
    if script.get("format") == "product_demo" or not script.get("number"):
        # Рекламный ролик — не серия: без номера и названия сериала
        return caption + "\n\n🤖 Видео создано с помощью AI"
    return caption + caption_footer(script["number"], series_title(script))
