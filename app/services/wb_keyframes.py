"""Ключевые кадры из настоящих фото Wildberries (задача #32): для товарных планов вещь не генерируется.

Рецепты с keyframe_source = "wb_photo" (показ товара, деталь, призыв) берут кадр прямо из фото карточки WB —
приведённым к 9:16 детерминированно, без модели картинок. Вещь не искажается, кадр бесплатный; видеомодель потом
только мягко оживляет его (камера, свет), а QC проверяет ролик.
"""

import io

from PIL import Image, ImageFilter

from app.services import shot_recipes

WIDTH, HEIGHT = 1080, 1920
# Деталь — фрагмент фото такой доли (по меньшей стороне) с центром на груди: фактура, молния, шов крупнее
DETAIL_ZOOM = 0.45
DETAIL_CENTER_Y = 0.40
BLUR = 36


def keyframe_source(scene: dict, script: dict | None = None) -> str:
    """Откуда кадр сцены: generated (модель картинок по референсам) или wb_photo (фото карточки WB).
    Фото WB берётся только если у товара есть «чистое» фото без надписей-инфографики (script["wb_photo"] —
    его номер в карточке): текст на кадре видеомодель исказила бы, а QC забраковал бы. Иначе кадр рисуется."""
    recipe = shot_recipes.REGISTRY.get(scene.get("recipe") or "")
    if recipe is None or recipe.keyframe_source != "wb_photo":
        return "generated"
    return "wb_photo" if script is None or script.get("wb_photo") else "generated"


def _cover(photo: Image.Image, width: int, height: int) -> Image.Image:
    scale = max(width / photo.width, height / photo.height)
    resized = photo.resize((round(photo.width * scale), round(photo.height * scale)), Image.LANCZOS)
    left, top = (resized.width - width) // 2, (resized.height - height) // 2
    return resized.crop((left, top, left + width, top + height))


def _fit(photo: Image.Image) -> Image.Image:
    """Фото целиком (надписи и вещь не обрезаются) на размытом фоне из него же — кадр 9:16."""
    canvas = _cover(photo, WIDTH, HEIGHT).filter(ImageFilter.GaussianBlur(BLUR))
    scale = min(WIDTH / photo.width, HEIGHT / photo.height)
    sharp = photo.resize((round(photo.width * scale), round(photo.height * scale)), Image.LANCZOS)
    canvas.paste(sharp, ((WIDTH - sharp.width) // 2, (HEIGHT - sharp.height) // 2))
    return canvas


def _detail(photo: Image.Image) -> Image.Image:
    """Фрагмент фото на уровне груди на весь кадр — крупный план фактуры, молнии, швов."""
    side = round(min(photo.width, photo.height) * DETAIL_ZOOM)
    left = (photo.width - side) // 2
    top = min(max(0, round(photo.height * DETAIL_CENTER_Y) - side // 2), photo.height - side)
    return _cover(photo.crop((left, top, left + side, top + side)), WIDTH, HEIGHT)


def compose(photo_jpeg: bytes, recipe_id: str) -> bytes:
    """Кадр 1080×1920 (JPEG) из фото WB по рецепту сцены."""
    photo = Image.open(io.BytesIO(photo_jpeg)).convert("RGB")
    frame = _detail(photo) if recipe_id == "detail_insert" else _fit(photo)
    buffer = io.BytesIO()
    frame.save(buffer, "JPEG", quality=92)
    return buffer.getvalue()
