"""Видео серии AI-сериала: кадры с героями в нашей вещи → ролики со звуком → склейка с финальной карточкой.

1. Кадр каждой сцены рисует Nano Banana (модель — settings.studio_image_model) по фото товара с WB и портретам
   актёров (одежда как на фото, лица те же): план и свет — от режиссёра, образ, костюмы и «избегать» —
   от арт-директора (app/ai/studio.py).
2. Veo 3.1 Fast оживляет кадр: 4–8 секунд, движение камеры, русская реплика голосом актёра и звуки.
3. ffmpeg склеивает сцены и карточку товара с ценой (как у Reels) и тихо подмешивает трек серии
   (app/services/music.py).
Сцена стоит $0,75–1,35 (кадр ~$0,15, секунда видео $0,15), поэтому:
- QC (app/ai/qc.py) проверяет кадр до видео — бракованный кадр перерисовывается с подсказкой, а не оживляется;
  готовый ролик QC смотрит по трём кадрам и при браке переснимает один раз, если это влезает в бюджет серии;
- готовые кадры и ролики лежат в папке серии под «отпечатком» сцены: после правки сценария или сбоя
  снимаются только изменённые и недостающие сцены;
- сцену, которую отклонил фильтр видеомодели, пробуем ещё раз в спокойной версии (без действия).
Отчёт QC по сценам записывается в сценарий (script["qc"]) — его видит владелец.
"""

import asyncio
import hashlib
import io
import json
import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from PIL import Image

from app.ai import qc
from app.config import get_settings
from app.models import ChannelPost
from app.services import ab_variants, assembly, fal, music, quality, references, storyboard, wb_keyframes
from app.services.reel_video import END_SECONDS, FPS, HEIGHT, WIDTH, ReelError, _end_card, _render_lock
from app.services.wb_images import product_photo, product_photos

logger = logging.getLogger(__name__)

VIDEO_MODEL = "fal-ai/veo3.1/fast/image-to-video"
# Цены fal.ai в долларах: секунда видео — Veo 3.1 Fast со звуком, 720p; портрет — по Nano Banana Pro.
# Цена кадра зависит от модели режима качества — quality.frame_price
VIDEO_PRICE_SEC = 0.15
PORTRAIT_PRICE = 0.15
# Сколько фото товара показать модели: с разных ракурсов она точнее повторяет вещь
PRODUCT_PHOTOS = 2
# В каких местах ролика (доля длины) QC берёт кадры
STILL_POINTS = (0.15, 0.5, 0.9)

# Одна картинка: при нескольких образцах модель иногда рисует коллаж из вариантов кадра
SINGLE = "One single photograph — no collage, no grid, no split panels."
FRAME_STYLE = ("Photorealistic vertical 9:16 frame from a cinematic short TV series, 35mm lens, "
               f"realistic skin. {SINGLE} No text, no captions, no logos, no watermark.")
VIDEO_STYLE = ("Realistic cinematic short-series style, natural movement. The clothes and hairstyles stay exactly "
               "as in the image. Speech is in Russian, clear and natural, lips synced. No subtitles, no text on screen, "
               "no background music.")
VIDEO_NEGATIVE = ("subtitles, text, watermark, logo, background music, morphing faces, changing clothes, "
                  "changing hairstyle")
HAIR_RULE = ("Hair: every character keeps exactly the same hairstyle, hair length and hair color as in their reference "
             "image in every shot — do not tie loose hair into a bun or ponytail, do not let tied hair down, no new "
             "haircut, unless the scene action says so.")
# Сцена с продакт-плейсментом Moodelle (поле brand): логотип можно — только наш и только там, где задумано
BRAND_FRAME_STYLE = ("Photorealistic vertical 9:16 frame from a cinematic short TV series, 35mm lens, "
                     f"realistic skin. {SINGLE} No captions, no watermark, no other brands; the only logo is "
                     "the Moodelle logo, exactly as in the logo image, only where the brand placement says.")
BRAND_VIDEO = "Keep the Moodelle logo on the bags or sign unchanged and sharp, do not morph it."
LOGO_PATH = Path(__file__).resolve().parent.parent / "site" / "static" / "logo.png"


def _logo_jpeg() -> bytes:
    """Логотип Moodelle с сайта на белом фоне — образец для генератора кадров."""
    with Image.open(LOGO_PATH) as logo:
        canvas = Image.new("RGB", (logo.width + 120, logo.height + 120), "white")
        canvas.paste(logo, (60, 60), logo if logo.mode == "RGBA" else None)
    buffer = io.BytesIO()
    canvas.save(buffer, "JPEG", quality=92)
    return buffer.getvalue()
# Планы режиссёра словами для модели. На крупном плане и детали вещь не видна — её там не сверяем с товаром
SHOT_PROMPTS = {
    "wide": "wide shot, full bodies and the surroundings visible",
    # Средний план — по середину бедра: «люди в полный рост» в каждой сцене делали серию похожей на слайд-шоу
    "medium": "medium shot framed from mid-thigh up, faces and expressions clearly readable",
    "close_up": "close-up on the face and shoulders",
    "over_shoulder": "over-the-shoulder shot",
    "insert": "insert detail shot",
}
UNCHECKED_SHOTS = ("close_up", "insert")
# Сколько кадров рисуется и роликов снимается одновременно: в серии до 20 сцен, а скачанные файлы и проверка QC
# держат память — на сервере с 1 ГБ всё разом не поместится
CLIPS_AT_ONCE = 4


@dataclass
class CastMember:
    """Актёр для съёмки: как выглядит, как звучит и его портрет (JPEG) — чтобы лицо не менялось."""

    slug: str
    name: str
    appearance: str
    voice: str
    portrait: bytes | None


