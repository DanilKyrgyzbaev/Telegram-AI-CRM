"""Музыка AI-студии: библиотека треков (загруженные владельцем и сочинённые AI) и подмешивание трека в серию.

- Трек хранится как var/media/music/<id>.mp3 (MP3 128 кбит/с, стерео) — любой загруженный файл приводится к нему.
- AI-трек сочиняет модель на fal.ai (settings.studio_music_model) — всегда без голоса, чтобы не спорить с репликами.
- В серии музыка идёт тихо и приглушается, когда герои говорят (sidechain-компрессия по дорожке реплик),
  плавно появляется и затухает. Видео при этом не перекодируется — на сервере с 1 ГБ памяти это важно.
"""

import asyncio
import logging
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import StudioTrack
from app.services import fal
from app.services.reel_video import _render_lock

logger = logging.getLogger(__name__)

# Верхняя оценка цены одного AI-трека в долларах (Lyria 2 — $0,10 за 30 с, CassetteAI — около $0,01)
MUSIC_PRICE = 0.10
# Длина AI-трека: серия до 30 с + карточка товара; короткий трек всё равно зацикливается
TRACK_SECONDS = 40
# Загруженный файл — не больше (в байтах) и не длиннее (в секундах)
UPLOAD_LIMIT = 15 * 1024 * 1024
MAX_SECONDS = 600
# Громкость музыки под репликами и насколько её приглушать, когда звучит речь
MUSIC_VOLUME = 0.22
FADE_IN, FADE_OUT = 1.0, 2.0
NO_VOCALS = "vocals, singing, voice, choir, lyrics, speech, low quality"


class MusicError(Exception):
    """Трек не удалось сохранить, сочинить или подмешать (текст — для владельца)."""


def tracks_dir() -> Path:
    path = Path(get_settings().media_dir) / "music"
    path.mkdir(parents=True, exist_ok=True)
    return path


def track_path(track_id: int) -> Path:
    return tracks_dir() / f"{track_id}.mp3"


async def library(session: AsyncSession, active_only: bool = True) -> list[StudioTrack]:
    query = select(StudioTrack).order_by(StudioTrack.id.desc())
    if active_only:
        query = query.where(StudioTrack.is_active)
    return [t for t in await session.scalars(query) if track_path(t.id).exists()]


def library_text(tracks: list[StudioTrack]) -> str:
    """Библиотека для режиссёра и владельца."""
    return "\n".join(
        f"#{t.id} «{t.title}» — {t.mood or 'настроение не указано'}, {t.duration:.0f} с"
        f"{' (AI)' if t.source == 'ai' else ''}"
        for t in tracks
    ) or "— библиотека пуста"


async def _run(*args: str) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await process.communicate()
    return process.returncode, out, err


