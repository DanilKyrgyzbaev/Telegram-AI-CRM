"""Финальный QC собранного ролика (#34): третий уровень проверки — после склейки, до публикации.

1. Из готового видео берутся кадры из начала, середины и конца каждой сцены (видны стыки) и финальная карточка;
   кадры складываются в одну «контактную» картинку — один вызов Claude вместо десятка.
2. QC (app/ai/qc.py, check_final) смотрит ролик целиком: та же вещь и те же лица во всех сценах, костюмы и цвет
   на стыках, мусорный текст, верная финальная карточка.
3. Вердикт: pass (принято), warn (замечания) или critical. Критично — только вещь не как на товаре или лицо героя
   другое: такой ролик не публикуется (publish_and_report), пока владелец явно не скажет «вопреки QC».
Отчёт хранится в сценарии: script["final_qc"] = {verdict, summary, issues, override, checked}.
"""

import asyncio
import io
import logging
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from app.ai import qc
from app.services.broadcasts import utcnow
from app.services.music import media_duration
from app.services.reel_video import END_SECONDS, _font

logger = logging.getLogger(__name__)

# Брак, с которым ролик не публикуется без явного «вопреки QC»
CRITICAL_TYPES = ("garment", "face")
TYPE_LABELS = {"garment": "вещь", "face": "лицо", "costume": "костюмы", "color": "цвет", "text": "надписи",
               "end_card": "карточка", "other": "другое"}
VERDICT_LABELS = {"pass": "✅ принято", "warn": "⚠️ есть замечания", "critical": "⛔ критично",
                  "unknown": "❔ не удалось проверить"}
TILE_W, TILE_H, LABEL_H, COLUMNS = 216, 384, 28, 6
EDGE = 0.4  # кадр «начало/конец» сцены — столько секунд от стыка


def plan(durations: list[float]) -> list[tuple[str, float]]:
    """Какие кадры взять из готового ролика: начало, середина и конец каждой сцены и финальная карточка."""
    shots, start = [], 0.0
    for n, duration in enumerate(durations, 1):
        edge = min(EDGE, duration / 4)
        shots += [(f"сц.{n} нач", start + edge), (f"сц.{n} сер", start + duration / 2),
                  (f"сц.{n} кон", start + duration - edge)]
        start += duration
    shots.append(("карточка", start + END_SECONDS / 2))
    return shots


async def _still(video: Path, at: float) -> bytes | None:
    """Один кадр ролика (JPEG, по одной нити — сервер маленький)."""
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-ss", f"{at:.2f}", "-i", str(video), "-frames:v", "1",
        "-vf", f"scale={TILE_W}:{TILE_H}", "-f", "image2", "-c:v", "mjpeg", "-threads", "1", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await process.communicate()
    return out or None


def contact_sheet(stills: list[tuple[str, bytes]]) -> bytes:
    """Кадры ролика сеткой с подписями — одна картинка для QC."""
    rows = (len(stills) + COLUMNS - 1) // COLUMNS
    sheet = Image.new("RGB", (COLUMNS * TILE_W, rows * (TILE_H + LABEL_H)), "white")
    draw = ImageDraw.Draw(sheet)
    font = _font(18, "Bold")
    for i, (label, jpeg) in enumerate(stills):
        x, y = (i % COLUMNS) * TILE_W, (i // COLUMNS) * (TILE_H + LABEL_H)
        tile = Image.open(io.BytesIO(jpeg)).convert("RGB").resize((TILE_W, TILE_H))
        sheet.paste(tile, (x, y + LABEL_H))
        draw.text((x + 6, y + 4), label, fill="black", font=font)
    buffer = io.BytesIO()
    sheet.save(buffer, "JPEG", quality=85)
    return buffer.getvalue()


def aggregate(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Вердикт из ответа QC. Критично — только вещь и лицо (critical); остальное critical — замечание."""
    if raw is None:
        return {"verdict": "unknown", "summary": "финальный QC не ответил — проверьте ролик глазами", "issues": []}
    issues = [i for i in raw.get("issues") or [] if i.get("text")]
    critical = any(i.get("severity") == "critical" and i.get("type") in CRITICAL_TYPES for i in issues)
    verdict = "critical" if critical else ("warn" if issues else "pass")
    return {"verdict": verdict, "summary": raw.get("summary", ""), "issues": issues}


def blocking_reasons(script: dict[str, Any]) -> list[str]:
    """Почему ролик нельзя публиковать (пусто — можно): критичный брак финального QC без «вопреки QC»."""
    report = script.get("final_qc") or {}
    if report.get("verdict") != "critical" or report.get("override"):
        return []
    return [_issue_text(i) for i in report.get("issues") or []
            if i.get("severity") == "critical" and i.get("type") in CRITICAL_TYPES]


def _issue_text(issue: dict[str, Any]) -> str:
    where = f"сцена {issue['scene']}: " if issue.get("scene") else ""
    return f"{where}{TYPE_LABELS.get(issue.get('type', ''), issue.get('type', ''))} — {issue.get('text', '')}"


def text(script: dict[str, Any]) -> str:
    """Отчёт финального QC для владельца; пусто — ролик ещё не проверялся."""
    report = script.get("final_qc")
    if not report:
        return ""
    lines = [f"🎬 Финальный QC: {VERDICT_LABELS.get(report['verdict'], report['verdict'])}"
             + (" (опубликовать разрешено вопреки QC)" if report.get("override") else "")]
    if report.get("summary"):
        lines.append(report["summary"])
    lines += [f"{'⛔' if i.get('severity') == 'critical' else '•'} {_issue_text(i)}" for i in report.get("issues") or []]
    return "\n".join(lines)


async def review(video: Path, clips: list[Path], portraits: dict[str, bytes], product: bytes | None,
                 expected: str) -> dict[str, Any]:
    """Финальный QC готового ролика. Сбой проверки не ломает съёмку: вердикт unknown (не блокирует)."""
    try:
        durations = [await media_duration(c) for c in clips]
        stills = []
        for label, at in plan(durations):
            if still := await _still(video, at):
                stills.append((label, still))
        scenes = [s for s in stills if s[0] != "карточка"]
        card = next((jpeg for label, jpeg in stills if label == "карточка"), None)
        if not scenes or card is None:
            raise ValueError("не удалось вынуть кадры из ролика")
        raw = await qc.check_final(contact_sheet(scenes), card, portraits, product, expected)
    except (OSError, ValueError):
        logger.exception("Final QC could not read video %s", video)
        raw = None
    return {**aggregate(raw), "override": False, "checked": utcnow().isoformat(timespec="seconds")}
