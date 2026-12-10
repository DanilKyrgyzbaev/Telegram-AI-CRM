"""AI-сценарист сериала «Своя в городе»: короткие серии для Reels, в каждой герои носят наш товар.

Серия — 3 сцены по 8 секунд с одной русской репликой в каждой. Сюжет продолжает прошлые опубликованные серии.
Описания сцен — по-английски: по ним видеомодель рисует кадры (app/services/series_video.py).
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
SCENES = 3
LINE_LIMIT = 70
# Сколько прошлых серий AI видит, чтобы продолжить сюжет
HISTORY = 5

# Внешность героев для видеомодели. У Ани и Макса есть портреты (app/assets/series) — лица не меняются от серии к серии
CHARACTERS = {
    "anya": ("Аня", "Anya: a 22-year-old woman with a shoulder-length chestnut bob with bangs, light freckles, "
                    "grey-green eyes, natural no-makeup look, slim build"),
    "max": ("Макс", "Max: a tall man about 25 with short dark hair and light stubble"),
    "liza": ("Лиза", "Liza: a 23-year-old woman with long straight black hair in a high ponytail, dark eyes, "
                     "bright red lipstick, confident look"),
}

SYSTEM_PROMPT = f"""Ты — сценарист короткого сериала «{SERIES_TITLE}» для Reels магазина одежды{{shop}}.
Каждая серия — 24 секунды: 3 сцены по 8 секунд. Сериал смотрят ради сюжета, а наша вещь живёт в кадре.

Герои:
- Аня (anya), 22 года: переехала в большой город, ищет работу дизайнером, снимает квартиру с подругой Лизой.
  Добрая, немного неуклюжая, вечно опаздывает, остроумная.
- Макс (max), около 25: сосед с 7 этажа, всегда с кофе, немного загадочный, явно симпатизирует Ане.
- Лиза (liza), 23 года: соседка по квартире и лучшая подруга Ани, прямолинейная, даёт советы.

Правила:
- Сюжет продолжает прошлые серии (они ниже): развивай линии, не повторяй ситуации.
- Сцена 1 — завязка, сцена 2 — развитие, сцена 3 — крючок или обрыв, чтобы ждали следующую серию.
- В каждой сцене ровно одна реплика по-русски, до {LINE_LIMIT} символов: её произносят за 3–5 секунд.
- Аня во всех сценах одета в нашу вещь (outfit). Вещь можно заметить или похвалить в диалоге, но без рекламных
  фраз, цен, названий магазина и маркетплейса.
- В сцене не больше двух героев. Без насилия, алкоголя, курения, интимных сцен, чужих брендов и реальных людей.
- Фильтры видеомодели отклоняют физический контакт и «аварии»: никаких столкновений, падений, толчков, пролитых
  напитков на людей, объятий и поцелуев. Драма — в репликах, взглядах и ситуациях, а не в действиях.
- place, action, sound и outfit пиши по-английски: коротко и конкретно, что видно и слышно в кадре.
- sound — только звуки сцены (шаги, город, лифт), без музыки: музыка заглушает реплики.
- title — название серии в 1–4 слова, без номера.
- outfit — как Аня носит нашу вещь и с чем (простые базовые вещи: белая футболка, белые кеды и т. п.).
  Нашу вещь называй только «the garment from the product photos»: НЕ пиши её цвет, ткань и фасон — их возьмут с фото,
  и любое твоё слово о цвете исказит товар. Остальные вещи образа — нейтральные (белое, серое, джинсы).
