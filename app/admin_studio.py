"""Вкладка «AI Studio» в админке: серии сериала, актёры и библия — то же, что умеет студия в Telegram-боте.

Одна страница /admin/studio с разделами (?tab=episodes | episode&id= | cast | bible): у SQLAdmin в меню одна ссылка
на страницу. Все действия — те же операции, что у кнопок бота и AI-помощника (app/services/studio.py,
app/services/channel_posts.py), поэтому статусы и проверки везде одинаковые.
"""

import json
from typing import Any
from urllib.parse import urlencode

from aiogram import Bot
from sqladmin import BaseView, expose
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import FormData, UploadFile
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from app.ai import owner, prompter
from app.ai.series import parse_script
from app.db import SessionLocal
from app.models import ChannelPost, Product, StudioActor, StudioMessage, StudioTrack
from app.services import ab_variants, fal, final_qc, references, jobs, keyframes, music, quality, shot_recipes, studio, wb_keyframes
from app.config import get_settings
from app.services.broadcasts import format_local, utcnow
from app.services.channel_posts import (
    STATUS_LABELS, allow_despite_qc, choose_variant, drop_scene, restart_episode_script, start_generation, start_shooting,
    start_variants, step_cost, step_message, storyboard,
)
from app.services.series_video import (
    VIDEO_PRICE_SEC, delete_episode_files, episode_path, frame_path, parts_dir, variant_path,
)

TABS = {"episodes": "🎞 Серии", "chat": "💬 Чат со студией", "cast": "🎭 Актёры", "music": "🎵 Музыка",
        "bible": "📖 Библия и стиль"}
# Сколько последних реплик показывать в чате
CHAT_SHOWN = 60
# Пока серия пишется или снимается, страница обновляется сама — видно, когда всё готово
REFRESH_SECONDS = 10
# Портрет, который загружает владелец, — не больше (в байтах)
PORTRAIT_LIMIT = 10 * 1024 * 1024


def _url(tab: str, post_id: int | None = None, msg: str = "", err: str = "") -> str:
    params = {"tab": tab, "id": post_id, "msg": msg, "err": err}
    return "/admin/studio?" + urlencode({k: v for k, v in params.items() if v})


async def _episode(session: AsyncSession, post_id: Any) -> ChannelPost | None:
    try:
        post = await session.get(ChannelPost, int(post_id))
    except (TypeError, ValueError):
        return None
    return post if post and post.kind in studio.STUDIO_KINDS else None


def _video_url(post: ChannelPost) -> str | None:
    path = episode_path(post)
    return f"/media/episodes/{post.id}.mp4?v={int(path.stat().st_mtime)}" if path.exists() else None


def _variants(post: ChannelPost, script: dict[str, Any]) -> list[dict[str, Any]]:
    """A/B-варианты для страницы серии: вариант, адрес видео и куда он уходит."""
    chosen = ab_variants.choice(script)
    result = []
    for variant in ab_variants.variants(script):
        path = variant_path(post, variant["id"])
        if not path.exists():
            continue
        result.append({**variant, "url": f"/media/episodes/{post.id}/variant/{variant['id']}.mp4"
                                         f"?v={int(path.stat().st_mtime)}",
                       "where": [p for p in ab_variants.PLATFORMS if chosen[p] == variant["id"]]})
    return result


def _portrait_url(actor: StudioActor) -> str | None:
    path = studio.portrait_path(actor.slug)
    return f"/media/cast/{actor.slug}.jpg?v={int(path.stat().st_mtime)}" if path else None


