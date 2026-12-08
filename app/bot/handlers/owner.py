"""Сообщения владельца обычным текстом — AI-помощнику, а не консультанту для покупателей."""

from aiogram import F, Router
from aiogram.enums import ChatAction
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import owner
from app.config import get_settings

router = Router()
# Чтобы проверить консультанта глазами покупателя, админ начинает сообщение с «как клиент»
CLIENT_PREFIX = "как клиент"


@router.message(
    F.from_user.id.in_(get_settings().admin_ids),
    F.text,
    ~F.text.startswith("/"),
    ~F.text.lower().startswith(CLIENT_PREFIX),
)
async def owner_message(message: Message, session: AsyncSession) -> None:
    await message.bot.send_chat_action(message.chat.id, ChatAction.TYPING)
    answer = await owner.reply(session, message.bot, message.from_user.id, message.text)
    await message.answer(answer)
