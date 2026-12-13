"""Инструменты AI-студии для помощника владельца: всё, что можно сделать с сериалом, — обычными словами в боте.

«Какие сценарии готовы?», «в серии 12 сцена 2 — реплика короче», «снимай 12», «заведи Ане начальницу» —
помощник вызывает эти инструменты. Тратят деньги только approve_shooting и redraw_portrait.
"""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.series import parse_script
from app.ai.tooling import tool
from app.models import ChannelPost, StudioActor
import json

from app.services import ab_variants, fal, jobs, keyframes, music, references, studio
from app.services.series_video import frame_path
from app.services.channel_posts import (
    STATUS_LABELS, choose_variant, restart_episode_script, start_shooting, start_variants, step_cost, step_message,
    storyboard,
)
from app.services.studio import PORTRAIT_PRICE

EPISODE_ID = {"type": "integer", "description": "Номер серии (#) из studio_board"}
SLUG = {"type": "string", "description": "slug актёра латиницей (anya, max…)"}
DOC = {"type": "string", "enum": ["bible", "style"], "description": "bible — библия сериала, style — стиль сериала"}

STUDIO_TOOLS = [
    tool("studio_board", "Серии AI-сериала: номер, статус (сценарий ждёт одобрения, снимается, черновик, опубликована), "
         "название, оценка продюсера, цена съёмки.",
         {"limit": {"type": "integer", "description": "Сколько показать, 1–20"}}, strict=False),
    tool("show_script", "Сценарий серии по сценам: план, длительность, место, кто говорит и реплика, цена, замечания.",
         {"post_id": EPISODE_ID}, strict=False),
    tool("revise_script", "Агенты переписывают сценарий серии по просьбе владельца (бесплатно, 1–2 минуты); новый "
         "вариант придёт владельцу на одобрение.",
         {"post_id": EPISODE_ID, "request": {"type": "string", "description": "Что изменить, словами владельца"}}),
    tool("edit_script", "Точная правка одного поля сценария без AI. scene ≥ 1 — поле сцены: line (реплика), speaker, "
         "characters (slug через запятую), action, place, location, shot (wide/medium/close_up/over_shoulder/insert), "
         "camera, lighting, sound, duration (4/6/8), brand (продакт-плейсмент Moodelle по-английски: пакеты, вывеска; "
         "пусто — убрать). scene = 0 — поле серии: title, logline, caption, outfit, wearer "
         "(кто носит нашу вещь), summary, look (образ серии), costumes (строки «slug: одежда»), avoid (пункты по строкам), "
         "quality (режим: fast / standard / cinematic / long — смета пересчитается), subtitles (да / нет — субтитры реплик в ролике). Описания для видео (action, place, location, camera, lighting, sound, outfit) "
         "пиши по-английски.",
         {"post_id": EPISODE_ID, "scene": {"type": "integer"}, "field": {"type": "string"},
          "value": {"type": "string"}}),
    tool("approve_shooting", "Запускает платную съёмку одобренного сценария (или досъёмку после сбоя). Только по прямой "
         "просьбе владельца снимать конкретную серию; назови цену. Если у продюсера есть замечания, инструмент их "
         "вернёт — перескажи владельцу и предложи исправить (revise_script); despite_remarks=true — только если "
         "владелец после этого всё равно просит снимать.",
         {"post_id": EPISODE_ID, "despite_remarks": {"type": "boolean"}}),
    tool("review_keyframes", "Раскадровка серии (ключевые кадры до оживления): status — показать состояние кадров; "
         "approve_all — одобрить все нарисованные кадры и начать оживление (платно, назови цену); approve — одобрить "
         "кадр scene; reject — перерисовать кадр scene с пожеланием note (по-английски для генератора, коротко); "
         "redraw_reference — перерисовать лист персонажа (reference = slug героя) или образец вещи (reference = "
         "garment) и все кадры с ним — платно, назови цену.",
         {"post_id": EPISODE_ID,
          "action": {"type": "string", "enum": ["status", "approve_all", "approve", "reject", "redraw_reference"]},
          "reference": {"type": "string", "description": "slug героя или garment (для redraw_reference), иначе пусто"},
          "scene": {"type": "integer", "description": "Номер сцены (для approve / reject), иначе 0"},
          "note": {"type": "string", "description": "Пожелание к перерисовке или пустая строка"}}),
    tool("ab_variants", "A/B-варианты снятого черновика (бесплатно: собираются из уже снятых сцен, другой порядок, "
         "крючок первые секунды и подпись). status — показать варианты и что куда уходит; make — собрать B и C "
         "(1–3 минуты, придут владельцу); choose — какой вариант в Telegram и в Instagram (A, B или C; пустая строка — "
         "не менять). Публикует потом publish_post.",
         {"post_id": EPISODE_ID, "action": {"type": "string", "enum": ["status", "make", "choose"]},
          "telegram": {"type": "string", "enum": ["A", "B", "C", ""]},
          "instagram": {"type": "string", "enum": ["A", "B", "C", ""]}}),
    tool("list_actors", "Актёры сериала: slug, имя, роль, характер, есть ли портрет.", {}, strict=False),
    tool("update_actor", "Добавляет актёра или меняет существующего (по slug). Пустая строка — поле не менять. "
         "appearance и voice — по-английски (их читает видеомодель), personality — по-русски. "
         "Портрет нового актёра нарисуется перед первой съёмкой с ним.",
         {"slug": SLUG, "name": {"type": "string"}, "role": {"type": "string", "enum": ["main", "secondary", ""]},
          "appearance": {"type": "string"}, "personality": {"type": "string"}, "voice": {"type": "string"}}),
    tool("remove_actor", "Убирает актёра из сериала (сценаристы перестанут его использовать; снятые серии не меняются).",
         {"slug": SLUG}),
    tool("redraw_portrait", f"Заново рисует портрет актёра (~${PORTRAIT_PRICE:.2f}). Только по прямой просьбе владельца. "
         "Лицо изменится во всех следующих сериях.",
         {"slug": SLUG, "hint": {"type": "string", "description": "Пожелание по-английски или пустая строка"}}),
    tool("list_music", "Музыкальная библиотека студии: номер трека, название, настроение, длина.", {}, strict=False),
    tool("set_music", "Ставит трек из библиотеки в серию (0 — без музыки). Серия снова ждёт «Снимать»: переснимать "
         "сцены не придётся — музыка подмешивается при склейке.",
         {"post_id": EPISODE_ID, "track_id": {"type": "integer"}}),
    tool("generate_music", f"AI сочиняет инструментальный трек (~${music.MUSIC_PRICE:.2f}) и кладёт в библиотеку. "
         "Только по прямой просьбе владельца.",
         {"title": {"type": "string"}, "mood": {"type": "string", "description": "Настроение по-русски"},
          "prompt": {"type": "string", "description": "Какая музыка, по-английски: жанр, темп, инструменты"}}),
    tool("get_bible", "Документ сериала: bible — библия для сценариста (суть, тон, сюжетные линии, что уже было); "
         "style — стиль для арт-директора (оптика, свет, палитра, Do и Don't).",
         {"doc": DOC}, strict=False),
    tool("edit_bible", "Меняет документ сериала (bible или style): append — дописать строки в конец, replace — "
         "заменить весь текст (перед этим прочитай get_bible).",
         {"doc": DOC, "mode": {"type": "string", "enum": ["append", "replace"]}, "text": {"type": "string"}}),
]
STUDIO_TOOL_NAMES = {t["name"] for t in STUDIO_TOOLS}


