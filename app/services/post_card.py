"""Фирменная карточка 1080×1350 для поста в Instagram, когда у поста нет товара с фото.

Instagram не публикует пост без картинки: вместо фото товара — логотип и первая фраза поста.
"""

import html
import io
import re
import textwrap

from PIL import Image, ImageDraw

from app.models import ChannelPost
from app.services.story_image import ACCENT, CREAM, INK, LOGO, MUTED, _font

WIDTH, HEIGHT = 1080, 1350
# Эмодзи и прочих символов нет в шрифте — вместо них были бы пустые квадраты
_NOT_IN_FONT = re.compile(r"[^\w\s.,:;!?«»\"'()%№+\-–—…/]")
HEADLINE_LIMIT = 140

_cache: dict[tuple[int, str], bytes] = {}


def headline(text: str) -> str:
    """Первая фраза поста без HTML и эмодзи."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", text))
    first = next((line for line in plain.splitlines() if line.strip()), "")
    first = re.sub(r"\s+", " ", _NOT_IN_FONT.sub("", first)).strip()
    if len(first) > HEADLINE_LIMIT:
        first = first[:HEADLINE_LIMIT].rsplit(" ", 1)[0] + "…"
    return first


def _lines(draw: ImageDraw.ImageDraw, y: int, lines: list[str], font, fill, spacing: int) -> int:
    for line in lines:
        left, top, right, bottom = draw.textbbox((0, 0), line, font=font)
        draw.text(((WIDTH - (right - left)) / 2 - left, y - top), line, font=font, fill=fill)
        y += bottom - top + spacing
    return y


def compose(title: str) -> bytes:
    canvas = Image.new("RGB", (WIDTH, HEIGHT), CREAM)
    draw = ImageDraw.Draw(canvas)

    logo = Image.open(LOGO)
    logo_width = 300
    logo = logo.resize((logo_width, logo.height * logo_width // logo.width), Image.LANCZOS)
    canvas.paste(logo, ((WIDTH - logo_width) // 2, 110), logo)

    # Чем длиннее фраза, тем мельче шрифт — чтобы влезла в 5–6 строк
    size, width = (84, 18) if len(title) <= 50 else (68, 22) if len(title) <= 90 else (56, 27)
    font = _font(size, "Bold")
    lines = textwrap.wrap(title, width) or [""]
    block = sum(draw.textbbox((0, 0), line, font=font)[3] - draw.textbbox((0, 0), line, font=font)[1] + 18
                for line in lines)
    y = (HEIGHT - block) // 2
    draw.rounded_rectangle(((WIDTH - 90) // 2, y - 70, (WIDTH + 90) // 2, y - 62), radius=4, fill=ACCENT)
    _lines(draw, y, lines, font, INK, 18)

    _lines(draw, HEIGHT - 150, ["moodelle.store · Wildberries"], _font(36, "SemiBold"), MUTED, 0)

    buffer = io.BytesIO()
    canvas.save(buffer, "JPEG", quality=90)
    return buffer.getvalue()


def post_card(post: ChannelPost) -> bytes | None:
    """JPEG карточки или None, если в посте нет текста."""
    title = headline(post.text or "")
    if not title:
        return None
    key = (post.id, title)
    if key not in _cache:
        _cache[key] = compose(title)
    return _cache[key]