async def media_duration(path: Path) -> float:
    code, out, _ = await _run("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path))
    try:
        return float(out.decode().strip()) if code == 0 else 0.0
    except ValueError:
        return 0.0


async def _save(session: AsyncSession, data: bytes, **fields: Any) -> StudioTrack:
    """Приводит аудио к MP3 и сохраняет трек в библиотеку. MusicError — это не аудио или оно слишком длинное."""
    track = StudioTrack(**fields)
    session.add(track)
    await session.flush()
    source = tracks_dir() / f"{track.id}.source"
    source.write_bytes(data)
    target = track_path(track.id)
    try:
        duration = await media_duration(source)
        if not 1 <= duration <= MAX_SECONDS:
            raise MusicError(f"это не аудио или оно длиннее {MAX_SECONDS // 60} минут")
        async with _render_lock:
            code, _, err = await _run("ffmpeg", "-y", "-loglevel", "error", "-i", str(source), "-vn", "-ac", "2",
                                      "-ar", "44100", "-b:a", "128k", "-threads", "1", str(target))
        if code != 0:
            logger.error("Track %s conversion failed: %s", track.id, err.decode(errors="replace")[-500:])
            raise MusicError("не удалось прочитать аудио — пришлите MP3, M4A или WAV")
    except MusicError:
        target.unlink(missing_ok=True)
        await session.rollback()
        raise
    finally:
        source.unlink(missing_ok=True)
    track.duration = duration
    await session.commit()
    return track


async def add_upload(session: AsyncSession, data: bytes, title: str, mood: str) -> StudioTrack:
    """Трек, который загрузил владелец. MusicError — файл не подошёл."""
    if len(data) > UPLOAD_LIMIT:
        raise MusicError(f"файл больше {UPLOAD_LIMIT // 1024 // 1024} МБ")
    return await _save(session, data, title=(title.strip() or "Без названия")[:128], mood=mood.strip(),
                       source="upload")


def _payload(model: str, prompt: str) -> dict[str, Any]:
    """У моделей разные поля: Lyria — фиксированные 30 с и список «без чего», CassetteAI — длина в секундах."""
    if "lyria" in model:
        return {"prompt": prompt, "negative_prompt": NO_VOCALS}
    return {"prompt": f"{prompt}. Instrumental only, no vocals.", "duration": TRACK_SECONDS}


async def generate_track(session: AsyncSession, title: str, mood: str, prompt: str) -> StudioTrack:
    """AI сочиняет инструментальный трек (~$0,01–0,10) и кладёт его в библиотеку. MusicError / fal.FalError — нет."""
    model = get_settings().studio_music_model
    prompt = prompt.strip() or mood.strip()
    if not prompt:
        raise MusicError("опишите, какая нужна музыка")
    result = await fal.run(model, _payload(model, prompt))
    audio = result.get("audio") or result.get("audio_file") or {}
    if not audio.get("url"):
        raise MusicError("модель не сочинила трек (возможно, сработал фильтр)")
    return await _save(session, await fal.download(audio["url"]), title=(title.strip() or mood.strip()
                       or "AI-трек")[:128], mood=mood.strip(), source="ai", prompt=prompt)


async def ensure_track(session: AsyncSession, script: dict[str, Any]) -> None:
    """Режиссёр заказал новый трек (track_id = 0 и есть запрос) — сочиняем его перед съёмкой и ставим в серию."""
    music = script.get("music") or {}
    if music.get("track_id") or not music.get("generate_prompt"):
        return
    track = await generate_track(session, music.get("mood", ""), music.get("mood", ""), music["generate_prompt"])
    music.update(track_id=track.id, generate_prompt="")
    script["music"] = music


def needs_generation(script: dict[str, Any]) -> bool:
    music = script.get("music") or {}
    return not music.get("track_id") and bool(music.get("generate_prompt"))


async def mix(video: Path, track: Path, output: Path) -> None:
    """Подмешивает трек под реплики серии: тихо, с приглушением на речи, плавным входом и затуханием.
    Видео копируется без перекодирования. MusicError — ffmpeg не справился (серия остаётся без музыки)."""
    total = await media_duration(video)
    if total <= 0:
        raise MusicError("не удалось прочитать видео серии")
    audio = (
        "[0:a]asplit=2[dialog][key];"
        f"[1:a]volume={MUSIC_VOLUME},afade=t=in:d={FADE_IN},"
        f"afade=t=out:st={max(0.0, total - FADE_OUT):.2f}:d={FADE_OUT}[music];"
        # Когда звучит речь, музыка уходит тише — реплики всегда слышно
        "[music][key]sidechaincompress=threshold=0.03:ratio=8:attack=20:release=400[ducked];"
        "[dialog][ducked]amix=inputs=2:duration=first:normalize=0[out]"
    )
    code, _, err = await _run(
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-stream_loop", "-1", "-i", str(track),
        "-filter_complex", audio, "-map", "0:v", "-map", "[out]", "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
        "-ar", "48000", "-ac", "2", "-t", f"{total:.2f}", "-movflags", "+faststart", "-threads", "1",
        "-f", "mp4", str(output),
    )
    if code != 0:
        output.unlink(missing_ok=True)
        logger.error("Music mix failed: %s", err.decode(errors="replace")[-1000:])
        raise MusicError("ffmpeg не смог подмешать музыку")


async def delete_track(session: AsyncSession, track: StudioTrack) -> None:
    track_path(track.id).unlink(missing_ok=True)
    await session.delete(track)
    await session.commit()


def music_file(track_id: int) -> Path | None:
    path = track_path(track_id)
    return path if path.exists() else None

