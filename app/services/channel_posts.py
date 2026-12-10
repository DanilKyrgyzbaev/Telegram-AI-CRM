"""Посты в Telegram-канал: AI пишет черновик, админ подтверждает, бот публикует."""

import asyncio
import html
import json
import logging
import re

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from aiogram.types import Message as TgMessage
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.posts import RUBRICS, write_post
from app.ai.series import episode_caption, parse_script, write_episode
from app.config import get_settings
from app.db import SessionLocal
from app.instagram import api as instagram
from app.models import ChannelPost
from app.services.broadcasts import format_local, utcnow
from app.services.reel_video import ReelError, parse_reel, reel_video
from app.services.series_video import EpisodeError, episode_path, pending_script, render_episode, start_parts
from app.services.story_image import story_image
from app.services.wb_images import CAPTION_LIMIT, product_photo

logger = logging.getLogger(__name__)

STATUS_LABELS = {
    "generating": "AI пишет…",
    "draft": "черновик",
    "scheduled": "ждёт публикации",
    "publishing": "публикуется",
    "published": "опубликован",
    "failed": "ошибка",
}

KIND_LABELS = {"post": "пост", "story": "сторис", "reel": "Reels", "episode": "серия", "ad": "рекламный ролик"}
# Готовое AI-видео в папке серий: серия сериала или разовый рекламный ролик (его не переснимают кнопкой)
VIDEO_KINDS = ("episode", "ad")

# Ссылки на фоновые задачи, чтобы сборщик мусора не остановил их раньше времени
_tasks: set[asyncio.Task] = set()


