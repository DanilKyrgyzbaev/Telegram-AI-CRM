"""AI-студия сериала: актёры с портретами, библия сериала, цена и проверка сценария, правки сценария.

Это общие операции: их вызывают кнопки бота и AI-помощник владельца.
Деньги (fal.ai) здесь тратит только generate_portrait; съёмка серии — в app/services/series_video.py.

Сценарий серии (ChannelPost.script, JSON):
{number, title, logline, summary, outfit, wearer, caption, bible_patch,
 scenes: [{place, action, characters, speaker, line, sound, shot, camera, lighting, location, duration}],
 critic: {score, verdict, strengths, issues: [{target, text, blocking}], rounds}}
"""

import io
import json
import logging
import shutil
from pathlib import Path
from typing import Any

from PIL import Image
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.series import LINE_LIMIT, SERIES_TITLE, episode_caption, parse_script, set_series
from app.config import get_settings
from app.models import AppSetting, ChannelPost, StudioActor, StudioTrack
from app.services import fal, music, quality, references, shot_recipes, storyboard, wb_keyframes
from app.services.shot_recipes import DURATIONS, SHOTS
from app.services.broadcasts import utcnow
from app.services.series_video import PORTRAIT_PRICE, VIDEO_PRICE_SEC, CastMember, episode_path

logger = logging.getLogger(__name__)

# Длительности сцены, которые умеет Veo, и сколько сцен в серии
# Сцен в ролике не меньше этого; больше — по режиму качества (app/services/quality.py)
MIN_SCENES = 3
# Что делает студия: серии сериала и рекламные ролики товара — один конвейер (сценарий → раскадровка → видео)
STUDIO_KINDS = ("episode", "ad")
SHOT_LABELS = {"wide": "общий план", "medium": "средний план", "close_up": "крупный план",
               "over_shoulder": "через плечо", "insert": "деталь"}

# Портреты, которые были в проекте до студии (Аня, Макс) — копируются в папку актёров при первом обращении
ASSET_PORTRAITS = Path(__file__).resolve().parent.parent / "assets" / "series"

BIBLE_KEY = "studio_bible"
DEFAULT_BIBLE = f"""Сериал «{SERIES_TITLE}» — короткие серии для Reels о жизни молодой девушки в большом городе.
Тон: лёгкий, ироничный, тёплый; драма — в репликах и взглядах, а не в действиях.
Аня ищет работу дизайнером и снимает квартиру с подругой Лизой. Макс — загадочный сосед с 7 этажа, симпатизирует Ане.
Сюжетные линии: поиски работы Ани; что между Аней и Максом; дружба и споры Ани и Лизы.

Что уже было:"""
# Сколько советов продюсера показать владельцу под сценарием
TIPS_SHOWN = 2
# Стиль сериала — документ арт-директора: из него он делает образ каждой серии и список «избегать»
STYLE_KEY = "studio_style"
DEFAULT_STYLE = """Реализм, как кадры современного короткого сериала: объектив 35 мм, мягкая глубина резкости,
естественная кожа без глянца и ретуши, лёгкое зерно.
Палитра: тёплые нейтральные тона города — беж, серый, мягкий белый, тёплое дерево; ярким пятном в кадре
остаётся наша вещь.
Свет: естественный и мягкий; утро — свет из окна, вечер — тёплые городские огни. Без резкого студийного света.
Герои выглядят как обычные молодые люди большого города, одеты просто и аккуратно.
Do: чистая композиция, вещь видна целиком хотя бы в одном кадре, лица героев как на портретах.
Don't: текст, надписи и логотипы в кадре, водяные знаки, чужие бренды, глянцевая «рекламная» картинка,
мультяшность, лишние люди на переднем плане, искажённые руки и лица."""
# Библия растёт с каждой опубликованной серией. В начале может лежать план сезона на 10 серий (~12 тыс. символов) —
# он нужен сценаристу целиком, поэтому начало библии берётся большим куском (BIBLE_HEAD)
BIBLE_PROMPT_LIMIT = 20000
BIBLE_HEAD = 14000

# Какие поля сценария можно править руками (владелец в боте, позже — в админке)
SCENE_FIELDS = ("recipe", "line", "speaker", "characters", "action", "place", "location", "shot", "camera", "lighting",
                "sound", "duration", "brand", "props")
EPISODE_FIELDS = ("title", "logline", "caption", "outfit", "wearer", "summary", "look", "costumes", "avoid",
                  "quality", "subtitles")
# В этих статусах сценарий ещё можно менять: после правки серию надо снять заново (снятые сцены не пропадут)
EDITABLE = ("script_ready", "storyboard", "draft", "failed")


