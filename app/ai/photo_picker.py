"""AI выбирает для сайта фото товара без надписей-инфографики маркетплейса.

Первое фото карточки WB обычно с крупными надписями («OVERSIZE», стрелки, значки) — на сайте бренда это
выглядит как маркетплейс. Claude смотрит первые фото карточки и выбирает чистое, где вещь видно лучше всего.
"""

import base64
import io
import json
import logging

import anthropic
from PIL import Image

from app.ai.manager import client
from app.config import get_settings
from app.models import Product
from app.services.wb_images import product_photos

logger = logging.getLogger(__name__)

CANDIDATES = 6
THUMB_WIDTH = 384

PROMPT = """Это фото одной вещи из карточки маркетплейса, по порядку (фото 1, фото 2, …).
Выбери одно фото для сайта премиального бренда одежды:
- без надписей, крупного текста, стрелок, значков и коллажей (логотип на самой одежде — можно);
- вещь хорошо видно целиком, лучше на модели, кадр выглядит как фотосъёмка, а не как реклама.
Если чистых фото нет, выбери то, где надписей меньше всего.
Ответь JSON: {"photo": номер, "clean": true, если на выбранном фото совсем нет надписей, иначе false}."""

SCHEMA = {
    "type": "object",
    "properties": {"photo": {"type": "integer"}, "clean": {"type": "boolean"}},
    "required": ["photo", "clean"],
    "additionalProperties": False,
}


def _thumb(jpeg: bytes) -> str:
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    image.thumbnail((THUMB_WIDTH, THUMB_WIDTH * 2))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=80)
    return base64.standard_b64encode(buffer.getvalue()).decode()


async def pick_site_photo(product: Product) -> bool:
    """Записывает в товар номер лучшего фото (site_photo) и нет ли на нём надписей (site_photo_clean).
    False — фото не скачались или AI не ответил; товар тогда не меняется."""
    if not product.wb_article:
        return False
    photos = await product_photos(product.wb_article, CANDIDATES)
    if not photos:
        return False
    content: list[dict] = []
    for number, photo in enumerate(photos, start=1):
        content.append({"type": "text", "text": f"Фото {number}:"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": _thumb(photo)}})
    content.append({"type": "text", "text": PROMPT})
    try:
        response = await client.beta.messages.create(
            model=get_settings().ai_model,
            max_tokens=2048,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
            # При отказе модели запрос автоматически повторяется на резервной модели
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[{"role": "user", "content": content}],
        )
    except anthropic.APIError:
        logger.exception("Claude API error while picking photo for product %s", product.id)
        return False
    if response.stop_reason == "refusal":
        return False
    try:
        data = json.loads("".join(b.text for b in response.content if b.type == "text"))
        number, clean = int(data["photo"]), bool(data["clean"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return False
    if not 1 <= number <= len(photos):
        return False
    product.site_photo, product.site_photo_clean = number, clean
    return True