class EpisodeError(ReelError):
    """Серию не удалось снять или собрать (для бота это такая же ошибка видео, как у Reels)."""


class SceneModerated(EpisodeError):
    """Фильтр видеомодели отклонил сцены (#64): остальные ролики сняты и сохранены — владелец решает, убрать
    сцену или перерисовать её кадр. Номера сцен — в scenes и в script["moderated"]."""

    def __init__(self, scenes: list[int]) -> None:
        self.scenes = scenes
        listed = ", ".join(map(str, scenes))
        super().__init__(f"фильтр видеомодели отклонил {'сцену' if len(scenes) == 1 else 'сцены'} {listed} — "
                         "остальные ролики сняты и сохранены. Уберите сцену или перерисуйте её кадр")


def episodes_dir() -> Path:
    path = Path(get_settings().media_dir) / "episodes"
    path.mkdir(parents=True, exist_ok=True)
    return path


def episode_path(post: ChannelPost) -> Path:
    """Готовая серия, которую видит админ и публикует бот."""
    return episodes_dir() / f"{post.id}.mp4"


def parts_dir(post: ChannelPost) -> Path:
    """Снятые кадры и ролики серии: живут до публикации, чтобы правка сценария не оплачивала всё заново."""
    return episodes_dir() / f"{post.id}-parts"


def delete_parts(post: ChannelPost) -> None:
    shutil.rmtree(parts_dir(post), ignore_errors=True)


def delete_episode_files(post: ChannelPost) -> None:
    episode_path(post).unlink(missing_ok=True)
    delete_variants(post)
    delete_parts(post)


def shoot_price(script: dict[str, Any]) -> float:
    """Цена кадров и видео серии без перерисовок и портретов. Кадры из фото WB бесплатные."""
    scenes = script.get("scenes") or []
    generated = sum(1 for s in scenes if wb_keyframes.keyframe_source(s, script) == "generated")
    return (generated * quality.frame_price(quality.of(script))
            + sum(int(s.get("duration", 8)) for s in scenes) * VIDEO_PRICE_SEC)


def add_extra(script: dict[str, Any], amount: float) -> None:
    """Траты на брак (перерисовки кадров, пересъёмки роликов) — отдельно: они идут из запаса режима."""
    spend = script.setdefault("spend", {})
    spend["extra"] = round(spend.get("extra", 0.0) + amount, 4)


def headroom(script: dict[str, Any]) -> float:
    """Сколько ещё можно потратить на брак, не выйдя из бюджета режима: бюджет − съёмка по смете − портреты
    и музыка (уже потрачено) − брак, оплаченный раньше (в прошлых задачах этой серии)."""
    spend = script.get("spend") or {}
    used = shoot_price(script) + spend.get("portraits", 0.0) + spend.get("music", 0.0) + spend.get("extra", 0.0)
    return max(0.0, quality.of(script).budget - used)