class StudioView(BaseView):
    name = "AI Studio"
    icon = "fa-solid fa-clapperboard"

    @expose("/studio", methods=["GET", "POST"], identity="studio")
    async def page(self, request: Request) -> Response:
        tab = request.query_params.get("tab", "episodes")
        post_id = request.query_params.get("id")
        if request.method == "POST":
            form = await request.form()
            async with SessionLocal() as session:
                url = await self._action(session, tab, post_id, form)
            return RedirectResponse(url, status_code=303)

        context: dict[str, Any] = {
            "tab": tab, "tabs": TABS, "msg": request.query_params.get("msg", ""),
            "err": request.query_params.get("err", ""), "status_labels": STATUS_LABELS,
        }
        async with SessionLocal() as session:
            if tab == "episode":
                post = await _episode(session, post_id)
                if post is None:
                    return RedirectResponse(_url("episodes", err="Серия не найдена"), status_code=303)
                context.update(await self._episode_context(session, post))
                template = "studio_episode.html"
            elif tab == "cast":
                actors = list(await session.scalars(
                    select(StudioActor).order_by(StudioActor.is_active.desc(), StudioActor.role, StudioActor.id)
                ))
                context.update(actors=actors, portrait=_portrait_url, portrait_price=studio.PORTRAIT_PRICE)
                template = "studio_cast.html"
            elif tab == "chat":
                context.update(messages=await owner.history(session, CHAT_SHOWN),
                               time=lambda value: format_local(value, "%d.%m %H:%M"))
                template = "studio_chat.html"
            elif tab == "music":
                context.update(tracks=await music.library(session, active_only=False), price=music.MUSIC_PRICE,
                               model=get_settings().studio_music_model)
                template = "studio_music.html"
            elif tab == "bible":
                context["bible"] = await studio.get_bible(session)
                context["style"] = await studio.get_style(session)
                template = "studio_bible.html"
            else:
                context.update(await self._episodes_context(session))
                context["tab"], template = "episodes", "studio_episodes.html"
        return await self.templates.TemplateResponse(request, template, context)

    # ── Данные для страниц ──────────────────────────────────────────────

    async def _episodes_context(self, session: AsyncSession) -> dict[str, Any]:
        posts = list(await session.scalars(
            select(ChannelPost).where(ChannelPost.kind.in_(studio.STUDIO_KINDS)).order_by(ChannelPost.id.desc()).limit(50)
        ))
        rows = []
        for post in posts:
            script = parse_script(post)
            job = await jobs.active_job(session, post.id)
            rows.append({
                "post": post, "script": script, "score": (script.get("critic") or {}).get("score"),
                "stage": jobs.STAGE_LABELS.get(job.stage, "в очереди") if job else "",
                "cost": await studio.shoot_cost(session, post) if script.get("scenes") else None,
                "seconds": studio.total_seconds(script),
                "created": format_local(post.created_at, "%d.%m %H:%M"),
            })
        products = list(await session.scalars(
            select(Product).where(Product.is_active, Product.wb_article.is_not(None)).order_by(Product.name)
        ))
        busy = any(p.status in ("generating", "shooting") for p in posts)
        return {"rows": rows, "products": products, "refresh": REFRESH_SECONDS if busy else 0,
                "modes": [quality.get(i) for i in quality.IDS]}

    async def _episode_context(self, session: AsyncSession, post: ChannelPost) -> dict[str, Any]:
        script = parse_script(post)
        actors = list(await session.scalars(select(StudioActor).order_by(StudioActor.role, StudioActor.id)))
        missing = await studio.missing_portraits(session, script) if script.get("scenes") else []
        critic = script.get("critic") or {}
        return {
            "post": post, "script": script, "scenes": script.get("scenes") or [], "critic": critic,
            "blocking": studio.blocking_issues(script, len(missing)),
            "tips": [i["text"] for i in critic.get("issues") or [] if not i.get("blocking")],
            "cost": studio.estimate_cost(script, len(missing)), "seconds": studio.total_seconds(script),
            "missing": missing, "actors": actors, "names": {a.slug: a.name for a in actors},
            "shots": studio.SHOTS, "shot_labels": studio.SHOT_LABELS, "durations": studio.DURATIONS,
            "recipes": shot_recipes.for_format(script.get("format", "series")),
            "modes": [quality.get(i) for i in quality.IDS], "mode": quality.of(script),
            "editable": post.status in studio.EDITABLE and bool(script.get("scenes")),
            "can_shoot": post.status in ("script_ready", "storyboard", "failed") and bool(script.get("scenes")),
            "can_publish": post.status == "draft" and episode_path(post).exists(),
            "final": script.get("final_qc") or {}, "final_text": final_qc.text(script),
            "final_blocking": final_qc.blocking_reasons(script),
            "variants": _variants(post, script), "ab_choice": ab_variants.choice(script),
            "platform_labels": ab_variants.PLATFORM_LABELS,
            "can_delete": post.status in ("draft", "failed", "script_ready", "storyboard"),
            "video": _video_url(post), "product": post.product,
            "costumes": "\n".join(f"{slug}: {outfit}" for slug, outfit in (script.get("costumes") or {}).items()),
            "avoid": "\n".join(script.get("avoid") or []),
            "qc": {int(n): r for n, r in (script.get("qc") or {}).items()},
            "tracks": await music.library(session), "music": script.get("music") or {},
            "fresh": [prompter.has_prompts(script, s) for s in script.get("scenes") or []],
            "refresh": REFRESH_SECONDS if post.status in ("generating", "shooting") else 0,
            "job": await jobs.last_job(session, post.id), "stage_labels": jobs.STAGE_LABELS,
            **await self._storyboard_context(session, post),
            "local": lambda value: format_local(value, "%d.%m %H:%M"),
        }

    async def _storyboard_context(self, session: AsyncSession, post: ChannelPost) -> dict[str, Any]:
        """Раскадровка для страницы серии: кадры, их состояние, оценка и реальные траты по сценам."""
        script = parse_script(post)
        if not script.get("scenes"):
            return {"board": [], "next_step": ""}
        script, keys, drawn, states = await storyboard(session, post)
        spend = (script.get("spend") or {}).get("scenes") or {}
        board = []
        for state, scene in zip(states, script["scenes"]):
            path = frame_path(post, state["key"])
            board.append({
                **state, "label": keyframes.LABELS[state["status"]],
                "image": f"/media/episodes/{post.id}/frames/{state['key']}.jpg?v={int(path.stat().st_mtime)}"
                         if state["key"] in drawn else None,
                "estimate": (quality.frame_price(quality.of(script)) if wb_keyframes.keyframe_source(scene, script)
                             == "generated" else 0.0) + int(scene.get("duration", 8)) * VIDEO_PRICE_SEC,
                "spent": spend.get(str(state["n"]), 0.0),
            })
        ready = keyframes.all_approved(script, keys, drawn)
        next_step = "shoot" if ready else "frames"
        refs = await self._references_context(session, post, script)
        return {"board": board, "next_step": next_step, "step_cost": await step_cost(session, post, next_step),
                "spend": script.get("spend") or {}, "any_rejected": any(s["status"] == "rejected" for s in states),
                "any_drawn": bool(drawn), "refs": refs}

    async def _references_context(self, session: AsyncSession, post: ChannelPost, script: dict) -> list[dict]:
        """Листы персонажей и образец вещи (#59, #60): картинка (если нарисована) и замечание QC."""
        if not references.enabled(script):
            return []
        cast = await studio.cast_members(session, script)
        notes = script["refs"].get("notes") or {}
        items = []
        garment = references.garment_path(script)
        if garment is not None:
            items.append({"id": "garment", "name": "Вещь без модели", "note": notes.get("garment", ""),
                          "image": f"/media/garments/{garment.stem}.jpg?v={int(garment.stat().st_mtime)}"
                                   if garment.exists() else None})
        for slug in references.characters(script, cast):
            key = references.sheet_key(script, cast[slug])
            path = references.sheet_path(parts_dir(post), key)
            items.append({"id": slug, "name": cast[slug].name, "note": notes.get(slug, ""),
                          "image": f"/media/episodes/{post.id}/sheets/{key}.jpg?v={int(path.stat().st_mtime)}"
                                   if path.exists() else None})
        return items

    async def _keyframe_action(self, session: AsyncSession, post: ChannelPost, action: str, form: FormData) -> str:
        if post.status not in ("storyboard", "failed"):
            return _url("episode", post.id, err="Раскадровку сейчас нельзя менять")
        script, keys, drawn, _ = await storyboard(session, post)
        scene = int(str(form.get("scene") or 0))
        if action == "ref_redraw":
            name = str(form.get("ref", ""))
            cast = await studio.cast_members(session, script)
            if name != "garment" and name not in references.characters(script, cast):
                return _url("episode", post.id, err="Такого образца нет")
            references.redraw(script, name)
            post.script = json.dumps(script, ensure_ascii=False)
            await session.commit()
            return _url("episode", post.id, msg="Образец перерисуется вместе с кадрами, где он нужен, — нажмите "
                                                "«Перерисовать отмеченные кадры»")
        if action == "kf_reject":
            try:
                key = keyframes.reject(script, keys, scene, str(form.get("note", "")))
            except ValueError as e:
                return _url("episode", post.id, err=str(e))
            frame_path(post, key).unlink(missing_ok=True)
            message = f"Кадр {scene} отправлен на перерисовку — нажмите «Перерисовать», когда отметите все"
        else:
            done = keyframes.approve(script, keys, drawn, None if action == "kf_approve_all" else [scene])
            message = f"Одобрено кадров: {len(done)}"
        post.script = json.dumps(script, ensure_ascii=False)
        await session.commit()
        if action == "kf_approve_all":
            claimed, kind = await start_shooting(session, post.id)
            if claimed is not None:
                message = step_message(claimed, kind, await step_cost(session, claimed, kind))
        return _url("episode", post.id, msg=message)

    # ── Действия ────────────────────────────────────────────────────────

    async def _action(self, session: AsyncSession, tab: str, post_id: Any, form: FormData) -> str:
        action = str(form.get("action", ""))
        if tab == "episodes" and action == "new":
            return await self._new_episode(session, form)
        if tab == "episode":
            post = await _episode(session, post_id)
            if post is None:
                return _url("episodes", err="Серия не найдена")
            return await self._episode_action(session, post, action, form)
        if tab == "cast":
            return await self._cast_action(session, action, form)
        if tab == "music":
            return await self._music_action(session, action, form)
        if tab == "chat":
            return await self._chat_action(session, action, form)
        if tab == "bible" and action in ("save", "save_style"):
            text = str(form.get("text", "")).strip()
            if not text:
                return _url("bible", err="Текст не может быть пустым")
            if action == "save":
                await studio.set_bible(session, text)
                return _url("bible", msg="Библия сериала сохранена")
            await studio.set_style(session, text)
            return _url("bible", msg="Стиль сериала сохранён — арт-директор применит его к следующим сценариям")
        return _url(tab if tab in TABS else "episodes")

    async def _new_episode(self, session: AsyncSession, form: FormData) -> str:
        try:
            product = await session.get(Product, int(str(form.get("product_id"))))
        except ValueError:
            product = None
        if product is None or not product.wb_article:
            return _url("episodes", err="Выберите товар с артикулом WB")
        kind = "ad" if form.get("kind") == "ad" else "episode"
        mode = str(form.get("quality", "")) if form.get("quality") in quality.IDS else quality.DEFAULT
        post = ChannelPost(kind=kind, status="generating", product_id=product.id, quality=mode,
                           topic=str(form.get("wish", "")).strip())
        session.add(post)
        await session.commit()
        start_generation(post.id)
        what = "Аналитик разбирает товар, агенты пишут рекламный сценарий" if kind == "ad" else "Агенты пишут сценарий"
        return _url("episode", post.id, msg=f"{what} — 1–3 минуты, страница обновится сама")

    async def _episode_action(self, session: AsyncSession, post: ChannelPost, action: str, form: FormData) -> str:
        if action == "save":
            edits = [(0, f, str(form[f"ep_{f}"])) for f in (*studio.EPISODE_FIELDS, "track") if f"ep_{f}" in form]
            for n in range(1, len(parse_script(post).get("scenes") or []) + 1):
                edits += [(n, f, str(form[f"s{n}_{f}"])) for f in studio.SCENE_FIELDS if f"s{n}_{f}" in form]
            if errors := await studio.apply_edits(session, post, edits):
                return _url("episode", post.id, err="Не сохранено: " + "; ".join(errors))
            return _url("episode", post.id, msg="Сценарий сохранён — снимите серию, когда он готов")
        if action == "shoot":
            claimed, kind = await start_shooting(session, post.id)
            if claimed is None:
                return _url("episode", post.id, err="Серию уже снимают или снимать нечего")
            return _url("episode", post.id, msg=step_message(claimed, kind, await step_cost(session, claimed, kind)))
        if action in ("kf_approve", "kf_approve_all", "kf_reject", "ref_redraw"):
            return await self._keyframe_action(session, post, action, form)
        if action == "prompts":
            # Промпт-инженер пишет промпты заранее — посмотреть, что уйдёт в генераторы (съёмка возьмёт их же)
            script = parse_script(post)
            if not script.get("scenes") or post.status not in studio.EDITABLE:
                return _url("episode", post.id, err="Промпты пишутся для готового сценария")
            await prompter.ensure_prompts(script, await studio.cast_members(session, script))
            post.script = json.dumps(script, ensure_ascii=False)
            await session.commit()
            return _url("episode", post.id, msg="Промпты готовы — они в каждой сцене, в блоке «Для видеомодели»")
        if action == "fix":
            if not await restart_episode_script(session, post, studio.FIX_REQUEST):
                return _url("episode", post.id, err="Эту серию сейчас нельзя переписать")
            return _url("episode", post.id, msg="Агенты исправляют замечания продюсера — 1–3 минуты")
        if action in ("rewrite", "revise"):
            request = str(form.get("request", "")).strip() if action == "revise" else ""
            if action == "revise" and not request:
                return _url("episode", post.id, err="Напишите, что изменить")
            if not await restart_episode_script(session, post, request):
                return _url("episode", post.id, err="Эту серию сейчас нельзя переписать")
            return _url("episode", post.id, msg="Агенты переписывают сценарий — 1–3 минуты")
        if action == "drop_scene":
            if reason := await drop_scene(session, post, int(str(form.get("scene") or 0))):
                return _url("episode", post.id, err=f"Нельзя: {reason}")
            claimed, kind = await start_shooting(session, post.id)
            message = step_message(claimed, kind, await step_cost(session, claimed, kind)) if claimed else "Сцена убрана"
            return _url("episode", post.id, msg=message)
        if action == "ab_make":
            if reason := await start_variants(session, post):
                return _url("episode", post.id, err=f"Нельзя: {reason}")
            return _url("episode", post.id, msg="Собираю A/B-варианты из снятых сцен (бесплатно) — 1–3 минуты")
        if action == "ab_choose":
            try:
                await choose_variant(session, post, str(form.get("telegram", "")), str(form.get("instagram", "")))
            except ValueError as e:
                return _url("episode", post.id, err=str(e))
            return _url("episode", post.id, msg="Выбор вариантов сохранён")
        if action in ("publish", "publish_force"):
            if post.status != "draft" or not episode_path(post).exists():
                return _url("episode", post.id, err="Публикуется только снятая серия")
            if action == "publish_force":
                await allow_despite_qc(session, post)
            elif reasons := final_qc.blocking_reasons(parse_script(post)):
                return _url("episode", post.id, err="Финальный QC нашёл критичный брак: " + "; ".join(reasons)
                            + " — переснимите или опубликуйте вопреки QC")
            # Публикует планировщик бота в течение 30 секунд; итог придёт в Telegram
            post.status, post.scheduled_at = "scheduled", utcnow()
            await session.commit()
            return _url("episode", post.id, msg="Серия выйдет в канал и Instagram в течение минуты")
        if action == "delete":
            if post.status not in ("draft", "failed", "script_ready", "storyboard"):
                return _url("episode", post.id, err="Эту серию сейчас нельзя удалить")
            delete_episode_files(post)
            await session.delete(post)
            await session.commit()
            return _url("episodes", msg=f"Серия #{post.id} удалена")
        return _url("episode", post.id)

    async def _cast_action(self, session: AsyncSession, action: str, form: FormData) -> str:
        fields = {f: str(form.get(f, "")) for f in studio.ACTOR_FIELDS}
        actor, message = await studio.upsert_actor(session, str(form.get("slug", "")), fields)
        if actor is None:
            return _url("cast", err=message)
        if action == "save":
            actor.is_active = form.get("is_active") == "on"
            await session.commit()
        portrait = form.get("portrait")
        if isinstance(portrait, UploadFile) and portrait.filename:
            data = await portrait.read(PORTRAIT_LIMIT + 1)
            if len(data) > PORTRAIT_LIMIT:
                return _url("cast", err="Портрет больше 10 МБ")
            if error := await studio.save_portrait(session, actor, data):
                return _url("cast", err=f"Портрет не сохранён: {error}")
            message = f"{actor.name}: сохранено, портрет загружен."
        if action == "draw":
            try:
                await studio.generate_portrait(session, actor, str(form.get("hint", "")))
            except fal.FalError as e:
                return _url("cast", err=f"Портрет не нарисован: {e}")
            message = f"Новый портрет {actor.name} готов."
        return _url("cast", msg=message)

    async def _music_action(self, session: AsyncSession, action: str, form: FormData) -> str:
        title, mood = str(form.get("title", "")), str(form.get("mood", ""))
        if action == "upload":
            file = form.get("file")
            if not isinstance(file, UploadFile) or not file.filename:
                return _url("music", err="Выберите аудиофайл")
            try:
                track = await music.add_upload(session, await file.read(music.UPLOAD_LIMIT + 1),
                                               title or file.filename.rsplit(".", 1)[0], mood)
            except music.MusicError as e:
                return _url("music", err=f"Трек не добавлен: {e}")
            return _url("music", msg=f"Трек #{track.id} «{track.title}» добавлен")
        if action == "generate":
            try:
                track = await music.generate_track(session, title, mood, str(form.get("prompt", "")))
            except (music.MusicError, fal.FalError) as e:
                return _url("music", err=f"Трек не сочинён: {e}")
            return _url("music", msg=f"AI сочинил трек #{track.id} «{track.title}»")
        try:
            track = await session.get(StudioTrack, int(str(form.get("track_id"))))
        except ValueError:
            track = None
        if track is None:
            return _url("music", err="Трек не найден")
        if action == "delete":
            await music.delete_track(session, track)
            return _url("music", msg=f"Трек «{track.title}» удалён")
        if action == "save":
            track.title = (title.strip() or track.title)[:128]
            track.mood = mood.strip()
            track.is_active = form.get("is_active") == "on"
            await session.commit()
            return _url("music", msg=f"Трек «{track.title}» сохранён")
        return _url("music")

    async def _chat_action(self, session: AsyncSession, action: str, form: FormData) -> str:
        if action == "clear":
            await session.execute(delete(StudioMessage))
            await session.commit()
            return _url("chat", msg="История очищена — помощник начнёт разговор с чистого листа")
        text = str(form.get("text", "")).strip()
        if not text:
            return _url("chat")
        # Тот же помощник, что в Telegram: инструменты студии могут отправлять сообщения в бот — нужен свой Bot
        bot = Bot(get_settings().bot_token)
        try:
            await owner.reply(session, bot, text, source="admin")
        finally:
            await bot.session.close()
        return _url("chat")
