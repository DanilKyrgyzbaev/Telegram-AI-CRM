"""Reels 9:16 из фото товара с WB: плавный проезд камеры по фото, плашки с текстом от AI, финал с ценой.

Кадры рисует Pillow (кириллица, логотип, плашки), движение и склейку делает ffmpeg — бесплатно, на своём сервере.
Готовое видео лежит в MEDIA_DIR: его показывает бот (черновик админу, пост в канале) и скачивает Instagram.
"""

import asyncio
import hashlib
import io
import logging
import os
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

from app.config import get_settings
from app.models import ChannelPost
from app.services.story_image import CREAM, INK, LOGO, MUTED, WHITE, _centered_lines, _font, _price
from app.services.wb_images import product_photos

logger = logging.getLogger(__name__)

WIDTH, HEIGHT = 1080, 1920
FPS = 30
# Фото чуть больше кадра — камера медленно проезжает по нему сверху вниз (или снизу вверх)
OVERSCAN = 1.15
SLIDE_SECONDS = 3.2
END_SECONDS = 3.0
FADE_SECONDS = 0.4
# Сколько фото товара и плашек с текстом в ролике
SLIDES = 3
# Плашка — над нижней зоной Reels, где Instagram показывает подпись и кнопки
PLATE_CENTER_Y = 1250
PLATE_MAX_TEXT_WIDTH = 880
LOGO_LIGHT = LOGO.with_name("logo-light.png")
ACCENT = "#8a2bb0"
# На 1 vCPU ffmpeg занимает весь процессор — собираем не больше одного ролика за раз
_render_lock = asyncio.Lock()


class ReelError(Exception):
    pass


def parse_reel(text: str) -> tuple[list[str], str]:
    """Текст Reels: первые строки — плашки на видео, после пустой строки — подпись к посту."""
    head, _, caption = text.strip().partition("\n\n")
    plates = [line.strip() for line in head.splitlines() if line.strip()]
    return plates[:SLIDES], caption.strip()


def reels_dir() -> Path:
    path = Path(get_settings().media_dir) / "reels"
    path.mkdir(parents=True, exist_ok=True)
    return path


def video_path(post: ChannelPost) -> Path:
    """Файл ролика для текущего текста: поправили плашки — получится новый файл."""
    digest = hashlib.sha1(f"{post.product_id}\n{post.text}".encode()).hexdigest()[:10]
    return reels_dir() / f"{post.id}-{digest}.mp4"


def _cover(photo: Image.Image, width: int, height: int) -> Image.Image:
    """Фото на весь кадр: масштабируем по большей стороне и обрезаем лишнее по центру."""
    scale = max(width / photo.width, height / photo.height)
    resized = photo.resize((round(photo.width * scale), round(photo.height * scale)), Image.LANCZOS)
    left, top = (resized.width - width) // 2, (resized.height - height) // 2
    return resized.crop((left, top, left + width, top + height))


