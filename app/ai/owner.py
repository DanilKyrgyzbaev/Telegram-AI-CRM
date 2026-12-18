"""AI-помощник владельца: понимает просьбы админа обычными словами и делает их инструментами CRM.

«Сделай пост про тёплые брюки», «запили рилс по худи», «что у нас по плану» — помощник сам решает,
какие инструменты вызвать. Публикует он только по прямой просьбе; обычно готовит черновики, которые
приходят админу с кнопками «Опубликовать / Переписать / Удалить».
"""

import asyncio
import json
import logging
from typing import Any

import anthropic
from aiogram import Bot
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.manager import client
from app.ai.series import current_series, parse_script
from app.ai.studio_tools import STUDIO_TOOL_NAMES, STUDIO_TOOLS, run_studio_tool
from app.ai.tooling import STRICT_LIMIT, tool
from app.config import get_settings
from app.models import ChannelPost, Product, StudioMessage
from app.services import dashboard, final_qc
from app.services.broadcasts import format_local, local_tz, utcnow
from app.services.channel_posts import KIND_LABELS, STATUS_LABELS, allow_despite_qc, start_generation
from app.services.content_plan import create_daily_drafts, products_by_freshness
from app.services.promo import current_promo, format_expires
from app.services.studio import PORTRAIT_PRICE

logger = logging.getLogger(__name__)

# Сколько прошлых реплик (вопрос + ответ) помнит помощник и сколько шагов с инструментами делает за раз
HISTORY_TURNS = 8
MAX_STEPS = 8
FALLBACK = "Не получилось разобраться с просьбой — попробуйте сформулировать иначе или используйте /post, /reel, /series, /plan."

SYSTEM_PROMPT = """Ты — помощник владельца магазина одежды{shop} в его Telegram-боте. С тобой пишет сам владелец (админ),
а не покупатель. Он пишет как угодно, с опечатками и сокращениями — пойми, чего он хочет, и сделай это инструментами.

Что умеешь:
- готовить черновики: пост в Telegram-канал и Instagram (create_post), сторис для Instagram (create_story),
  видео Reels (create_reel), серию AI-сериала «{series}» (create_episode),
  черновики на сегодня по контент-плану (prepare_today_plan);
- переписать черновик с пожеланием (rewrite_post), показать последние посты и черновики (list_posts);
- найти товары и их номера (find_products), показать статистику CRM (stats);
- опубликовать готовый черновик (publish_post) — ТОЛЬКО если владелец прямо просит опубликовать/выложить конкретный пост.

Правила:
- «Пост в телеграм», «пост в инсту», «напиши пост» — это create_post: пост всегда выходит и в канал, и в Instagram.
- Если товар назван словами («худи», «брюки палаццо»), сначала найди его через find_products и передай номер.
  Если подходит несколько — возьми самый подходящий; если товар не важен — передай 0, система выберет сама.
- Для create_post товар особенно важен: в Instagram пост выходит с фото этого товара. Если пост про вещь,
  категорию или скидку на неё («скидки на тёплые брюки») — найди товар и передай номер. 0 в create_post — пост
  без товара (праздник, новости магазина): в Instagram он выйдет с фирменной карточкой вместо фото.
- Ты же — глава AI-студии сериала «{series}»: в студии шоураннер, режиссёр-оператор, кастинг и продюсер.
  «Новая серия», «следующая серия» — create_episode: агенты пишут сценарий, он приходит владельцу на одобрение.
  «Реклама», «рекламный ролик», «ролик про худи» — create_ad: ролик одного товара по фактам из карточки WB
  (без сериала и библии); дальше — тот же путь: сценарий → раскадровка → оживление.
  «Какие сценарии готовы», «что снимается» — studio_board; «покажи сценарий» — show_script.
  Просьбы изменить сюжет или настроение, «исправь замечания продюсера» — revise_script (для замечаний
  request: «Исправь замечания и учти советы продюсера»); точечные правки (реплика, план, длительность, кто носит
  вещь, образ, костюмы, «избегать») — edit_script. Актёры — list_actors / update_actor / remove_actor; библия
  и стиль сериала — get_bible / edit_bible; музыка — list_music / set_music / generate_music (платно,
  только по прямой просьбе). Свой mp3 владелец может просто прислать в чат — он попадёт в библиотеку;
  фото с подписью «актёр <имя>» станет портретом актёра.
- Съёмка идёт в два шага: approve_shooting сначала рисует раскадровку (кадры ~$0.15 за сцену), она приходит
  владельцу на одобрение; «одобряю кадры», «кадр 2 перерисуй: …» — review_keyframes; оживление (Veo) — только
  после одобрения всех кадров.
- Режимы качества (quality): ⚡ fast — быстрый до $3, 🎞 standard — до ${budget:.0f}, 🎬 cinematic — кино до $10
  (строже к лицам, запас на пересъёмки). «Быстро/дёшево» — fast, «качественно/кино» — cinematic, иначе standard;
  поменять у готового сценария — edit_script quality.
- Платно только approve_shooting / review_keyframes approve_all и redraw_portrait (~${portrait:.2f}): вызывай их, только если владелец прямо
  просит снимать конкретную серию или перерисовать портрет, и назови цену.
- Черновики готовятся в фоне и приходят владельцу отдельными сообщениями с кнопками — так и скажи, текст за AI не пересказывай.
- Ничего не выдумывай: цифры и факты бери только из инструментов.
- Если просьба непонятна или инструментами её не сделать — коротко скажи, что умеешь.
- Отвечай коротко, по-русски, обычным текстом без Markdown. Эмодзи — в меру.
- Сайт, соцсети и Wildberries магазина — ниже: давай эти ссылки, если владелец о них спрашивает.

Ресурсы магазина:
{links}"""


