"""Сторож ключа Claude API. Если ключ удалили, у него истёк срок или на счёте кончились деньги, владелец
сразу узнаёт об этом понятными словами. Иначе молча перестают работать и консультант покупателей, и посты,
и студия, а в боте каждый день приходит непонятное «AI не смог написать пост».

Как устроено:
- раз в час планировщик бота проверяет ключ бесплатным запросом (список моделей);
- копирайтер постов, получив такую ошибку, сообщает о ней сразу (`AIKeyError`);
- предупреждение приходит не чаще раза в сутки (отметка в AppSetting), а когда AI снова отвечает,
  приходит «починилось».
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

import anthropic
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from app.ai.manager import client
from app.config import get_settings
from app.db import SessionLocal
from app.models import AppSetting
from app.services.broadcasts import utcnow

logger = logging.getLogger(__name__)

ALERT_KEY = "ai_key_alert"  # Есть отметка — владельцу уже сообщили о проблеме, текст проблемы в value
CHECK_EVERY = timedelta(hours=1)
REPEAT_AFTER = timedelta(hours=24)

KEY_FIX = ("Как починить: console.anthropic.com → API Keys → «Создать ключ» (срок — «Никогда»). "
           "Впишите его в ANTHROPIC_API_KEY в файле .env на сервере и перезапустите api и bot.")
BALANCE_FIX = "Как починить: пополните баланс на console.anthropic.com → Billing."

_last_check: datetime | None = None


@dataclass
class KeyProblem:
    text: str  # Что сломалось, для сообщения владельцу
    fix: str  # Что сделать


class AIKeyError(Exception):
    """Claude не отвечает из-за ключа или баланса — переписывать пост бесполезно, нужен владелец."""

    def __init__(self, problem: KeyProblem):
        super().__init__(problem.text)
        self.problem = problem


def key_problem(error: Exception) -> KeyProblem | None:
    """Ошибка, которую чинит только владелец, или None — обычный сбой, пройдёт сам."""
    if isinstance(error, anthropic.AuthenticationError):
        return KeyProblem("ключ Claude API недействителен: его удалили или у него истёк срок", KEY_FIX)
    if isinstance(error, anthropic.PermissionDeniedError):
        return KeyProblem("у ключа Claude API нет доступа: его отключили в консоли", KEY_FIX)
    if isinstance(error, anthropic.BadRequestError) and "credit balance" in str(error).lower():
        return KeyProblem("на счёте Claude API закончились деньги", BALANCE_FIX)
    return None


async def _notify_admins(bot: Bot, text: str) -> None:
    for chat_id in get_settings().admin_ids:
        try:
            await bot.send_message(chat_id, text, parse_mode="HTML")
        except TelegramAPIError:
            logger.exception("Не удалось сообщить админу %s о ключе Claude", chat_id)


async def report(bot: Bot, problem: KeyProblem) -> bool:
    """Предупреждает владельца, но не чаще раза в сутки. True — сообщение отправлено сейчас."""
    async with SessionLocal() as session:
        mark = await session.get(AppSetting, ALERT_KEY)
        if mark is not None and mark.updated_at > utcnow() - REPEAT_AFTER:
            return False
        if mark is None:
            session.add(AppSetting(key=ALERT_KEY, value=problem.text))
        else:
            mark.value, mark.updated_at = problem.text, utcnow()
        await session.commit()
    logger.error("Claude API key problem: %s", problem.text)
    await _notify_admins(
        bot,
        f"🔑 <b>AI не работает: {problem.text}.</b>\n"
        "Пока это не починить, AI-консультант не отвечает покупателям, "
        "а посты и сценарии серий не пишутся.\n\n" + problem.fix,
    )
    return True


async def resolved(bot: Bot, checked_for_free: bool = False) -> None:
    """AI снова ответил — снимаем отметку и говорим владельцу, что всё починилось.

    checked_for_free — ответил бесплатный запрос: пустой баланс он не видит, поэтому предупреждение
    о деньгах так не снимается, только настоящим ответом AI.
    """
    async with SessionLocal() as session:
        mark = await session.get(AppSetting, ALERT_KEY)
        if mark is None or (checked_for_free and "деньги" in mark.value):
            return
        await session.delete(mark)
        await session.commit()
    await _notify_admins(bot, "✅ AI снова работает: отвечает покупателям и пишет посты.")


async def check_if_due(bot: Bot) -> None:
    """Вызывается планировщиком: раз в час (и сразу после запуска бота) проверяет ключ."""
    global _last_check
    if _last_check is not None and utcnow() - _last_check < CHECK_EVERY:
        return
    _last_check = utcnow()
    try:
        # Список моделей бесплатный, но без рабочего ключа не отдаётся
        await client.models.list(limit=1)
    except anthropic.APIError as e:
        problem = key_problem(e)
        if problem is not None:
            await report(bot, problem)
        # Остальное (сеть, перегрузка) — временное: не тревожим владельца
        return
    await resolved(bot, checked_for_free=True)
