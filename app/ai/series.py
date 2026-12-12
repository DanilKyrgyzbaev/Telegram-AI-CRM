"""Сериал «Своя в городе»: общее для сценария серии — номер, прошлые серии, подпись, проверка вещи на кадре.

Сценарий пишет команда агентов AI-студии (app/ai/studio.py), снимает — app/services/series_video.py.
"""

import html
import json
import logging
from typing import Any

import anthropic
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.manager import client
from app.ai.photo_picker import _thumb
from app.config import get_settings
from app.models import ChannelPost

logger = logging.getLogger(__name__)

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


CHECK_PROMPT = """Фото 1 — наш товар из карточки маркетплейса. Фото 2 — кадр рекламного видео, где герой (героиня) должен быть
в этой же вещи. Совпадает ли вещь на кадре с товаром: тот же тип вещи, тот же цвет, похожий крой и детали
(молния, капюшон, карманы, ширина штанин)? Мелкие отличия складок и освещения — не важны; другой цвет,
другой тип вещи или вещи нет в кадре — не совпадает.
Ответь JSON: {"match": true/false, "reason": "коротко по-русски, что не так (или пусто)"}."""
CHECK_SCHEMA = {
    "type": "object",
    "properties": {"match": {"type": "boolean"}, "reason": {"type": "string"}},
    "required": ["match", "reason"],
    "additionalProperties": False,
}


async def check_frame(product_photo: bytes, frame: bytes) -> tuple[bool, str]:
    """Claude сверяет вещь на кадре с фото товара. Если проверить не удалось — пропускаем кадр (True)."""
    content = [
        {"type": "text", "text": "Фото 1:"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": _thumb(product_photo)}},
        {"type": "text", "text": "Фото 2:"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": _thumb(frame)}},
        {"type": "text", "text": CHECK_PROMPT},
    ]
    try:
        response = await client.beta.messages.create(
            model=get_settings().ai_model,
            max_tokens=1024,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": CHECK_SCHEMA}},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[{"role": "user", "content": content}],
        )
        data = json.loads("".join(b.text for b in response.content if b.type == "text"))
        return bool(data["match"]), str(data["reason"])
    except (anthropic.APIError, json.JSONDecodeError, KeyError, TypeError):
        logger.exception("Frame check failed")
        return True, ""


def episode_caption(script: dict[str, Any]) -> str:
    """Подпись к серии в HTML-разметке Telegram (как у постов в канал)."""
    return html.escape(script["caption"].strip(), quote=False) + caption_footer(script["number"])
