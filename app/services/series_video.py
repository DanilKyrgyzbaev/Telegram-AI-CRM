"""Видео серии AI-сериала: кадры с героями в нашей вещи → ролики со звуком → склейка с финальной карточкой.

1. Кадр каждой сцены рисует Nano Banana (модель — settings.studio_image_model) по фото товара с WB и портретам
   актёров (одежда как на фото, лица те же), с планом и светом, которые выбрал режиссёр (app/ai/studio.py).
2. Veo 3.1 Fast оживляет кадр: 4–8 секунд, движение камеры, русская реплика голосом актёра и звуки.
3. ffmpeg склеивает сцены и карточку товара с ценой (как у Reels).
Сцена стоит $0,75–1,35 (кадр ~$0,15, секунда видео $0,15), поэтому:
- перед видео Claude сверяет вещь на кадре с фото товара — неточный кадр перерисовывается, а не оживляется;
- готовые кадры и ролики лежат в папке серии под «отпечатком» сцены: после правки сценария или сбоя
  снимаются только изменённые и недостающие сцены;
- сцену, которую отклонил фильтр видеомодели, пробуем ещё раз в спокойной версии (без действия).
"""

import asyncio
import hashlib
import json
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.ai.series import check_frame
from app.config import get_settings
from app.models import ChannelPost
from app.services import fal
from app.services.reel_video import END_SECONDS, FPS, HEIGHT, WIDTH, ReelError, _end_card, _render_lock
from app.services.wb_images import product_photos

logger = logging.getLogger(__name__)

VIDEO_MODEL = "fal-ai/veo3.1/fast/image-to-video"
# Сколько фото товара показать модели: с разных ракурсов она точнее повторяет вещь
PRODUCT_PHOTOS = 2
# Сколько раз перерисовать кадр, если вещь на нём не совпала с товаром
FRAME_ATTEMPTS = 2

FRAME_STYLE = ("Photorealistic vertical 9:16 frame from a cinematic short TV series, 35mm lens, "
               "realistic skin. No text, no captions, no logos, no watermark.")
VIDEO_STYLE = ("Realistic cinematic short-series style, natural movement. The clothes stay exactly "
               "as in the image. Speech is in Russian, clear and natural, lips synced. No subtitles, no text on screen, "
               "no background music.")
# Планы режиссёра словами для модели. На крупном плане и детали вещь не видна — их не сверяем с товаром
SHOT_PROMPTS = {
    "wide": "wide shot, full bodies and the surroundings visible",
    "medium": "medium full shot, whole figures visible from head to shoes",
    "close_up": "close-up on the face and shoulders",
    "over_shoulder": "over-the-shoulder shot",
    "insert": "insert detail shot",
}
UNCHECKED_SHOTS = ("close_up", "insert")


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
    delete_parts(post)


