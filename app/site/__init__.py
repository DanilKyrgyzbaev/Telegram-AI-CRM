"""Публичный сайт-каталог магазина: карточки товаров с кнопками на Wildberries."""

import io
import logging
from datetime import timedelta
from pathlib import Path

import segno
from PIL import Image
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.utils.web_app import safe_parse_webapp_init_data

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import Select, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import manager
from app.bot.keyboards import height_keyboard
from app.config import get_settings
from app.db import SessionLocal, get_session
from app.models import CategoryText, Product, Subscriber
from app.services.broadcasts import utcnow
from app.services.clients import get_or_create_client
from app.services.promo import current_promo, format_expires
from app.services.qr import APP_START_PARAM, ASK_START_PREFIX, SIZE_START_PREFIX, bot_username

logger = logging.getLogger(__name__)

router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
STATIC = Path(__file__).parent / "static"
# Картинки бренда из корня сайта: логотип (тёмный и светлый — для тёмного меню админки), значок вкладки,
# иконка для iPhone, QR Instagram для подвала (вырезан из brand/instagram_qr_code.jpg)
BRAND_FILES = ("logo.png", "logo-light.png", "favicon.png", "apple-touch-icon.png", "instagram-qr.png")
QR_COLOR = "#1d1a17"
# Метка кампании для ссылки на бота: клиенты с сайта видны в CRM с источником «site»
BOT_START_PARAM = "site"
SIMILAR_LIMIT = 4
# Сколько товаров в ленте «Хиты» на главной
FEATURED_LIMIT = 8
# Информационные страницы: адрес → (шаблон, заголовок)
INFO_PAGES = {
    "about": ("info/about.html", "О бренде"),
    "delivery": ("info/delivery.html", "Доставка и оплата"),
    "returns": ("info/returns.html", "Обмен и возврат"),
    "sizes": ("info/sizes.html", "Таблица размеров"),
    "contacts": ("info/contacts.html", "Контакты"),
}
# Подпись Telegram у данных Mini App старше суток не принимаем — защита от повторного использования
INIT_DATA_MAX_AGE = timedelta(days=1)
# Дата текущей редакции политики конфиденциальности — менять при правке текста
PRIVACY_UPDATED = "8 декабря 2026 г."


def _price(value) -> str:
    return f"{int(value):,}".replace(",", " ") + " ₽"


templates.env.filters["price"] = _price

# Транслитерация для адресов категорий: «Худи и свитшоты» → /catalog/hudi-i-svitshoty
_TRANSLIT = dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u", "f",
     "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"],
))


def slugify(text: str) -> str:
    latin = "".join(_TRANSLIT.get(ch, ch) for ch in text.lower())
    return "-".join(filter(None, "".join(ch if ch.isascii() and ch.isalnum() else " " for ch in latin).split()))


def _photo(product: Product, number: int | None = None) -> str:
    """Адрес лёгкого WebP-фото товара для сайта; номер — для галереи. ?v — чтобы браузер обновил смененное фото."""
    if number is not None:
        return f"/media/products/{product.id}/{number}.webp"
    return f"/media/products/{product.id}.webp?v={product.site_photo}"


templates.env.filters["slug"] = slugify
templates.env.filters["photo"] = _photo


async def _bot_url() -> str | None:
    # Ссылка на бота не должна ронять сайт, если Telegram недоступен
    try:
        return f"https://t.me/{await bot_username()}?start={BOT_START_PARAM}"
    except Exception:
        logger.exception("Не удалось узнать username бота")
        return None


async def _context(request: Request, **extra) -> dict:
    settings = get_settings()
    async with SessionLocal() as session:
        categories = sorted(filter(None, await session.scalars(
            select(Product.category).where(Product.is_active).distinct()
        )))
        promo = await current_promo(session)
        # Фото во всплывающем окне подписки — товар с выбранным «чистым» фото
        modal_product = await session.scalar(
            select(Product).where(Product.is_active, Product.wb_article.is_not(None))
            .order_by(Product.site_photo_clean.desc(), Product.id).limit(1)
        )
    return {
        "modal_product": modal_product,
        # Категории — для меню и подвала на всех страницах; промокод — для окна подписки
        "nav_categories": categories,
        "promo": promo,
        "request": request,
        "shop": settings.shop_name or "Магазин",
        "shop_url": settings.shop_url,
        "channel_url": settings.channel_url,
        "instagram_url": settings.instagram_url,
        "whatsapp_url": settings.whatsapp_url,
        "whatsapp_number": settings.whatsapp_number,
        "owner": settings.shop_legal_name or settings.shop_name or "Магазин",
        "contact_email": settings.contact_email,
        "bot_url": await _bot_url(),
        # Для поисковиков: полный адрес сайта (canonical, микроразметка) и коды подтверждения владения
        "site_url": settings.site_url or str(request.base_url).rstrip("/"),
        "google_verification": settings.google_site_verification,
        "yandex_verification": settings.yandex_verification,
        **extra,
    }


