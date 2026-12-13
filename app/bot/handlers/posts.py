import json

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import ChannelPost, Product
from app.services.broadcasts import format_local, utcnow
from app.services.channel_posts import (
    allow_despite_qc, choose_variant, describe, drop_scene, publish_and_report, restart_episode_script, send_script_to_admins,
    start_generation, start_shooting, start_variants, step_cost, step_message, storyboard, variants_keyboard,
)
from app.services.content_plan import create_daily_drafts, products_by_freshness
from app.services import ab_variants, keyframes, music, quality, studio
from app.services.series_video import delete_episode_files, frame_path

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
    # Первое слово может быть режимом качества: /ad быстрый 45, /series кино Аня идёт на свидание
    first, _, rest = args.partition(" ")
    mode = quality.parse(first) if first else None
    if mode:
        args = rest.strip()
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


@router.message(Command("ad"))
async def ad_command(message: Message, command: CommandObject, session: AsyncSession) -> None:
    # /ad 12 — рекламный ролик товара #12; /ad <пожелание> — с пожеланием (товар — о котором дольше не писали).
    # Аналитик разбирает товар по фото и карточке WB, сценарий приходит на одобрение, дальше — раскадровка
    await _start_studio(message, command, session, "ad")


@router.message(Command("series"))
async def series_command(message: Message, command: CommandObject, session: AsyncSession) -> None:
    # /series — следующая серия AI-сериала с товаром, о котором дольше всего не писали; /series 12 — с товаром #12;
    # /series <пожелание> — с пожеланием к сюжету. Сначала агенты пишут сценарий (почти бесплатно) — он приходит
    # на одобрение; платная съёмка (~$4) — только по кнопке «Снимать», публикация — только после просмотра видео
    await _start_studio(message, command, session, "episode")


async def _start_studio(message: Message, command: CommandObject, session: AsyncSession, kind: str) -> None:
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
    post = ChannelPost(kind=kind, topic=topic, product_id=product.id, status="generating",
                       quality=mode or quality.DEFAULT)
    session.add(post)
    await session.commit()
    if kind == "ad":
        intro = (f"📣 Студия готовит рекламный ролик #{post.id} для «{product.name}»: аналитик разбирает товар, "
                 "сценарист, режиссёр и продюсер — 1–3 минуты.")
    else:
        intro = f"🎞 Студия пишет серию #{post.id} с «{product.name}»: шоураннер, режиссёр и продюсер — 1–3 минуты."
    await message.answer(intro + "\nПришлю сценарий на одобрение; снимать (платно) начнём только по кнопке.")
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


@router.callback_query(F.data.startswith("post:pubforce:"))
async def post_publish_despite_qc(callback: CallbackQuery, session: AsyncSession) -> None:
    # Владелец посмотрел видео и решил публиковать, хотя финальный QC нашёл критичный брак
    post = await session.get(ChannelPost, int(callback.data.rsplit(":", 1)[1]))
    if post is None or post.status not in ("draft", "failed"):
        await callback.answer("Этот ролик уже нельзя опубликовать.", show_alert=True)
        return
    await allow_despite_qc(session, post)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Публикую вопреки QC…")
    await publish_and_report(callback.bot, post.id, ("draft", "failed"))


@router.callback_query(F.data.startswith("post:ab:"))
async def post_ab_variants(callback: CallbackQuery, session: AsyncSession) -> None:
    # A/B-варианты готового черновика: собираются из снятых сцен, fal.ai не тратится
    post = await session.get(ChannelPost, int(callback.data.rsplit(":", 1)[1]))
    if post is None:
        await callback.answer("Ролик не найден.", show_alert=True)
        return
    if reason := await start_variants(session, post):
        await callback.answer(reason[:190], show_alert=True)
        return
    await callback.answer("Собираю варианты…")
    await callback.message.answer(f"🧪 Ролик #{post.id}: AI предлагает варианты B и C, монтаж соберёт их из уже "
                                  "снятых сцен — бесплатно, ~1–3 минуты. Пришлю на выбор.")


@router.callback_query(F.data.startswith("post:abset:"))
async def post_ab_choose(callback: CallbackQuery, session: AsyncSession) -> None:
    # post:abset:<id>:<telegram|instagram>:<буква>
    _, _, post_id, platform, letter = callback.data.split(":")
    post = await session.get(ChannelPost, int(post_id))
    if post is None or post.status not in ("draft", "scheduled") or platform not in ab_variants.PLATFORMS:
        await callback.answer("Этот ролик уже нельзя поменять.", show_alert=True)
        return
    try:
        await choose_variant(session, post, **{platform: letter})
    except ValueError as e:
        await callback.answer(str(e)[:190], show_alert=True)
        return
    await callback.message.edit_reply_markup(reply_markup=variants_keyboard(post))
    await callback.answer(f"{ab_variants.PLATFORM_LABELS[platform]}: вариант {letter}")