def _fingerprint(*parts: Any) -> str:
    """Отпечаток сцены: меняется вместе со всем, что влияет на картинку или звук."""
    return hashlib.sha1(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


def _portrait_id(member: CastMember | None) -> str:
    return hashlib.sha1(member.portrait).hexdigest()[:8] if member and member.portrait else ""


def _wears(scene: dict[str, Any], script: dict[str, Any]) -> bool:
    """Есть ли в сцене герой, который носит нашу вещь."""
    return script.get("wearer", "") in scene["characters"]


def _frame_key(scene: dict[str, Any], script: dict[str, Any], cast: dict[str, CastMember], first: str) -> str:
    people = [(c, cast[c].appearance, _portrait_id(cast[c])) for c in scene["characters"] if c in cast]
    return _fingerprint(get_settings().studio_image_model, scene.get("place"), scene.get("location"),
                        scene.get("action"), scene.get("shot"), scene.get("lighting"), people, script.get("outfit"),
                        _wears(scene, script), first)


def _clip_key(scene: dict[str, Any], cast: dict[str, CastMember], frame_key: str) -> str:
    speaker = cast.get(scene.get("speaker", ""))
    return _fingerprint(frame_key, scene.get("action"), scene.get("camera"), scene.get("line"), scene.get("sound"),
                        scene.get("duration", 8), speaker.voice if speaker else "")


def _frame_prompt(scene: dict[str, Any], script: dict[str, Any], cast: dict[str, CastMember], refs: list[str]) -> str:
    people = "; ".join(f"{cast[c].name}: {cast[c].appearance}" for c in scene["characters"] if c in cast)
    shot = SHOT_PROMPTS.get(scene.get("shot", ""), SHOT_PROMPTS["medium"])
    lines = [
        FRAME_STYLE,
        f"Shot: {shot}. Lighting: {scene.get('lighting') or 'soft natural light'}.",
        f"Scene: {scene.get('location') or scene.get('place', '')}. {scene.get('action', '')}",
        f"Characters: {people}.",
    ]
    if _wears(scene, script):
        lines.append(
            f"{cast[script['wearer']].name} wears: {script.get('outfit', '')}. The garment from the product photos "
            "must look EXACTLY like in those photos: same color, fabric, cut, length and details. If any words here "
            "contradict the product photos, follow the product photos."
        )
    if refs:
        lines.append("Reference images: " + "; ".join(refs) + ".")
    return "\n".join(lines)


async def _draw(scene: dict[str, Any], script: dict[str, Any], cast: dict[str, CastMember], photos: list[bytes],
                previous: bytes | None) -> bytes:
    images, refs = [], []
    # Фото товара — только если в кадре тот, кто его носит: иначе модель оденет в нашу вещь кого-то другого
    if _wears(scene, script):
        for photo in photos:
            images.append(fal.data_uri(photo))
            refs.append(f"image {len(images)} — product photo, use ONLY the clothes, do not copy the person")
    for slug in scene["characters"]:
        member = cast.get(slug)
        if member and member.portrait:
            images.append(fal.data_uri(member.portrait))
            refs.append(f"image {len(images)} — {member.name}'s face and hair, keep them identical")
    if previous is not None:
        images.append(fal.data_uri(previous))
        refs.append(f"image {len(images)} — previous shot of this episode: keep the characters' looks, outfits "
                    "and color grading")
    model = get_settings().studio_image_model
    # Без единого образца (например, в первой сцене один герой без портрета) — рисуем с нуля
    endpoint, extra = (f"{model}/edit", {"image_urls": images}) if images else (model, {})
    result = await fal.run(endpoint, {
        "prompt": _frame_prompt(scene, script, cast, refs), **extra,
        "aspect_ratio": "9:16", "resolution": "1K", "output_format": "jpeg", "num_images": 1,
    })
    images_out = result.get("images") or []
    if not images_out:
        raise EpisodeError("Модель не нарисовала кадр (возможно, сработал фильтр безопасности)")
    return await fal.download(images_out[0]["url"])


async def _frame(path: Path, n: int, scene: dict[str, Any], script: dict[str, Any], cast: dict[str, CastMember],
                 photos: list[bytes], previous: bytes | None) -> bytes:
    """Кадр сцены из папки серии или новый — с проверкой, что вещь на нём как на фото товара."""
    if path.exists():
        return path.read_bytes()
    check = _wears(scene, script) and scene.get("shot") not in UNCHECKED_SHOTS
    reason = ""
    for _ in range(FRAME_ATTEMPTS):
        frame = await _draw(scene, script, cast, photos, previous)
        if not check:
            break
        ok, reason = await check_frame(photos[0], frame)
        if ok:
            break
        logger.warning("Episode frame %s: garment mismatch: %s", path, reason)
    else:
        raise EpisodeError(f"на кадре сцены {n} вещь не похожа на товар ({reason})")
    path.write_bytes(frame)
    return frame


async def _clip(path: Path, scene: dict[str, Any], cast: dict[str, CastMember], frame: bytes) -> bytes:
    """Ролик сцены из папки серии или новый. Отклонённую фильтром сцену снимаем ещё раз без действия."""
    if path.exists():
        return path.read_bytes()
    said = ""
    if speaker := cast.get(scene.get("speaker", "")):
        voice = f" Voice: {speaker.voice}." if speaker.voice else ""
        said = f"The speaker is {speaker.name}, {speaker.appearance}.{voice} Says in Russian: «{scene['line']}»"
    camera = f" Camera: {scene['camera']}." if scene.get("camera") else ""
    prompts = [
        f"{scene.get('action', '')}{camera} {said} Sound: {scene.get('sound', '')}. {VIDEO_STYLE}",
        f"The people in the image talk calmly with small natural gestures. {said} {VIDEO_STYLE}",
    ]
    for attempt, prompt in enumerate(prompts):
        try:
            result = await fal.run(VIDEO_MODEL, {
                "prompt": prompt, "image_url": fal.data_uri(frame), "aspect_ratio": "9:16",
                "duration": f"{scene.get('duration', 8)}s", "resolution": "720p", "generate_audio": True,
            })
            break
        except fal.FalError as e:
            if not e.moderated or attempt == len(prompts) - 1:
                raise
            logger.warning("Episode clip %s moderated, retrying calm version", path)
    if not result.get("video"):
        raise EpisodeError("Модель не сняла видео (возможно, сработал фильтр безопасности)")
    clip = await fal.download(result["video"]["url"])
    path.write_bytes(clip)
    return clip


ENCODE = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p", "-r", str(FPS),
          "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2", "-threads", "1"]