# ── Актёры ──────────────────────────────────────────────────────────────────


def clean_slug(text: str) -> str:
    """slug актёра: латиница, цифры и _ (boss-irina → boss_irina), до 32 символов."""
    slug = "".join(ch if ch.isascii() and ch.isalnum() else "_" for ch in text.strip().lower())
    return "_".join(filter(None, slug.split("_")))[:32]


def actor_line(actor: StudioActor, details: bool = False) -> str:
    """Актёр одной строкой — для сценариста (характер) и для владельца (ещё внешность и голос)."""
    role = "главный" if actor.role == "main" else "второстепенный"
    removed = "" if actor.is_active else ", убран из сериала"
    portrait = "есть портрет" if portrait_path(actor.slug) else "портрета нет"
    line = f"{actor.slug} — {actor.name} ({role}{removed}, {portrait}): {actor.personality}"
    if details:
        line += f" Внешность: {actor.appearance}. Голос: {actor.voice}"
    return line


def cast_dir() -> Path:
    path = Path(get_settings().media_dir) / "cast"
    path.mkdir(parents=True, exist_ok=True)
    return path


def portrait_path(slug: str) -> Path | None:
    """Портрет актёра или None. Старые портреты из app/assets/series переезжают в папку актёров сами."""
    path = cast_dir() / f"{slug}.jpg"
    if not path.exists() and (asset := ASSET_PORTRAITS / f"{slug}.jpg").exists():
        shutil.copyfile(asset, path)
    return path if path.exists() else None


async def active_cast(session: AsyncSession) -> list[StudioActor]:
    actors = await session.scalars(
        select(StudioActor).where(StudioActor.is_active).order_by(StudioActor.role, StudioActor.id)
    )
    return list(actors)


async def actor_by_slug(session: AsyncSession, slug: str) -> StudioActor | None:
    return await session.scalar(select(StudioActor).where(StudioActor.slug == slug.strip().lower()))


async def find_actor(session: AsyncSession, key: str) -> StudioActor | None:
    """Актёр по slug или имени («liza», «Лиза»)."""
    return await actor_by_slug(session, key) or await session.scalar(
        select(StudioActor).where(func.lower(StudioActor.name) == key.strip().lower())
    )


def script_slugs(script: dict[str, Any]) -> list[str]:
    """Все герои сценария по порядку появления."""
    slugs: list[str] = []
    for scene in script.get("scenes") or []:
        for slug in scene.get("characters") or []:
            if slug not in slugs:
                slugs.append(slug)
    return slugs


async def missing_portraits(session: AsyncSession, script: dict[str, Any]) -> list[StudioActor]:
    """Герои сценария без портрета: их портреты нарисуются перед съёмкой (платно)."""
    missing = []
    for slug in script_slugs(script):
        actor = await actor_by_slug(session, slug)
        if actor is not None and portrait_path(slug) is None:
            missing.append(actor)
    return missing


async def generate_portrait(session: AsyncSession, actor: StudioActor, hint: str = "") -> None:
    """Рисует портрет актёра (~$0.15) и сохраняет: дальше по нему рисуются все кадры с этим героем.
    fal.FalError — модель не нарисовала."""
    prompt = (
        "Photorealistic head-and-shoulders portrait photo for a casting card of a TV series actor. "
        f"{actor.appearance}. {hint} Looking at the camera, neutral relaxed expression, plain light-grey studio "
        "background, soft even light, simple plain top, realistic skin. No text, no logos, no watermark."
    )
    result = await fal.run(get_settings().studio_image_model, {
        "prompt": prompt, "aspect_ratio": "3:4", "resolution": "1K", "output_format": "jpeg", "num_images": 1,
    })
    images = result.get("images") or []
    if not images:
        raise fal.FalError("модель не нарисовала портрет (возможно, сработал фильтр безопасности)")
    (cast_dir() / f"{actor.slug}.jpg").write_bytes(await fal.download(images[0]["url"]))
    actor.portrait_at = utcnow()
    await session.commit()


async def save_portrait(session: AsyncSession, actor: StudioActor, data: bytes) -> str | None:
    """Портрет, который загрузил владелец: приводим к JPEG до 1024 px. Возвращает ошибку или None."""
    try:
        image = Image.open(io.BytesIO(data))
        image.thumbnail((1024, 1024))
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, "JPEG", quality=90)
    except (OSError, Image.DecompressionBombError):
        return "это не картинка (нужен JPG или PNG)"
    (cast_dir() / f"{actor.slug}.jpg").write_bytes(buffer.getvalue())
    actor.portrait_at = utcnow()
    await session.commit()
    return None