PRODUCT_ID = {"type": "integer", "description": "Номер товара (#) из find_products; 0 — выбрать автоматически"}
POST_ID = {"type": "integer", "description": "Номер поста (#)"}
QUALITY = {"type": "string", "enum": ["fast", "standard", "cinematic", "long", "series"],
           "description": "Режим: fast — быстрый (до $3, 20 с, без пересъёмок), standard — обычный (до $5, 30 с), "
                          "cinematic — кино (до $10, строже QC и запас на пересъёмки), long — длинная серия до минуты "
                          "и 10 сцен (до $15), series — полноценная серия сериала 2–2,5 минуты и до 20 сцен (до $28). "
                          "Не сказано — standard"}

TOOLS = [
    tool("find_products", "Ищет товары каталога по словам в названии или категории. Пустой запрос — весь каталог.",
          {"query": {"type": "string"}}, strict=False),
    tool("create_post", "Черновик поста в Telegram-канал и Instagram: AI напишет текст по заданию.",
          {"task": {"type": "string", "description": "О чём пост, своими словами владельца"},
           "product_id": {"type": "integer", "description": "Номер товара (#) из find_products; 0 — пост без товара"}}),
    tool("create_story", "Черновик сторис для Instagram (картинка с фото товара, текстом и ценой).",
          {"product_id": PRODUCT_ID}),
    tool("create_reel", "Черновик видео Reels (12 с) из фото товара с плашками от AI — для Instagram и канала.",
          {"product_id": PRODUCT_ID, "wish": {"type": "string", "description": "Пожелание к сценарию или пустая строка"}}),
    tool("create_episode", "Новая серия AI-сериала (текущего, по его библии): агенты студии пишут сценарий (бесплатно) и присылают "
          f"владельцу на одобрение. Снимать (платно, до ${get_settings().studio_budget_usd:.0f}) — отдельно, "
          "approve_shooting.",
          {"product_id": PRODUCT_ID, "wish": {"type": "string", "description": "Пожелание к сюжету или пустая строка"},
           "quality": QUALITY}),
    tool("create_ad", "Рекламный ролик одного товара (Reels): аналитик разбирает вещь по фото и карточке WB, сценарист "
          "пишет ролик только по фактам (проблема → показ → польза → призыв), товарные кадры — с настоящих фото. "
          "Сценарий придёт владельцу на одобрение (бесплатно); съёмка — отдельно.",
          {"product_id": PRODUCT_ID, "wish": {"type": "string", "description": "Пожелание к ролику или пустая строка"},
           "quality": QUALITY}),
    tool("prepare_today_plan", "Готовит черновики на сегодня по контент-плану (пост, сторис, Reels).", {}, strict=False),
    tool("list_posts", "Последние посты, сторис и Reels: номер, тип, статус, о чём, когда.",
          {"limit": {"type": "integer", "description": "Сколько показать, 1–20"}}, strict=False),
    tool("rewrite_post", "AI заново пишет черновик (или пост с ошибкой) с учётом пожелания.",
          {"post_id": POST_ID, "wish": {"type": "string", "description": "Что изменить или пустая строка"}}),
    tool("publish_post", "Публикует черновик сейчас (канал, Instagram). Только по прямой просьбе владельца. "
          "Ролик с критичным браком финального QC не публикуется: перескажи владельцу причины; despite_final_qc=true — "
          "только если он, посмотрев видео, прямо просит опубликовать всё равно.",
          {"post_id": POST_ID, "despite_final_qc": {"type": "boolean"}}),
    tool("stats", "Статистика CRM: новые клиенты, сообщения, сканы QR, посты, промокод.", {}, strict=False),
    *STUDIO_TOOLS,
]
assert sum(t["strict"] for t in TOOLS) <= STRICT_LIMIT, "у Claude не больше 20 строгих инструментов в запросе"

