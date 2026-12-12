"""Клиент fal.ai: запуск генеративной модели через очередь и скачивание результата.

Модель работает от 20 секунд до нескольких минут: ставим задачу в очередь и опрашиваем статус.
"""

import asyncio
import base64
import logging
import time
from typing import Any

import aiohttp

from app.config import get_settings

logger = logging.getLogger(__name__)

QUEUE = "https://queue.fal.run"
POLL_SECONDS = 5
TIMEOUT_SECONDS = 900
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=120)


class FalError(Exception):
    def __init__(self, message: str, moderated: bool = False, transient: bool = False) -> None:
        super().__init__(message)
        # Запрос отклонил фильтр контента модели — повтор с тем же текстом не поможет
        self.moderated = moderated
        # Временный сбой (перегрузка, 5xx, таймаут) — тот же запрос можно повторить позже
        self.transient = transient


def _temporary(status: int) -> bool:
    return status == 429 or status >= 500


def data_uri(jpeg: bytes) -> str:
    """Картинка прямо в запросе — без загрузки на чужой хостинг."""
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()


async def run(endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Результат модели (JSON). FalError — модель не справилась или не ответила за 15 минут."""
    headers = {"Authorization": f"Key {get_settings().fal_key}"}
    async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT, headers=headers) as http:
        async with http.post(f"{QUEUE}/{endpoint}", json=payload) as response:
            job = await response.json(content_type=None)
            if response.status >= 400 or "status_url" not in job:
                raise FalError(f"{endpoint}: {response.status} {str(job)[:300]}", transient=_temporary(response.status))
        started = time.monotonic()
        while True:
            await asyncio.sleep(POLL_SECONDS)
            async with http.get(job["status_url"]) as response:
                status = await response.json(content_type=None)
            if status.get("status") == "COMPLETED":
                break
            if time.monotonic() - started > TIMEOUT_SECONDS:
                raise FalError(f"{endpoint}: нет ответа {TIMEOUT_SECONDS // 60} минут", transient=True)
        async with http.get(job["response_url"]) as response:
            result = await response.json(content_type=None)
            if response.status >= 400:
                moderated = "content_policy_violation" in str(result)
                raise FalError(f"{endpoint}: {response.status} {str(result)[:300]}", moderated,
                               transient=not moderated and _temporary(response.status))
    logger.info("fal %s done in %.0f s", endpoint, time.monotonic() - started)
    return result


async def download(url: str) -> bytes:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as http:
        async with http.get(url) as response:
            if response.status >= 400:
                raise FalError(f"Не удалось скачать результат: {response.status}", transient=_temporary(response.status))
            return await response.read()