def _active() -> Select:
    return select(Product).where(Product.is_active).order_by(Product.category, Product.name)


def _showcase_order(products: list[Product]) -> list[Product]:
    """Для витрины: сначала товары с фото без надписей — они выглядят лучше на первом экране."""
    return sorted(products, key=lambda p: (not p.site_photo_clean, p.site_photo == 0, p.id))


@router.get("/catalog/{slug}", response_class=HTMLResponse)
async def category_page(request: Request, slug: str, session: AsyncSession = Depends(get_session)) -> HTMLResponse:
    """Страница категории — сетка товаров, текст о категории и разметка для поисковиков."""
    products = list(await session.scalars(_active()))
    categories = sorted({p.category for p in products if p.category})
    current = next((c for c in categories if slugify(c) == slug), None)
    if current is None:
        raise HTTPException(status_code=404)
    info = await session.get(CategoryText, current)
    return templates.TemplateResponse(
        request, "catalog.html",
        await _context(request, products=[p for p in products if p.category == current],
                       categories=categories, current=current, info=info),
    )


@router.get("/", response_class=HTMLResponse)
async def catalog(
    request: Request, category: str | None = None, session: AsyncSession = Depends(get_session)
) -> Response:
    if category:
        # Старые ссылки вида /?category=Брюки — навсегда переадресуем на /catalog/bryuki. Адрес берём только
        # из категорий в базе (не из запроса): неизвестная категория ведёт на главную
        wanted = slugify(category)
        known = {slugify(c) for c in await session.scalars(select(Product.category).distinct()) if c}
        target = next((f"/catalog/{slug}" for slug in known if slug == wanted), "/")
        return RedirectResponse(target, status_code=301)
    products = list(await session.scalars(_active()))
    categories = sorted({p.category for p in products if p.category})
    showcase = _showcase_order(products)
    # Обложка категории — первый товар с «чистым» фото
    covers = {}
    for p in showcase:
        if p.category and p.wb_article:
            covers.setdefault(p.category, p)
    counts = {c: sum(1 for p in products if p.category == c) for c in categories}
    # Хиты — по одному-два товара из каждой категории по очереди, чтобы лента была разнообразной
    by_category = [[p for p in showcase if p.category == c] for c in categories]
    featured = [group[i] for i in range(FEATURED_LIMIT) for group in by_category if i < len(group)][:FEATURED_LIMIT]
    look = next((p for p in showcase if p.category and "костюм" in p.category.lower()), showcase[0] if showcase else None)
    return templates.TemplateResponse(
        request, "home.html",
        await _context(
            request, products=products, categories=categories, covers=covers, counts=counts,
            featured=featured, hero=showcase[:2], look=look,
        ),
    )


def _info_page(page: str):
    template, title = INFO_PAGES[page]

    async def serve(request: Request, session: AsyncSession = Depends(get_session)) -> HTMLResponse:
        extra = {"page_title": title}
        if page == "sizes":
            # Таблица размеров каждой категории — с карточки WB первого товара, где она есть
            products = list(await session.scalars(_active().where(Product.size_chart != "")))
            charts: dict[str, Product] = {}
            for p in products:
                charts.setdefault(p.category or "Другое", p)
            extra["charts"] = {c: _size_rows(p.size_chart) for c, p in sorted(charts.items())}
        return templates.TemplateResponse(request, template, await _context(request, **extra))

    return serve


for _page in INFO_PAGES:
    router.add_api_route(f"/{_page}", _info_page(_page), methods=["GET"], response_class=HTMLResponse,
                         include_in_schema=False)


def _size_rows(size_chart: str) -> tuple[list[str], list[list[str]]]:
    """«S: RU 46-48, Обхват талии 78-86 см» → заголовки и строки таблицы."""
    header: list[str] = ["Размер"]
    rows = []
    for line in size_chart.splitlines():
        size, _, rest = line.partition(":")
        cells = [size.strip()]
        for part in filter(None, (x.strip() for x in rest.split(","))):
            name, _, value = part.rpartition(" ")
            if not name:
                name, value = part, ""
            if name not in header:
                header.append(name)
            cells.append(value)
        rows.append(cells)
    width = len(header)
    return header, [row + [""] * (width - len(row)) for row in rows]


