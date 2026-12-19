"""Посты в Telegram-канал: AI пишет черновик, админ подтверждает, бот публикует."""

import asyncio
import html
import json
import logging
import re
from collections.abc import Awaitable, Callable

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, LinkPreviewOptions,
)
from aiogram.types import Message as TgMessage
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.posts import RUBRICS, write_post
from app.ai.series import parse_script
from app.ai import ab, prompter
from app.ai.studio import make_script
from app.config import get_settings
from app.db import SessionLocal
from app.instagram import api as instagram
from app.models import ChannelPost, StudioJob
from app.services.broadcasts import format_local, utcnow
from app.services.reel_video import ReelError, parse_reel, reel_video
from app.services import ai_health
from app.services import ab_variants, fal, final_qc, jobs, references, keyframes, music, quality, studio, wb_keyframes
from app.services.series_video import (
    PORTRAIT_PRICE, EpisodeError, add_spend, delete_episode_files, delete_parts, draw_keyframes, episode_path,
    clip_paths, delete_variants, frame_keys, frame_path, parts_dir, render_episode, render_variant, variant_path,
)
from app.services.wb_images import product_photos
from app.services.music import MUSIC_PRICE
from app.services.story_image import story_image
from app.services.wb_images import CAPTION_LIMIT, product_photo

logger = logging.getLogger(__name__)

