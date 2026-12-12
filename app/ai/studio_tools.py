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
from app.services import fal, studio
from app.services.channel_posts import STATUS_LABELS, restart_episode_script, start_shooting
from app.services.studio import PORTRAIT_PRICE

EPISODE_ID = {"type": "integer", "description": "Номер серии (#) из studio_board"}
SLUG = {"type": "string", "description": "slug актёра латиницей (anya, max…)"}

STUDIO_TOOLS = [
    tool("studio_board", "Серии AI-сериала: номер, статус (сценарий ждёт одобрения, снимается, черновик, опубликована), "
         "название, оценка продюсера, цена съёмки.",
         {"limit": {"type": "integer", "description": "Сколько показать, 1–20"}}),
    tool("show_script", "Сценарий серии по сценам: план, длительность, место, кто говорит и реплика, цена, замечания.",
         {"post_id": EPISODE_ID}),
    tool("revise_script", "Агенты переписывают сценарий серии по просьбе владельца (бесплатно, 1–2 минуты); новый "
         "вариант придёт владельцу на одобрение.",
         {"post_id": EPISODE_ID, "request": {"type": "string", "description": "Что изменить, словами владельца"}}),
    tool("edit_script", "Точная правка одного поля сценария без AI. scene ≥ 1 — поле сцены: line (реплика), speaker, "
         "characters (slug через запятую), action, place, location, shot (wide/medium/close_up/over_shoulder/insert), "
         "camera, lighting, sound, duration (4/6/8). scene = 0 — поле серии: title, logline, caption, outfit, wearer "
         "(кто носит нашу вещь), summary. Описания для видео (action, place, location, camera, lighting, sound, outfit) "
         "пиши по-английски.",
         {"post_id": EPISODE_ID, "scene": {"type": "integer"}, "field": {"type": "string"},
          "value": {"type": "string"}}),
    tool("approve_shooting", "Запускает платную съёмку одобренного сценария (или досъёмку после сбоя). Только по прямой "
         "просьбе владельца снимать конкретную серию; назови цену.",
         {"post_id": EPISODE_ID}),
    tool("list_actors", "Актёры сериала: slug, имя, роль, характер, есть ли портрет.", {}),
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
    tool("get_bible", "Библия сериала: суть, тон, сюжетные линии и что уже было.", {}),
    tool("edit_bible", "Меняет библию сериала: append — дописать строки в конец, replace — заменить весь текст "
         "(перед этим прочитай get_bible).",
         {"mode": {"type": "string", "enum": ["append", "replace"]}, "text": {"type": "string"}}),
]
STUDIO_TOOL_NAMES = {t["name"] for t in STUDIO_TOOLS}


async def _episode(session: AsyncSession, post_id: int) -> ChannelPost | None:
    post = await session.get(ChannelPost, post_id)
    return post if post and post.kind == "episode" else None


async def run_studio_tool(name: str, args: dict[str, Any], session: AsyncSession) -> str:
    if name == "studio_board":
        posts = await session.scalars(
            select(ChannelPost).where(ChannelPost.kind == "episode").order_by(ChannelPost.id.desc())
            .limit(max(1, min(args["limit"], 20)))
        )
        lines = []
        for p in posts:
            script = parse_script(p)
            score = (script.get("critic") or {}).get("score")
            cost = f", съёмка ~${await studio.shoot_cost(session, p):.2f}" if p.status == "script_ready" else ""
            lines.append(f"#{p.id} серия {script.get('number', '?')} «{script.get('title', '—')}» — "
                         f"{STATUS_LABELS.get(p.status, p.status)}{f', оценка {score}/10' if score else ''}{cost}"
                         f"{f' (ошибка: {p.error})' if p.status == 'failed' and p.error else ''}")
        return "\n".join(lines) or "Серий пока нет."

    if name in ("show_script", "revise_script", "edit_script", "approve_shooting"):
        post = await _episode(session, args["post_id"])
        if post is None:
            return f"Серии #{args['post_id']} нет."
        if name == "show_script":
            return await studio.script_text(session, post)
        if name == "edit_script":
            return await studio.edit_script(session, post, args["scene"], args["field"], args["value"])
        status = STATUS_LABELS.get(post.status, post.status)
        if name == "revise_script":
            if not await restart_episode_script(session, post, args["request"].strip()):
                return f"Серию #{post.id} сейчас нельзя переписать (статус «{status}»)."
            return f"Агенты переписывают сценарий #{post.id}; новый вариант придёт владельцу на одобрение."
        claimed = await start_shooting(session, post.id)
        if claimed is None:
            return (f"Серию #{post.id} нельзя снимать сейчас (статус «{status}»): снимается одобренный сценарий "
                    "или серия после сбоя.")
        cost = await studio.shoot_cost(session, claimed)
        return f"Снимаю серию #{claimed.id} (~${cost:.2f}); видео придёт владельцу через 3–8 минут."

    if name == "list_actors":
        actors = await session.scalars(select(StudioActor).order_by(StudioActor.role, StudioActor.id))
        return "\n".join(studio.actor_line(a, details=True) for a in actors) or "Актёров нет."

    if name == "update_actor":
        slug = studio.clean_slug(args["slug"])
        if not slug:
            return "slug — латиницей, например boss_irina."
        actor = await studio.actor_by_slug(session, slug)
        fields = {k: args[k].strip() for k in ("name", "role", "appearance", "personality", "voice") if args[k].strip()}
        if actor is None:
            if not fields.get("name") or not fields.get("appearance"):
                return "Для нового актёра нужны хотя бы name и appearance."
            actor = StudioActor(slug=slug, created_by="owner", **fields)
            session.add(actor)
            await session.commit()
            return f"Актёр {actor.name} ({slug}) добавлен; портрет нарисуется перед первой съёмкой с ним."
        for field, value in fields.items():
            setattr(actor, field, value[:64] if field == "name" else value)
        actor.is_active = True
        await session.commit()
        note = " Внешность изменилась — портрет стоит перерисовать (redraw_portrait)." if "appearance" in fields else ""
        return f"Актёр {actor.name} ({slug}) обновлён.{note}"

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

    if name == "get_bible":
        return await studio.get_bible(session)

    if name == "edit_bible":
        text = args["text"].strip()
        if not text:
            return "Пустой текст — библия не изменена."
        if args["mode"] == "append":
            text = (await studio.get_bible(session)).rstrip() + "\n" + text
        await studio.set_bible(session, text)
        return "Библия сериала обновлена."

    return f"Неизвестный инструмент {name}."