ACTOR_FIELDS = ("name", "role", "appearance", "personality", "voice")


async def upsert_actor(session: AsyncSession, slug: str, fields: dict[str, str]) -> tuple[StudioActor | None, str]:
    """Новый актёр или правка существующего (пустые поля не меняются). Возвращает актёра и ответ для владельца."""
    slug = clean_slug(slug)
    if not slug:
        return None, "slug — латиницей, например boss_irina."
    fields = {k: v.strip() for k, v in fields.items() if k in ACTOR_FIELDS and v and v.strip()}
    if fields.get("role", "main") not in ("main", "secondary"):
        return None, "роль — main (главный) или secondary (второстепенный)."
    if "name" in fields:
        fields["name"] = fields["name"][:64]
    actor = await actor_by_slug(session, slug)
    if actor is None:
        if not fields.get("name") or not fields.get("appearance"):
            return None, "Для нового актёра нужны хотя бы имя и внешность."
        actor = StudioActor(slug=slug, created_by="owner", **fields)
        session.add(actor)
        await session.commit()
        return actor, f"Актёр {actor.name} ({slug}) добавлен; портрет нарисуется перед первой съёмкой с ним."
    for field, value in fields.items():
        setattr(actor, field, value)
    actor.is_active = True
    await session.commit()
    note = " Внешность изменилась — портрет стоит перерисовать." if "appearance" in fields else ""
    return actor, f"Актёр {actor.name} ({slug}) обновлён.{note}"


async def ensure_portraits(session: AsyncSession, script: dict[str, Any]) -> None:
    for actor in await missing_portraits(session, script):
        await generate_portrait(session, actor)


async def cast_members(session: AsyncSession, script: dict[str, Any]) -> dict[str, CastMember]:
    """Актёры сценария для съёмки. Неизвестный герой (удалили из базы) снимается по одному имени."""
    cast = {}
    for slug in script_slugs(script):
        actor = await actor_by_slug(session, slug)
        path = portrait_path(slug)
        cast[slug] = CastMember(
            slug=slug,
            name=actor.name if actor else slug,
            appearance=actor.appearance if actor else "",
            voice=actor.voice if actor else "",
            portrait=path.read_bytes() if path else None,
        )
    return cast


def cast_text(actors: list[StudioActor]) -> str:
    """Список актёров для сценариста."""
    return "\n".join(f"- {actor_line(a)}" for a in actors) or "— актёров нет"


# ── Библия сериала ──────────────────────────────────────────────────────────


async def _get_doc(session: AsyncSession, key: str, default: str) -> str:
    stored = await session.get(AppSetting, key)
    return stored.value if stored else default


async def _set_doc(session: AsyncSession, key: str, text: str) -> None:
    stored = await session.get(AppSetting, key)
    if stored is None:
        session.add(AppSetting(key=key, value=text))
    else:
        stored.value = text
    await session.commit()


async def get_bible(session: AsyncSession) -> str:
    return await _get_doc(session, BIBLE_KEY, DEFAULT_BIBLE)


async def set_bible(session: AsyncSession, text: str) -> None:
    await _set_doc(session, BIBLE_KEY, text)


async def get_style(session: AsyncSession) -> str:
    return await _get_doc(session, STYLE_KEY, DEFAULT_STYLE)


async def set_style(session: AsyncSession, text: str) -> None:
    await _set_doc(session, STYLE_KEY, text)


def bible_for_prompt(bible: str) -> str:
    if len(bible) <= BIBLE_PROMPT_LIMIT:
        return bible
    # Начало (суть сериала и план сезона) и последние события важнее середины
    head = bible[:BIBLE_HEAD]
    return head + "\n…\n" + bible[-(BIBLE_PROMPT_LIMIT - len(head)):]