- caption — подпись к Reels по-русски: 1–3 коротких предложения с интригой, 1–2 эмодзи, 3–5 хэштегов в конце.
- summary — что случилось в серии, 1–2 предложения по-русски: по нему ты продолжишь сюжет в следующий раз."""

SCENE_SCHEMA = {
    "type": "object",
    "properties": {
        "place": {"type": "string"},
        "action": {"type": "string"},
        "characters": {"type": "array", "items": {"type": "string", "enum": list(CHARACTERS)}},
        "speaker": {"type": "string", "enum": list(CHARACTERS)},
        "line": {"type": "string"},
        "sound": {"type": "string"},
    },
    "required": ["place", "action", "characters", "speaker", "line", "sound"],
    "additionalProperties": False,
}
SCRIPT_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "outfit": {"type": "string"},
        "scenes": {"type": "array", "items": SCENE_SCHEMA},
        "caption": {"type": "string"},
    },
    "required": ["title", "summary", "outfit", "scenes", "caption"],
    "additionalProperties": False,
}


def parse_script(post: ChannelPost) -> dict[str, Any]:
    try:
        return json.loads(post.script or "{}")
    except json.JSONDecodeError:
        return {}


def caption_footer(number: int) -> str:
    return f"\n\n🎬 «{SERIES_TITLE}» · серия {number}\n🤖 Видео создано с помощью AI"


async def _previous(session: AsyncSession, post: ChannelPost) -> list[dict[str, Any]]:
    """Сценарии последних опубликованных серий — от старых к новым."""
    posts = await session.scalars(
        select(ChannelPost)
        .where(ChannelPost.kind == "episode", ChannelPost.status == "published", ChannelPost.id != post.id)
        .order_by(ChannelPost.published_at.desc())
        .limit(HISTORY)
    )
    return [script for p in reversed(list(posts)) if (script := parse_script(p))]


async def _number(session: AsyncSession, post: ChannelPost) -> int:
    published = await session.scalar(
        select(func.count()).select_from(ChannelPost)
        .where(ChannelPost.kind == "episode", ChannelPost.status == "published", ChannelPost.id != post.id)
    )
    return (published or 0) + 1


async def write_episode(session: AsyncSession, post: ChannelPost) -> dict[str, Any] | None:
    """Сценарий следующей серии (номер, сцены, подпись) или None, если AI не ответил."""
    product = post.product
    if product is None:
        return None
    number = await _number(session, post)
    history = "\n".join(f"Серия {s.get('number', '?')} «{s.get('title', '')}»: {s.get('summary', '')}"
                        for s in await _previous(session, post))
    task = (
        f"Напиши серию {number}.\n"
        f"Прошлые серии:\n{history or '— это первая серия: познакомь зрителя с Аней.'}\n\n"
        f"Наша вещь в этой серии: «{product.name}» ({product.category}). {product.description}"
    )
    if post.topic.strip():
        task += f"\nПожелание владельца к серии: {post.topic.strip()}"
    shop = get_settings().shop_name
    try:
        response = await client.beta.messages.create(
            model=get_settings().ai_model,
            max_tokens=4096,
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCRIPT_SCHEMA}},
            # При отказе модели запрос автоматически повторяется на резервной модели
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=SYSTEM_PROMPT.format(shop=f" {shop}" if shop else ""),
            messages=[{"role": "user", "content": task}],
        )
    except anthropic.APIError:
        logger.exception("Claude API error while writing episode %s", post.id)
        return None
    text = "".join(b.text for b in response.content if b.type == "text").strip()
    if response.stop_reason == "refusal" or not text:
        return None
    try:
        script = json.loads(text)
    except json.JSONDecodeError:
        return None
    scenes = [s for s in script["scenes"] if s["line"].strip()][:SCENES]
    if len(scenes) < SCENES:
        return None
    for scene in scenes:
        scene["line"] = scene["line"].strip()[:LINE_LIMIT]
        # Говорящий всегда в кадре
        if scene["speaker"] not in scene["characters"]:
            scene["characters"].append(scene["speaker"])
    script["scenes"], script["number"] = scenes, number
    return script


CHECK_PROMPT = """Фото 1 — наш товар из карточки маркетплейса. Фото 2 — кадр рекламного видео, где героиня должна быть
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