async def _episode(session: AsyncSession, post_id: Any) -> ChannelPost | None:
    try:
        post = await session.get(ChannelPost, int(post_id))
    except (TypeError, ValueError):
        return None
    return post if post and post.kind in studio.STUDIO_KINDS else None


async def run_studio_tool(name: str, args: dict[str, Any], session: AsyncSession) -> str:
    if name == "studio_board":
        posts = await session.scalars(
            select(ChannelPost).where(ChannelPost.kind.in_(studio.STUDIO_KINDS)).order_by(ChannelPost.id.desc())
            .limit(max(1, min(int(args.get("limit") or 10), 20)))
        )
        lines = []
        for p in posts:
            script = parse_script(p)
            score = (script.get("critic") or {}).get("score")
            cost = f", съёмка ~${await studio.shoot_cost(session, p):.2f}" if p.status == "script_ready" else ""
            if job := await jobs.active_job(session, p.id):
                cost += f", сейчас: {jobs.STAGE_LABELS.get(job.stage, 'в очереди')}"
                cost += f" (повтор после сбоя: {job.error})" if job.status == "queued" and job.error else ""
            lines.append(f"#{p.id} серия {script.get('number', '?')} «{script.get('title', '—')}» — "
                         f"{STATUS_LABELS.get(p.status, p.status)}{f', оценка {score}/10' if score else ''}{cost}"
                         f"{f' (ошибка: {p.error})' if p.status == 'failed' and p.error else ''}")
        return "\n".join(lines) or "Серий пока нет."

    if name in ("show_script", "revise_script", "edit_script", "approve_shooting"):
        post = await _episode(session, args.get("post_id"))
        if post is None:
            return f"Серии #{args.get('post_id')} нет."
        if name == "show_script":
            return await studio.script_text(session, post)
        if name == "edit_script":
            return await studio.edit_script(session, post, args["scene"], args["field"], args["value"])
        status = STATUS_LABELS.get(post.status, post.status)
        if name == "revise_script":
            if not await restart_episode_script(session, post, args["request"].strip()):
                return f"Серию #{post.id} сейчас нельзя переписать (статус «{status}»)."
            return f"Агенты переписывают сценарий #{post.id}; новый вариант придёт владельцу на одобрение."
        if post.status == "script_ready" and not args.get("despite_remarks") and (
                issues := await studio.remarks(session, post)):
            return (f"Не снимаю: продюсер против серии #{post.id} — " + "; ".join(issues)
                    + ". Предложи владельцу исправить замечания (revise_script) или снять всё равно.")
        claimed, kind = await start_shooting(session, post.id)
        if claimed is None:
            return (f"Серию #{post.id} нельзя снимать сейчас (статус «{status}»): снимается одобренный сценарий, "
                    "раскадровка или серия после сбоя.")
        return step_message(claimed, kind, await step_cost(session, claimed, kind))

    if name == "review_keyframes":
        return await _review_keyframes(session, args)

    if name == "ab_variants":
        post = await _episode(session, args.get("post_id"))
        if post is None:
            return "Такой серии или ролика студии нет."
        if args.get("action") == "make":
            if reason := await start_variants(session, post):
                return f"Нельзя: {reason}."
            return "Собираю варианты B и C из снятых сцен (бесплатно, 1–3 минуты) — пришлю владельцу на выбор."
        if args.get("action") == "choose":
            try:
                chosen = await choose_variant(session, post, args.get("telegram") or None,
                                              args.get("instagram") or None)
            except ValueError as e:
                return f"Нельзя: {e}."
            return f"Запомнил: Telegram — вариант {chosen['telegram']}, Instagram — вариант {chosen['instagram']}."
        return ab_variants.text(parse_script(post)) or "Вариантов пока нет (action=make — собрать)."

    if name == "list_actors":
        actors = await session.scalars(select(StudioActor).order_by(StudioActor.role, StudioActor.id))
        return "\n".join(studio.actor_line(a, details=True) for a in actors) or "Актёров нет."

    if name == "update_actor":
        _, message = await studio.upsert_actor(session, args["slug"], args)
        return message

    if name in ("remove_actor", "redraw_portrait"):
        actor = await studio.actor_by_slug(session, args["slug"])
        if actor is None:
            return f"Актёра «{args['slug']}» нет."
        if name == "remove_actor":
            actor.is_active = False
            await session.commit()
            return f"{actor.name} больше не появится в новых сериях."
        try:
            await studio.generate_portrait(session, actor, args["hint"])
        except fal.FalError as e:
            return f"Портрет не нарисован: {e}"
        return f"Новый портрет {actor.name} готов — он будет во всех следующих сериях."

    if name == "list_music":
        return music.library_text(await music.library(session, active_only=False))

    if name == "set_music":
        post = await _episode(session, args["post_id"])
        if post is None:
            return f"Серии #{args['post_id']} нет."
        if errors := await studio.apply_edits(session, post, [(0, "track", str(args["track_id"]))]):
            return "Не изменено: " + "; ".join(errors) + "."
        return f"Музыка серии #{post.id}: {(await studio.music_line(session, parse_script(post)))[2:]}."

    if name == "generate_music":
        try:
            track = await music.generate_track(session, args["title"], args["mood"], args["prompt"])
        except (music.MusicError, fal.FalError) as e:
            return f"Трек не сочинён: {e}"
        return f"Готово: трек #{track.id} «{track.title}» ({track.duration:.0f} с) в библиотеке."

    if name in ("get_bible", "edit_bible"):
        get, save, title = ((studio.get_style, studio.set_style, "Стиль сериала") if args.get("doc") == "style"
                            else (studio.get_bible, studio.set_bible, "Библия сериала"))
        if name == "get_bible":
            return await get(session)
        text = args["text"].strip()
        if not text:
            return f"Пустой текст — {title.lower()} не изменён(а)."
        if args["mode"] == "append":
            text = (await get(session)).rstrip() + "\n" + text
        await save(session, text)
        return f"{title} обновлён(а)."

    return f"Неизвестный инструмент {name}."