@router.callback_query(F.data.startswith("post:rewrite:"))
async def post_rewrite(callback: CallbackQuery, session: AsyncSession) -> None:
    post = await session.get(ChannelPost, int(callback.data.rsplit(":", 1)[1]))
    if post is not None and post.kind in studio.STUDIO_KINDS and (post.kind == "episode" or post.script):
        if not await restart_episode_script(session, post):
            await callback.answer("Эту серию сейчас нельзя переписать.", show_alert=True)
            return
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.answer("Пишу другой сюжет…")
        await callback.message.answer(f"🎞 Студия пишет другой сюжет серии #{post.id} — пришлю сценарий через 1–3 минуты.")
        return
    if post is None or post.status not in ("draft", "failed") or post.kind == "ad":
        await callback.answer("Этот пост уже нельзя переписать.", show_alert=True)
        return
    post.status = "generating"
    await session.commit()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Пишу новый вариант…")
    start_generation(post.id)


@router.callback_query(F.data.startswith("post:fix:"))
async def post_fix(callback: CallbackQuery, session: AsyncSession) -> None:
    # Агенты исправляют замечания продюсера (бесплатно) — новый вариант придёт на одобрение
    post = await session.get(ChannelPost, int(callback.data.rsplit(":", 1)[1]))
    if post is None or not await restart_episode_script(session, post, studio.FIX_REQUEST):
        await callback.answer("Эту серию сейчас нельзя переписать.", show_alert=True)
        return
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Исправляю…")
    await callback.message.answer(f"🔧 Агенты исправляют замечания продюсера в серии #{post.id} — 1–3 минуты.")


@router.callback_query(F.data.startswith("post:q:"))
async def post_quality(callback: CallbackQuery, session: AsyncSession) -> None:
    # Режим качества под сценарием: ⚡ быстрый / 🎞 стандарт / 🎬 кино — смета и сцены пересчитываются
    _, _, post_id, mode = callback.data.split(":")
    post = await session.get(ChannelPost, int(post_id))
    if post is None or post.status not in ("script_ready", "storyboard"):
        await callback.answer("Режим этой серии уже не поменять.", show_alert=True)
        return
    if errors := await studio.apply_edits(session, post, [(0, "quality", mode)]):
        await callback.answer("; ".join(errors)[:190], show_alert=True)
        return
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer(f"Режим: {quality.get(mode).label}")
    await send_script_to_admins(callback.bot, session, post)


@router.callback_query(F.data.startswith("post:shootask:"))
async def post_shoot_ask(callback: CallbackQuery, session: AsyncSession) -> None:
    # Продюсер против — переспрашиваем перед платной съёмкой
    post = await session.get(ChannelPost, int(callback.data.rsplit(":", 1)[1]))
    if post is None or post.status != "script_ready":
        await callback.answer("Эту серию сейчас нельзя снимать.", show_alert=True)
        return
    issues = await studio.remarks(session, post)
    cost = await step_cost(session, post, "frames")
    await callback.answer()
    listed = "\n".join(f"• {i}" for i in issues)[:3000]
    await callback.message.answer(
        f"⚠️ Продюсер против съёмки серии #{post.id}:\n{listed}"
        "\n\nКадры с этим, скорее всего, выйдут с браком, и QC будет перерисовывать их за деньги. Точно снимать?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"✅ Да, рисовать раскадровку (~${cost:.2f})", callback_data=f"post:shoot:{post.id}")],
            [InlineKeyboardButton(text="🔧 Сначала исправить замечания", callback_data=f"post:fix:{post.id}")],
        ]),
    )


@router.callback_query(F.data.startswith("post:shoot:"))
async def post_shoot(callback: CallbackQuery, session: AsyncSession) -> None:
    # Админ одобрил сценарий: сначала раскадровка (кадры), оживление — после её одобрения. Двойное нажатие
    # не запустит работу дважды
    post, kind = await start_shooting(session, int(callback.data.rsplit(":", 1)[1]))
    if post is None:
        await callback.answer("Эту серию уже снимают или сценарий изменился.", show_alert=True)
        return
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Запускаю…")
    await callback.message.answer(step_message(post, kind, await step_cost(session, post, kind)))


@router.callback_query(F.data.startswith("post:retry:"))
async def post_retry(callback: CallbackQuery, session: AsyncSession) -> None:
    # Серия не досняла сцены: доделываем только недостающее по тому же сценарию (кадры или ролики)
    post, kind = await start_shooting(session, int(callback.data.rsplit(":", 1)[1]))
    if post is None:
        await callback.answer("Эту серию уже нельзя доснять.", show_alert=True)
        return
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Доснимаю…")
    await callback.message.answer(step_message(post, kind, await step_cost(session, post, kind)))


@router.callback_query(F.data.startswith("post:kfok:"))
async def keyframes_approve(callback: CallbackQuery, session: AsyncSession) -> None:
    # Владелец одобрил раскадровку целиком — оживляем (платно)
    post = await session.get(ChannelPost, int(callback.data.rsplit(":", 1)[1]))
    if post is None or post.status != "storyboard":
        await callback.answer("Эту раскадровку уже нельзя одобрить.", show_alert=True)
        return
    script, keys, drawn, _ = await storyboard(session, post)
    keyframes.approve(script, keys, drawn)
    post.script = json.dumps(script, ensure_ascii=False)
    await session.commit()
    post, kind = await start_shooting(session, post.id)
    if post is None or kind != "shoot":
        await callback.answer("Не все кадры нарисованы — дорисовываю.", show_alert=True)
        return
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Оживляю…")
    await callback.message.answer(step_message(post, kind, await step_cost(session, post, kind)))