def _background(photo_jpeg: bytes) -> Image.Image:
    """Фото целиком по ширине кадра (надписи-инфографика WB не обрезаются), сверху и снизу — оно же размытое."""
    photo = Image.open(io.BytesIO(photo_jpeg)).convert("RGB")
    width, height = round(WIDTH * OVERSCAN), round(HEIGHT * OVERSCAN)
    canvas = _cover(photo, width, height).filter(ImageFilter.GaussianBlur(40))
    canvas = Image.blend(canvas, Image.new("RGB", canvas.size, INK), 0.25)
    sharp = photo.resize((width, photo.height * width // photo.width), Image.LANCZOS)
    if sharp.height > height:
        sharp = _cover(sharp, width, height)
    canvas.paste(sharp, (0, (height - sharp.height) // 2))
    return canvas


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> list[str]:
    """Переносит текст по словам так, чтобы каждая строка влезала в max_width пикселей."""
    lines: list[str] = []
    for word in text.split():
        candidate = f"{lines[-1]} {word}" if lines else word
        if lines and draw.textlength(candidate, font=font) <= max_width:
            lines[-1] = candidate
        else:
            lines.append(word)
    return lines


def _overlay(plate: str) -> Image.Image:
    """Прозрачный слой поверх фото: логотип сверху, тень для читаемости и плашка с текстом."""
    layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    # Мягкое затемнение сверху — светлый логотип читается на любом фото
    shade = Image.new("L", (1, 360))
    shade.putdata([round(110 * (1 - y / 360)) for y in range(360)])
    layer.paste((0, 0, 0, 255), (0, 0, WIDTH, 360), shade.resize((WIDTH, 360)))

    logo = Image.open(LOGO_LIGHT)
    logo_width = 300
    logo = logo.resize((logo_width, logo.height * logo_width // logo.width), Image.LANCZOS)
    layer.alpha_composite(logo, ((WIDTH - logo_width) // 2, 110))

    draw = ImageDraw.Draw(layer)
    font = _font(68, "ExtraBold")
    lines = _wrap(draw, plate, font, PLATE_MAX_TEXT_WIDTH)
    boxes = [draw.textbbox((0, 0), line, font=font) for line in lines]
    line_height = max(bottom - top for _, top, _, bottom in boxes) + 14
    text_width = max(right - left for left, _, right, _ in boxes)
    pad_x, pad_y = 48, 36
    plate_w, plate_h = text_width + 2 * pad_x, line_height * len(lines) - 14 + 2 * pad_y
    x0, y0 = (WIDTH - plate_w) // 2, PLATE_CENTER_Y - plate_h // 2
    plate_layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    ImageDraw.Draw(plate_layer).rounded_rectangle(
        (x0, y0, x0 + plate_w, y0 + plate_h), radius=36, fill=(29, 26, 23, 215)
    )
    layer.alpha_composite(plate_layer)
    _centered_lines(draw, y0 + pad_y, lines, font, CREAM, 14)
    return layer


def _end_card(photo_jpeg: bytes, name: str, price, article: int, offer: str = "") -> Image.Image:
    """Финальный кадр: размытое фото, карточка с названием, ценой и где купить. offer — призыв рекламного ролика
    (над карточкой), его пишет сценарист; цену и артикул всегда ставит код — не модель."""
    photo = Image.open(io.BytesIO(photo_jpeg)).convert("RGB")
    canvas = _cover(photo, WIDTH, HEIGHT).filter(ImageFilter.GaussianBlur(28))
    canvas = Image.blend(canvas, Image.new("RGB", canvas.size, INK), 0.45).convert("RGBA")

    card = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    card_x0, card_y0, card_x1, card_y1 = 90, 520, WIDTH - 90, 1440
    ImageDraw.Draw(card).rounded_rectangle((card_x0, card_y0, card_x1, card_y1), radius=48, fill=CREAM)
    canvas.alpha_composite(card)
    if offer:
        offer_font = _font(60, "Bold")
        offer_draw = ImageDraw.Draw(canvas)
        _centered_lines(offer_draw, card_y0 - 200, _wrap(offer_draw, offer, offer_font, WIDTH - 160)[:2], offer_font,
                        WHITE, 10)

    logo = Image.open(LOGO)
    logo_width = 340
    logo = logo.resize((logo_width, logo.height * logo_width // logo.width), Image.LANCZOS)
    canvas.alpha_composite(logo, ((WIDTH - logo_width) // 2, card_y0 + 70))

    draw = ImageDraw.Draw(canvas)
    title_font = _font(58, "Bold")
    y = card_y0 + 70 + logo.height + 60
    y = _centered_lines(draw, y, _wrap(draw, name, title_font, card_x1 - card_x0 - 120)[:3], title_font, INK, 12) + 40

    price_font = _font(64, "Bold")
    text = _price(price)
    left, top, right, bottom = draw.textbbox((0, 0), text, font=price_font)
    pill_w, pill_h = right - left + 96, bottom - top + 48
    pill_x = (WIDTH - pill_w) // 2
    draw.rounded_rectangle((pill_x, y, pill_x + pill_w, y + pill_h), radius=pill_h // 2, fill=ACCENT)
    draw.text((pill_x + 48 - left, y + 24 - top), text, font=price_font, fill=WHITE)
    y += pill_h + 50

    y = _centered_lines(draw, y, ["Ищите на Wildberries"], _font(44, "Bold"), INK, 10)
    _centered_lines(draw, y + 6, [f"Артикул {article}"], _font(38, "Medium"), MUTED, 0)
    return canvas.convert("RGB")


def _ffmpeg_args(folder: Path, slides: int, output: Path) -> list[str]:
    args = ["ffmpeg", "-y", "-loglevel", "error"]
    for i in range(slides):
        args += ["-loop", "1", "-t", str(SLIDE_SECONDS), "-i", str(folder / f"bg{i}.jpg")]
        args += ["-loop", "1", "-t", str(SLIDE_SECONDS), "-i", str(folder / f"text{i}.png")]
    args += ["-loop", "1", "-t", str(END_SECONDS), "-i", str(folder / "end.jpg")]
    total = slides * SLIDE_SECONDS + END_SECONDS - slides * FADE_SECONDS
    # Беззвучная дорожка: у Reels и видео в Telegram должна быть аудиодорожка; музыку добавляют в Instagram
    args += ["-f", "lavfi", "-t", f"{total:.2f}", "-i", "anullsrc=r=48000:cl=stereo"]

    filters = []
    for i in range(slides):
        # Чётные кадры камера проезжает сверху вниз, нечётные — снизу вверх
        progress = f"t/{SLIDE_SECONDS}" if i % 2 == 0 else f"(1-t/{SLIDE_SECONDS})"
        filters.append(
            f"[{2 * i}:v]crop={WIDTH}:{HEIGHT}:(iw-ow)/2:(ih-oh)*{progress},setsar=1,fps={FPS}[bg{i}]"
        )
        filters.append(f"[{2 * i + 1}:v]format=rgba,fade=t=in:st=0.25:d=0.45:alpha=1[tx{i}]")
        filters.append(f"[bg{i}][tx{i}]overlay=0:0:shortest=1,format=yuv420p[s{i}]")
    filters.append(f"[{2 * slides}:v]setsar=1,fps={FPS},format=yuv420p[s{slides}]")

    previous, offset = "s0", 0.0
    for i in range(1, slides + 1):
        offset += SLIDE_SECONDS - FADE_SECONDS
        label = "v" if i == slides else f"x{i}"
        filters.append(f"[{previous}][s{i}]xfade=transition=fade:duration={FADE_SECONDS}:offset={offset:.2f}[{label}]")
        previous = label

    args += [
        "-filter_complex", ";".join(filters), "-map", "[v]", "-map", f"{2 * slides + 1}:a",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p", "-r", str(FPS),
        "-c:a", "aac", "-b:a", "128k", "-shortest", "-movflags", "+faststart", "-f", "mp4", str(output),
    ]
    return args


async def _render(post: ChannelPost, output: Path) -> None:
    product = post.product
    plates, _ = parse_reel(post.text)
    if not plates:
        raise ReelError("Нет текста для плашек")
    photos = await product_photos(product.wb_article, SLIDES)
    if not photos:
        raise ReelError("Не удалось скачать фото товара с Wildberries")
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for i, plate in enumerate(plates):
            # Фото меньше, чем плашек, — повторяем по кругу
            _background(photos[i % len(photos)]).save(folder / f"bg{i}.jpg", quality=92)
            _overlay(plate).save(folder / f"text{i}.png")
        _end_card(photos[0], product.name, product.price, product.wb_article).save(folder / "end.jpg", quality=92)

        # Своё имя у каждого процесса: бот и сайт могут собирать один ролик одновременно
        partial = output.with_name(f"{output.name}.{os.getpid()}.part")
        process = await asyncio.create_subprocess_exec(
            *_ffmpeg_args(folder, len(plates), partial),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate()
        if process.returncode != 0:
            partial.unlink(missing_ok=True)
            logger.error("ffmpeg failed for reel %s: %s", post.id, stderr.decode(errors="replace")[-2000:])
            raise ReelError("ffmpeg не смог собрать видео")
        # Переименование атомарно: Instagram и бот не увидят недописанный файл
        partial.rename(output)


async def reel_video(post: ChannelPost) -> Path:
    """Готовый MP4 для Reels (собирает, если ещё нет). ReelError — собрать не получилось."""
    if post.product is None or not post.product.wb_article:
        raise ReelError("У Reels нет товара с артикулом WB")
    output = video_path(post)
    if output.exists():
        return output
    async with _render_lock:
        # Пока ждали очереди, этот же ролик мог собрать другой запрос
        if not output.exists():
            for old in reels_dir().glob(f"{post.id}-*.mp4"):
                old.unlink(missing_ok=True)
            await _render(post, output)
    return output