async def _review_keyframes(session: AsyncSession, args: dict[str, Any]) -> str:
    post = await _episode(session, args.get("post_id"))
    if post is None:
        return f"Серии #{args.get('post_id')} нет."
    script, keys, drawn, states = await storyboard(session, post)
    action, scene = args.get("action", "status"), int(args.get("scene") or 0)
    if action == "status":
        return f"Раскадровка #{post.id} ({STATUS_LABELS.get(post.status, post.status)}): " + "; ".join(
            f"кадр {s['n']} — {keyframes.LABELS[s['status']]}" + (f" ({s['note']})" if s["note"] else "")
            for s in states)
    if post.status not in ("storyboard", "failed"):
        return f"Раскадровку #{post.id} сейчас нельзя менять (статус «{STATUS_LABELS.get(post.status, post.status)}»)."
    if action == "redraw_reference":
        name = str(args.get("reference") or "").strip().lower()
        if name != "garment" and name not in references.characters(script, await studio.cast_members(session, script)):
            return f"Образца «{name}» в серии нет — есть листы героев сцен и garment."
        references.redraw(script, name)
    elif action == "reject":
        try:
            key = keyframes.reject(script, keys, scene, str(args.get("note", "")))
        except ValueError as e:
            return f"Не изменено: {e}."
        frame_path(post, key).unlink(missing_ok=True)
    else:
        keyframes.approve(script, keys, drawn, None if action == "approve_all" else [scene])
    post.script = json.dumps(script, ensure_ascii=False)
    await session.commit()
    if action == "approve":
        return f"Кадр {scene} одобрен. " + await _review_keyframes(session, {**args, "action": "status"})
    claimed, kind = await start_shooting(session, post.id)
    if claimed is None:
        return "Серия уже в работе."
    return step_message(claimed, kind, await step_cost(session, claimed, kind))