@router.callback_query(F.data.startswith("post:kfredo:"))
async def keyframes_redraw(callback: CallbackQuery, session: AsyncSession) -> None:
    # Перерисовать один кадр раскадровки (без пожелания; с пожеланием — написать AI-помощнику)
    _, _, post_id, scene = callback.data.split(":")
    post = await session.get(ChannelPost, int(post_id))
    if post is None or post.status not in ("storyboard", "failed"):
        await callback.answer("Эту раскадровку сейчас нельзя менять.", show_alert=True)
        return
    script, keys, _, _ = await storyboard(session, post)
    frame_path(post, keyframes.reject(script, keys, int(scene))).unlink(missing_ok=True)
    post.script = json.dumps(script, ensure_ascii=False)
    await session.commit()
    post, kind = await start_shooting(session, post.id)
    if post is None:
        await callback.answer("Серия уже в работе.", show_alert=True)
        return
    await callback.answer(f"Перерисовываю кадр {scene}…")
    await callback.message.answer(f"🔁 Перерисовываю кадр {scene} серии #{post.id} — одобренные кадры не трогаю.")


@router.callback_query(F.data.startswith("post:dropscene:"))
async def post_drop_scene(callback: CallbackQuery, session: AsyncSession) -> None:
    # Сцену отклонил фильтр видеомодели — убираем её и склеиваем серию из остальных роликов (#64)
    _, _, post_id, scene = callback.data.split(":")
    post = await session.get(ChannelPost, int(post_id))
    if post is None:
        await callback.answer("Серия не найдена.", show_alert=True)
        return
    if reason := await drop_scene(session, post, int(scene)):
        await callback.answer(reason[:190], show_alert=True)
        return
    await callback.message.edit_reply_markup(reply_markup=None)
    post, kind = await start_shooting(session, post.id)
    if post is None:
        await callback.answer("Сцена убрана, но серия уже в работе.", show_alert=True)
        return
    await callback.answer(f"Сцена {scene} убрана")
    await callback.message.answer(step_message(post, kind, await step_cost(session, post, kind)))


@router.callback_query(F.data.startswith("post:delete:"))
async def post_delete(callback: CallbackQuery, session: AsyncSession) -> None:
    post = await session.get(ChannelPost, int(callback.data.rsplit(":", 1)[1]))
    if post is not None and post.status in ("draft", "failed", "script_ready", "storyboard"):
        if post.kind in ("episode", "ad"):
            delete_episode_files(post)
        await session.delete(post)
        await session.commit()
        await callback.message.edit_text("🗑 Черновик удалён.")
    else:
        await callback.answer("Этот пост уже нельзя удалить.", show_alert=True)


@router.message(F.audio | F.document.mime_type.startswith("audio/"))
async def music_upload(message: Message, session: AsyncSession) -> None:
    # Владелец прислал трек — в музыкальную библиотеку студии. Подпись: «Название | настроение»
    file = message.audio or message.document
    if file.file_size and file.file_size > music.UPLOAD_LIMIT:
        await message.answer("Файл больше 15 МБ — пришлите трек поменьше.")
        return
    title, _, mood = (message.caption or "").partition("|")
    title = title.strip() or getattr(file, "title", None) or (file.file_name or "Трек").rsplit(".", 1)[0]
    data = await message.bot.download(file)
    try:
        track = await music.add_upload(session, data.read(), title, mood)
    except music.MusicError as e:
        await message.answer(f"Трек не добавлен: {e}")
        return
    await message.answer(
        f"🎵 Трек #{track.id} «{track.title}» ({track.duration:.0f} с) в библиотеке студии — режиссёр сможет выбрать его.\n"
        f"Поставить в серию: «поставь трек {track.id} в серию N». Настроение можно указать в подписи: «Название | настроение»."
    )


@router.message(F.photo, F.caption.regexp(r"(?i)^\s*(актёр|актер|портрет)\s+\S"))
async def portrait_upload(message: Message, session: AsyncSession) -> None:
    # Фото с подписью «актёр liza» или «портрет Лиза» — новый портрет актёра студии
    key = message.caption.split(maxsplit=1)[1].strip()
    actor = await studio.find_actor(session, key)
    if actor is None:
        await message.answer(f"Актёра «{key}» нет. Посмотрите список: напишите «покажи актёров».")
        return
    data = await message.bot.download(message.photo[-1])
    if error := await studio.save_portrait(session, actor, data.read()):
        await message.answer(f"Портрет не сохранён: {error}")
        return
    await message.answer(f"🖼 Новый портрет {actor.name} сохранён — по нему будут рисоваться все следующие кадры с ним.")
