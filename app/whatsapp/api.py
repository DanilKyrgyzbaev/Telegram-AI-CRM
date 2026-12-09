"""WhatsApp Cloud API: ответы покупателям и карточки товаров."""

import logging
from collections.abc import Sequence
from typing import Any

import aiohttp

from app.config import get_settings
from app.instagram.api import product_image_url
from app.models import Product

logger = logging.getLogger(__name__)

TIMEOUT = aiohttp.ClientTimeout(total=30)
GRAPH_HOST = "graph.facebook.com"
# Ограничения WhatsApp: текст сообщения и подпись под кнопкой
MESSAGE_LIMIT = 4096
BODY_LIMIT = 1024
BUTTON_LIMIT = 20
# Каждая карточка — отдельное сообщение; больше трёх подряд выглядит как спам
CARDS_LIMIT = 3


class WhatsAppError(Exception):
    pass


async def _post(payload: dict[str, Any]) -> dict[str, Any]:
    settings = get_settings()
    url = f"https://{GRAPH_HOST}/{settings.instagram_api_version}/{settings.whatsapp_phone_number_id}/messages"
    headers = {"Authorization": f"Bearer {settings.whatsapp_access_token}"}
    async with aiohttp.ClientSession(timeout=TIMEOUT) as http:
        async with http.post(url, json={"messaging_product": "whatsapp", **payload}, headers=headers) as response:
            data = await response.json(content_type=None)
    if response.status >= 400 or "error" in data:
        error = data.get("error", {}) if isinstance(data, dict) else {}
        raise WhatsAppError(error.get("message") or f"HTTP {response.status}")
    return data


async def mark_read(message_id: str) -> None:
    """Две синие галочки у покупателя — сообщение прочитано, ответ готовится."""
    await _post({"status": "read", "message_id": message_id})


async def send_text(wa_id: str, text: str) -> None:
    await _post({"to": wa_id, "type": "text", "text": {"body": text[:MESSAGE_LIMIT], "preview_url": False}})


async def send_products(wa_id: str, products: Sequence[Product]) -> None:
    """Карточки товаров: фото, название с ценой и кнопка «Смотреть на WB»."""
    for p in [p for p in products if p.wb_url][:CARDS_LIMIT]:
        interactive: dict[str, Any] = {
            "type": "cta_url",
            "body": {"text": f"{p.name} — {p.price:.0f} ₽"[:BODY_LIMIT]},
            "action": {"name": "cta_url", "parameters": {"display_text": "Смотреть на WB"[:BUTTON_LIMIT], "url": p.wb_url}},
        }
        if image_url := product_image_url(p):
            interactive["header"] = {"type": "image", "image": {"link": image_url}}
        await _post({"to": wa_id, "type": "interactive", "interactive": interactive})