SCALE = f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,crop={WIDTH}:{HEIGHT},setsar=1,fps={FPS}"


def _ffmpeg_steps(folder: Path, clips: list[Path], output: Path) -> list[list[str]]:
    """Команды ffmpeg по шагам: каждая сцена и карточка кодируются отдельно (на сервере 1 ГБ памяти —
    одновременная обработка всех роликов в 1080×1920 съедает её целиком), затем склейка без перекодирования."""
    base = ["ffmpeg", "-y", "-loglevel", "error"]
    steps = []
    for i, clip in enumerate(clips):
        steps.append(base + ["-i", str(clip), "-vf", f"{SCALE},format=yuv420p", *ENCODE, str(folder / f"seg{i}.mp4")])
    steps.append(base + [
        "-loop", "1", "-t", str(END_SECONDS), "-i", str(folder / "end.jpg"),
        # Беззвучная дорожка под финальную карточку
        "-f", "lavfi", "-t", str(END_SECONDS), "-i", "anullsrc=r=48000:cl=stereo",
        "-vf", f"{SCALE},fade=t=in:st=0:d=0.4,format=yuv420p", "-shortest", *ENCODE,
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


def _raise_first_error(post: ChannelPost, results: list[Any]) -> None:
    for result in results:
        if isinstance(result, fal.FalError):
            logger.error("Episode %s scene failed: %s", post.id, result)
            raise EpisodeError(_friendly(result))
        if isinstance(result, BaseException):
            raise result


async def render_episode(post: ChannelPost, script: dict[str, Any], cast: dict[str, CastMember]) -> Path:
    """Снимает серию по сценарию и заменяет ею готовое видео. EpisodeError — не получилось;
    снятые кадры и ролики остаются в папке серии для повторной попытки."""
    product, scenes = post.product, script.get("scenes") or []
    if not scenes or product is None or not product.wb_article:
        raise EpisodeError("Нет сценария или товара с артикулом WB")
    photos = await product_photos(product.wb_article, PRODUCT_PHOTOS)
    if not photos:
        raise EpisodeError("Не удалось скачать фото товара с Wildberries")
    folder = parts_dir(post)
    folder.mkdir(parents=True, exist_ok=True)
    first_key = _frame_key(scenes[0], script, cast, "")
    frame_keys = [first_key] + [_frame_key(s, script, cast, first_key) for s in scenes[1:]]
    frame_paths = [folder / f"frame-{k}.jpg" for k in frame_keys]
    clip_paths = [folder / f"clip-{_clip_key(s, cast, k)}.mp4" for s, k in zip(scenes, frame_keys)]
    try:
        # Первый кадр задаёт образ серии — остальные рисуются с оглядкой на него
        first = await _frame(frame_paths[0], 1, scenes[0], script, cast, photos, None)
    except fal.FalError as e:
        logger.exception("Episode %s generation failed", post.id)
        raise EpisodeError(_friendly(e)) from e
    # return_exceptions: остальные кадры и ролики дорисуются и сохранятся, даже если один упал, — «Доснять»
    # не заплатит за них второй раз
    rest = await asyncio.gather(*(
        _frame(frame_paths[i], i + 1, s, script, cast, photos, first) for i, s in enumerate(scenes) if i
    ), return_exceptions=True)
    _raise_first_error(post, rest)
    frames = [first, *rest]
    clips = await asyncio.gather(
        *(_clip(p, s, cast, f) for p, s, f in zip(clip_paths, scenes, frames)), return_exceptions=True
    )
    _raise_first_error(post, clips)

    output = episode_path(post)
    async with _render_lock:
        _end_card(photos[0], product.name, product.price, product.wb_article).save(folder / "end.jpg", quality=92)
        partial = output.with_name(f"{output.name}.{os.getpid()}.part")
        for step in _ffmpeg_steps(folder, clip_paths, partial):
            process = await asyncio.create_subprocess_exec(
                *step, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await process.communicate()
            if process.returncode != 0:
                partial.unlink(missing_ok=True)
                logger.error("ffmpeg failed for episode %s: %s", post.id, stderr.decode(errors="replace")[-2000:])
                raise EpisodeError("ffmpeg не смог склеить серию")
        # Переименование атомарно: Instagram и бот не увидят недописанный файл
        partial.rename(output)
    # В папке остаются только кадры и ролики этого сценария — для правок до публикации
    keep = set(frame_paths) | set(clip_paths)
    for file in folder.iterdir():
        if file not in keep:
            file.unlink(missing_ok=True)
    return output