def post_keyboard(post: ChannelPost) -> InlineKeyboardMarkup | None:
    """Кнопки под постом в канале: товар на WB, все товары магазина, сайт и Instagram."""
    settings = get_settings()
    rows = []
    if post.product and post.product.wb_url:
        rows.append([InlineKeyboardButton(text="🛒 Смотреть на Wildberries", url=post.product.wb_url)])
    if settings.shop_url:
        rows.append([InlineKeyboardButton(text="🛍 Все товары магазина", url=settings.shop_url)])
    # Сайт и Instagram — в одну строку, чтобы кнопки не растягивали пост
    last = []
    if site := settings.site_url:
        # Пост про товар ведёт на его страницу на сайте (фото, состав, размеры), иначе — на главную
        url = f"{site}/product/{post.product.id}" if post.product and post.product.is_active else site
        last.append(InlineKeyboardButton(text="🌐 Наш сайт", url=url))
    if settings.instagram_url:
        last.append(InlineKeyboardButton(text="📸 Instagram", url=settings.instagram_url))
    if last:
        rows.append(last)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def admin_keyboard(post: ChannelPost) -> InlineKeyboardMarkup:
    rows = []
    # Черновик контент-плана: можно выпустить в запланированное время, а не сразу
    if post.planned_at and post.planned_at > utcnow():
        rows.append([InlineKeyboardButton(
            text=f"🕙 Запланировать на {format_local(post.planned_at, '%d.%m в %H:%M')}",
            callback_data=f"post:schedule:{post.id}",
        )])
    # Серию снимают заново вместе с видео — это платно; рекламный ролик снят по разовому сценарию — только удалить
    second = [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"post:delete:{post.id}")]
    if post.kind != "ad":
        rewrite = "🔄 Переснять (~$4)" if post.kind == "episode" else "🔄 Переписать"
        second.insert(0, InlineKeyboardButton(text=rewrite, callback_data=f"post:rewrite:{post.id}"))
    rows += [
        [InlineKeyboardButton(text="📢 Опубликовать сейчас", callback_data=f"post:publish:{post.id}")],
        second,
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def describe(post: ChannelPost) -> str:
    """«пост #5» / «сторис #6» — для сообщений админу."""
    return f"{KIND_LABELS.get(post.kind, 'пост')} #{post.id}"


async def _send_episode(bot: Bot, chat_id: int | str, post: ChannelPost) -> TgMessage:
    """Видео серии с подписью и кнопками на WB. EpisodeError — серия ещё не снята."""
    video = episode_path(post)
    if not video.exists():
        raise EpisodeError("Видео серии не найдено — нажмите «Переснять»")
    caption = post.text if len(post.text) <= CAPTION_LIMIT else post.text[: CAPTION_LIMIT - 1] + "…"
    return await bot.send_video(
        chat_id, BufferedInputFile(video.read_bytes(), f"episode-{post.id}.mp4"),
        caption=caption, parse_mode="HTML", reply_markup=post_keyboard(post),
        width=1080, height=1920, supports_streaming=True,
    )


async def _send_reel(bot: Bot, chat_id: int | str, post: ChannelPost) -> TgMessage:
    """Видео Reels с подписью и кнопками на WB. ReelError — видео собрать не удалось."""
    video = await reel_video(post)
    _, caption = parse_reel(post.text)
    if len(caption) > CAPTION_LIMIT:
        caption = caption[: CAPTION_LIMIT - 1] + "…"
    return await bot.send_video(
        chat_id, BufferedInputFile(video.read_bytes(), f"reels-{post.id}.mp4"),
        caption=caption, parse_mode="HTML", reply_markup=post_keyboard(post),
        width=1080, height=1920, supports_streaming=True,
    )


async def _send_post(bot: Bot, chat_id: int | str, post: ChannelPost) -> TgMessage:
    """Пост про товар — фото товара с WB и текст подписью; иначе (или если фото не нашлось) — просто текст."""
    if post.kind == "reel":
        return await _send_reel(bot, chat_id, post)
    if post.kind in VIDEO_KINDS:
        return await _send_episode(bot, chat_id, post)
    if post.kind == "story":
        # Сторис уходит только в Instagram; админу показываем ту же картинку
        picture = await story_image(post)
        if picture is not None:
            return await bot.send_photo(chat_id, BufferedInputFile(picture, f"story-{post.id}.jpg"))
        return await bot.send_message(chat_id, html.escape(post.text) or "(нет текста)")
    photo = None
    if post.product and post.product.wb_article and len(post.text) <= CAPTION_LIMIT:
        photo = await product_photo(post.product.wb_article, post.product.site_photo or 1)
    if photo is not None:
        return await bot.send_photo(
            chat_id, BufferedInputFile(photo, f"product-{post.product.id}.jpg"),
            caption=post.text, parse_mode="HTML", reply_markup=post_keyboard(post),
        )
    return await bot.send_message(
        chat_id, post.text, parse_mode="HTML", reply_markup=post_keyboard(post),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def _notify_admins(bot: Bot, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    for chat_id in get_settings().admin_ids:
        try:
            await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=reply_markup)
        except TelegramAPIError:
            logger.exception("Не удалось отправить сообщение о посте админу %s", chat_id)


async def send_draft_to_admins(bot: Bot, post: ChannelPost) -> None:
    """Черновик в личку админам: так он будет выглядеть в канале, плюс кнопки «Опубликовать» и т. д."""
    if post.kind == "story":
        title = f"📝 Черновик сторис #{post.id} для Instagram"
    elif post.kind == "ad":
        title = f"📣 Рекламный ролик #{post.id} для канала и Instagram. Посмотрите видео и решите"
    elif post.kind == "episode":
        script = parse_script(post)
        title = (f"🎞 Серия {script.get('number', '?')} «{html.escape(script.get('title', ''))}» (#{post.id}) "
                 "для канала и Instagram. Посмотрите видео и решите")
    elif post.kind == "reel":
        title = f"🎬 Черновик Reels #{post.id} для Instagram и канала (плашки и подпись можно поправить в админке)"
    else:
        title = f"📝 Черновик поста #{post.id} для канала и Instagram"
    if post.rubric in RUBRICS:
        title += f" · рубрика «{RUBRICS[post.rubric][0]}»"
    for chat_id in get_settings().admin_ids:
        try:
            await bot.send_message(chat_id, title + ":")
            try:
                await _send_post(bot, chat_id, post)
            except ReelError as e:
                await bot.send_message(chat_id, f"⚠️ Видео не собралось: {html.escape(str(e))}")
            await bot.send_message(chat_id, "Что делаем?", reply_markup=admin_keyboard(post))
        except TelegramAPIError:
            logger.exception("Не удалось отправить черновик поста %s админу %s", post.id, chat_id)


async def _episode_failed(bot: Bot, post: ChannelPost, reason: str, has_video: bool) -> None:
    rows = [[InlineKeyboardButton(text="🔁 Доснять (только недостающие сцены)", callback_data=f"post:retry:{post.id}")]]
    rows.append([
        InlineKeyboardButton(text="🔄 Переснять (~$4)", callback_data=f"post:rewrite:{post.id}"),
        InlineKeyboardButton(text="🗑 Удалить", callback_data=f"post:delete:{post.id}"),
    ])
    note = "\nПрошлая версия серии осталась — её можно опубликовать из прошлого сообщения." if has_video else ""
    await _notify_admins(
        bot, f"⚠️ Серия #{post.id} не снята: {html.escape(reason)}\n"
             f"Снятые сцены сохранены — «Доснять» доплатит только за недостающие.{note}",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


async def generate_episode(bot: Bot, post_id: int, retry: bool = False) -> None:
    """AI пишет сценарий серии, fal.ai снимает видео, черновик приходит админам. Сам не публикуется никогда.

    retry — доснять недостающие сцены прошлого сценария, не придумывая новый.
    Прошлая версия серии (видео и подпись) заменяется только готовой новой.
    """
    async with SessionLocal() as session:
        post = await session.get(ChannelPost, post_id)
        if post is None:
            return
        has_video = episode_path(post).exists()
        # Статус для неудачи: если прошлая версия есть, её всё ещё можно опубликовать
        fallback = "draft" if has_video else "failed"
        script = pending_script(post) if retry else None
        if script is None:
            script = await write_episode(session, post)
            if script is None:
                post.status, post.error = fallback, "AI не написал сценарий"
                await session.commit()
                await _notify_admins(bot, f"⚠️ AI не написал сценарий серии #{post_id} — попробуйте «Переснять».")
                return
            start_parts(post, script)
        try:
            await render_episode(post, script)
        except EpisodeError as e:
            post.status, post.error = fallback, str(e)
            await session.commit()
            await _episode_failed(bot, post, str(e), has_video)
            return
        post.script = json.dumps(script, ensure_ascii=False)
        post.text = episode_caption(script)
        post.status, post.error = "draft", None
        await session.commit()
    await send_draft_to_admins(bot, post)


async def generate(bot: Bot, post_id: int, autopublish: bool = False, retry: bool = False) -> None:
    """AI пишет текст поста. Дальше — в очередь на публикацию или черновиком админам."""
    async with SessionLocal() as session:
        kind = await session.scalar(select(ChannelPost.kind).where(ChannelPost.id == post_id))
    if kind == "episode":
        # Серия дорогая и долгая (видео) — свой путь, и только через одобрение админа
        await generate_episode(bot, post_id, retry)
        return
    async with SessionLocal() as session:
        post = await session.get(ChannelPost, post_id)
        if post is None:
            return
        text = await write_post(session, post)
        if text is None:
            post.status = "draft"
            await session.commit()
            await _notify_admins(
                bot, f"⚠️ AI не смог написать пост #{post_id}. Напишите текст в админке или нажмите «Переписать».",
                InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="🔄 Переписать", callback_data=f"post:rewrite:{post_id}")
                ]]),
            )
            return

        post.text = text
        if autopublish or post.scheduled_at is not None:
            post.status = "scheduled"
            post.scheduled_at = post.scheduled_at or utcnow()
        else:
            post.status = "draft"
        await session.commit()

    if post.status == "scheduled" and post.scheduled_at > utcnow():
        await _notify_admins(bot, f"🕒 {describe(post).capitalize()} готов и выйдет {format_local(post.scheduled_at)}.")
    elif post.status == "draft":
        await send_draft_to_admins(bot, post)


