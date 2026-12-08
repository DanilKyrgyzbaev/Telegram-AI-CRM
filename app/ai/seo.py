"""AI пишет тексты для сайта, которые помогают поисковикам (Google, Яндекс) и AI-ассистентам понять товар.

Только по данным карточки Wildberries и нашего каталога: никаких выдуманных свойств, отзывов и обещаний.
"""

import json
import logging

import anthropic

from app.ai.manager import client
from app.config import get_settings
from app.models import Product
from app.services.wb_cards import fetch_card

logger = logging.getLogger(__name__)

PRODUCT_PROMPT = """Ты — копирайтер интернет-магазина одежды {shop}. Напиши описание товара для его страницы на сайте.
Текст читают покупатели и поисковики (Google, Яндекс), поэтому он должен быть полезным и естественным.

Требования:
- 3–4 коротких абзаца, всего 600–1000 символов, обычный текст без Markdown, заголовков, списков и эмодзи;
- о чём писать: что это за вещь и для кого, крой и посадка, материал и ощущения, сезон, с чем носить и куда надеть,
  как подобрать размер (по таблице размеров; помочь может наш Telegram-бот);
- естественно упомяни категорию и ключевые свойства так, как их ищут люди (например, «широкие брюки палаццо с начёсом»),
  без перечисления ключевых слов подряд;
- в конце — одно предложение, что купить можно на Wildberries;
- используй ТОЛЬКО факты из данных ниже: не выдумывай состав, свойства, страну производства, отзывы и гарантии;
- не пиши цену (она меняется) и не повторяй название товара в каждом абзаце."""

CATEGORY_PROMPT = """Ты — копирайтер интернет-магазина одежды {shop}. Напиши текст для страницы категории «{category}» на сайте
и заголовок страницы для поисковиков. Ниже — товары этой категории.

Ответь JSON: {{"title": "...", "text": "..."}}
- title — до 60 символов, как люди ищут такие вещи, с названием магазина в конце через « — »
  (пример: «Широкие спортивные брюки оверсайз — {shop}»);
- text — 2 коротких абзаца, 350–600 символов, обычный текст без Markdown и эмодзи: какие модели есть в категории,
  для кого и куда их носить, как выбрать; упомяни, что купить можно на Wildberries;
- используй только факты из списка товаров, ничего не выдумывай, цены не пиши."""

CATEGORY_SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "text": {"type": "string"}},
    "required": ["title", "text"],
    "additionalProperties": False,
}


def _shop() -> str:
    return get_settings().shop_name or "магазина"


async def _ask(system: str, task: str, schema: dict | None = None) -> str | None:
    output_config: dict = {"effort": "low"}
    if schema:
        output_config["format"] = {"type": "json_schema", "schema": schema}
    try:
        response = await client.beta.messages.create(
            model=get_settings().ai_model,
            max_tokens=4096,
            output_config=output_config,
            # При отказе модели запрос автоматически повторяется на резервной модели
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=system,
            messages=[{"role": "user", "content": task}],
        )
    except anthropic.APIError:
        logger.exception("Claude API error while writing SEO text")
        return None
    text = "".join(b.text for b in response.content if b.type == "text").strip()
    if response.stop_reason == "refusal" or not text:
        return None
    return text


async def write_product_text(product: Product) -> str | None:
    """Подробное описание товара для сайта или None, если AI не ответил."""
    card = await fetch_card(product.wb_article) if product.wb_article else None
    task = (
        f"Название: {product.name}\nКатегория: {product.category}\nКраткое описание: {product.description}\n"
        f"Характеристики:\n{product.specs or '—'}\n"
        f"Размеры: {', '.join(line.split(':')[0] for line in product.size_chart.splitlines()) or 'см. карточку WB'}\n"
        f"Описание продавца с Wildberries:\n{card.description if card else '—'}"
    )
    return await _ask(PRODUCT_PROMPT.format(shop=_shop()), task)


async def write_category_text(category: str, products: list[Product]) -> tuple[str, str] | None:
    """(заголовок для поисковиков, текст) для страницы категории или None."""
    items = "\n".join(f"- {p.name}: {p.description}" for p in products)
    raw = await _ask(CATEGORY_PROMPT.format(shop=_shop(), category=category), items, CATEGORY_SCHEMA)
    try:
        data = json.loads(raw or "")
        return data["title"].strip()[:160], data["text"].strip()
    except (json.JSONDecodeError, KeyError, AttributeError):
        return None
