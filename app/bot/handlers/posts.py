from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import ChannelPost, Product
from app.services.broadcasts import format_local, utcnow
from app.services.channel_posts import describe, publish_and_report, start_generation
from app.services.content_plan import create_daily_drafts, products_by_freshness
from app.services.series_video import delete_episode_files

router = Router()
# Все хендлеры этого роутера — только для админов
is_admin = F.from_user.id.in_(get_settings().admin_ids)
router.message.filter(is_admin)
router.callback_query.filter(is_admin)


@router.message(Command("post"))
async def post_command(message: Message, command: CommandObject, session: AsyncSession) -> None:
    # /post <задание> — AI пишет пост в канал, черновик придёт сюда с кнопкой «Опубликовать»
    if not command.args:
        await message.answer(
            "Напишите задание для поста после команды, например:\n"
            "/post скидки чёрной пятницы на тёплые брюки\n"
            "/post подборка худи на зиму"
        )
        return
    post = ChannelPost(topic=command.args, status="generating")
    session.add(post)
    await session.commit()
    await message.answer(f"✍️ AI пишет пост #{post.id}, пришлю черновик через несколько секунд.")
    start_generation(post.id)


@router.message(Command("reel"))
async def reel_command(message: Message, command: CommandObject, session: AsyncSession) -> None:
    # /reel — Reels о товаре, о котором дольше всего не писали; /reel 12 — о товаре #12;
    # /reel <пожелание> — с пожеланием к сценарию
    args = (command.args or "").strip()
    product, topic = None, ""
    if args.isdigit():
        product = await session.get(Product, int(args))
        if product is None or not product.wb_article:
            await message.answer(f"Товара #{args} с артикулом WB нет — посмотрите номера в админке, раздел «Товары».")
            return
    else:
        topic = args
        products = await products_by_freshness(session)
        product = products[0] if products else None
    if product is None:
        await message.answer("Нет активных товаров с артикулом WB — не из чего делать Reels.")
        return
    post = ChannelPost(kind="reel", topic=topic, product_id=product.id, status="generating")
    session.add(post)
    await session.commit()
    await message.answer(f"🎬 Делаю Reels #{post.id} про «{product.name}» — сценарий и видео будут через 1–2 минуты.")
    start_generation(post.id)


@router.message(Command("series"))
async def series_command(message: Message, command: CommandObject, session: AsyncSession) -> None:
    # /series — следующая серия AI-сериала с товаром, о котором дольше всего не писали; /series 12 — с товаром #12;
    # /series <пожелание> — с пожеланием к сюжету. Видео платное (~$4), публикуется только после одобрения
    if not get_settings().series_enabled:
        await message.answer("AI-сериал выключен: в .env не указан FAL_KEY.")
        return
    args = (command.args or "").strip()
    product, topic = None, ""
    if args.isdigit():
        product = await session.get(Product, int(args))
        if product is None or not product.wb_article:
            await message.answer(f"Товара #{args} с артикулом WB нет — посмотрите номера в админке, раздел «Товары».")
            return
    else:
        topic = args
        products = await products_by_freshness(session)
        product = products[0] if products else None
    if product is None:
        await message.answer("Нет активных товаров с артикулом WB — не во что одеть героев.")
        return
    post = ChannelPost(kind="episode", topic=topic, product_id=product.id, status="generating")
    session.add(post)
    await session.commit()
    await message.answer(
        f"🎞 Снимаю серию #{post.id} с «{product.name}»: сценарий, кадры и видео со звуком — 3–5 минут, около $4.\n"
        "Пришлю сюда видео — опубликуете кнопкой."
    )
    start_generation(post.id)


@router.message(Command("plan"))
async def plan_command(message: Message) -> None:
    # /plan — сразу подготовить пост и сторис на сегодня по контент-плану (не дожидаясь утра)
    await message.answer("✍️ Готовлю пост и сторис на сегодня, черновики придут сюда через минуту.")
    if not await create_daily_drafts(message.bot):
        await message.answer("Нет активных товаров с артикулом WB — не из чего делать пост.")


@router.callback_query(F.data.startswith("post:schedule:"))
async def post_schedule(callback: CallbackQuery, session: AsyncSession) -> None:
    post = await session.get(ChannelPost, int(callback.data.rsplit(":", 1)[1]))
    if post is None or post.status not in ("draft", "failed") or not post.planned_at or post.planned_at <= utcnow():
        await callback.answer("Время уже прошло — нажмите «Опубликовать сейчас».", show_alert=True)
        return
    post.status, post.scheduled_at = "scheduled", post.planned_at
    await session.commit()
    await callback.message.edit_text(f"🕙 {describe(post).capitalize()} выйдет {format_local(post.planned_at, '%d.%m в %H:%M')}.")
    await callback.answer("Запланировано")


@router.callback_query(F.data.startswith("post:publish:"))
async def post_publish(callback: CallbackQuery) -> None:
    post_id = int(callback.data.rsplit(":", 1)[1])
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Публикую…")
    await publish_and_report(callback.bot, post_id, ("draft", "failed"))


@router.callback_query(F.data.startswith("post:rewrite:"))
async def post_rewrite(callback: CallbackQuery, session: AsyncSession) -> None:
    post = await session.get(ChannelPost, int(callback.data.rsplit(":", 1)[1]))
    if post is None or post.status not in ("draft", "failed") or post.kind == "ad":
        await callback.answer("Этот пост уже нельзя переписать.", show_alert=True)
        return
    post.status = "generating"
    await session.commit()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Пишу новый вариант…")
    if post.kind == "episode":
        await callback.message.answer(f"🎞 Переснимаю серию #{post.id}: новый сценарий и видео — 3–5 минут, около $4.")
    start_generation(post.id)


@router.callback_query(F.data.startswith("post:retry:"))
async def post_retry(callback: CallbackQuery, session: AsyncSession) -> None:
    # Серия не досняла сцены: снимаем только недостающие по тому же сценарию
    post = await session.get(ChannelPost, int(callback.data.rsplit(":", 1)[1]))
    if post is None or post.kind != "episode" or post.status not in ("draft", "failed"):
        await callback.answer("Эту серию уже нельзя доснять.", show_alert=True)
        return
    post.status = "generating"
    await session.commit()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Доснимаю…")
    await callback.message.answer(f"🎞 Доснимаю серию #{post.id} — пришлю видео через 2–4 минуты.")
    start_generation(post.id, retry=True)


@router.callback_query(F.data.startswith("post:delete:"))
async def post_delete(callback: CallbackQuery, session: AsyncSession) -> None:
    post = await session.get(ChannelPost, int(callback.data.rsplit(":", 1)[1]))
    if post is not None and post.status in ("draft", "failed"):
        if post.kind in ("episode", "ad"):
            delete_episode_files(post)
        await session.delete(post)
        await session.commit()
        await callback.message.edit_text("🗑 Черновик удалён.")
    else:
        await callback.answer("Этот пост уже нельзя удалить.", show_alert=True)