@dataclass
class _Shoot:
    """Всё, что нужно сценам одной съёмки: сценарий, актёры, фото товара, отчёт QC и запас бюджета на пересъёмки."""

    script: dict[str, Any]
    cast: dict[str, CastMember]
    photos: list[bytes]
    # Деньги, которые ещё можно потратить на брак (перерисовки, пересъёмки), не выходя из бюджета режима
    headroom: float
    # «Чистое» фото товара без надписей — из него собираются товарные кадры (#32)
    hero: bytes | None = None
    report: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Образцы (#59, #60): вещь без модели и листы персонажей серии — кадры рисуются по ним
    garment: bytes | None = None
    sheets: dict[str, bytes] = field(default_factory=dict)

    @property
    def mode(self) -> quality.QualityMode:
        return quality.of(self.script)

    def take(self, amount: float) -> bool:
        """Списать из запаса на брак. False — запаса не хватает (перерисовки/пересъёмки не будет).
        Списывается до await — параллельные сцены не потратят запас дважды."""
        if amount > self.headroom:
            return False
        self.headroom -= amount
        add_extra(self.script, amount)
        return True

    def spent(self, n: int, kind: str, amount: float) -> None:
        """Реальные траты на fal.ai (по попыткам, с перерисовками и пересъёмками) — в script["spend"]."""
        add_spend(self.script, kind, amount, n)

    def record(self, n: int) -> dict[str, Any]:
        return self.report.setdefault(str(n), {"frame_redraws": 0, "clip_retakes": 0, "fixed": [], "notes": []})

    def restart(self, n: int, what: str) -> dict[str, Any]:
        """Сцена снимается заново (кадр или ролик) — прошлые замечания QC о нём больше не верны."""
        record = self.record(n)
        prefix = "кадр" if what == "frame" else "ролик"
        record[f"{'frame_redraws' if what == 'frame' else 'clip_retakes'}"] = 0
        for key in ("fixed", "notes"):
            record[key] = [t for t in record[key] if not t.startswith(prefix)]
        return record

    def wears(self, scene: dict[str, Any]) -> bool:
        """Есть ли в сцене герой, который носит нашу вещь, и одет ли он в неё по сюжету."""
        return storyboard.wears_garment(self.script, scene)

    def changed(self, scene: dict[str, Any]) -> str:
        """Герой, который носит вещь, в кадре, но по сюжету ещё (или уже) не в ней: во что он одет. Пусто — не так."""
        wearer = self.script.get("wearer", "")
        if wearer in scene["characters"] and not self.wears(scene):
            return (scene.get("own_outfit") or "").strip() or "their own everyday clothes, NOT the product garment"
        return ""

    def others(self, scene: dict[str, Any]) -> dict[str, str]:
        """Костюмы остальных героев сцены от арт-директора."""
        costumes = self.script.get("costumes") or {}
        return {c: costumes[c] for c in scene["characters"] if c in costumes and c != self.script.get("wearer")}

    def portraits(self, scene: dict[str, Any]) -> dict[str, bytes]:
        return {self.cast[c].name: self.cast[c].portrait for c in scene["characters"]
                if c in self.cast and self.cast[c].portrait}

    def describe(self, scene: dict[str, Any]) -> str:
        """Сцена словами для QC."""
        people = ", ".join(self.cast[c].name for c in scene["characters"] if c in self.cast) or "никого"
        brand = (f"; задуман логотип Moodelle ({scene['brand']}) — наш логотип там не брак"
                 if scene.get("brand") else "")
        if scene.get("props"):
            brand += f"; предметы в руках: {scene['props']}"
        if own := self.changed(scene):
            # Без этого QC в сценах до переодевания писал «нашей вещи нет» — ложная тревога
            name = self.cast[self.script["wearer"]].name if self.script["wearer"] in self.cast else "герой"
            brand += f"; по сюжету {name} в этой сцене НЕ в нашей вещи, а в: {own} — это не брак"
        return (f"план {scene.get('shot', 'medium')}; {scene.get('location') or scene.get('place', '')}; "
                f"{scene.get('action', '')}; в кадре: {people}{brand}")

    def avoid(self) -> list[str]:
        return list(self.script.get("avoid") or [])


def add_spend(script: dict[str, Any], kind: str, amount: float, scene: int | None = None) -> None:
    """Копит реальные траты серии: по видам (frames, video, portraits, music) и по сценам."""
    spend = script.setdefault("spend", {})
    spend[kind] = round(spend.get(kind, 0.0) + amount, 4)
    spend["total"] = round(spend.get("total", 0.0) + amount, 4)
    if scene is not None:
        scenes = spend.setdefault("scenes", {})
        scenes[str(scene)] = round(scenes.get(str(scene), 0.0) + amount, 4)


def _fingerprint(*parts: Any) -> str:
    """Отпечаток сцены: меняется вместе со всем, что влияет на картинку или звук."""
    return hashlib.sha1(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


def _portrait_id(member: CastMember | None) -> str:
    return hashlib.sha1(member.portrait).hexdigest()[:8] if member and member.portrait else ""


def _frame_key(shoot: _Shoot, scene: dict[str, Any], first: str) -> str:
    if wb_keyframes.keyframe_source(scene, shoot.script) == "wb_photo":
        # Кадр из фото WB зависит только от фото и рецепта (как кадрировать) — модель картинок и сюжет его не меняют
        return _fingerprint("wb_photo", shoot.script.get("wb_photo"), scene.get("recipe"))
    people = [(c, shoot.cast[c].appearance, _portrait_id(shoot.cast[c])) for c in scene["characters"]
              if c in shoot.cast]
    return _fingerprint(quality.image_model(shoot.mode), scene.get("place"), scene.get("location"),
                        scene.get("action"), scene.get("shot"), scene.get("lighting"), people,
                        shoot.script.get("outfit"), shoot.wears(scene), shoot.script.get("look"), shoot.others(scene),
                        # Одежда до переодевания — только если есть: отпечатки прежних сцен не меняются
                        *([shoot.changed(scene)] if shoot.changed(scene) else []),
                        shoot.avoid(), _prompts(scene).get("keyframe"), first,
                        # Бренд — только если есть: отпечатки прежних сцен без бренда не меняются
                        *([scene["brand"]] if scene.get("brand") else []),
                        # Предметы в руках — только если режиссёр их задал (#62): прежние кадры целы
                        *([scene["props"]] if scene.get("props") else []),
                        # Образцы — только у серий, где они включены (#59, #60)
                        *references.scene_key(shoot.script, shoot.cast, scene))


def _clip_key(shoot: _Shoot, scene: dict[str, Any], frame_key: str) -> str:
    speaker = shoot.cast.get(scene.get("speaker", ""))
    return _fingerprint(frame_key, scene.get("action"), scene.get("camera"), scene.get("line"), scene.get("sound"),
                        scene.get("duration", 8), speaker.voice if speaker else "", shoot.avoid(),
                        _prompts(scene).get("motion"), _prompts(scene).get("sfx"))


def _prompts(scene: dict[str, Any]) -> dict[str, str]:
    """Промпты промпт-инженера для сцены (app/ai/prompter.py); пусто — сцена снимается по шаблону."""
    return scene.get("prompts") or {}


def _frame_prompt(shoot: _Shoot, scene: dict[str, Any], refs: list[str], fix: str) -> str:
    cast, script = shoot.cast, shoot.script
    people = "; ".join(f"{cast[c].name}: {cast[c].appearance}" for c in scene["characters"] if c in cast)
    shot = SHOT_PROMPTS.get(scene.get("shot", ""), SHOT_PROMPTS["medium"])
    lines = [BRAND_FRAME_STYLE if scene.get("brand") else FRAME_STYLE]
    if script.get("look"):
        lines.append(f"Look of the episode: {script['look']}")
    if keyframe := _prompts(scene).get("keyframe"):
        # План уже в промпте инженера (он мог расширить кадр, чтобы вещь была видна) — шаблонный не дописываем,
        # иначе промпт противоречит сам себе
        lines += [keyframe, f"Characters: {people}."]
    else:
        lines += [
            f"Shot: {shot}. Lighting: {scene.get('lighting') or 'soft natural light'}.",
            f"Scene: {scene.get('location') or scene.get('place', '')}. {scene.get('action', '')}",
            f"Characters: {people}.",
        ]
    if shoot.wears(scene):
        lines.append(
            f"{cast[script['wearer']].name} wears: {script.get('outfit', '')}. The garment from the product photos "
            "must look EXACTLY like in those photos: same color, fabric, cut, length and details. If any words here "
            "contradict the product photos, follow the product photos."
        )
    elif own := shoot.changed(scene):
        lines.append(f"{cast[script['wearer']].name} wears: {own}. In this shot they are NOT wearing the product "
                     "garment.")
    for slug, costume in shoot.others(scene).items():
        lines.append(f"{cast[slug].name} wears: {costume}.")
    # Причёска плыла от кадра к кадру (серия #43: то пучок, то распущенные волосы)
    lines.append(HAIR_RULE)
    if scene.get("brand"):
        lines.append(f"Brand placement: {scene['brand']}. The logo must match the logo image exactly.")
    if scene.get("props"):
        lines.append(f"Props in hands at the start of the shot: {scene['props']}.")
    if refs:
        lines.append("Reference images: " + "; ".join(refs) + ".")
    if avoid := shoot.avoid():
        lines.append("Avoid: " + "; ".join(avoid) + ".")
    if fix:
        # Подсказка QC после бракованного кадра
        lines.append(f"Important: {fix}")
    return "\n".join(lines)


async def _draw(shoot: _Shoot, scene: dict[str, Any], previous: bytes | None, fix: str) -> bytes:
    images, refs = [], []
    # Вещь — только если в кадре тот, кто её носит: иначе модель оденет в нашу вещь кого-то другого.
    # Образец без модели лучше фото WB: с фото генератор копирует и волосы модели (#60)
    if shoot.wears(scene):
        if shoot.garment:
            images.append(fal.data_uri(shoot.garment))
            refs.append(f"image {len(images)} — the product garment alone: exact color, fabric, cut, length and "
                        "details (there is no person in it)")
        else:
            for photo in shoot.photos:
                images.append(fal.data_uri(photo))
                refs.append(f"image {len(images)} — product photo, use ONLY the clothes, do not copy the person")
    for slug in scene["characters"]:
        member = shoot.cast.get(slug)
        if slug in shoot.sheets:
            # Лист персонажа: лицо, причёска, телосложение и костюм этой серии — одинаковые во всех сценах (#59)
            images.append(fal.data_uri(shoot.sheets[slug]))
            clothes = ("but NOT these clothes in this shot (see what they wear below)"
                       if slug == shoot.script.get("wearer") and shoot.changed(scene) else "and exactly these clothes")
            refs.append(f"image {len(images)} — {member.name}'s character sheet: the same face, ethnicity, hair, "
                        f"build {clothes}")
        elif member and member.portrait:
            images.append(fal.data_uri(member.portrait))
            refs.append(f"image {len(images)} — {member.name}'s face, ethnicity, hair and build: keep them identical")
    if scene.get("brand"):
        images.append(fal.data_uri(_logo_jpeg()))
        refs.append(f"image {len(images)} — the Moodelle logo: reproduce it exactly, only on the items in the brand "
                    "placement")
    if previous is not None:
        images.append(fal.data_uri(previous))
        refs.append(f"image {len(images)} — previous shot of this episode: keep the characters' looks, outfits "
                    "and color grading")
    model = quality.image_model(shoot.mode)
    # Без единого образца (например, в первой сцене один герой без портрета) — рисуем с нуля
    endpoint, extra = (f"{model}/edit", {"image_urls": images}) if images else (model, {})
    result = await fal.run(endpoint, {
        "prompt": _frame_prompt(shoot, scene, refs, fix), **extra,
        "aspect_ratio": "9:16", "resolution": "1K", "output_format": "jpeg", "num_images": 1,
    })
    images_out = result.get("images") or []
    if not images_out:
        raise EpisodeError("Модель не нарисовала кадр (возможно, сработал фильтр безопасности)")
    return await fal.download(images_out[0]["url"])


async def _frame(shoot: _Shoot, path: Path, n: int, scene: dict[str, Any], previous: bytes | None,
                 note: str = "") -> bytes:
    """Кадр сцены из папки серии или новый. QC проверяет лица, вещь, анатомию и надписи; брак перерисовывается
    с подсказкой, пока есть попытки режима и запас бюджета. Не исправилось — кадр всё равно идёт в раскадровку
    с пометкой QC: решает владелец (одобрить или перерисовать с пожеланием). Раньше раскадровка падала целиком,
    а каждое «Доснять» снова оплачивало перерисовки спорного кадра."""
    if path.exists():
        return path.read_bytes()
    if wb_keyframes.keyframe_source(scene, shoot.script) == "wb_photo" and shoot.hero:
        # Товарный план — кадр из настоящего «чистого» фото WB: без генерации и QC кадра, бесплатно (#32)
        frame = wb_keyframes.compose(shoot.hero, scene.get("recipe", ""))
        path.write_bytes(frame)
        return frame
    product = shoot.photos[0] if shoot.wears(scene) and scene.get("shot") not in UNCHECKED_SHOTS else None
    record, verdict, first_problems = shoot.restart(n, "frame"), None, ""
    mode, price = shoot.mode, quality.frame_price(shoot.mode)
    for attempt in range(mode.frame_attempts):
        # Перерисовка — только из запаса режима на брак: итог не выйдет за бюджет
        if attempt and not shoot.take(price):
            record["notes"].append("кадр: на перерисовку не хватило запаса бюджета")
            break
        if attempt:
            record["frame_redraws"] += 1
        # Первая попытка — с пожеланием владельца (если он отклонил прошлый кадр), следующие — с подсказкой QC
        frame = await _draw(shoot, scene, previous, verdict.fix if verdict else note)
        shoot.spent(n, "frames", price)
        verdict = await qc.check_keyframe(frame, shoot.describe(scene), shoot.portraits(scene), product)
        if verdict.ok:
            break
        logger.warning("Episode frame %s rejected by QC: %s", path, verdict.summary())
        first_problems = first_problems or verdict.summary()
    if not verdict.ok:
        # Вещь или лицо не как на образце — особая пометка: на это владельцу смотреть в первую очередь
        serious = verdict.garment or (mode.face_blocking and verdict.face)
        record["notes"].append(f"{'⚠️ ' if serious else ''}кадр: {verdict.summary()}")
    elif first_problems:
        record["fixed"].append(f"кадр: {first_problems}")
    path.write_bytes(frame)
    return frame


async def _generate_clip(shoot: _Shoot, path: Path, n: int, scene: dict[str, Any], frame: bytes, fix: str) -> bytes:
    """Один ролик Veo. Отклонённую фильтром сцену снимаем ещё раз без действия."""
    said = ""
    if speaker := shoot.cast.get(scene.get("speaker", "")):
        voice = f" Voice: {speaker.voice}." if speaker.voice else ""
        said = f"The speaker is {speaker.name}, {speaker.appearance}.{voice} Says in Russian: «{scene['line']}»"
    camera = f" Camera: {scene['camera']}." if scene.get("camera") else ""
    extra = f" Important: {fix}" if fix else ""
    if scene.get("brand"):
        extra = f" {BRAND_VIDEO}{extra}"
    if scene.get("props"):
        # Видеомодель теряет мелкие предметы — говорим, что у кого остаётся в руках весь кадр (#62)
        extra = (f" Props: {scene['props']}. Props never vanish or appear from nowhere; hands keep holding them "
                 f"unless the action says otherwise.{extra}")
    engineered = _prompts(scene)
    action = engineered.get("motion") or f"{scene.get('action', '')}{camera}"
    sound = engineered.get("sfx") or scene.get("sound", "")
    prompts = [
        f"{action} {said} Sound: {sound}. {VIDEO_STYLE}{extra}",
        f"The people in the image talk calmly with small natural gestures. {said} {VIDEO_STYLE}{extra}",
    ]
    base_negative = VIDEO_NEGATIVE.replace("logo, ", "") if scene.get("brand") else VIDEO_NEGATIVE
    negative = ", ".join([base_negative, *shoot.avoid()])
    for attempt, prompt in enumerate(prompts):
        try:
            result = await fal.run(VIDEO_MODEL, {
                "prompt": prompt, "negative_prompt": negative, "image_url": fal.data_uri(frame),
                "aspect_ratio": "9:16", "duration": f"{scene.get('duration', 8)}s", "resolution": "720p",
                "generate_audio": True,
            })
            # Трата — только за выполненный запрос: fal не берёт деньги за отклонённые фильтром и упавшие (#65)
            shoot.spent(n, "video", int(scene.get("duration", 8)) * VIDEO_PRICE_SEC)
            break
        except fal.FalError as e:
            if not e.moderated or attempt == len(prompts) - 1:
                raise
            logger.warning("Episode clip %s moderated, retrying calm version", path)
    if not result.get("video"):
        raise EpisodeError("Модель не сняла видео (возможно, сработал фильтр безопасности)")
    return await fal.download(result["video"]["url"])


async def _stills(clip: bytes, path: Path) -> list[bytes]:
    """Три кадра из ролика для QC (начало, середина, конец). Временные файлы сразу удаляются."""
    source = path.with_name(f"{path.stem}-qc.mp4")
    source.write_bytes(clip)
    stills = []
    try:
        # Длина — из самого файла: модель может вернуть ролик короче заказанного
        probe = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(source),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        output, _ = await probe.communicate()
        try:
            duration = float(output.decode().strip())
        except ValueError:
            return []
        for i, point in enumerate(STILL_POINTS):
            still = path.with_name(f"{path.stem}-qc{i}.jpg")
            process = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-loglevel", "error", "-ss", f"{duration * point:.2f}", "-i", str(source),
                "-frames:v", "1", "-vf", "scale=540:-2", "-q:v", "4", "-threads", "1", str(still),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await process.wait()
            if still.exists():
                stills.append(still.read_bytes())
                still.unlink()
    finally:
        source.unlink(missing_ok=True)
    return stills


async def _clip(shoot: _Shoot, path: Path, n: int, scene: dict[str, Any], frame: bytes) -> bytes:
    """Ролик сцены из папки серии или новый. QC смотрит его по трём кадрам; брак переснимается один раз,
    если пересъёмка влезает в бюджет серии, иначе — замечание в отчёт владельцу."""
    if path.exists():
        return path.read_bytes()
    duration = int(scene.get("duration", 8))
    product = shoot.photos[0] if shoot.wears(scene) and scene.get("shot") not in UNCHECKED_SHOTS else None
    record = shoot.restart(n, "clip")
    clip = await _generate_clip(shoot, path, n, scene, frame, "")
    # Быстрый режим ролики не проверяет — экономит время и Claude
    if shoot.mode.check_clips and (stills := await _stills(clip, path)):
        verdict = await qc.check_clip(stills, shoot.describe(scene), shoot.portraits(scene), product)
        if not verdict.ok:
            logger.warning("Episode clip %s rejected by QC: %s", path, verdict.summary())
            cost = duration * VIDEO_PRICE_SEC
            if not shoot.mode.clip_retakes:
                record["notes"].append(f"ролик: {verdict.summary()} — в этом режиме ролики не переснимаются")
            elif shoot.take(cost):
                record["clip_retakes"] += 1
                clip = await _generate_clip(shoot, path, n, scene, frame, verdict.fix)
                retake = await qc.check_clip(await _stills(clip, path), shoot.describe(scene),
                                             shoot.portraits(scene), product)
                if retake.ok:
                    record["fixed"].append(f"ролик: {verdict.summary()}")
                else:
                    record["notes"].append(f"ролик (после пересъёмки): {retake.summary()}")
            else:
                record["notes"].append(f"ролик: {verdict.summary()} — на пересъёмку не хватило бюджета")
    path.write_bytes(clip)
    return clip


ENCODE = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p", "-r", str(FPS),
          "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2", "-threads", "1"]
SCALE = f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,crop={WIDTH}:{HEIGHT},setsar=1,fps={FPS}"


def _encode(crf: int) -> list[str]:
    return [*ENCODE[:ENCODE.index("-crf") + 1], str(crf), *ENCODE[ENCODE.index("-crf") + 2:]]


# Бот может отправить видео до 50 МБ: серия на 2 минуты при crf 21 весит ~48 МБ, на 2,5 — уже больше.
# Длинные серии сжимаем сильнее (crf 24 — примерно на треть легче; Veo снимает в 720p, разницы почти не видно)
LONG_EPISODE_SECONDS = 75
LONG_EPISODE_CRF = 24


def _segment_step(folder: Path, i: int, clip: Path, duration: float, segment: assembly.Segment | None,
                  static: Path | None, title: Path | None, encode: list[str] = ENCODE) -> list[str]:
    """Команда ffmpeg для одной сцены: масштаб, затемнения на стыках, текст поверх (PNG) и плавный звук."""
    fades, audio = [], "[0:a]aresample=48000"
    if segment is not None and duration > 4 * assembly.FADE:
        if segment.fade_in:
            fades.append(f"fade=t=in:st=0:d={assembly.FADE}")
            audio += f",afade=t=in:st=0:d={assembly.AUDIO_FADE}"
        if segment.fade_out:
            fades.append(f"fade=t=out:st={duration - assembly.FADE:.3f}:d={assembly.FADE}")
            audio += f",afade=t=out:st={duration - assembly.AUDIO_FADE:.3f}:d={assembly.AUDIO_FADE}"
    inputs, graph, last = ["-i", str(clip)], [f"[0:v]{SCALE}[base]"], "base"
    for n, (png, enable) in enumerate(((static, ""), (title, f":enable='lt(t,{assembly.TITLE_SECONDS})'")), 1):
        if png is None:
            continue
        inputs += ["-i", str(png)]
        graph.append(f"[{last}][{len(inputs) // 2 - 1}:v]overlay=0:0{enable}[v{n}]")
        last = f"v{n}"
    # Затемнение — после текста: на стыке уходит весь кадр вместе с субтитрами
    graph.append(f"[{last}]{','.join([*fades, 'format=yuv420p'])}[vout]")
    graph.append(f"{audio}[aout]")
    return ["ffmpeg", "-y", "-loglevel", "error", *inputs, "-filter_complex", ";".join(graph),
            "-map", "[vout]", "-map", "[aout]", "-t", f"{duration:.3f}", *encode, str(folder / f"seg{i}.mp4")]


def _ffmpeg_steps(folder: Path, clips: list[Path], output: Path, durations: list[float] | None = None,
                  segments: list[assembly.Segment] | None = None) -> list[list[str]]:
    """Команды ffmpeg по шагам: каждая сцена (с текстом поверх) и карточка кодируются отдельно (на сервере 1 ГБ
    памяти — одновременная обработка всех роликов в 1080×1920 съедает её целиком), затем склейка без перекодирования.
    Тексты (субтитры, титр, плашка) — PNG от assembly, их файлы пишутся в папку серии."""
    base = ["ffmpeg", "-y", "-loglevel", "error"]
    steps = []
    total = sum(d if d and d > 0 else 8.0 for d in (durations or [8.0] * len(clips)))
    encode = _encode(LONG_EPISODE_CRF) if total > LONG_EPISODE_SECONDS else ENCODE
    for i, clip in enumerate(clips):
        segment = segments[i] if segments and i < len(segments) else None
        static = title = None
        if segment is not None:
            if png := assembly.static_overlay(segment):
                static = folder / f"seg{i}-text.png"
                static.write_bytes(png)
            if png := assembly.title_overlay(segment):
                title = folder / f"seg{i}-title.png"
                title.write_bytes(png)
        duration = durations[i] if durations and i < len(durations) and durations[i] > 0 else 8.0
        steps.append(_segment_step(folder, i, clip, duration, segment, static, title, encode))
    steps.append(base + [
        "-loop", "1", "-t", str(END_SECONDS), "-i", str(folder / "end.jpg"),
        # Беззвучная дорожка под финальную карточку
        "-f", "lavfi", "-t", str(END_SECONDS), "-i", "anullsrc=r=48000:cl=stereo",
        "-vf", f"{SCALE},fade=t=in:st=0:d=0.4,format=yuv420p", "-shortest", *encode,
        str(folder / f"seg{len(clips)}.mp4"),
    ])
    (folder / "segments.txt").write_text("".join(f"file 'seg{i}.mp4'\n" for i in range(len(clips) + 1)))
    steps.append(base + ["-f", "concat", "-safe", "0", "-i", str(folder / "segments.txt"), "-c", "copy",
                         "-movflags", "+faststart", "-f", "mp4", str(output)])
    return steps


def _friendly(error: fal.FalError) -> str:
    if error.moderated:
        return ("фильтр видеомодели отклонил сцену даже в спокойной версии — поправьте сцену или нажмите "
                "«Другой сюжет»")
    return f"fal.ai: {error}"


async def _add_music(script: dict[str, Any], video: Path) -> None:
    """Трек серии под реплики. Не вышло — серия остаётся без музыки (заметка владельцу), оплаченное видео цело."""
    settings = script.setdefault("music", {})
    if not settings.get("track_id"):
        return
    track = music.music_file(int(settings["track_id"]))
    if track is None:
        settings["note"] = "трек не найден в библиотеке — серия без музыки"
        return
    mixed = video.with_name(f"{video.name}.music")
    try:
        await music.mix(video, track, mixed)
    except music.MusicError as e:
        settings["note"] = f"{e} — серия без музыки"
        return
    mixed.replace(video)


def _offer(script: dict[str, Any]) -> str:
    """Надпись над карточкой товара в конце ролика. В серии сериала — без рекламы: «Вещи из серии — сайт»."""
    if offer := str(script.get("offer") or "").strip():
        return offer[:60]
    domain = get_settings().domain
    if script.get("format", "series") == "series" and domain:
        return f"Вещи из серии — {domain}"
    return ""


async def _assemble(post: ChannelPost, script: dict[str, Any], folder: Path, clips: list[Path], output: Path,
                    photo: bytes) -> None:
    """Монтаж готовых роликов сцен в один ролик: текст поверх и стыки (assembly), карточка, музыка.
    По одной сцене за раз и под общим замком — сервер с 1 ГБ памяти."""
    product = post.product
    async with _render_lock:
        _end_card(photo, product.name, product.price, product.wb_article,
                  offer=_offer(script)).save(folder / "end.jpg", quality=92)
        partial = output.with_name(f"{output.name}.{os.getpid()}.part")
        # Монтаж: субтитры, титр, плашки и мягкие стыки ставит код (assembly), длина сцен — по самим роликам
        durations = [await music.media_duration(p) for p in clips]
        for step in _ffmpeg_steps(folder, clips, partial, durations, assembly.plan(script)):
            process = await asyncio.create_subprocess_exec(
                *step, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await process.communicate()
            if process.returncode != 0:
                partial.unlink(missing_ok=True)
                logger.error("ffmpeg failed for episode %s: %s", post.id, stderr.decode(errors="replace")[-2000:])
                raise EpisodeError("ffmpeg не смог склеить серию")
        await _add_music(script, partial)
        # Переименование атомарно: Instagram и бот не увидят недописанный файл
        partial.rename(output)


def variant_path(post: ChannelPost, letter: str) -> Path:
    """Видео A/B-варианта (#35). У варианта A своего файла нет — это сама серия."""
    return episode_path(post) if letter == "A" else episodes_dir() / f"{post.id}-{letter}.mp4"


def delete_variants(post: ChannelPost, keep: tuple[str, ...] = ()) -> None:
    """Удаляет файлы вариантов B, C (кроме keep) — ролик пересняли или вариант не пригодился."""
    for letter in ab_variants.LETTERS[1:]:
        if letter not in keep:
            variant_path(post, letter).unlink(missing_ok=True)


async def render_variant(post: ChannelPost, script: dict[str, Any], cast: dict[str, CastMember],
                         variant: dict[str, Any]) -> Path:
    """Собирает A/B-вариант из уже снятых роликов сцен — без генераторов (бесплатно). EpisodeError — роликов нет."""
    clips = clip_paths(post, script, cast)
    if missing := [n for n, p in enumerate(clips, 1) if not p.exists()]:
        raise EpisodeError("нет снятых роликов сцен " + ", ".join(map(str, missing)) + " — переснимите серию")
    photos = await _product_photos(post, script)
    work = parts_dir(post) / f"ab-{variant['id']}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        output = variant_path(post, variant["id"])
        await _assemble(post, ab_variants.variant_script(script, variant), work,
                        [clips[n - 1] for n in variant["order"]], output, photos[0])
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return output


def _raise_first_error(post: ChannelPost, results: list[Any]) -> None:
    for result in results:
        if isinstance(result, fal.FalError) and result.transient:
            # Временный сбой fal — наверх как есть: очередь задач повторит съёмку позже (снятое сохранено)
            raise result
        if isinstance(result, fal.FalError):
            logger.error("Episode %s scene failed: %s", post.id, result)
            raise EpisodeError(_friendly(result))
        if isinstance(result, BaseException):
            raise result


async def _nothing(stage: str) -> None:
    return None


def _shoot_for(script: dict[str, Any], cast: dict[str, CastMember], photos: list[bytes]) -> _Shoot:
    return _Shoot(script=script, cast=cast, photos=photos, headroom=headroom(script),
                  # Отчёт по сценам, снятым в прошлый раз (досъёмка), сохраняется
                  report=dict(script.get("qc") or {}))


def frame_keys(script: dict[str, Any], cast: dict[str, CastMember]) -> list[str]:
    """Отпечатки ключевых кадров сцен: кадр и его одобрение действительны, пока отпечаток тот же."""
    scenes = script.get("scenes") or []
    if not scenes:
        return []
    shoot = _shoot_for(script, cast, [])
    first = _frame_key(shoot, scenes[0], "")
    return [first] + [_frame_key(shoot, s, first) for s in scenes[1:]]


def clip_paths(post: ChannelPost, script: dict[str, Any], cast: dict[str, CastMember]) -> list[Path]:
    """Ролики сцен текущего сценария в папке серии (по отпечаткам) — для финального QC."""
    shoot = _shoot_for(script, cast, [])
    return [parts_dir(post) / f"clip-{_clip_key(shoot, s, k)}.mp4"
            for s, k in zip(script.get("scenes") or [], frame_keys(script, cast))]


def frame_path(post: ChannelPost, key: str) -> Path:
    return parts_dir(post) / f"frame-{key}.jpg"


async def _product_photos(post: ChannelPost, script: dict[str, Any]) -> list[bytes]:
    product = post.product
    if not script.get("scenes") or product is None or not product.wb_article:
        raise EpisodeError("Нет сценария или товара с артикулом WB")
    photos = await product_photos(product.wb_article, PRODUCT_PHOTOS)
    if not photos:
        raise EpisodeError("Не удалось скачать фото товара с Wildberries")
    return photos


def _trim_report(script: dict[str, Any], shoot: _Shoot) -> None:
    """Отчёт QC — только по сценам этого сценария."""
    count = len(script.get("scenes") or [])
    script["qc"] = {k: v for k, v in shoot.report.items() if k.isdigit() and int(k) <= count}


async def _hero_photo(post: ChannelPost, script: dict[str, Any]) -> bytes | None:
    """«Чистое» фото товара (номер в карточке — script["wb_photo"]) для товарных кадров."""
    number = script.get("wb_photo")
    return await product_photo(post.product.wb_article, int(number)) if number and post.product.wb_article else None


async def draw_keyframes(post: ChannelPost, script: dict[str, Any], cast: dict[str, CastMember],
                         notes: dict[str, str] | None = None,
                         on_stage: Callable[[str], Awaitable[None]] = _nothing) -> list[Path]:
    """Рисует ключевые кадры сцен, которых ещё нет (готовые берутся из папки серии), с проверкой QC.
    notes — пожелания владельца к перерисовке: отпечаток кадра → текст. Видео не снимается — это отдельный шаг
    после одобрения раскадровки (render_episode). Возвращает пути кадров по сценам."""
    photos = await _product_photos(post, script)
    scenes = script["scenes"]
    parts_dir(post).mkdir(parents=True, exist_ok=True)
    shoot = _shoot_for(script, cast, photos)
    shoot.hero = await _hero_photo(post, script)
    if script.get("wb_photo") and shoot.hero is None:
        # Фото не скачалось — товарные кадры нарисует модель по референсам
        script["wb_photo"] = 0
    script["qc"] = shoot.report
    if references.enabled(script):
        # Образцы — до кадров: все кадры серии рисуются по одним и тем же листам персонажей и вещи
        await on_stage("references")
        refs = await references.ensure(script, cast, photos, parts_dir(post),
                                       lambda kind, amount: add_spend(script, kind, amount))
        shoot.garment, shoot.sheets = refs["garment"], refs["sheets"]
    keys = frame_keys(script, cast)
    paths = [frame_path(post, k) for k in keys]
    notes = notes or {}
    await on_stage("frames")
    try:
        # Первый кадр задаёт образ серии — остальные рисуются с оглядкой на него
        first = await _frame(shoot, paths[0], 1, scenes[0], None, notes.get(keys[0], ""))
    except fal.FalError as e:
        logger.exception("Episode %s keyframe failed", post.id)
        if e.transient:
            raise
        raise EpisodeError(_friendly(e)) from e
    # return_exceptions: остальные кадры дорисуются и сохранятся, даже если один упал, — повтор не заплатит за них
    slots = asyncio.Semaphore(CLIPS_AT_ONCE)

    async def one_frame(i: int, scene: dict[str, Any]) -> None:
        async with slots:
            await _frame(shoot, paths[i], i + 1, scene, first, notes.get(keys[i], ""))

    rest = await asyncio.gather(*(one_frame(i, s) for i, s in enumerate(scenes) if i), return_exceptions=True)
    _raise_first_error(post, rest)
    _trim_report(script, shoot)
    return paths


async def render_episode(post: ChannelPost, script: dict[str, Any], cast: dict[str, CastMember],
                         on_stage: Callable[[str], Awaitable[None]] = _nothing) -> Path:
    """Оживляет одобренные ключевые кадры (Veo), склеивает серию и заменяет ею готовое видео. Кадры здесь
    не рисуются: нет кадра сцены — EpisodeError (сначала раскадровка и её одобрение). Снятые ролики остаются
    в папке серии для повторной попытки. Отчёт QC дописывается в script["qc"]."""
    scenes = script.get("scenes") or []
    photos = await _product_photos(post, script)
    folder = parts_dir(post)
    folder.mkdir(parents=True, exist_ok=True)
    shoot = _shoot_for(script, cast, photos)
    script["qc"] = shoot.report
    keys = frame_keys(script, cast)
    frame_paths = [frame_path(post, k) for k in keys]
    if missing := [n for n, p in enumerate(frame_paths, 1) if not p.exists()]:
        raise EpisodeError("нет одобренных кадров для сцен " + ", ".join(map(str, missing)) + " — сначала раскадровка")
    clip_paths = [folder / f"clip-{_clip_key(shoot, s, k)}.mp4" for s, k in zip(scenes, keys)]
    frames = [p.read_bytes() for p in frame_paths]
    await on_stage("clips")
    slots = asyncio.Semaphore(CLIPS_AT_ONCE)

    async def one_clip(path: Path, n: int, scene: dict[str, Any], frame: bytes) -> None:
        # Ролик уже лежит в папке серии — байты в памяти не держим
        async with slots:
            await _clip(shoot, path, n, scene, frame)

    clips = await asyncio.gather(
        *(one_clip(p, i + 1, s, f) for i, (p, s, f) in enumerate(zip(clip_paths, scenes, frames))),
        return_exceptions=True,
    )
    moderated = [i + 1 for i, r in enumerate(clips) if isinstance(r, fal.FalError) and r.moderated]
    others = [r for r in clips if isinstance(r, BaseException) and not (isinstance(r, fal.FalError) and r.moderated)]
    if moderated and not others:
        # Отклонённая фильтром сцена не роняет съёмку молча: остальные ролики сохранены, решает владелец (#64)
        script["moderated"] = moderated
        raise SceneModerated(moderated)
    _raise_first_error(post, clips)
    script.pop("moderated", None)

    await on_stage("assembly")
    output = episode_path(post)
    await _assemble(post, script, folder, clip_paths, output, photos[0])
    # В папке остаются только кадры и ролики этого сценария — для правок до публикации
    keep = set(frame_paths) | set(clip_paths)
    for file in folder.iterdir():
        # Листы персонажей тоже остаются: без них перерисовка кадра после склейки заново платила за листы
        if file not in keep and not file.name.startswith("sheet-"):
            file.unlink(missing_ok=True)
    _trim_report(script, shoot)
    return output