async def start_series(session: AsyncSession, title: str, bible: str, actors: dict[str, dict[str, str]],
                       style: str = "") -> list[str]:
    """Новый сериал: своё название, библия (с планом сезона) и актёры. Нумерация серий и «прошлые серии» для
    сценариста начинаются заново; актёры прошлого сериала убираются из списка (их портреты и серии остаются).
    Бесплатно: портреты новых героев нарисуются перед первой съёмкой. Возвращает ответы по каждому актёру."""
    if not title.strip() or not bible.strip() or not actors:
        raise ValueError("нужны название, библия и хотя бы один актёр")
    keep = {clean_slug(slug) for slug in actors}
    for actor in await active_cast(session):
        if actor.slug not in keep:
            actor.is_active = False
    for slug, fields in actors.items():
        actor = await actor_by_slug(session, clean_slug(slug))
        old = portrait_path(actor.slug) if actor else None
        if old is not None and fields.get("appearance", "").strip() not in ("", actor.appearance):
            # Тот же slug, но другой человек: со старым портретом все кадры рисовались бы со старым лицом.
            # Портрет не удаляем — переносим в архив рядом, новый нарисуется перед съёмкой
            old.rename(old.with_name(f"{actor.slug}-old-{utcnow():%Y%m%d}.jpg"))
            actor.portrait_at = None
    await set_series(session, title.strip(), utcnow())
    await set_bible(session, bible.strip())  # сохраняет и всё выше
    if style.strip():
        await set_style(session, style.strip())
    return [(await upsert_actor(session, slug, fields))[1] for slug, fields in actors.items()]


async def on_published(session: AsyncSession, post: ChannelPost) -> None:
    """Серия вышла — что в ней изменилось, становится частью библии. Неопубликованные сценарии библию не трогают."""
    script = parse_script(post)
    patch = (script.get("bible_patch") or script.get("summary") or "").strip()
    if not patch:
        return
    bible = await get_bible(session)
    await set_bible(session, f"{bible.rstrip()}\nСерия {script.get('number', '?')} «{script.get('title', '')}»: {patch}")


# ── Цена и проверка сценария ────────────────────────────────────────────────


def min_duration(line: str) -> int:
    """Сколько секунд нужно, чтобы реплика успела прозвучать (по-русски ~10–12 символов в секунду)."""
    length = len(line)
    return 4 if length <= 35 else 6 if length <= 55 else 8


def total_seconds(script: dict[str, Any]) -> int:
    return sum(int(s.get("duration", 8)) for s in script.get("scenes") or [])


def estimate_cost(script: dict[str, Any], missing: int = 0) -> dict[str, float]:
    """Цена съёмки в долларах. Перерисовки кадров (если вещь не совпала с товаром) — сверху, до +$0.15 за сцену."""
    # Кадры из фото WB (товарные планы, #32) не генерируются — бесплатно
    frames = sum(1 for s in script.get("scenes") or [] if wb_keyframes.keyframe_source(s, script) == "generated") * quality.frame_price(quality.of(script))
    video = total_seconds(script) * VIDEO_PRICE_SEC
    portraits = missing * PORTRAIT_PRICE
    track = music.MUSIC_PRICE if music.needs_generation(script) else 0.0
    # Листы персонажей и образец вещи (#59, #60) — один раз на серию (образец вещи может быть уже готов)
    refs = references.planned(script) * quality.frame_price(quality.of(script))
    return {"frames": frames, "video": video, "portraits": portraits, "music": track, "references": refs,
            "total": frames + video + portraits + track + refs}