STATUS_LABELS = {
    "generating": "AI пишет…",
    "script_ready": "сценарий ждёт одобрения",
    "keyframes": "рисуются кадры",
    "storyboard": "кадры ждут одобрения",
    "shooting": "снимается",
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
    # Серии и ролику студии можно написать другой сюжет (новый сценарий придёт на одобрение); старый разовый
    # рекламный ролик без сценария — только удалить
    second = [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"post:delete:{post.id}")]
    if post.kind != "ad" or post.script:
        rewrite = "🔄 Другой сюжет" if post.kind in studio.STUDIO_KINDS else "🔄 Переписать"
        second.insert(0, InlineKeyboardButton(text=rewrite, callback_data=f"post:rewrite:{post.id}"))
    if post.kind in VIDEO_KINDS and final_qc.blocking_reasons(parse_script(post)):
        # Финальный QC нашёл критичный брак — публикация только явным «вопреки QC»
        publish = InlineKeyboardButton(text="⛔ Опубликовать вопреки QC", callback_data=f"post:pubforce:{post.id}")
    else:
        publish = InlineKeyboardButton(text="📢 Опубликовать сейчас", callback_data=f"post:publish:{post.id}")
    rows += [[publish], second]
    if post.kind in studio.STUDIO_KINDS and post.status == "draft" and post.script and episode_path(post).exists():
        # A/B-варианты собираются из уже снятых сцен — бесплатно (кроме одного вызова AI)
        rows.append([InlineKeyboardButton(text="🧪 A/B-варианты", callback_data=f"post:ab:{post.id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def describe(post: ChannelPost) -> str:
    """«пост #5» / «сторис #6» — для сообщений админу."""
    return f"{KIND_LABELS.get(post.kind, 'пост')} #{post.id}"


async def _send_episode(bot: Bot, chat_id: int | str, post: ChannelPost) -> TgMessage:
    """Видео серии с подписью и кнопками на WB — вариант, выбранный для Telegram (#35; по умолчанию сама серия).
    EpisodeError — серия ещё не снята."""
    script = parse_script(post) if post.script else {}
    video = variant_path(post, ab_variants.choice(script)["telegram"])
    if not video.exists():
        video = episode_path(post)
    if not video.exists():
        raise EpisodeError("Видео серии не найдено — нажмите «Переснять»")
    text = ab_variants.caption(script, post.text, "telegram")
    caption = text if len(text) <= CAPTION_LIMIT else text[: CAPTION_LIMIT - 1] + "…"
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


MESSAGE_LIMIT = 3800  # с запасом до 4096 символов Telegram


def split_message(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    """Режет длинный текст на сообщения по границам строк (строку длиннее limit — по limit символов)."""
    parts, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            parts.append(current)
            candidate = line
        current = candidate
    parts.append(current)
    return [p for p in parts if p.strip()] or [""]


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
        if report := "\n\n".join(filter(None, [studio.qc_text(script), final_qc.text(script)])):
            # Сообщение с заголовком уходит без HTML-разметки — отчёт как есть
            title = f"{report}\n\n{title}"
    elif post.kind == "reel":
        title = f"🎬 Черновик Reels #{post.id} для Instagram и канала (плашки и подпись можно поправить в админке)"
    else:
        title = f"📝 Черновик поста #{post.id} для канала и Instagram"
    if post.rubric in RUBRICS:
        title += f" · рубрика «{RUBRICS[post.rubric][0]}»"
    for chat_id in get_settings().admin_ids:
        try:
            # Отчёт QC по серии на 19 сцен длиннее 4096 символов: одним сообщением Telegram его не примет,
            # и видео не дошло бы вовсе (серия #43)
            for part in split_message(title + ":"):
                await bot.send_message(chat_id, part)
            try:
                await _send_post(bot, chat_id, post)
            except ReelError as e:
                await bot.send_message(chat_id, f"⚠️ Видео не собралось: {html.escape(str(e))}")
            await bot.send_message(chat_id, "Что делаем?", reply_markup=admin_keyboard(post))
        except TelegramAPIError:
            logger.exception("Не удалось отправить черновик поста %s админу %s", post.id, chat_id)


async def _episode_failed(bot: Bot, post: ChannelPost, reason: str) -> None:
    rows = [[InlineKeyboardButton(text="🔁 Доснять (только недостающие сцены)", callback_data=f"post:retry:{post.id}")]]
    rows.append([
        InlineKeyboardButton(text="🔄 Другой сюжет", callback_data=f"post:rewrite:{post.id}"),
        InlineKeyboardButton(text="🗑 Удалить", callback_data=f"post:delete:{post.id}"),
    ])
    await _notify_admins(
        bot, f"⚠️ Серия #{post.id} не снята: {html.escape(reason)}\n"
             "Снятые сцены сохранены — «Доснять» доплатит только за недостающие.",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


async def send_script_to_admins(bot: Bot, session: AsyncSession, post: ChannelPost) -> None:
    """Сценарий серии на одобрение: съёмка (платная) начнётся только по кнопке «Снимать»."""
    cost = await step_cost(session, post, "frames")
    # Владелец решает, видя и верхнюю границу: перерисовки QC в серии #43 добавили почти столько же, сколько смета
    upto = await step_cost(session, post, "frames_max")
    price = f"~${cost:.2f}" + (f", до ${upto:.2f}" if upto - cost >= 0.01 else "")
    rows = []
    if (parse_script(post).get("critic") or {}).get("issues"):
        rows.append([InlineKeyboardButton(text="🔧 Исправить замечания продюсера", callback_data=f"post:fix:{post.id}")])
    if await studio.remarks(session, post):
        # Продюсер против — съёмка через подтверждение (post:shootask)
        rows.append([InlineKeyboardButton(text=f"⚠️ Раскадровка, несмотря на замечания ({price})",
                                          callback_data=f"post:shootask:{post.id}")])
    else:
        rows.append([InlineKeyboardButton(text=f"🖼 Нарисовать раскадровку ({price})",
                                          callback_data=f"post:shoot:{post.id}")])
    current = quality.of(parse_script(post))
    modes = [InlineKeyboardButton(text=("✅ " if m.id == current.id else "") + m.label,
                                  callback_data=f"post:q:{post.id}:{m.id}") for m in (quality.get(i) for i in quality.IDS)]
    rows += [modes[i:i + 2] for i in range(0, len(modes), 2)]
    rows.append([InlineKeyboardButton(text="🔄 Другой сюжет", callback_data=f"post:rewrite:{post.id}"),
                 InlineKeyboardButton(text="🗑 Удалить", callback_data=f"post:delete:{post.id}")])
    keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    text = html.escape(await studio.script_text(session, post), quote=False)
    hint = (f"\n\nЧтобы поправить, напишите мне, например: «в серии #{post.id} сцена 2 — реплика короче» "
            "или «перепиши с учётом советов продюсера»")
    # Серия на 20 сцен не влезает в одно сообщение Telegram (4096 символов): раньше конец со сметой и замечаниями
    # обрезался. Теперь — несколько сообщений, кнопки под последним
    *head, last = split_message(text + hint)
    for part in head:
        await _notify_admins(bot, part)
    await _notify_admins(bot, last, keyboard)


async def run_script_job(bot: Bot, job: StudioJob, stage: Callable[[str], Awaitable[None]]) -> None:
    """Задача очереди «написать сценарий»: команда агентов пишет его (почти бесплатно) и присылает на одобрение.

    job.request — правка владельца к текущему сценарию; пусто — новый сюжет. AI не ответил — jobs.Retryable
    (очередь повторит), окончательная неудача — fail_script_job.
    """
    await stage("writing")
    async with SessionLocal() as session:
        post = await session.get(ChannelPost, job.post_id)
        if post is None:
            return
        script = await make_script(session, post, job.request)
        if script is None:
            raise jobs.Retryable("AI не написал сценарий")
        if not job.request:
            # Новый сюжет — старое видео и снятые сцены к нему не подходят
            delete_episode_files(post)
        await studio.save_script(session, post, script)
        await send_script_to_admins(bot, session, post)


async def fail_script_job(bot: Bot, job: StudioJob, reason: str) -> None:
    async with SessionLocal() as session:
        post = await session.get(ChannelPost, job.post_id)
        if post is None:
            return
        # Правка не удалась — прошлый сценарий остаётся в силе
        post.status = "script_ready" if job.request and post.script else "failed"
        post.error = reason
        await session.commit()
    await _notify_admins(bot, f"⚠️ AI не написал сценарий серии #{job.post_id}: {html.escape(reason)}\n"
                              "Попробуйте ещё раз — «Другой сюжет» или «Переписать».")


async def storyboard(session: AsyncSession, post: ChannelPost) -> tuple[dict, list[str], set[str], list[dict]]:
    """Раскадровка серии: сценарий, отпечатки кадров, какие кадры нарисованы и их состояние для владельца."""
    script = parse_script(post)
    keys = frame_keys(script, await studio.cast_members(session, script))
    drawn = {k for k in keys if frame_path(post, k).exists()}
    return script, keys, drawn, keyframes.states(script, keys, drawn)


async def _prepare_cast(session: AsyncSession, script: dict, stage: Callable[[str], Awaitable[None]]) -> dict:
    """Портреты новых героев (платно, учитывается в тратах) и промпты сцен — перед кадрами."""
    await stage("portraits")
    missing = len(await studio.missing_portraits(session, script))
    await studio.ensure_portraits(session, script)
    if missing:
        add_spend(script, "portraits", missing * PORTRAIT_PRICE)
    cast = await studio.cast_members(session, script)
    # Промпт-инженер пишет промпты для сцен без них (или изменённых) — по финальному сценарию
    await stage("prompts")
    await prompter.ensure_prompts(script, cast)
    return cast


async def run_frames_job(bot: Bot, job: StudioJob, stage: Callable[[str], Awaitable[None]]) -> None:
    """Задача очереди «нарисовать раскадровку»: ключевые кадры сцен, которых нет (и отклонённые — с пожеланием
    владельца), с проверкой QC. Видео не снимается — раскадровка уходит владельцу на одобрение."""
    async with SessionLocal() as session:
        post = await session.get(ChannelPost, job.post_id)
        if post is None:
            return
        script = parse_script(post)
        try:
            cast = await _prepare_cast(session, script, stage)
            keys = frame_keys(script, cast)
            await draw_keyframes(post, script, cast, keyframes.redraw_notes(script, keys), on_stage=stage)
            keyframes.after_drawing(script, keys, {k for k in keys if frame_path(post, k).exists()})
        except BaseException:
            # Траты, отчёт QC и промпты по уже нарисованным кадрам сохраняются — повтор возьмёт их
            post.script = json.dumps(script, ensure_ascii=False)
            await session.commit()
            raise
        post.script = json.dumps(script, ensure_ascii=False)
        post.status, post.error = "storyboard", None
        await session.commit()
        await send_storyboard_to_admins(bot, session, post)


ALBUM_LIMIT = 10  # больше фото в одном альбоме Telegram не принимает


def albums(media: list) -> list[list]:
    """Фото по альбомам Telegram. Альбом из одного фото Telegram не принимает — его присоединяем к прошлому."""
    groups = [media[i:i + ALBUM_LIMIT] for i in range(0, len(media), ALBUM_LIMIT)]
    if len(groups) > 1 and len(groups[-1]) == 1:
        # 11 фото → 9 + 2, а не 10 + 1
        groups[-1].insert(0, groups[-2].pop())
    return groups


async def _send_photos(bot: Bot, chat_id: int, media: list[InputMediaPhoto]) -> None:
    """Фото альбомами по 10 (серия на 18 сцен — несколько альбомов); одно фото — обычным сообщением."""
    for album in albums(media):
        if len(album) == 1:
            await bot.send_photo(chat_id, album[0].media, caption=album[0].caption)
        else:
            await bot.send_media_group(chat_id, album)


def _reference_media(post: ChannelPost, script: dict, cast: dict) -> list[InputMediaPhoto]:
    """Листы персонажей и образец вещи для альбома в Telegram (до 10 штук) с замечаниями QC."""
    if not references.enabled(script):
        return []
    notes = script["refs"].get("notes") or {}
    items = []
    garment = references.garment_path(script)
    if garment is not None and garment.exists():
        items.append((garment, "Вещь без модели", notes.get("garment", "")))
    for slug in references.characters(script, cast):
        path = references.sheet_path(parts_dir(post), references.sheet_key(script, cast[slug]))
        if path.exists():
            items.append((path, f"Лист персонажа: {cast[slug].name}", notes.get(slug, "")))
    return [InputMediaPhoto(media=BufferedInputFile(path.read_bytes(), path.name),
                            caption=(title + (f"\nQC: {note}" if note else ""))[:1000])
            for path, title, note in items[:10]]


async def send_storyboard_to_admins(bot: Bot, session: AsyncSession, post: ChannelPost) -> None:
    """Раскадровка в Telegram: альбом кадров с подписями и кнопки «одобрить все и оживить» / «перерисовать кадр»."""
    script, keys, drawn, states = await storyboard(session, post)
    names = {a.slug: a.name for a in await studio.active_cast(session)}
    media = []
    for state, scene in zip(states, script.get("scenes") or []):
        if state["key"] not in drawn:
            continue
        caption = (f"Сцена {state['n']} · {studio.SHOT_LABELS.get(scene.get('shot', ''), '')} · "
                   f"{scene.get('duration', 8)} с · {keyframes.LABELS[state['status']]}")
        if scene.get("line"):
            caption += f"\n{names.get(scene.get('speaker', ''), scene.get('speaker', ''))}: «{scene['line']}»"
        # Замечание QC, которое не исправилось перерисовками, — владелец решает сам
        if notes := ((script.get("qc") or {}).get(str(state["n"])) or {}).get("notes"):
            caption += "\nQC: " + "; ".join(notes)
        media.append(InputMediaPhoto(media=BufferedInputFile(frame_path(post, state["key"]).read_bytes(),
                                                             f"scene-{state['n']}.jpg"), caption=caption[:1000]))
    video = sum(int(s.get("duration", 8)) for s in script.get("scenes") or []) * studio.VIDEO_PRICE_SEC
    rows = [[InlineKeyboardButton(text=f"✅ Одобрить все и оживить (~${video:.2f})",
                                  callback_data=f"post:kfok:{post.id}")]]
    redraw = [InlineKeyboardButton(text=f"🔁 Кадр {s['n']}", callback_data=f"post:kfredo:{post.id}:{s['n']}")
              for s in states if s["key"] in drawn]
    rows += [redraw[i:i + 5] for i in range(0, len(redraw), 5)]
    rows.append([InlineKeyboardButton(text="🗑 Удалить", callback_data=f"post:delete:{post.id}")])
    spent = (script.get("spend") or {}).get("total", 0)
    text = (f"🖼 Раскадровка серии #{post.id} «{html.escape(script.get('title', ''))}» — посмотрите кадры.\n"
            f"Потрачено на кадры: ${spent:.2f}. Оживление (Veo) начнётся только после одобрения всех кадров.\n"
            f"Перерисовать с пожеланием — напишите мне: «серия {post.id}, кадр 2: Аня с чёлкой, без каски».")
    sheets = _reference_media(post, script, await studio.cast_members(session, script))
    for chat_id in get_settings().admin_ids:
        try:
            # Сначала образцы (#59, #60): по ним нарисованы кадры — так видно, откуда взялись лица и одежда
            await _send_photos(bot, chat_id, sheets)
            await _send_photos(bot, chat_id, media)
            await bot.send_message(chat_id, text, parse_mode="HTML",
                                   reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        except TelegramAPIError:
            logger.exception("Не удалось отправить раскадровку серии %s админу %s", post.id, chat_id)


async def run_shoot_job(bot: Bot, job: StudioJob, stage: Callable[[str], Awaitable[None]]) -> None:
    """Задача очереди «оживить серию» (статус shooting ставит start_shooting) — только по одобренной раскадровке.
    Сама не публикуется никогда.

    Снятые сцены сохраняются в кэше: повтор после сбоя или перезапуска доснимает только недостающие.
    Временные сбои уходят наверх — очередь повторит; окончательная неудача — fail_shoot_job.
    """
    async with SessionLocal() as session:
        post = await session.get(ChannelPost, job.post_id)
        if post is None:
            return
        script, keys, drawn, _ = await storyboard(session, post)
        if not keyframes.all_approved(script, keys, drawn):
            # Оживлять можно только одобренную раскадровку — даже если задачу поставили в обход кнопок
            post.status, post.error = "storyboard", None
            await session.commit()
            await _notify_admins(bot, f"🖼 Серия #{post.id}: не все кадры одобрены — сначала одобрите раскадровку.")
            return
        # Прошлое видео (и его A/B-варианты) снято по другому сценарию — опубликовать его с новой подписью нельзя
        episode_path(post).unlink(missing_ok=True)
        delete_variants(post)
        ab_variants.drop(script)
        try:
            await stage("music")
            await _ensure_music(session, script)
            cast = await _prepare_cast(session, script, stage)
            await render_episode(post, script, cast, on_stage=stage)
            # Третий уровень QC: готовый ролик целиком (стыки, лица и вещь во всех сценах, карточка)
            await stage("final_qc")
            script["final_qc"] = await _final_review(post, script, cast)
        except BaseException:
            # Отчёт QC и промпты по уже снятым сценам сохраняются — повтор возьмёт их
            post.script = json.dumps(script, ensure_ascii=False)
            await session.commit()
            raise
        post.script = json.dumps(script, ensure_ascii=False)
        post.status, post.error = "draft", None
        await session.commit()
    await send_draft_to_admins(bot, post)


async def _final_review(post: ChannelPost, script: dict, cast: dict) -> dict:
    product = post.product
    photos = await product_photos(product.wb_article, 1) if product.wb_article else []
    portraits = {m.name: m.portrait for m in cast.values() if m.portrait}
    expected = f"название «{product.name}», цена {product.price:.0f} ₽, артикул {product.wb_article}"
    return await final_qc.review(episode_path(post), clip_paths(post, script, cast), portraits,
                                 photos[0] if photos else None, expected)


async def start_variants(session: AsyncSession, post: ChannelPost) -> str | None:
    """Ставит в очередь сборку A/B-вариантов готового черновика. Возвращает причину отказа или None."""
    if post.kind not in studio.STUDIO_KINDS or post.status != "draft" or not post.script:
        return "A/B-варианты собираются только у снятого черновика студии"
    if not episode_path(post).exists():
        return "видео ещё не снято"
    if await jobs.enqueue(session, post.id, "variants") is None:
        return "у этого ролика уже идёт задача — дождитесь её"
    return None


async def run_variants_job(bot: Bot, job: StudioJob, stage: Callable[[str], Awaitable[None]]) -> None:
    """Задача очереди «A/B-варианты»: AI предлагает B и C, монтаж собирает их из снятых сцен (fal не вызывается)."""
    async with SessionLocal() as session:
        post = await session.get(ChannelPost, job.post_id)
        if post is None or post.status != "draft":
            return
        script = parse_script(post)
        await stage("variants")
        proposed = await ab.propose(script, re.sub(r"<[^>]+>", "", post.text), post.product.name)
        if proposed is None:
            raise jobs.Retryable("AI не предложил варианты")
        cast = await studio.cast_members(session, script)
        await stage("assembly")
        for variant in proposed[1:]:
            await render_variant(post, script, cast, variant)
        script["variants"] = proposed
        script.pop("ab", None)
        post.script = json.dumps(script, ensure_ascii=False)
        await session.commit()
    await send_variants_to_admins(bot, post)


async def fail_variants_job(bot: Bot, job: StudioJob, reason: str) -> None:
    # Черновик остаётся как был — варианты просто не собрались
    await _notify_admins(bot, f"⚠️ Ролик #{job.post_id}: A/B-варианты не собрались — {html.escape(reason[:300])}. "
                              "Исходный черновик цел.")


def variants_keyboard(post: ChannelPost) -> InlineKeyboardMarkup:
    """Выбор варианта для каждой площадки; ✓ — текущий выбор."""
    script = parse_script(post)
    chosen = ab_variants.choice(script)
    rows = [[InlineKeyboardButton(text=f"{'✓ ' if chosen[p] == v['id'] else ''}{ab_variants.PLATFORM_LABELS[p]}: {v['id']}",
                                  callback_data=f"post:abset:{post.id}:{p}:{v['id']}")
             for v in ab_variants.variants(script)] for p in ab_variants.PLATFORMS]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_variants_to_admins(bot: Bot, post: ChannelPost) -> None:
    """Варианты B и C видео с подписями (A — уже присланный черновик) и выбор площадок."""
    script = parse_script(post)
    for chat_id in get_settings().admin_ids:
        try:
            for variant in ab_variants.variants(script)[1:]:
                video = variant_path(post, variant["id"])
                if not video.exists():
                    continue
                caption = (f"🧪 Вариант {variant['id']} — {variant['idea']}\n\n"
                           + html.escape(variant["caption"] or re.sub(r"<[^>]+>", "", post.text)))
                await bot.send_video(chat_id, BufferedInputFile(video.read_bytes(), f"{post.id}-{variant['id']}.mp4"),
                                     caption=caption[:CAPTION_LIMIT], width=1080, height=1920, supports_streaming=True)
            await bot.send_message(
                chat_id, f"{html.escape(ab_variants.text(script))}\n\nA — исходный черновик выше. Какой вариант куда? "
                         "Можно один везде или разные, чтобы сравнить. Потом — «📢 Опубликовать» в черновике.",
                reply_markup=variants_keyboard(post))
        except TelegramAPIError:
            logger.exception("Не удалось отправить A/B-варианты %s админу %s", post.id, chat_id)


async def choose_variant(session: AsyncSession, post: ChannelPost, telegram: str | None = None,
                         instagram: str | None = None) -> dict[str, str]:
    """Запоминает, какой вариант уходит в Telegram и Instagram. ValueError — такого варианта нет."""
    script = parse_script(post)
    chosen = ab_variants.choose(script, telegram, instagram)
    post.script = json.dumps(script, ensure_ascii=False)
    await session.commit()
    return chosen


async def fail_shoot_job(bot: Bot, job: StudioJob, reason: str) -> None:
    async with SessionLocal() as session:
        post = await session.get(ChannelPost, job.post_id)
        if post is None:
            return
        post.status, post.error = "failed", reason
        await session.commit()
        if moderated := parse_script(post).get("moderated"):
            await _scenes_moderated(bot, post, moderated)
            return
        await _episode_failed(bot, post, reason)


async def _scenes_moderated(bot: Bot, post: ChannelPost, scenes: list[int]) -> None:
    """Фильтр отклонил сцены (#64): по каждой — убрать её или перерисовать кадр; остальные ролики уже сняты."""
    rows = [[InlineKeyboardButton(text=f"✂️ Убрать сцену {n}", callback_data=f"post:dropscene:{post.id}:{n}"),
             InlineKeyboardButton(text=f"🖼 Перерисовать кадр {n}", callback_data=f"post:kfredo:{post.id}:{n}")]
            for n in scenes]
    rows.append([InlineKeyboardButton(text="🗑 Удалить серию", callback_data=f"post:delete:{post.id}")])
    listed = ", ".join(map(str, scenes))
    await _notify_admins(
        bot, f"⚠️ Серия #{post.id}: фильтр видеомодели отклонил {'сцену' if len(scenes) == 1 else 'сцены'} {listed} "
             "(за отклонённые попытки fal не платим). Остальные ролики сняты и сохранены.\n"
             "Убрать сцену — серия склеится без неё бесплатно; перерисовать кадр — новый кадр (~$0.15), "
             "одобрите его и оживите.",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


async def drop_scene(session: AsyncSession, post: ChannelPost, n: int) -> str | None:
    """Убирает сцену n из сценария (одобрения и снятые ролики остальных сцен целы). Причина отказа или None."""
    if post.kind not in studio.STUDIO_KINDS or post.status not in ("failed", "storyboard", "script_ready"):
        return "сцену сейчас нельзя убрать"
    script = parse_script(post)
    scenes = script.get("scenes") or []
    if not 1 <= n <= len(scenes):
        return f"в серии {len(scenes)} сцен(ы)"
    if len(scenes) <= studio.MIN_SCENES:
        return f"меньше {studio.MIN_SCENES} сцен оставить нельзя"
    scenes.pop(n - 1)
    # Отчёт QC — по номерам сцен: сцены после убранной сдвигаются на одну
    script["qc"] = {str(int(k) - 1 if int(k) > n else int(k)): v for k, v in (script.get("qc") or {}).items()
                    if int(k) != n}
    script["moderated"] = [m - 1 if m > n else m for m in script.get("moderated") or [] if m != n]
    post.script = json.dumps(script, ensure_ascii=False)
    await session.commit()
    return None


async def notify_job_retry(bot: Bot, job: StudioJob, reason: str, when) -> None:
    what = {"script": "сценарий", "frames": "раскадровка", "variants": "A/B-варианты"}.get(job.kind, "съёмка")
    await _notify_admins(
        bot, f"⏳ Серия #{job.post_id}: {what} — временный сбой ({html.escape(reason[:200])}). "
             f"Повторю в {format_local(when, '%H:%M')} (попытка {job.attempts + 1} из {job.max_attempts}); "
             "уже готовое не переделывается.",
    )


async def _ensure_music(session: AsyncSession, script: dict) -> None:
    """Трек, который заказал режиссёр, сочиняется перед съёмкой. Не вышло — серия будет без музыки, а не без видео."""
    # Заметка о музыке от прошлой съёмки больше не верна
    script.setdefault("music", {}).pop("note", None)
    try:
        if music.needs_generation(script):
            await music.ensure_track(session, script)
            add_spend(script, "music", MUSIC_PRICE)
    except (music.MusicError, fal.FalError) as e:
        logger.warning("Episode music was not generated: %s", e)
        script["music"] = {**script.get("music", {}), "generate_prompt": "", "note": f"трек не сочинён: {e}"}


async def recover_interrupted(bot: Bot) -> None:
    """Серии, которые писались или снимались при перезапуске бота, иначе так и висели бы «в работе»."""
    async with SessionLocal() as session:
        # Серии «в работе», у которых нет задачи в очереди (их начали до появления очереди задач)
        active = select(StudioJob.post_id).where(StudioJob.status.in_(("queued", "running")))
        posts = list(await session.scalars(
            select(ChannelPost).where(ChannelPost.kind.in_(studio.STUDIO_KINDS),
                                      ChannelPost.status.in_(("generating", "keyframes", "shooting")),
                                      ChannelPost.id.not_in(active))
        ))
        for post in posts:
            if post.status == "generating" and post.script:
                # Прерванная правка сценария — прошлый вариант остаётся в силе
                post.status, post.error = "script_ready", None
                await session.commit()
                await send_script_to_admins(bot, session, post)
                continue
            post.status, post.error = "failed", "работу прервал перезапуск сервера"
            await session.commit()
            if post.script:
                await _episode_failed(bot, post, post.error)
            else:
                await _notify_admins(
                    bot, f"⚠️ Сценарий серии #{post.id} не дописан: работу прервал перезапуск сервера.",
                    InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="🔄 Написать заново", callback_data=f"post:rewrite:{post.id}"),
                        InlineKeyboardButton(text="🗑 Удалить", callback_data=f"post:delete:{post.id}"),
                    ]]),
                )


async def generate(bot: Bot, post_id: int, autopublish: bool = False, request: str = "") -> None:
    """AI пишет текст поста. Дальше — в очередь на публикацию или черновиком админам."""
    async with SessionLocal() as session:
        kind, status = (await session.execute(
            select(ChannelPost.kind, ChannelPost.status).where(ChannelPost.id == post_id)
        )).one_or_none() or (None, None)
    if kind in studio.STUDIO_KINDS:
        # Серия или рекламный ролик: сценарий → одобрение админа → съёмка (платно) → черновик → публикация. Это долгая и платная работа —
        # она идёт через надёжную очередь задач (её выполняет бот, app/services/jobs.py)
        async with SessionLocal() as session:
            kind = {"shooting": "shoot", "keyframes": "frames"}.get(status, "script")
        await jobs.enqueue(session, post_id, kind, request)
        return
    async with SessionLocal() as session:
        post = await session.get(ChannelPost, post_id)
        if post is None:
            return
        try:
            text = await write_post(session, post)
        except ai_health.AIKeyError as e:
            post.status = "draft"
            await session.commit()
            # Подробное предупреждение приходит раз в сутки, в остальные разы — коротко про этот пост
            if not await ai_health.report(bot, e.problem):
                await _notify_admins(bot, f"⚠️ Пост #{post_id} не написан: {e.problem.text}.")
            return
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

    # AI ответил по-настоящему — если владелец ждал починки ключа или баланса, скажем, что всё работает
    await ai_health.resolved(bot)
    if post.status == "scheduled" and post.scheduled_at > utcnow():
        await _notify_admins(bot, f"🕒 {describe(post).capitalize()} готов и выйдет {format_local(post.scheduled_at)}.")
    elif post.status == "draft":
        await send_draft_to_admins(bot, post)


def start_generation(post_id: int, autopublish: bool = False, request: str = "") -> None:
    """Запускает AI в фоне — админка и бот не ждут, пока он пишет. Серию в статусе shooting — снимает.

    request — правка владельца к сценарию серии.
    """

    async def run() -> None:
        bot = Bot(get_settings().bot_token)
        try:
            await generate(bot, post_id, autopublish, request)
        except Exception:
            logger.exception("Channel post %s generation crashed", post_id)
        finally:
            await bot.session.close()

    task = asyncio.create_task(run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def restart_episode_script(session: AsyncSession, post: ChannelPost, request: str = "") -> bool:
    """Агенты пишут серии другой сюжет (request пуст) или правят сценарий по просьбе владельца. Бесплатно:
    новый сценарий придёт на одобрение. False — серию сейчас нельзя переписать."""
    if post.kind not in studio.STUDIO_KINDS or post.status not in studio.EDITABLE or (request and not post.script):
        return False
    post.status = "generating"
    await session.commit()
    start_generation(post.id, request=request)
    return True


async def start_shooting(session: AsyncSession, post_id: int) -> tuple[ChannelPost | None, str]:
    """«Снимать» (или досъёмка после сбоя): если не все кадры раскадровки одобрены — рисуем кадры (frames),
    иначе оживляем их (shoot). Возвращает серию и шаг; серия None — она уже в работе или снимать нечего."""
    post = await session.get(ChannelPost, post_id)
    if post is None or post.kind not in studio.STUDIO_KINDS or not post.script:
        return None, ""
    script, keys, drawn, _ = await storyboard(session, post)
    if keyframes.all_approved(script, keys, drawn):
        kind, claimed = "shoot", await studio.claim_status(
            session, post_id, ("script_ready", "storyboard", "failed"), "shooting")
    else:
        kind, claimed = "frames", await studio.claim_status(
            session, post_id, ("script_ready", "storyboard", "failed"), "keyframes")
    if claimed is not None:
        await jobs.enqueue(session, post_id, kind)
    return claimed, kind


def step_message(post: ChannelPost, kind: str, cost: float) -> str:
    """Что запущено по «Снимать» — для владельца, с предупреждением, если серия выходит за бюджет режима."""
    if kind == "frames":
        text = (f"🖼 Рисую раскадровку серии #{post.id} (~${cost:.2f}) — пришлю кадры на одобрение через 1–3 минуты. "
                "Оживлять (платно) начну только после вашего «Одобрить».")
    else:
        text = f"🎬 Оживляю одобренные кадры серии #{post.id} (~${cost:.2f}) — пришлю видео через 3–8 минут."
    return text + budget_note(parse_script(post) if post.script else {}, cost)


def budget_note(script: dict, cost: float) -> str:
    """Предупреждение, если с этим шагом серия выйдет за бюджет режима (#65): перерисовки и пересъёмки по просьбе
    владельца бюджетом не ограничены — владелец должен видеть, сколько уже ушло."""
    mode = quality.of(script)
    spent = float((script.get("spend") or {}).get("total", 0.0))
    if spent + cost <= mode.budget:
        return ""
    return (f"\n⚠️ Уже потрачено ${spent:.2f}; с этим шагом будет ~${spent + cost:.2f} — больше бюджета режима "
            f"«{mode.title}» (${mode.budget:.0f}).")


async def step_cost(session: AsyncSession, post: ChannelPost, kind: str) -> float:
    """Сколько стоит шаг: раскадровка — кадры, которых нет, и портреты; оживление — видео (и музыка, если заказана)."""
    script, keys, drawn, _ = await storyboard(session, post)
    if kind == "frames":
        # Кадры из фото WB бесплатные — считаем только те, что рисует модель
        to_draw = [k for k, scene in zip(keys, script.get("scenes") or [])
                   if k not in drawn and wb_keyframes.keyframe_source(scene, script) == "generated"]
        refs = references.to_draw(script, await studio.cast_members(session, script), parts_dir(post))
        return studio.keyframes_cost(len(to_draw) + refs, len(await studio.missing_portraits(session, script)), script)
    if kind == "frames_max":
        # Верхняя граница: та же раскадровка плюс перерисовки QC
        base = await step_cost(session, post, "frames")
        frames = sum(1 for k, scene in zip(keys, script.get("scenes") or [])
                     if k not in drawn and wb_keyframes.keyframe_source(scene, script) == "generated")
        refs = references.to_draw(script, await studio.cast_members(session, script), parts_dir(post))
        return base + studio.keyframes_redraws(frames, refs, script)
    cost = studio.estimate_cost(script)
    return cost["video"] + cost["music"]


async def allow_despite_qc(session: AsyncSession, post: ChannelPost) -> None:
    """Владелец явно разрешил публикацию вопреки критичному вердикту финального QC."""
    script = parse_script(post)
    if script.get("final_qc"):
        script["final_qc"]["override"] = True
        post.script = json.dumps(script, ensure_ascii=False)
        await session.commit()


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
        # Вариант, выбранный для Instagram (#35); по умолчанию — сама серия
        script = parse_script(post) if post.script else {}
        letter = ab_variants.choice(script)["instagram"]
        media_url = (instagram.episode_video_url(post.id) if letter == "A"
                     else instagram.episode_variant_url(post.id, letter))
        text = ab_variants.caption(script, post.text, "instagram")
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
        # Ролик с критичным браком финального QC не публикуется ни кнопкой, ни из админки, ни по расписанию
        candidate = await session.get(ChannelPost, post_id)
        if candidate is not None and candidate.kind in VIDEO_KINDS and candidate.status in statuses and (
                reasons := final_qc.blocking_reasons(parse_script(candidate))):
            if candidate.status == "scheduled":
                candidate.status = "draft"
                await session.commit()
            await _notify_admins(
                bot, f"⛔ {describe(candidate).capitalize()} не опубликован: финальный QC нашёл критичный брак —\n"
                     + "\n".join(f"• {html.escape(r)}" for r in reasons)
                     + "\nМожно переснять серию или опубликовать вопреки QC.",
                InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                    text="⛔ Опубликовать вопреки QC", callback_data=f"post:pubforce:{post_id}")]]),
            )
            return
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
            if post.kind == "episode":
                # Серия вышла: её события — в библию сериала
                await studio.on_published(session, post)
            if post.kind in studio.STUDIO_KINDS:
                # Черновые кадры и ролики больше не нужны, как и варианты, которые никуда не ушли
                delete_parts(post)
                delete_variants(post, keep=tuple(ab_variants.choice(parse_script(post)).values()))
            await _notify_admins(
                bot, "\n".join(filter(None, [f"✅ {describe(post).capitalize()} опубликован в канале.", instagram_note]))
            )
        else:
            await _notify_admins(
                bot,
                f"⚠️ {describe(post).capitalize()} не опубликован: {html.escape(post.error or '')}\n"
                "Проверьте, что бот — администратор канала с правом «Публикация сообщений».",
            )
