import asyncio
import logging

from aiogram import Bot, Dispatcher

from app.bot.handlers import broadcast, channel, chat, owner, posts, size, start
from app.bot.keyboards import catalog_menu_button
from app.bot.middlewares.db import DbSessionMiddleware
from app.config import get_settings
from app.services import jobs
from app.services.channel_posts import recover_interrupted
from app.services.scheduler import run_scheduler


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    bot = Bot(get_settings().bot_token)
    dp = Dispatcher()
    dp.update.middleware(DbSessionMiddleware())
    # Порядок важен: команды раньше общего текстового хендлера AI-менеджера
    dp.include_routers(
        start.router, broadcast.router, posts.router, channel.router, size.router, owner.router, chat.router
    )

    # Кнопка «Каталог» слева от поля ввода во всех чатах с ботом открывает Mini App
    if menu_button := catalog_menu_button():
        await bot.set_chat_menu_button(menu_button=menu_button)

    # Серии, которые писались или снимались до перезапуска, — снова на решение админу
    await recover_interrupted(bot)

    # Отложенные рассылки (и созданные в боте, и через API) отправляет процесс бота
    scheduler = asyncio.create_task(run_scheduler(bot))
    # Надёжная очередь AI-студии: сценарии и съёмки серий выполняет только бот, по одной
    worker = asyncio.create_task(jobs.run_worker(bot))
    try:
        # chat_member (подписки на канал) Telegram присылает, только если запросить явно
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        scheduler.cancel()
        worker.cancel()


if __name__ == "__main__":
    asyncio.run(main())