def normalize(script: dict[str, Any], known: set[str]) -> list[str]:
    """Чинит то, что можно починить кодом, и возвращает проблемы, которые должен исправить сценарист."""
    issues = []
    fmt = script.setdefault("format", "series")
    for scene in script.get("scenes") or []:
        # Рецепт, которого нет или который не для этого формата, — убираем: сцена снимется по общим правилам
        recipe = shot_recipes.REGISTRY.get((scene.get("recipe") or "").strip())
        scene["recipe"] = recipe.id if recipe and fmt in recipe.formats else ""
    # Сцена без реплики допустима только в рецепте без речи (показ товара, деталь)
    scenes = [s for s in script.get("scenes") or [] if (s.get("line") or "").strip() or _silent(s)]
    max_scenes = quality.of(script).max_scenes
    if len(scenes) < MIN_SCENES:
        issues.append(f"сцен {len(scenes)}, нужно {MIN_SCENES}–{max_scenes}")
    if len(scenes) > max_scenes:
        issues.append(f"сцен {len(scenes)} — оставлены первые {max_scenes}")
        scenes = scenes[:max_scenes]
    for n, scene in enumerate(scenes, 1):
        line = (scene.get("line") or "").strip()
        if len(line) > LINE_LIMIT:
            issues.append(f"сцена {n}: реплика длиннее {LINE_LIMIT} символов — обрезана, сократите")
        scene["line"] = line[:LINE_LIMIT]
        characters = []
        for slug in scene.get("characters") or []:
            slug = slug.strip().lower()
            if slug not in known:
                issues.append(f"сцена {n}: героя «{slug}» нет среди актёров — убран")
            elif slug not in characters:
                characters.append(slug)
        speaker = (scene.get("speaker") or "").strip().lower()
        if not line and _silent(scene):
            speaker = ""
        elif speaker not in known:
            issues.append(f"сцена {n}: говорит неизвестный герой «{speaker}»")
            speaker = characters[0] if characters else ""
        # Говорящий всегда в кадре
        if speaker and speaker not in characters:
            characters.append(speaker)
        if len(characters) > 2:
            issues.append(f"сцена {n}: в кадре {len(characters)} героя — видеомодель справляется максимум с двумя")
        scene["characters"], scene["speaker"] = characters, speaker
        board_scene = storyboard.StoryboardScene.model_validate(scene)
        if recipe := board_scene.recipe_obj:
            # Настройки рецепта — туда, где их не задал режиссёр; длительность — ближайшая допустимая
            storyboard.apply_recipe(board_scene, recipe)
            scene.update(purpose=board_scene.purpose, camera=board_scene.camera, shot=board_scene.shot)
        scene["duration"] = board_scene.duration if board_scene.duration in storyboard.allowed_durations(
            board_scene) else storyboard.nearest_duration(board_scene.duration, storyboard.allowed_durations(board_scene))
        if scene["duration"] < min_duration(line):
            issues.append(f"сцена {n}: реплика не успеет прозвучать за {scene['duration']} с")
        if scene.get("shot") not in SHOTS:
            scene["shot"] = "medium"
    script["scenes"] = scenes
    wearer = (script.get("wearer") or "").strip().lower()
    if wearer not in known and scenes:
        # Носит вещь тот, кто чаще всех в кадре
        slugs = [c for s in scenes for c in s["characters"]]
        wearer = max(set(slugs), key=slugs.count) if slugs else ""
    script["wearer"] = wearer
    if wearer and not any(storyboard.wears_garment(script, s) for s in scenes):
        issues.append("герой, который носит нашу вещь, ни в одной сцене не одет в неё")
    # Что требует рецепт (герой, реплика, наша вещь на герое) — код этого не починит, исправит сценарист
    issues += storyboard.check(storyboard.Storyboard.from_script(script), wearer=wearer)
    return issues


def _silent(scene: dict[str, Any]) -> bool:
    """Сцена по рецепту без реплики (показ товара, деталь, призыв)."""
    recipe = shot_recipes.REGISTRY.get(scene.get("recipe") or "")
    return recipe is not None and not recipe.speech


def clamp_durations(script: dict[str, Any], missing: int = 0) -> None:
    """Укорачивает сцены (8 → 6 → 4 с), пока серия не уложится в смету и длину режима (запас на брак режима
    остаётся нетронутым). Реплики не обрезает."""
    mode = quality.of(script)
    scenes = script.get("scenes") or []
    while (estimate_cost(script, missing)["total"] > mode.shoot_budget
           or total_seconds(script) > mode.max_seconds):
        spare = [s for s in scenes if _shorter(s) is not None]
        if not spare:
            return
        # Сначала — сцену с самым большим запасом, при равенстве — с самой короткой репликой
        scene = max(spare, key=lambda s: (s["duration"] - min_duration(s["line"]), -len(s["line"])))
        scene["duration"] = _shorter(scene)


def _shorter(scene: dict[str, Any]) -> int | None:
    """Следующая, более короткая длительность сцены: допустимая рецептом и такая, что реплика успеет прозвучать."""
    allowed = storyboard.allowed_durations(storyboard.StoryboardScene.model_validate(scene))
    shorter = [d for d in allowed if min_duration(scene.get("line", "")) <= d < scene["duration"]]
    return max(shorter) if shorter else None


def budget_issues(script: dict[str, Any], missing: int = 0) -> list[str]:
    mode, issues = quality.of(script), []
    cost = estimate_cost(script, missing)["total"]
    if cost > mode.shoot_budget:
        issues.append(f"съёмка стоит ${cost:.2f} — дороже бюджета режима «{mode.title}» ${mode.shoot_budget:.2f}: "
                      "меньше сцен или короче реплики (или режим дороже)")
    if total_seconds(script) > mode.max_seconds:
        issues.append(f"ролик {total_seconds(script)} с — длиннее {mode.max_seconds} с (режим «{mode.title}»)")
    if total_seconds(script) < mode.min_seconds:
        issues.append(f"серия {total_seconds(script)} с — короче {mode.min_seconds} с (режим «{mode.title}»): "
                      "нужно больше сцен или сцены длиннее")
    return issues


# ── Сценарий для людей ──────────────────────────────────────────────────────