def start_generation(post_id: int, autopublish: bool = False, retry: bool = False) -> None:
    """Запускает AI в фоне — админка и бот не ждут, пока он пишет."""

    async def run() -> None:
        bot = Bot(get_settings().bot_token)
        try:
            await generate(bot, post_id, autopublish, retry)
        except Exception:
            logger.exception("Channel post %s generation crashed", post_id)
        finally:
            await bot.session.close()

    task = asyncio.create_task(run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def create_auto_post(*, product_id: int | None = None, discount_id: int | None = None) -> None:
    """Пост, который AI пишет сам: о новом товаре или промокоде."""
    async with SessionLocal() as session:
        post = ChannelPost(product_id=product_id, discount_id=discount_id, status="generating")
        session.add(post)
        await session.commit()
    start_generation(post.id, autopublish=get_settings().channel_autopublish)


async def claim(session: AsyncSession, post_id: int, statuses: tuple[str, ...]) -> ChannelPost | None:
    """Атомарно берёт пост в публикацию. None — его уже публикует кто-то другой или он не готов."""
    claimed = await session.scalar(
        update(ChannelPost)
        .where(ChannelPost.id == post_id, ChannelPost.status.in_(statuses), ChannelPost.text != "")
        .values(status="publishing")
        .returning(ChannelPost.id)
    )
    await session.commit()
    if claimed is None:
        return None
    post = await session.get(ChannelPost, post_id)
    await session.refresh(post)
    return post


async def publish(bot: Bot, session: AsyncSession, post: ChannelPost) -> bool:
    """Отправляет пост в канал. Итог (опубликован / ошибка) записывает в базу."""
    channel_id = get_settings().channel_id
    if not channel_id:
        post.status, post.error = "failed", "В .env не указан CHANNEL_ID"
        await session.commit()
        return False
    try:
        message = await _send_post(bot, channel_id, post)
    except (TelegramAPIError, ReelError) as e:
        logger.exception("Channel post %s failed", post.id)
        # Частая причина — бот не админ канала или нет права публиковать сообщения
        post.status, post.error = "failed", str(e)
        await session.commit()
        return False
    post.status, post.error = "published", None
    post.message_id = message.message_id
    post.published_at = utcnow()
    await session.commit()
    return True


async def publish_instagram(session: AsyncSession, post: ChannelPost) -> str | None:
    """Копия поста в Instagram. Возвращает строку для отчёта админу или None, если Instagram не подключён.

    Пост про товар выходит с фото товара; пост без товара — с фирменной карточкой (Instagram не берёт пост без картинки).
    """
    if not get_settings().instagram_enabled:
        return None
    if post.kind == "reel":
        if post.product is None:
            return None
        media_url, text = instagram.reel_video_url(post.id), parse_reel(post.text)[1]
    elif post.kind in VIDEO_KINDS:
        media_url, text = instagram.episode_video_url(post.id), post.text
    elif post.product is not None:
        media_url, text = instagram.product_image_url(post.product), post.text
    else:
        media_url, text = instagram.post_card_url(post.id), post.text
    if media_url is None:
        return "⚠️ В Instagram не опубликован: нет картинки (у товара нет артикула WB или не задан DOMAIN)"
    # В Instagram нет HTML-разметки: снимаем теги, возвращаем экранированные символы
    caption = html.unescape(re.sub(r"<[^>]+>", "", text))
    # Ссылки в подписи Instagram не кликабельны — даём артикул для поиска на WB
    if post.product is not None and post.product.wb_article:
        caption += f"\n\n🛒 Артикул на Wildberries: {post.product.wb_article}"
    try:
        if post.kind in ("reel", *VIDEO_KINDS):
            post.instagram_media_id = await instagram.publish_reel(media_url, caption)
        else:
            post.instagram_media_id = await instagram.publish_photo(media_url, caption)
        post.instagram_error = None
    except (instagram.InstagramError, aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.exception("Instagram post %s failed", post.id)
        post.instagram_error = str(e)
    await session.commit()
    if post.instagram_error:
        return f"⚠️ В Instagram не опубликован: {html.escape(post.instagram_error)}"
    return "📸 И в Instagram."


async def publish_story(session: AsyncSession, post: ChannelPost) -> bool:
    """Сторис в Instagram. Итог записывает в базу."""
    image_url = instagram.story_image_url(post.id)
    if not get_settings().instagram_enabled or image_url is None or await story_image(post) is None:
        post.status, post.error = "failed", "Instagram не подключён или нет картинки для сторис"
        await session.commit()
        return False
    try:
        post.instagram_media_id = await instagram.publish_story(image_url)
    except (instagram.InstagramError, aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.exception("Instagram story %s failed", post.id)
        post.status, post.error = "failed", str(e)
        await session.commit()
        return False
    post.status, post.error, post.published_at = "published", None, utcnow()
    await session.commit()
    return True


async def publish_and_report(bot: Bot, post_id: int, statuses: tuple[str, ...]) -> None:
    async with SessionLocal() as session:
        post = await claim(session, post_id, statuses)
        if post is None:
            return
        if post.kind == "story":
            if await publish_story(session, post):
                await _notify_admins(bot, f"✅ Сторис #{post_id} опубликована в Instagram.")
            else:
                await _notify_admins(bot, f"⚠️ Сторис #{post_id} не опубликована: {html.escape(post.error or '')}")
            return
        if await publish(bot, session, post):
            instagram_note = await publish_instagram(session, post)
            await _notify_admins(
                bot, "\n".join(filter(None, [f"✅ {describe(post).capitalize()} опубликован в канале.", instagram_note]))
            )
        else:
            await _notify_admins(
                bot,
                f"⚠️ {describe(post).capitalize()} не опубликован: {html.escape(post.error or '')}\n"
                "Проверьте, что бот — администратор канала с правом «Публикация сообщений».",
            )