# Ссылки на фоновые задачи, чтобы сборщик мусора не остановил их раньше времени
_tasks: set[asyncio.Task] = set()


def _shop() -> str:
    shop = get_settings().shop_name
    return f" {shop}" if shop else ""


async def _product(session: AsyncSession, product_id: int) -> Product | None:
    """Товар по номеру; 0 — тот, о котором дольше всего не писали."""
    if product_id:
        product = await session.get(Product, product_id)
        return product if product and product.is_active and product.wb_article else None
    products = await products_by_freshness(session)
    return products[0] if products else None


async def _new_post(session: AsyncSession, **fields) -> ChannelPost:
    post = ChannelPost(status="generating", **fields)
    session.add(post)
    await session.commit()
    start_generation(post.id)
    return post


async def _run_tool(name: str, args: dict[str, Any], session: AsyncSession, bot: Bot) -> str:
    if name == "find_products":
        words = [w for w in str(args.get("query", "")).lower().split() if len(w) > 2]
        query = select(Product).where(Product.is_active).order_by(Product.id)
        if words:
            query = query.where(or_(*(Product.name.ilike(f"%{w[:6]}%") | Product.category.ilike(f"%{w[:6]}%")
                                      for w in words)))
        products = list(await session.scalars(query.limit(30)))
        if not products:
            return "Ничего не нашлось."
        return "\n".join(f"#{p.id} {p.name} [{p.category}] — {p.price:.0f} ₽" for p in products)

    if name in ("create_episode", "create_ad"):
        if not get_settings().series_enabled:
            return "AI-студия выключена: в .env не указан FAL_KEY."
        product = await _product(session, args["product_id"])
        if product is None:
            return "Товар не найден или у него нет артикула WB."
        kind = "ad" if name == "create_ad" else "episode"
        post = await _new_post(session, kind=kind, product_id=product.id, topic=args["wish"],
                               quality=args.get("quality") or "standard")
        what = f"рекламный ролик #{post.id}" if kind == "ad" else f"серию #{post.id}"
        return f"Студия готовит {what} с «{product.name}»; сценарий придёт владельцу на одобрение через 1–3 минуты."

    if name in ("create_post", "create_story", "create_reel"):
        product = await _product(session, args["product_id"])
        if name == "create_post":
            if args["product_id"] and product is None:
                return f"Товара #{args['product_id']} нет в каталоге."
            post = await _new_post(session, topic=args["task"], product_id=product.id if args["product_id"] else None)
        elif product is None:
            return "Нет подходящего товара с артикулом WB."
        elif name == "create_story":
            post = await _new_post(session, kind="story", product_id=product.id)
        else:
            post = await _new_post(session, kind="reel", product_id=product.id, topic=args["wish"])
        about = f" про «{product.name}»" if product and (name != "create_post" or args["product_id"]) else ""
        return f"Готовлю {KIND_LABELS[post.kind]} #{post.id}{about}; черновик придёт владельцу через 10–90 секунд."

    if name == "prepare_today_plan":
        task = asyncio.create_task(create_daily_drafts(bot))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
        return "Запущено: черновики на сегодня придут владельцу в течение пары минут."

    if name == "list_posts":
        limit = max(1, min(int(args.get("limit") or 10), 20))
        posts = await session.scalars(select(ChannelPost).order_by(ChannelPost.id.desc()).limit(limit))
        lines = []
        for p in posts:
            moment = p.published_at or p.scheduled_at or p.planned_at or p.created_at
            about = p.topic or (p.product.name if p.product else "") or "—"
            lines.append(f"#{p.id} {KIND_LABELS.get(p.kind, p.kind)}, {STATUS_LABELS.get(p.status, p.status)}, "
                         f"{format_local(moment, '%d.%m %H:%M')}: {about[:80]}")
        return "\n".join(lines) or "Постов пока нет."

    if name in ("rewrite_post", "publish_post"):
        post = await session.get(ChannelPost, args["post_id"])
        if post is None:
            return f"Поста #{args['post_id']} нет."
        if post.status not in ("draft", "failed"):
            return f"{KIND_LABELS[post.kind]} #{post.id} сейчас «{STATUS_LABELS.get(post.status, post.status)}» — это уже нельзя."
        if name == "rewrite_post":
            if args["wish"].strip():
                post.topic = args["wish"].strip()
            post.status = "generating"
            await session.commit()
            start_generation(post.id)
            return f"Переписываю #{post.id}; новый черновик придёт владельцу."
        if not post.text:
            return f"У #{post.id} ещё нет текста."
        if reasons := final_qc.blocking_reasons(parse_script(post)):
            if not args.get("despite_final_qc"):
                return (f"Не публикую #{post.id}: финальный QC нашёл критичный брак — " + "; ".join(reasons)
                        + ". Предложи владельцу переснять или опубликовать вопреки QC.")
            await allow_despite_qc(session, post)
        # Публикует планировщик бота в течение 30 секунд и присылает итог владельцу
        post.status, post.scheduled_at = "scheduled", utcnow()
        await session.commit()
        return f"#{post.id} поставлен на публикацию — выйдет в течение минуты, итог придёт сообщением."

    if name == "stats":
        d = await dashboard.build(session)
        promo = await current_promo(session)
        sources = ", ".join(f"{label}: {count}" for label, count in d.sources_week) or "—"
        return (
            f"Новые клиенты: сегодня {d.new_clients_today}, за 7 дней {d.new_clients_week} (источники: {sources}).\n"
            f"Сообщений клиентов сегодня: {d.client_messages_today}, ответов AI: {d.ai_replies_today}.\n"
            f"Сканов QR: сегодня {d.qr_scans_today}, за 7 дней {d.qr_scans_week}.\n"
            f"Опубликовано за 7 дней: {d.published_week}. Черновиков ждут решения: {len(d.drafts)}, "
            f"с ошибкой: {len(d.failed)}, запланировано: {len(d.scheduled)}.\n"
            f"Промокод: {f'{promo.code} −{promo.percent}% до {format_expires(promo)}' if promo else 'нет действующего'}."
            + (f"\nПредупреждения: {'; '.join(d.warnings)}" if d.warnings else "")
        )

    if name in STUDIO_TOOL_NAMES:
        return await run_studio_tool(name, args, session)

    return f"Неизвестный инструмент {name}."