async def script_text(session: AsyncSession, post: ChannelPost) -> str:
    """Сценарий серии обычным текстом: для сообщения в боте и для AI-помощника."""
    script = parse_script(post)
    if not script.get("scenes"):
        return f"У серии #{post.id} ещё нет сценария."
    names = {a.slug: a.name for a in await session.scalars(select(StudioActor))}
    lines = [f"📣 Рекламный ролик «{script.get('title', '')}» (#{post.id})" if post.kind == "ad" else
             f"🎞 Серия {script.get('number', '?')} «{script.get('title', '')}» (#{post.id})"]
    if script.get("logline"):
        lines.append(script["logline"])
    critic = script.get("critic") or {}
    if critic.get("score"):
        lines.append(f"Оценка продюсера: {critic['score']}/10. {critic.get('strengths', '')}".strip())
    lines.append("")
    for n, s in enumerate(script["scenes"], 1):
        speaker = names.get(s.get("speaker", ""), s.get("speaker", ""))
        lines.append(f"{n}) {SHOT_LABELS.get(s.get('shot', ''), s.get('shot', ''))} · {s.get('duration', 8)} с · "
                     f"{s.get('place', '')}\n   {speaker}: «{s.get('line', '')}»")
    lines.append("")
    if post.product:
        lines.append(f"👗 {names.get(script.get('wearer', ''), script.get('wearer', ''))} в «{post.product.name}»")
    if script.get("look"):
        lines.append(f"🎨 Образ серии: {script['look']}")
    lines.append(await music_line(session, script))
    missing = await missing_portraits(session, script)
    cost = estimate_cost(script, len(missing))
    portraits = f" + портреты {cost['portraits']:.2f}" if missing else ""
    portraits += f" + музыка {cost['music']:.2f}" if cost["music"] else ""
    mode = quality.of(script)
    lines.append(f"💰 ~${cost['total']:.2f} (кадры {cost['frames']:.2f} + видео {cost['video']:.2f}{portraits}), "
                 f"{total_seconds(script)} с · режим {mode.label}: потолок ${mode.budget:.0f} с перерисовками")
    if missing:
        lines.append("🖼 Портрет нарисуется перед съёмкой: " + ", ".join(a.name for a in missing))
    issues = blocking_issues(script, len(missing))
    if issues:
        lines.append("⚠️ Замечания: " + "; ".join(issues))
    # Советы продюсера, с которыми можно снимать, — владелец может попросить переписать с их учётом
    if tips := [i["text"] for i in critic.get("issues") or [] if not i.get("blocking")][:TIPS_SHOWN]:
        lines.append("💡 Советы продюсера:\n" + "\n".join(f"• {t}" for t in tips))
    return "\n".join(lines)


async def music_line(session: AsyncSession, script: dict[str, Any]) -> str:
    """Какая музыка в серии — для владельца."""
    settings = script.get("music") or {}
    if track_id := settings.get("track_id"):
        track = await session.get(StudioTrack, int(track_id))
        return f"🎵 Музыка: #{track_id} «{track.title if track else 'удалён'}»"
    if settings.get("generate_prompt"):
        return f"🎵 Музыка: AI сочинит перед съёмкой — {settings.get('mood') or settings['generate_prompt']}"
    return "🎵 Без музыки"


def qc_text(script: dict[str, Any]) -> str:
    """Отчёт QC о снятой серии для владельца; пусто — серия ещё не снималась."""
    report = script.get("qc") or {}
    if not report:
        return ""
    redraws = sum(r.get("frame_redraws", 0) for r in report.values())
    retakes = sum(r.get("clip_retakes", 0) for r in report.values())
    lines = ["🔍 QC: " + (", ".join(filter(None, [
        f"перерисовано кадров: {redraws}" if redraws else "",
        f"переснято роликов: {retakes}" if retakes else "",
    ])) or "все кадры и ролики приняты с первого раза")]
    for n in sorted(report, key=int):
        if notes := report[n].get("notes"):
            lines.append(f"⚠️ Сцена {n}: " + "; ".join(notes))
    if note := (script.get("music") or {}).get("note"):
        lines.append(f"🎵 {note}")
    return "\n".join(lines)


# Просьба к агентам, когда владелец жмёт «Исправить замечания продюсера»
FIX_REQUEST = "Исправь замечания и учти советы продюсера; удачное сохрани."


def blocking_issues(script: dict[str, Any], missing: int = 0) -> list[str]:
    """Замечания, с которыми продюсер не советует снимать: его блокирующие и превышение бюджета или длины."""
    critic = script.get("critic") or {}
    return [i["text"] for i in critic.get("issues") or [] if i.get("blocking")] + budget_issues(script, missing)


