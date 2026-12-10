"""Видео серии AI-сериала: кадры с героями в нашей вещи → ролики со звуком → склейка с финальной карточкой.

1. Кадр каждой сцены рисует Nano Banana Pro по фото товара с WB и портретам героев (одежда как на фото, лица те же).
2. Veo 3.1 Fast оживляет кадр: 8 секунд, движение, русская реплика и звуки.
3. ffmpeg склеивает три сцены и карточку товара с ценой (как у Reels).
Серия стоит около $4 (кадр $0,15, секунда видео $0,15), поэтому:
- перед видео Claude сверяет вещь на кадре с фото товара — неточный кадр перерисовывается, а не оживляется;
- готовые кадры и ролики сохраняются в папке серии: при сбое доснимаются только недостающие сцены;
- сцену, которую отклонил фильтр видеомодели, пробуем ещё раз в спокойной версии (без действия).
"""

import asyncio
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any

from app.ai.series import CHARACTERS, SCENES, check_frame
from app.config import get_settings
from app.models import ChannelPost
from app.services import fal
from app.services.reel_video import END_SECONDS, FPS, HEIGHT, WIDTH, ReelError, _end_card, _render_lock
from app.services.wb_images import product_photos

logger = logging.getLogger(__name__)

IMAGE_MODEL = "fal-ai/nano-banana-pro/edit"
VIDEO_MODEL = "fal-ai/veo3.1/fast/image-to-video"
# Сколько фото товара показать модели: с разных ракурсов она точнее повторяет вещь
PRODUCT_PHOTOS = 2
PORTRAITS = Path(__file__).resolve().parent.parent / "assets" / "series"
# Сколько раз перерисовать кадр, если вещь на нём не совпала с товаром
FRAME_ATTEMPTS = 2

FRAME_STYLE = ("Photorealistic vertical 9:16 frame from a cinematic short TV series, 35mm lens, soft natural light, "
               "realistic skin. No text, no captions, no logos, no watermark.")
VIDEO_STYLE = ("Realistic cinematic short-series style, handheld camera, natural movement. The clothes stay exactly "
               "as in the image. Speech is in Russian, clear and natural, lips synced. No subtitles, no text on screen, "
               "no background music.")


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
    """Кадры и ролики серии, которая снимается сейчас, и её сценарий (script.json)."""
    return episodes_dir() / f"{post.id}-parts"


def start_parts(post: ChannelPost, script: dict[str, Any]) -> None:
    """Новый сценарий — новая съёмка: старые кадры и ролики к нему не подходят."""
    folder = parts_dir(post)
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    (folder / "script.json").write_text(json.dumps(script, ensure_ascii=False))


def delete_episode_files(post: ChannelPost) -> None:
    episode_path(post).unlink(missing_ok=True)
    shutil.rmtree(parts_dir(post), ignore_errors=True)


def pending_script(post: ChannelPost) -> dict[str, Any] | None:
    """Сценарий недоснятой серии — по нему можно доснять недостающие сцены."""
    path = parts_dir(post) / "script.json"
    return json.loads(path.read_text()) if path.exists() else None


def _frame_prompt(scene: dict[str, Any], outfit: str, refs: list[str]) -> str:
    people = "; ".join(CHARACTERS[c][1] for c in scene["characters"])
    return (
        f"{FRAME_STYLE}\nScene: {scene['place']}. {scene['action']}\nCharacters: {people}.\n"
        f"Anya wears: {outfit}. The garment from the product photos must look EXACTLY like in those photos: "
        "same color, fabric, cut, length and details. If any words here contradict the product photos, "
        "follow the product photos.\nReference images: " + "; ".join(refs) + "."
    )


async def _draw(scene: dict[str, Any], outfit: str, photos: list[bytes], previous: bytes | None) -> bytes:
    images = [fal.data_uri(p) for p in photos]
    refs = [f"image {i + 1} — product photo, use ONLY the clothes, do not copy the person" for i in range(len(photos))]
    for key in scene["characters"]:
        portrait = PORTRAITS / f"{key}.jpg"
        if portrait.exists():
            images.append(fal.data_uri(portrait.read_bytes()))
            refs.append(f"image {len(images)} — {CHARACTERS[key][0]}'s face and hair, keep them identical")
    if previous is not None:
        images.append(fal.data_uri(previous))
        refs.append(f"image {len(images)} — previous shot of this episode: keep Anya's look, outfit and color grading")
    result = await fal.run(IMAGE_MODEL, {
        "prompt": _frame_prompt(scene, outfit, refs), "image_urls": images,
        "aspect_ratio": "9:16", "resolution": "1K", "output_format": "jpeg", "num_images": 1,
    })
    images_out = result.get("images") or []
    if not images_out:
        raise EpisodeError("Модель не нарисовала кадр (возможно, сработал фильтр безопасности)")
    return await fal.download(images_out[0]["url"])