async def history(session: AsyncSession, limit: int = 2 * HISTORY_TURNS) -> list[StudioMessage]:
    """Последние реплики переписки владельца с помощником — от старых к новым."""
    rows = await session.scalars(select(StudioMessage).order_by(StudioMessage.id.desc()).limit(limit))
    return list(reversed(list(rows)))


async def reply(session: AsyncSession, bot: Bot, text: str, source: str = "telegram") -> str:
    """Ответ помощника владельцу. Действия (черновики и т. п.) выполняются по ходу.

    Переписка общая для Telegram-бота и чата в админке (source — откуда написал владелец) и хранится в базе,
    поэтому её можно начать в боте и продолжить в админке, и она не пропадает при перезапуске.
    """
    past = [{"role": m.role, "content": m.text} for m in await history(session)]
    # API ждёт, что переписка начинается с реплики владельца
    while past and past[0]["role"] != "user":
        past.pop(0)
    # Прошлые реплики — только текстом; текущий ход с инструментами дописывается целиком, как вернул API
    messages: list[dict[str, Any]] = [*past, {"role": "user", "content": text}]
    now = format_local(utcnow(), "%d.%m.%Y %H:%M")
    settings = get_settings()
    system = SYSTEM_PROMPT.format(
        shop=_shop(), links=settings.shop_links(), budget=settings.studio_budget_usd, portrait=PORTRAIT_PRICE,
        series=(await current_series(session)).title,
    ) + f"\n\nСейчас {now} ({local_tz()})."

    answer = ""
    for _ in range(MAX_STEPS):
        try:
            response = await client.beta.messages.create(
                model=get_settings().ai_model,
                max_tokens=4096,
                output_config={"effort": "low"},
                # При отказе модели запрос автоматически повторяется на резервной модели
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                system=system,
                tools=TOOLS,
                messages=messages,
            )
        except anthropic.APIError:
            logger.exception("Claude API error in owner assistant")
            answer = FALLBACK
            break
        if response.stop_reason == "refusal":
            answer = FALLBACK
            break
        answer = "".join(b.text for b in response.content if b.type == "text").strip()
        if response.stop_reason != "tool_use":
            break
        messages.append({"role": "assistant", "content": response.content})
        results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            try:
                output, is_error = await _run_tool(block.name, block.input, session, bot), False
            except Exception:
                logger.exception("Owner tool %s failed", block.name)
                output, is_error = "Инструмент упал с ошибкой — попробуйте ещё раз.", True
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": output, "is_error": is_error})
        messages.append({"role": "user", "content": results})

    answer = answer or "Готово."
    session.add_all([StudioMessage(role="user", text=text, source=source),
                     StudioMessage(role="assistant", text=answer, source=source)])
    await session.commit()
    return answer
