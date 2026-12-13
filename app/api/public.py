"""Публичные файлы без ключа API: фото товаров, картинки сторис и видео Reels для Instagram и сайта."""

import io
from collections import OrderedDict

from fastapi import APIRouter, Depends, HTTPException, Path, Response
from fastapi.responses import FileResponse
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.series import parse_script
from app.db import get_session
from app.models import ChannelPost, Product, StudioActor, StudioTrack
from app.services.post_card import post_card
from app.services.reel_video import ReelError, reel_video
from app.services import ab_variants
from app.services.references import garments_dir
from app.services.series_video import episode_path, frame_path, parts_dir, variant_path
from app.services.music import music_file
from app.services.studio import portrait_path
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


# Фото для сайта: уменьшенное и в WebP — в 3–4 раза легче JPEG с WB, страница открывается быстрее
SITE_PHOTO_WIDTH = 900
_webp: OrderedDict[tuple[int, int], bytes] = OrderedDict()


async def _webp_response(article: int, number: int) -> Response:
    key = (article, number)
    if key not in _webp:
        jpeg = (await _photo_response(article, number)).body
        image = Image.open(io.BytesIO(jpeg)).convert("RGB")
        if image.width > SITE_PHOTO_WIDTH:
            image = image.resize((SITE_PHOTO_WIDTH, image.height * SITE_PHOTO_WIDTH // image.width), Image.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, "WEBP", quality=80, method=4)
        _webp[key] = buffer.getvalue()
        if len(_webp) > PHOTOS_LIMIT:
            _webp.popitem(last=False)
    return Response(_webp[key], media_type="image/webp", headers={"Cache-Control": "public, max-age=604800"})


@router.get("/media/products/{product_id}.webp")
async def product_image_webp(product_id: int, session: AsyncSession = Depends(get_session)) -> Response:
    product = await session.get(Product, product_id)
    if product is None or not product.wb_article:
        raise HTTPException(status_code=404)
    return await _webp_response(product.wb_article, product.site_photo or 1)


@router.get("/media/products/{product_id}/{number}.webp")
async def product_gallery_webp(product_id: int, number: int, session: AsyncSession = Depends(get_session)) -> Response:
    product = await session.get(Product, product_id)
    if product is None or not product.wb_article or not 1 <= number <= GALLERY_LIMIT:
        raise HTTPException(status_code=404)
    return await _webp_response(product.wb_article, number)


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


@router.get("/media/posts/{post_id}.jpg")
async def post_picture(post_id: int, session: AsyncSession = Depends(get_session)) -> Response:
    """Фирменная карточка поста без товара: Instagram скачивает её при публикации."""
    post = await session.get(ChannelPost, post_id)
    picture = post_card(post) if post and post.kind == "post" and post.product_id is None else None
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


@router.get("/media/episodes/{post_id}.mp4")
async def episode_file(post_id: int, session: AsyncSession = Depends(get_session)) -> FileResponse:
    """Видео серии AI-сериала: Instagram скачивает его при публикации. Здесь не снимается — только готовое."""
    post = await session.get(ChannelPost, post_id)
    path = episode_path(post) if post and post.kind in ("episode", "ad") else None
    if path is None or not path.exists():
        raise HTTPException(status_code=404)
    # Серию могут переснять под тем же адресом — долго не кэшируем
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "public, max-age=300"})


@router.get("/media/episodes/{post_id}/variant/{letter}.mp4")
async def episode_variant_file(post_id: int, letter: str, session: AsyncSession = Depends(get_session)) -> FileResponse:
    """A/B-вариант ролика (#35): Instagram скачивает выбранный, админ смотрит все. Путь строится только из
    постоянной буквы (A, B, C) варианта, который есть в сценарии в базе, — не из адреса запроса."""
    post = await session.get(ChannelPost, post_id)
    path = None
    if post is not None and post.kind in ("episode", "ad") and post.script:
        script = parse_script(post)
        known = next((v for v in ab_variants.LETTERS if v == letter and ab_variants.get(script, v)), None)
        path = variant_path(post, known) if known else None
    if path is None or not path.exists():
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "public, max-age=300"})


@router.get("/media/cast/{slug}.jpg")
async def cast_portrait(slug: str = Path(pattern=r"^[a-z0-9_]{1,32}$"),
                        session: AsyncSession = Depends(get_session)) -> FileResponse:
    """Портрет актёра AI-студии (вкладка AI Studio в админке). Адрес меняется вместе с портретом (?v=).
    Путь к файлу строится только из slug актёра из базы, не из адреса запроса."""
    actor = await session.scalar(select(StudioActor).where(StudioActor.slug == slug))
    path = portrait_path(actor.slug) if actor else None
    if path is None:
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


@router.get("/media/music/{track_id}.mp3")
async def music_track(track_id: int, session: AsyncSession = Depends(get_session)) -> FileResponse:
    """Трек музыкальной библиотеки AI-студии — для прослушивания во вкладке AI Studio.
    Путь к файлу строится только из номера трека из базы, не из адреса запроса."""
    track = await session.get(StudioTrack, track_id)
    path = music_file(track.id) if track else None
    if path is None:
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type="audio/mpeg", headers={"Cache-Control": "public, max-age=86400"})


@router.get("/media/episodes/{post_id}/sheets/{key}.jpg")
async def episode_sheet(post_id: int, key: str = Path(pattern=r"^[0-9a-f]{12}$"),
                        session: AsyncSession = Depends(get_session)) -> FileResponse:
    """Лист персонажа серии (#59) — для просмотра во вкладке AI Studio."""
    post = await session.get(ChannelPost, post_id)
    if post is None or post.kind not in ("episode", "ad"):
        raise HTTPException(status_code=404)
    # Файл берём из списка листов в папке серии, а не собираем путь из адреса запроса
    wanted = f"sheet-{key}.jpg"
    path = next((p for p in parts_dir(post).glob("sheet-*.jpg") if p.name == wanted), None)
    if path is None:
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})


@router.get("/media/garments/{key}.jpg")
async def garment_reference(key: str = Path(pattern=r"^[0-9a-f]{12}$")) -> FileResponse:
    """Образец вещи без модели (#60) — для просмотра во вкладке AI Studio. Файл — из списка папки образцов."""
    wanted = f"{key}.jpg"
    folder = garments_dir()
    path = next((p for p in folder.glob("*.jpg") if p.name == wanted), None) if folder.exists() else None
    if path is None:
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})


@router.get("/media/episodes/{post_id}/frames/{key}.jpg")
async def episode_frame(post_id: int, key: str = Path(pattern=r"^[0-9a-f]{12}$"),
                        session: AsyncSession = Depends(get_session)) -> FileResponse:
    """Ключевой кадр раскадровки серии — для одобрения во вкладке AI Studio."""
    post = await session.get(ChannelPost, post_id)
    if post is None or post.kind not in ("episode", "ad"):
        raise HTTPException(status_code=404)
    # Файл берём из списка кадров в папке серии, а не собираем путь из адреса запроса
    wanted = f"frame-{key}.jpg"
    path = next((p for p in frame_path(post, "0" * 12).parent.glob("frame-*.jpg") if p.name == wanted), None)
    if path is None:
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})