class Subscription(BaseModel):
    email: str = Field(max_length=255, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    gender: str = "none"
    consent: bool


@router.post("/subscribe", include_in_schema=False)
async def subscribe(data: Subscription, session: AsyncSession = Depends(get_session)) -> dict:
    """Подписка из формы на сайте. В ответ — действующий промокод WB, если он есть."""
    if not data.consent:
        raise HTTPException(status_code=400, detail="Нужно согласие на обработку данных")
    gender = data.gender if data.gender in ("female", "male") else "none"
    # Повторная подписка того же email — не ошибка, просто снова показываем промокод
    await session.execute(
        insert(Subscriber).values(email=data.email.strip().lower(), gender=gender).on_conflict_do_nothing()
    )
    await session.commit()
    promo = await current_promo(session)
    if promo is None:
        return {"ok": True}
    return {"ok": True, "code": promo.code, "percent": promo.percent, "expires": format_expires(promo)}


@router.get("/product/{product_id}", response_class=HTMLResponse)
async def product_page(
    request: Request, product_id: int, session: AsyncSession = Depends(get_session)
) -> HTMLResponse:
    product = await session.get(Product, product_id)
    if product is None or not product.is_active:
        raise HTTPException(status_code=404)
    similar = list(
        await session.scalars(
            _active().where(Product.category == product.category, Product.id != product.id).limit(SIMILAR_LIMIT)
        )
    )
    return templates.TemplateResponse(
        request, "product.html",
        await _context(request, product=product, similar=similar,
                       size_table=_size_rows(product.size_chart) if product.size_chart else None,
                       bot_size_url=await _ask_url(f"{SIZE_START_PREFIX}{product.id}")),
    )


# Telegram Mini App: каталог внутри Telegram, открывается кнопкой «Каталог» в боте
async def _ask_url(start: str) -> str | None:
    try:
        return f"https://t.me/{await bot_username()}?start={start}"
    except Exception:
        logger.exception("Не удалось узнать username бота")
        return None


@router.get("/app", response_class=HTMLResponse)
async def app_catalog(request: Request, session: AsyncSession = Depends(get_session)) -> HTMLResponse:
    products = list(await session.scalars(_active()))
    categories = sorted({p.category for p in products if p.category})
    return templates.TemplateResponse(
        request, "app/catalog.html",
        await _context(request, products=products, categories=categories, bot_ask_url=await _ask_url(APP_START_PARAM)),
    )


@router.get("/app/product/{product_id}", response_class=HTMLResponse)
async def app_product(request: Request, product_id: int, session: AsyncSession = Depends(get_session)) -> HTMLResponse:
    product = await session.get(Product, product_id)
    if product is None or not product.is_active:
        raise HTTPException(status_code=404)
    similar = list(
        await session.scalars(
            _active().where(Product.category == product.category, Product.id != product.id).limit(SIMILAR_LIMIT)
        )
    )
    return templates.TemplateResponse(
        request, "app/product.html",
        await _context(request, product=product, similar=similar, bot_ask_url=await _ask_url(f"{ASK_START_PREFIX}{product.id}")),
    )


@router.get("/privacy", response_class=HTMLResponse)
async def privacy(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "privacy.html", await _context(request, updated=PRIVACY_UPDATED))


@router.get("/data-deletion", response_class=HTMLResponse)
async def data_deletion(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "data_deletion.html", await _context(request))


@router.get("/qr/telegram.svg", include_in_schema=False)
async def telegram_qr() -> Response:
    """QR на бота с меткой «site» — посетители с компьютера сканируют его телефоном."""
    url = await _bot_url()
    if url is None:
        raise HTTPException(status_code=404)
    buffer = io.BytesIO()
    segno.make(url, error="m").save(buffer, kind="svg", scale=8, border=2, dark=QR_COLOR, light="#ffffff", xmldecl=False)
    return Response(buffer.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=3600"})


def _brand_file(name: str):
    async def serve() -> FileResponse:
        return FileResponse(STATIC / name, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})

    return serve


for _name in BRAND_FILES:
    router.add_api_route(f"/{_name}", _brand_file(_name), methods=["GET"], include_in_schema=False)


class AppQuestion(BaseModel):
    # initData от Telegram — подписанные Telegram данные о том, кто открыл Mini App
    init_data: str
    product_id: int | None = None
    about_size: bool = False


@router.post("/app/ask", include_in_schema=False)
async def app_ask(question: AppQuestion, session: AsyncSession = Depends(get_session)) -> dict[str, bool]:
    """«Спросить AI» в каталоге: бот сам пишет клиенту в чат, без ссылки и сообщения «/start»."""
    token = get_settings().bot_token
    try:
        data = safe_parse_webapp_init_data(token, question.init_data)
    except ValueError:
        raise HTTPException(status_code=403)
    if data.user is None or utcnow() - data.auth_date.replace(tzinfo=None) > INIT_DATA_MAX_AGE:
        raise HTTPException(status_code=403)
    user = data.user
    product = await session.get(Product, question.product_id) if question.product_id else None
    crm_client = await get_or_create_client(
        session, telegram_id=user.id, full_name=" ".join(filter(None, [user.first_name, user.last_name])),
        username=user.username, source=APP_START_PARAM,
    )
    if product is not None:
        await manager.note_product_interest(session, crm_client, product, question.about_size)
    bot = Bot(token)
    try:
        await bot.send_message(
            user.id, manager.product_question_text(product, question.about_size),
            reply_markup=height_keyboard() if product is not None and question.about_size else None,
        )
    except TelegramAPIError:
        # Клиент ещё не запускал бота или заблокировал его — каталог откроет чат ссылкой
        logger.info("Mini App: не удалось написать клиенту %s", user.id)
        return {"ok": False}
    finally:
        await bot.session.close()
    return {"ok": True}


# Для поисковиков и AI-ассистентов

@router.get("/robots.txt", include_in_schema=False)
async def robots(request: Request) -> PlainTextResponse:
    site = get_settings().site_url or str(request.base_url).rstrip("/")
    # Роботы поисковиков и AI-ассистентов (Google, Яндекс, Apple/Safari, Gemini, ChatGPT, Perplexity, Bing) —
    # всем можно; закрыты только служебные адреса
    return PlainTextResponse(
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        "Disallow: /api/\n"
        "Disallow: /app\n"
        "Disallow: /subscribe\n"
        "Disallow: /instagram/\n"
        "Disallow: /whatsapp/\n"
        "Disallow: /qr/\n"
        "Disallow: /*?category=\n"
        f"\nSitemap: {site}/sitemap.xml\n"
    )


@router.get("/sitemap.xml", include_in_schema=False)
async def sitemap(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    site = get_settings().site_url or str(request.base_url).rstrip("/")
    products = list(await session.scalars(_active()))
    urls = [(f"{site}/", "1.0")]
    urls += [(f"{site}/catalog/{slugify(c)}", "0.9") for c in sorted({p.category for p in products if p.category})]
    urls += [(f"{site}/product/{p.id}", "0.8") for p in products]
    urls += [(f"{site}/{page}", "0.5") for page in INFO_PAGES]
    body = "".join(f"<url><loc>{loc}</loc><priority>{priority}</priority></url>" for loc, priority in urls)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>'
    return Response(xml, media_type="application/xml")


@router.get("/llms.txt", include_in_schema=False)
async def llms_txt(request: Request, session: AsyncSession = Depends(get_session)) -> PlainTextResponse:
    """Краткая справка о магазине для AI-ассистентов (Gemini, ChatGPT, Perplexity) — формат llms.txt."""
    settings = get_settings()
    site = settings.site_url or str(request.base_url).rstrip("/")
    shop = settings.shop_name or "Магазин"
    products = list(await session.scalars(_active()))
    lines = [
        f"# {shop}",
        "",
        f"> {shop} — бренд базовой одежды оверсайз: худи и свитшоты, широкие спортивные брюки, лонгсливы и костюмы "
        "для города и отдыха. Все модели продаются на Wildberries; на сайте — каталог с фото, составом и таблицами размеров.",
        "",
        "## Разделы",
        f"- [Каталог]({site}/): все модели с ценами",
    ]
    for category in sorted({p.category for p in products if p.category}):
        lines.append(f"- [{category}]({site}/catalog/{slugify(category)})")
    lines += [
        f"- [Таблица размеров]({site}/sizes)",
        f"- [Доставка и оплата]({site}/delivery): заказ и доставка через Wildberries",
        f"- [Обмен и возврат]({site}/returns)",
        f"- [О бренде]({site}/about)",
        f"- [Контакты]({site}/contacts)",
        "",
        "## Товары",
    ]
    lines += [f"- [{p.name}]({site}/product/{p.id}): {p.category}, {_price(p.price)}. {p.description}" for p in products]
    links = [("Wildberries", settings.shop_url), ("Instagram", settings.instagram_url), ("Telegram", settings.channel_url),
             ("WhatsApp", settings.whatsapp_url)]
    lines += ["", "## Где купить и связаться"] + [f"- [{name}]({url})" for name, url in links if url]
    return PlainTextResponse("\n".join(lines) + "\n")


@router.get("/favicon.ico", include_in_schema=False)
async def favicon_ico() -> Response:
    """Значок для Яндекса и старых браузеров — они ищут именно /favicon.ico."""
    if not hasattr(favicon_ico, "data"):
        buffer = io.BytesIO()
        Image.open(STATIC / "favicon.png").save(buffer, "ICO", sizes=[(16, 16), (32, 32), (48, 48)])
        favicon_ico.data = buffer.getvalue()
    return Response(favicon_ico.data, media_type="image/x-icon", headers={"Cache-Control": "public, max-age=604800"})