async def _frame(folder: Path, i: int, scene: dict[str, Any], outfit: str, photos: list[bytes],
                 previous: bytes | None) -> bytes:
    """Кадр сцены из папки серии или новый — с проверкой, что вещь на нём как на фото товара."""
    path = folder / f"frame{i}.jpg"
    if path.exists():
        return path.read_bytes()
    reason = ""
    for _ in range(FRAME_ATTEMPTS):
        frame = await _draw(scene, outfit, photos, previous)
        # Без Ани в кадре сверять нечего
        if "anya" not in scene["characters"]:
            break
        ok, reason = await check_frame(photos[0], frame)
        if ok:
            break
        logger.warning("Episode frame %s: garment mismatch: %s", path, reason)
    else:
        raise EpisodeError(f"на кадре сцены {i + 1} вещь не похожа на товар ({reason})")
    path.write_bytes(frame)
    return frame


def _speaker(scene: dict[str, Any]) -> str:
    return CHARACTERS[scene["speaker"]][1].split(":", 1)[1].strip()


async def _clip(folder: Path, i: int, scene: dict[str, Any], frame: bytes) -> bytes:
    """Ролик сцены из папки серии или новый. Отклонённую фильтром сцену снимаем ещё раз без действия."""
    path = folder / f"clip{i}.mp4"
    if path.exists():
        return path.read_bytes()
    said = f"The speaker is {_speaker(scene)}; says in Russian: «{scene['line']}»"
    prompts = [
        f"{scene['action']} {said} Sound: {scene['sound']}. {VIDEO_STYLE}",
        f"The people in the image talk calmly with small natural gestures. {said} {VIDEO_STYLE}",
    ]
    for attempt, prompt in enumerate(prompts):
        try:
            result = await fal.run(VIDEO_MODEL, {
                "prompt": prompt, "image_url": fal.data_uri(frame), "aspect_ratio": "9:16",
                "duration": "8s", "resolution": "720p", "generate_audio": True,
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


def _ffmpeg_steps(folder: Path, clips: int, output: Path) -> list[list[str]]:
    """Команды ffmpeg по шагам: каждая сцена и карточка кодируются отдельно (на сервере 1 ГБ памяти —
    одновременная обработка всех роликов в 1080×1920 съедает её целиком), затем склейка без перекодирования."""
    base = ["ffmpeg", "-y", "-loglevel", "error"]
    steps = []
    for i in range(clips):
        steps.append(base + ["-i", str(folder / f"clip{i}.mp4"), "-vf", f"{SCALE},format=yuv420p",
                             *ENCODE, str(folder / f"seg{i}.mp4")])
    steps.append(base + [
        "-loop", "1", "-t", str(END_SECONDS), "-i", str(folder / "end.jpg"),
        # Беззвучная дорожка под финальную карточку
        "-f", "lavfi", "-t", str(END_SECONDS), "-i", "anullsrc=r=48000:cl=stereo",
        "-vf", f"{SCALE},fade=t=in:st=0:d=0.4,format=yuv420p", "-shortest", *ENCODE, str(folder / f"seg{clips}.mp4"),
    ])
    (folder / "segments.txt").write_text("".join(f"file 'seg{i}.mp4'\n" for i in range(clips + 1)))
    steps.append(base + ["-f", "concat", "-safe", "0", "-i", str(folder / "segments.txt"), "-c", "copy",
                         "-movflags", "+faststart", "-f", "mp4", str(output)])
    return steps


def _friendly(error: fal.FalError) -> str:
    if error.moderated:
        return "фильтр видеомодели отклонил сцену даже в спокойной версии — нажмите «Переснять» для нового сюжета"
    return f"fal.ai: {error}"


async def render_episode(post: ChannelPost, script: dict[str, Any]) -> Path:
    """Снимает серию по сценарию (из start_parts) и заменяет ею готовое видео. EpisodeError — не получилось;
    снятые кадры и ролики остаются в папке серии для повторной попытки."""
    product, scenes = post.product, script.get("scenes") or []
    if len(scenes) < SCENES or product is None or not product.wb_article:
        raise EpisodeError("Нет сценария или товара с артикулом WB")
    photos = await product_photos(product.wb_article, PRODUCT_PHOTOS)
    if not photos:
        raise EpisodeError("Не удалось скачать фото товара с Wildberries")
    folder, outfit = parts_dir(post), script.get("outfit", "")
    try:
        # Первый кадр задаёт образ серии — остальные рисуются с оглядкой на него
        first = await _frame(folder, 0, scenes[0], outfit, photos, None)
        frames = [first] + list(await asyncio.gather(
            *(_frame(folder, i, s, outfit, photos, first) for i, s in enumerate(scenes) if i)
        ))
        # return_exceptions: удачные ролики успеют сохраниться, даже если один упал
        results = await asyncio.gather(
            *(_clip(folder, i, s, f) for i, (s, f) in enumerate(zip(scenes, frames))), return_exceptions=True
        )
    except fal.FalError as e:
        logger.exception("Episode %s generation failed", post.id)
        raise EpisodeError(_friendly(e)) from e
    for result in results:
        if isinstance(result, fal.FalError):
            logger.error("Episode %s clip failed: %s", post.id, result)
            raise EpisodeError(_friendly(result))
        if isinstance(result, BaseException):
            raise result

    output = episode_path(post)
    async with _render_lock:
        _end_card(photos[0], product.name, product.price, product.wb_article).save(folder / "end.jpg", quality=92)
        partial = output.with_name(f"{output.name}.{os.getpid()}.part")
        for step in _ffmpeg_steps(folder, len(scenes), partial):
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
    shutil.rmtree(folder, ignore_errors=True)
    return output