async def remarks(session: AsyncSession, post: ChannelPost) -> list[str]:
    script = parse_script(post)
    return blocking_issues(script, len(await missing_portraits(session, script))) if script.get("scenes") else []


def keyframes_redraws(frames: int, refs: int, script: dict[str, Any] | None = None) -> float:
    """Сколько могут добавить перерисовки QC к раскадровке: листы и образец вещи — до references.ATTEMPTS раз,
    кадры — до frame_attempts раз, но не больше запаса режима на брак. В серии #43 это было +$2.25."""
    mode = quality.of(script or {})
    price = quality.frame_price(mode)
    frames_extra = frames * max(0, mode.frame_attempts - 1) * price
    if mode.reserve:
        frames_extra = min(frames_extra, mode.reserve)
    return refs * max(0, references.ATTEMPTS - 1) * price + frames_extra


def keyframes_cost(to_draw: int, missing_portraits: int, script: dict[str, Any] | None = None) -> float:
    """Цена раскадровки: кадры, которых ещё нет (без перерисовок QC — они из запаса режима), и портреты."""
    return to_draw * quality.frame_price(quality.of(script or {})) + missing_portraits * PORTRAIT_PRICE


async def shoot_cost(session: AsyncSession, post: ChannelPost) -> float:
    script = parse_script(post)
    return estimate_cost(script, len(await missing_portraits(session, script)))["total"]


# ── Правки и запуск съёмки ──────────────────────────────────────────────────


def _value(field: str, value: str, known: set[str]) -> Any:
    """Значение поля сценария из текста. ValueError — недопустимое значение (текст ошибки — для владельца)."""
    value = value.strip()
    if field == "duration":
        if not value.isdigit() or int(value) not in DURATIONS:
            raise ValueError("длительность сцены — 4, 6 или 8 секунд")
        return int(value)
    if field == "subtitles":
        # Субтитры реплик при монтаже (app/services/assembly.py): да / нет
        return value.lower() not in ("0", "false", "нет", "off", "выкл", "без")
    if field == "quality":
        mode = quality.parse(value) or (value if value in quality.IDS else None)
        if mode is None:
            raise ValueError("режим — быстрый, стандарт или кино")
        return mode
    if field == "recipe":
        if value and value not in shot_recipes.REGISTRY:
            raise ValueError(f"неизвестный рецепт «{value}»")
        return value
    if field == "shot":
        if value not in SHOTS:
            raise ValueError("план — один из: " + ", ".join(SHOTS))
        return value
    if field in ("speaker", "wearer"):
        if value.lower() not in known:
            raise ValueError(f"героя «{value}» нет среди актёров: " + ", ".join(sorted(known)))
        return value.lower()
    if field == "characters":
        slugs = [s.strip().lower() for s in value.split(",") if s.strip()]
        unknown = [s for s in slugs if s not in known]
        if unknown or not 1 <= len(slugs) <= 2:
            raise ValueError("в кадре 1–2 героя из актёров, через запятую: " + ", ".join(sorted(known)))
        return slugs
    if field == "avoid":
        # По одному пункту в строке
        return [line.strip(" -•") for line in value.splitlines() if line.strip(" -•")]
    if field == "costumes":
        # «slug: во что одет» — по герою в строке
        costumes = {}
        for line in value.splitlines():
            slug, _, outfit = line.partition(":")
            if not outfit.strip():
                continue
            if slug.strip().lower() not in known:
                raise ValueError(f"героя «{slug.strip()}» нет среди актёров; формат строки — «slug: одежда»")
            costumes[slug.strip().lower()] = outfit.strip()
        return costumes
    if not value and field not in ("sound", "logline", "look"):
        raise ValueError("пустое значение")
    if field == "line" and len(value) > LINE_LIMIT:
        raise ValueError(f"реплика длиннее {LINE_LIMIT} символов")
    return value


