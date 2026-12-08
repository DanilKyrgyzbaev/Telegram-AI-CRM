"""Публичные файлы без ключа API: фото товаров, картинки сторис и видео Reels для Instagram и сайта."""

from collections import OrderedDict

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import ChannelPost, Product
from app.services.reel_video import ReelError, reel_video
from app.services.story_image import story_image
from app.services.wb_images import product_photo

router = APIRouter()

# Instagram и сайт берут фото отсюда — не ходим каждый раз на WB. Ключ — (артикул, номер фото)
_photos: OrderedDict[tuple[int, int], bytes] = OrderedDict()
PHOTOS_LIMIT = 200
# Галерея на странице товара — не больше стольких фото
GALLERY_LIMIT = 8


async def _photo_response(article: int, number: int) -> Response:
    key = (article, number)
    if key not in _photos:
        photo = await product_photo(article, number)
        if photo is None:
            raise HTTPException(status_code=404)
        _photos[key] = photo
        if len(_photos) > PHOTOS_LIMIT:
            _photos.popitem(last=False)
    return Response(_photos[key], media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


@router.get("/media/products/{product_id}.jpg")
async def product_image(product_id: int, session: AsyncSession = Depends(get_session)) -> Response:
    """Главное фото товара: выбранное для сайта (без надписей), иначе первое фото карточки WB."""
    product = await session.get(Product, product_id)
    if product is None or not product.wb_article:
        raise HTTPException(status_code=404)
    return await _photo_response(product.wb_article, product.site_photo or 1)


@router.get("/media/products/{product_id}/{number}.jpg")
async def product_gallery_image(product_id: int, number: int, session: AsyncSession = Depends(get_session)) -> Response:
    """N-е фото карточки WB — для галереи на странице товара."""
    product = await session.get(Product, product_id)
    if product is None or not product.wb_article or not 1 <= number <= GALLERY_LIMIT:
        raise HTTPException(status_code=404)
    return await _photo_response(product.wb_article, number)


@router.get("/media/stories/{post_id}.jpg")
async def story_picture(post_id: int, session: AsyncSession = Depends(get_session)) -> Response:
    """Картинка сторис: Instagram скачивает её при публикации."""
    post = await session.get(ChannelPost, post_id)
    picture = await story_image(post) if post and post.kind == "story" else None
    if picture is None:
        raise HTTPException(status_code=404)
    return Response(picture, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


@router.get("/media/reels/{post_id}.mp4")
async def reel_file(post_id: int, session: AsyncSession = Depends(get_session)) -> FileResponse:
    """Видео Reels: Instagram скачивает его при публикации. Обычно уже собрано ботом, иначе соберётся сейчас."""
    post = await session.get(ChannelPost, post_id)
    if post is None or post.kind != "reel":
        raise HTTPException(status_code=404)
    try:
        path = await reel_video(post)
    except ReelError:
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "public, max-age=86400"})
