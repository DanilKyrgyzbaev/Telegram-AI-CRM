"""Детерминированный монтаж AI-студии (#50): текст и переходы ставит код, а не видеомодель.

План (plan) решает для каждой сцены, что поверх видео:
- субтитры реплики — нижняя треть, выше зоны подписи и кнопок Reels (Reels часто смотрят без звука);
- титр серии в первые секунды первой сцены («Название сериала · серия N» и название серии);
- плашка сверху — текст сцены (overlay) или оффер на сцене призыва рекламы;
- крючок A/B-варианта (script["hook"]) — крупная надпись первые секунды вместо титра серии (#35);
- короткие затемнения на стыках сцен и плавный звук — без резких щелчков.
Картинки текста рисует Pillow (прозрачные PNG на весь кадр), склейку делает series_video по одной сцене —
сервер с 1 ГБ памяти. Модель текст не рисует, поэтому он не искажается.
"""

import io
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageDraw

from app.ai.series import series_title
from app.services import shot_recipes
from app.services.reel_video import HEIGHT, WIDTH, _wrap
from app.services.story_image import _font

# Субтитры — над нижними ~25% кадра, которые в Reels закрывают подпись и кнопки
SUBTITLE_BOTTOM = 1420
SUBTITLE_MAX_WIDTH = 900
SUBTITLE_SIZE = 54
PLATE_TOP = 220
TITLE_SECONDS = 2.5  # сколько держится титр серии
FADE = 0.12  # затемнение на стыке сцен, с
AUDIO_FADE = 0.06
BOX = (0, 0, 0, 150)  # полупрозрачная плашка под текстом
PADDING = 24


@dataclass
class Segment:
    """Что поверх сцены n (1, 2, …)."""

    n: int
    subtitle: str = ""
    plate: str = ""
    title: tuple[str, str] | None = None
    hook: str = ""  # крючок A/B-варианта — вместо титра первые TITLE_SECONDS секунд
    fade_in: bool = True
    fade_out: bool = True

    @property
    def has_static(self) -> bool:
        return bool(self.subtitle or self.plate)


def plan(script: dict[str, Any]) -> list[Segment]:
    """План монтажа по сценарию: субтитры (если не выключены), титр серии, плашки и стыки."""
    subtitles = script.get("subtitles", True) is not False
    segments = []
    for i, scene in enumerate(script.get("scenes") or []):
        recipe = shot_recipes.REGISTRY.get(scene.get("recipe") or "")
        plate = (scene.get("overlay") or "").strip()
        if not plate and recipe is not None and recipe.overlay:
            plate = str(script.get("offer") or "").strip()
        title = None
        if i == 0 and script.get("number") and script.get("format", "series") == "series":
            title = (f"«{series_title(script)}» · серия {script['number']}", str(script.get("title") or ""))
        hook = str(script.get("hook") or "").strip()[:60] if i == 0 else ""
        segments.append(Segment(n=i + 1, subtitle=(scene.get("line") or "").strip() if subtitles else "",
                                plate=plate[:60], title=None if hook else title, hook=hook, fade_in=i > 0,
                                fade_out=True))
    return segments


def _boxed_lines(draw: ImageDraw.ImageDraw, lines: list[str], font, top: int | None = None,
                 bottom: int | None = None) -> None:
    """Строки по центру кадра на полупрозрачной плашке: от top вниз или до bottom вверх."""
    boxes = [draw.textbbox((0, 0), line, font=font) for line in lines]
    line_h = max(b[3] - b[1] for b in boxes) + 10
    height = line_h * len(lines) + 2 * PADDING
    width = max(b[2] - b[0] for b in boxes) + 2 * PADDING
    y0 = top if top is not None else bottom - height
    x0 = (WIDTH - width) // 2
    draw.rounded_rectangle((x0, y0, x0 + width, y0 + height), radius=24, fill=BOX)
    y = y0 + PADDING
    for line, (left, top_, right, _) in zip(lines, boxes):
        draw.text(((WIDTH - (right - left)) / 2 - left, y - top_), line, font=font, fill="white")
        y += line_h


def _png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def static_overlay(segment: Segment) -> bytes | None:
    """Прозрачный PNG на весь кадр: субтитры снизу и плашка сверху. None — сцене текст не нужен."""
    if not segment.has_static:
        return None
    layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    if segment.subtitle:
        font = _font(SUBTITLE_SIZE, "Bold")
        _boxed_lines(draw, _wrap(draw, segment.subtitle, font, SUBTITLE_MAX_WIDTH)[:3], font, bottom=SUBTITLE_BOTTOM)
    if segment.plate:
        font = _font(62, "Bold")
        _boxed_lines(draw, _wrap(draw, segment.plate, font, SUBTITLE_MAX_WIDTH)[:2], font, top=PLATE_TOP)
    return _png(layer)


def title_overlay(segment: Segment) -> bytes | None:
    """Титр серии или крючок A/B-варианта сверху — показывается первые TITLE_SECONDS секунд первой сцены."""
    if not segment.title and not segment.hook:
        return None
    layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    if segment.hook:
        # Крючок — крупно: он должен остановить ленту в первые секунды
        font = _font(74, "Bold")
        _boxed_lines(draw, _wrap(draw, segment.hook, font, SUBTITLE_MAX_WIDTH)[:3], font, top=PLATE_TOP + 80)
    else:
        series, title = segment.title
        _boxed_lines(draw, [series] + ([f"«{title}»"] if title else []), _font(48, "Bold"), top=PLATE_TOP)
    return _png(layer)