async def apply_edits(session: AsyncSession, post: ChannelPost, edits: list[tuple[int, str, str]]) -> list[str]:
    """Правки сценария: (номер сцены или 0 — поле серии, поле, новое значение). Сохраняет, только если все правки
    допустимы; возвращает ошибки для владельца (пусто — сохранено). Неизменённые поля пропускаются."""
    if post.kind not in STUDIO_KINDS or post.status not in EDITABLE:
        return [f"серию #{post.id} сейчас нельзя править (статус «{post.status}»)"]
    script = parse_script(post)
    scenes = script.get("scenes") or []
    if not scenes:
        return [f"у серии #{post.id} ещё нет сценария — сначала его напишут агенты"]
    known = {a.slug for a in await session.scalars(select(StudioActor))}
    errors, changed = [], False
    for scene_no, field, value in edits:
        if field == "track" and not scene_no:
            # Трек серии: номер из библиотеки, 0 — без музыки
            value = value.strip()
            track = await session.get(StudioTrack, int(value)) if value.isdigit() and value != "0" else None
            if value not in ("0", "") and track is None:
                errors.append(f"трека «{value}» нет в библиотеке")
                continue
            current = script.get("music") or {}
            new = {**current, "track_id": track.id if track else 0, "generate_prompt": ""}
            if new != current:
                script["music"], changed = new, True
            continue
        where = f"сцена {scene_no}" if scene_no else "серия"
        allowed = SCENE_FIELDS if scene_no else EPISODE_FIELDS
        if field not in allowed:
            errors.append(f"{where}: поле «{field}» не правится, можно: " + ", ".join(allowed))
            continue
        if scene_no and not 1 <= scene_no <= len(scenes):
            errors.append(f"в серии {len(scenes)} сцен(ы)")
            continue
        target = scenes[scene_no - 1] if scene_no else script
        try:
            parsed = _value(field, value, known)
            _fits_recipe(script, target, field, parsed)
        except ValueError as e:
            errors.append(f"{where}, «{field}»: {e}")
            continue
        # Субтитры по умолчанию включены: «нет поля» и «да» — одно и то же, сохранение формы ничего не меняет
        if parsed == target.get(field, True if field == "subtitles" else None):
            continue
        target[field], changed = parsed, True
        if scene_no and field == "speaker" and parsed not in target["characters"]:
            target["characters"] = (target["characters"] + [parsed])[-2:]
    if not errors and changed:
        # Другой режим — другие бюджет и длина: сцены ужимаются под него (реплики не обрезаются)
        post.quality = script.get("quality", post.quality)
        clamp_durations(script, len(await missing_portraits(session, script)))
        await save_script(session, post, script)
    return errors


def _fits_recipe(script: dict[str, Any], scene: dict[str, Any], field: str, value: Any) -> None:
    """Длительность и рецепт сцены согласованы с рецептом и форматом. ValueError — нет (текст для владельца)."""
    if field == "recipe" and value:
        recipe = shot_recipes.get(value)
        if script.get("format", "series") not in recipe.formats:
            raise ValueError(f"рецепт «{value}» не для формата «{script.get('format', 'series')}»")
        if scene.get("duration") not in recipe.durations:
            scene["duration"] = recipe.default_duration
    if field == "duration" and (recipe := shot_recipes.REGISTRY.get(scene.get("recipe") or "")):
        if value not in recipe.durations:
            raise ValueError(f"рецепту «{recipe.id}» подходит {', '.join(map(str, recipe.durations))} с")


async def edit_script(session: AsyncSession, post: ChannelPost, scene_no: int, field: str, value: str) -> str:
    """Правка одного поля сценария: scene_no ≥ 1 — поле сцены, 0 — поле серии. Возвращает ответ для владельца."""
    if errors := await apply_edits(session, post, [(scene_no, field, value)]):
        return "Не изменено: " + "; ".join(errors) + "."
    where = f"сцене {scene_no}" if scene_no else "серии"
    note = " Видео снято по старому сценарию — нажмите «Снимать»: переснимутся только изменённые сцены." \
        if episode_path(post).exists() else ""
    return f"Готово: в {where} изменено «{field}».{note}"


async def save_script(session: AsyncSession, post: ChannelPost, script: dict[str, Any]) -> None:
    """Сохраняет сценарий; серия снова ждёт одобрения (снимать старое видео с новой подписью нельзя)."""
    post.script = json.dumps(script, ensure_ascii=False)
    post.text = episode_caption(script)
    post.status, post.error = "script_ready", None
    await session.commit()


async def claim_status(session: AsyncSession, post_id: int, statuses: tuple[str, ...],
                       new_status: str) -> ChannelPost | None:
    """Атомарно переводит серию в работу (рисовать кадры или оживлять): двойное нажатие не заплатит дважды.
    None — серия уже в работе или ей нечего снимать."""
    claimed = await session.scalar(
        update(ChannelPost)
        .where(ChannelPost.id == post_id, ChannelPost.kind.in_(STUDIO_KINDS),
               ChannelPost.status.in_(statuses), ChannelPost.script != "")
        .values(status=new_status, error=None)
        .returning(ChannelPost.id)
    )
    await session.commit()
    if claimed is None:
        return None
    post = await session.get(ChannelPost, post_id)
    await session.refresh(post)
    return post
