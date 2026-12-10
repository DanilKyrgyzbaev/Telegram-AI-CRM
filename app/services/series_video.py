"""Видео серии AI-сериала: кадры с героями в нашей вещи → ролики со звуком → склейка с финальной карточкой.

1. Кадр каждой сцены рисует Nano Banana Pro по фото товара с WB и портретам героев (одежда как на фото, лица те же).
2. Veo 3.1 Fast оживляет кадр: 8 секунд, движение, русская реплика и звуки.
3. ffmpeg склеивает три сцены и карточку товара с ценой (как у Reels).
Серия стоит около $4 (кадр $0,15, секунда видео $0,15), поэтому готовый файл не пересобирается без команды.
"""

import asyncio
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from app.ai.series import CHARACTERS, SCENES, parse_script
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
    return episodes_dir() / f"{post.id}.mp4"


def _frame_prompt(scene: dict[str, Any], outfit: str, refs: list[str]) -> str:
    people = "; ".join(CHARACTERS[c][1] for c in scene["characters"])
    return (
        f"{FRAME_STYLE}\nScene: {scene['place']}. {scene['action']}\nCharacters: {people}.\n"
        f"Anya wears: {outfit} — the garment must look EXACTLY like in the product photos "
        f"(same color, fabric, cut, length and details).\nReference images: " + "; ".join(refs) + "."
    )


async def _frame(scene: dict[str, Any], outfit: str, photos: list[bytes], previous: bytes | None) -> bytes:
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


async def _clip(scene: dict[str, Any], frame: bytes) -> bytes:
    speaker = CHARACTERS[scene["speaker"]][1].split(":", 1)[1].strip()
    prompt = (f"{scene['action']} The speaker is {speaker}; says in Russian: «{scene['line']}» "
              f"Sound: {scene['sound']}. {VIDEO_STYLE}")
    result = await fal.run(VIDEO_MODEL, {
        "prompt": prompt, "image_url": fal.data_uri(frame), "aspect_ratio": "9:16",
        "duration": "8s", "resolution": "720p", "generate_audio": True,
    })
    if not result.get("video"):
        raise EpisodeError("Модель не сняла видео (возможно, сработал фильтр безопасности)")
    return await fal.download(result["video"]["url"])


def _ffmpeg_args(folder: Path, clips: int, output: Path) -> list[str]:
    args = ["ffmpeg", "-y", "-loglevel", "error"]
    for i in range(clips):
        args += ["-i", str(folder / f"clip{i}.mp4")]
    args += ["-loop", "1", "-t", str(END_SECONDS), "-i", str(folder / "end.jpg")]
    # Беззвучная дорожка под финальную карточку
    args += ["-f", "lavfi", "-t", str(END_SECONDS), "-i", "anullsrc=r=48000:cl=stereo"]
    scale = f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,crop={WIDTH}:{HEIGHT},setsar=1,fps={FPS}"
    filters = [f"[{i}:v]{scale},format=yuv420p[v{i}]" for i in range(clips)]
    filters += [f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo[a{i}]" for i in range(clips)]
    filters.append(f"[{clips}:v]{scale},fade=t=in:st=0:d=0.4,format=yuv420p[v{clips}]")
    filters.append(f"[{clips + 1}:a]aformat=channel_layouts=stereo[a{clips}]")
    joined = "".join(f"[v{i}][a{i}]" for i in range(clips + 1))
    filters.append(f"{joined}concat=n={clips + 1}:v=1:a=1[v][a]")
    return args + [
        "-filter_complex", ";".join(filters), "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", "-f", "mp4", str(output),
    ]


async def render_episode(post: ChannelPost) -> Path:
    """Снимает серию по сценарию (post.script) и кладёт MP4 в MEDIA_DIR. EpisodeError — не получилось."""
    script, product = parse_script(post), post.product
    scenes = script.get("scenes") or []
    if len(scenes) < SCENES or product is None or not product.wb_article:
        raise EpisodeError("Нет сценария или товара с артикулом WB")
    photos = await product_photos(product.wb_article, PRODUCT_PHOTOS)
    if not photos:
        raise EpisodeError("Не удалось скачать фото товара с Wildberries")
    outfit = script.get("outfit", "")
    try:
        # Первый кадр задаёт образ серии — остальные рисуются с оглядкой на него
        first = await _frame(scenes[0], outfit, photos, None)
        frames = [first] + list(await asyncio.gather(*(_frame(s, outfit, photos, first) for s in scenes[1:])))
        clips = await asyncio.gather(*(_clip(s, f) for s, f in zip(scenes, frames)))
    except fal.FalError as e:
        logger.exception("Episode %s generation failed", post.id)
        raise EpisodeError(f"fal.ai: {e}") from e

    output = episode_path(post)
    async with _render_lock:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for i, clip in enumerate(clips):
                (folder / f"clip{i}.mp4").write_bytes(clip)
            _end_card(photos[0], product.name, product.price, product.wb_article).save(folder / "end.jpg", quality=92)
            partial = output.with_name(f"{output.name}.{os.getpid()}.part")
            process = await asyncio.create_subprocess_exec(
                *_ffmpeg_args(folder, len(clips), partial),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await process.communicate()
            if process.returncode != 0:
                partial.unlink(missing_ok=True)
                logger.error("ffmpeg failed for episode %s: %s", post.id, stderr.decode(errors="replace")[-2000:])
                raise EpisodeError("ffmpeg не смог склеить серию")
            # Переименование атомарно: Instagram и бот не увидят недописанный файл
            partial.rename(output)
    return output
