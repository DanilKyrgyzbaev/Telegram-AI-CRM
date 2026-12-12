"""Аналитик товара: перед рекламным роликом разбирает вещь по фото и карточке Wildberries — только факты.

Рекламный сценарий пишется строго по этим фактам: что это за вещь, материал, посадка, сезон, кому и где носить.
Отдельно — чего обещать нельзя (того, что не следует из карточки): так в рекламе не появляются ложные характеристики.
"""

import logging
from typing import Any

from app.ai.photo_picker import _thumb
from app.ai.studio import _ask
from app.models import Product

logger = logging.getLogger(__name__)

ANALYST_PROMPT = """Ты — аналитик товара для рекламы магазина одежды. По фото и карточке Wildberries выпиши ФАКТЫ
о вещи — только то, что видно на фото или написано в карточке. Ничего не додумывай: если состав или сезон не указан —
не пиши его. Всё по-русски, коротко.
- what — что это за вещь, одной фразой (тип, силуэт, цвет);
- features — 3–6 заметных особенностей (крой, детали, фурнитура, фактура);
- material — состав и ткань, если указаны, иначе пусто;
- fit — посадка и как сидит, если понятно;
- season — сезон и погода, если указаны или очевидны по вещи;
- audience — кому подойдёт (стиль, ситуация);
- use_cases — 2–4 ситуации, где её носить;
- selling_points — 2–4 честных аргумента «почему купить», только из фактов выше;
- do_not_claim — чего НЕЛЬЗЯ обещать в рекламе, потому что этого нет в карточке (например: «водонепроницаемость»,
  «утеплитель», «100% хлопок», если не указано)."""
FACTS_SCHEMA = {
    "type": "object",
    "properties": {
        "what": {"type": "string"},
        "features": {"type": "array", "items": {"type": "string"}},
        "material": {"type": "string"},
        "fit": {"type": "string"},
        "season": {"type": "string"},
        "audience": {"type": "string"},
        "use_cases": {"type": "array", "items": {"type": "string"}},
        "selling_points": {"type": "array", "items": {"type": "string"}},
        "do_not_claim": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["what", "features", "material", "fit", "season", "audience", "use_cases", "selling_points",
                 "do_not_claim"],
    "additionalProperties": False,
}
PHOTOS_SHOWN = 3


def card_text(product: Product) -> str:
    parts = [f"Название: {product.name}", f"Категория: {product.category}", f"Цена: {product.price:.0f} ₽"]
    if product.description:
        parts.append(f"Описание: {product.description}")
    if product.specs:
        parts.append(f"Характеристики с карточки WB:\n{product.specs}")
    return "\n".join(parts)


async def analyze(product: Product, photos: list[bytes]) -> dict[str, Any] | None:
    """Факты о товаре для рекламы или None, если аналитик не ответил (тогда сценарист работает по карточке)."""
    content: list[dict[str, Any]] = []
    for n, photo in enumerate(photos[:PHOTOS_SHOWN], 1):
        content += [{"type": "text", "text": f"Фото {n}:"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": _thumb(photo)}}]
    content.append({"type": "text", "text": f"Карточка товара:\n{card_text(product)}"})
    return await _ask("product_analyst", ANALYST_PROMPT, content, FACTS_SCHEMA, effort="low", max_tokens=4096)


def facts_text(facts: dict[str, Any] | None, product: Product) -> str:
    """Факты для сценариста и продюсера; без анализа — карточка как есть."""
    if not facts:
        return card_text(product)
    lines = [f"Что это: {facts['what']}"]
    for label, key in (("Особенности", "features"), ("Где носить", "use_cases"), ("Почему купить", "selling_points")):
        if facts.get(key):
            lines.append(f"{label}: " + "; ".join(facts[key]))
    for label, key in (("Материал", "material"), ("Посадка", "fit"), ("Сезон", "season"), ("Кому", "audience")):
        if facts.get(key):
            lines.append(f"{label}: {facts[key]}")
    if facts.get("do_not_claim"):
        lines.append("НЕЛЬЗЯ обещать (этого нет в карточке): " + "; ".join(facts["do_not_claim"]))
    lines.append(f"Цена: {product.price:.0f} ₽")
    return "\n".join(lines)
