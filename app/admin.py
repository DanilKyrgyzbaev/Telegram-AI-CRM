"""Веб-админка CRM на SQLAdmin: /admin"""

import re
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from sqladmin import Admin, BaseView, ModelView, action, expose
from sqladmin.authentication import AuthenticationBackend, login_required
from sqladmin.filters import AllUniqueStringValuesFilter, BooleanFilter, OperationColumnFilter
from sqladmin.i18n import I18nConfig
from sqlalchemy import select, update
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from app.admin_studio import StudioView
from app.ai.catalog import product_draft
from app.ai.photo_picker import pick_site_photo
from app.ai.seo import write_category_text, write_product_text
from app.ai.posts import RUBRICS
from app.config import get_settings
from app.db import SessionLocal, engine
from app.models import (
    Broadcast, Campaign, CategoryText, ChannelPost, Client, Discount, Message, Product, Purchase, Subscriber,
)
from app.services.broadcasts import format_local, local_tz, utcnow
from app.services.channel_posts import STATUS_LABELS, create_auto_post, start_generation
from app.services.content_plan import create_day_drafts, week_plan
from app.services.dashboard import build as build_dashboard
from app.services.promo import promo_status
from app.services.qr import product_link, qr_png
from app.services.wb_cards import fetch_card, refresh_product


class AdminAuth(AuthenticationBackend):
    async def login(self, request: Request) -> bool:
        form = await request.form()
        settings = get_settings()
        # Пустой пароль в .env — вход запрещён, чтобы админка не оказалась открытой
        if not settings.admin_password:
            return False
        ok = secrets.compare_digest(str(form.get("username", "")), settings.admin_username) and secrets.compare_digest(
            str(form.get("password", "")), settings.admin_password
        )
        if ok:
            request.session["admin"] = True
        return ok

    async def logout(self, request: Request) -> bool:
        request.session.clear()
        return True

    async def authenticate(self, request: Request) -> bool:
        return bool(request.session.get("admin"))


def post_about(post: ChannelPost) -> str:
    """О чём пост — коротко, для списков: «📱 сторис · 📅 Образ дня: Брюки палаццо»."""
    if post.rubric in RUBRICS:
        about = f"📅 {RUBRICS[post.rubric][0]}: {post.product}"
    elif post.topic:
        about = post.topic
    elif post.product:
        about = f"🆕 {post.product}"
    else:
        about = f"🎁 {post.discount.code}" if post.discount else "—"
    if post.kind == "story":
        return f"📱 сторис · {post.product}"
    if post.kind == "reel":
        return f"🎬 Reels · {post.product}"
    if post.kind == "episode":
        return f"🎞 серия · {post.product}"
    if post.kind == "ad":
        return f"📣 реклама · {post.product}"
    return about


def _local(model: Any, attr: str) -> str:
    """Форматтер колонки: время из базы (UTC) → часовой пояс админа."""
    value = getattr(model, attr)
    return format_local(value) if value else "—"


class ClientAdmin(ModelView, model=Client):
    name = "Клиент"
    name_plural = "Клиенты"
    icon = "fa-solid fa-users"
    column_list = [
        Client.id, Client.full_name, Client.username, Client.source,
        Client.subscribed, Client.is_blocked, Client.created_at,
    ]
    column_labels = {
        Client.full_name: "Имя", Client.username: "Username", Client.source: "Источник",
        Client.subscribed: "Подписан", Client.is_blocked: "Заблокировал бота",
        Client.created_at: "Создан", Client.telegram_id: "Telegram ID", Client.instagram_id: "Instagram ID",
        Client.whatsapp_id: "WhatsApp",
    }
    column_searchable_list = [Client.full_name, Client.username, Client.telegram_id, Client.whatsapp_id]
    column_filters = [
        AllUniqueStringValuesFilter(Client.source, title="Источник"),
        BooleanFilter(Client.subscribed, title="Подписан"),
        BooleanFilter(Client.is_blocked, title="Заблокировал бота"),
    ]
    column_sortable_list = [Client.id, Client.created_at]
    column_default_sort = (Client.id, True)
    column_formatters = {Client.created_at: lambda m, a: _local(m, "created_at")}
    # Клиенты появляются из бота, вручную их не создаём
    can_create = False
    can_export = True


class ProductAdmin(ModelView, model=Product):
    name = "Товар"
    name_plural = "Товары"
    icon = "fa-solid fa-box"
    column_list = [
        Product.id, Product.name, Product.category, Product.price, Product.wb_article, "sizes", Product.is_active,
    ]
    column_labels = {
        Product.name: "Название", Product.category: "Категория", Product.description: "Описание",
        Product.price: "Цена", Product.wb_article: "Артикул WB", Product.is_active: "В продаже",
        Product.specs: "Характеристики (с WB)", Product.size_chart: "Размеры (с WB)", "sizes": "Размеры",
        Product.site_photo: "Фото для сайта (№)", Product.site_photo_clean: "Фото без надписей",
        Product.seo_text: "Подробное описание (сайт)",
    }
    column_formatters = {
        "sizes": lambda m, a: ", ".join(line.split(":")[0] for line in m.size_chart.splitlines()) or "—",
    }
    column_searchable_list = [Product.name, Product.wb_article]
    column_filters = [
        AllUniqueStringValuesFilter(Product.category, title="Категория"),
        BooleanFilter(Product.is_active, title="В продаже"),
    ]
    column_sortable_list = [Product.id, Product.name, Product.category, Product.price]
    form_columns = [
        Product.name, Product.category, Product.price, Product.wb_article, Product.description, Product.is_active,
        Product.specs, Product.size_chart, Product.site_photo, Product.site_photo_clean, Product.seo_text,
    ]
    form_args = {
        "wb_article": {"description": "Артикул на Wildberries — под рекомендациями AI появится кнопка на этот товар."},
        "category": {"description": "Например: куртки, шапки, обувь. По категориям AI подбирает похожие товары."},
        "description": {"description": "Материал, цвет, с чем сочетается — AI использует это в рекомендациях."},
        "specs": {"description": "Заполняется с карточки WB кнопкой «🔄 Обновить с WB». Можно поправить вручную."},
        "size_chart": {"description": "Таблица размеров с WB — по ней AI называет покупателю точный размер."},
        "site_photo": {"description": "Какое по счёту фото карточки WB показывать на сайте и в постах (лучше без "
                       "надписей). 0 — первое. Подобрать автоматически — кнопка «🖼 Подобрать фото (AI)» в списке."},
        "seo_text": {"description": "Текст на странице товара на сайте — его читают покупатели и поисковики. "
                     "Написать автоматически — кнопка «✍️ SEO-тексты (AI)» в списке товаров."},
        "site_photo_clean": {"description": "Отметьте, если на фото нет надписей: такие фото сайт ставит на первый "
                             "экран, в плитки категорий и в окно подписки."},
    }
    form_widget_args = {
        "description": {"rows": 5}, "specs": {"rows": 6}, "size_chart": {"rows": 6}, "seo_text": {"rows": 10},
    }

    async def after_model_change(self, data: dict, model: Product, is_created: bool, request: Request) -> None:
        # Указали артикул, а размеров ещё нет — сразу подтягиваем их с карточки WB
        if model.wb_article and not model.size_chart:
            async with SessionLocal() as session:
                product = await session.get(Product, model.id)
                if await refresh_product(product):
                    await session.commit()
        # Новый товар — AI пишет пост о поступлении для канала
        if is_created and model.is_active:
            await create_auto_post(product_id=model.id)

    @action(name="refresh_wb", label="🔄 Обновить с WB",
            confirmation_message="Обновить характеристики и размеры выбранных товаров с карточек Wildberries?")
    async def refresh_from_wb(self, request: Request) -> RedirectResponse:
        ids = [int(pk) for pk in request.query_params.get("pks", "").split(",") if pk]
        async with SessionLocal() as session:
            for product_id in ids:
                product = await session.get(Product, product_id)
                if product is not None:
                    await refresh_product(product)
            await session.commit()
        return RedirectResponse(request.url_for("admin:list", identity=self.identity), status_code=302)

    @action(name="pick_photo", label="🖼 Подобрать фото (AI)",
            confirmation_message="AI выберет для сайта фото без надписей — по 5–10 секунд на товар. Продолжить?")
    async def pick_photo(self, request: Request) -> RedirectResponse:
        ids = [int(pk) for pk in request.query_params.get("pks", "").split(",") if pk]
        async with SessionLocal() as session:
            for product_id in ids:
                product = await session.get(Product, product_id)
                if product is not None:
                    await pick_site_photo(product)
            await session.commit()
        return RedirectResponse(request.url_for("admin:list", identity=self.identity), status_code=302)

    @action(name="seo_texts", label="✍️ SEO-тексты (AI)",
            confirmation_message="AI напишет подробные описания выбранных товаров для сайта (заменит текущие) "
            "и тексты их категорий, если их ещё нет. ~10–20 секунд на товар. Продолжить?")
    async def seo_texts(self, request: Request) -> RedirectResponse:
        ids = [int(pk) for pk in request.query_params.get("pks", "").split(",") if pk]
        async with SessionLocal() as session:
            for product_id in ids:
                product = await session.get(Product, product_id)
                if product is not None and (text := await write_product_text(product)):
                    product.seo_text = text
            await session.commit()
            await fill_category_texts(session)
        return RedirectResponse(request.url_for("admin:list", identity=self.identity), status_code=302)

    @action(name="qr", label="Скачать QR для упаковки", add_in_list=False)
    async def download_qr(self, request: Request) -> Response:
        product_id = int(request.query_params["pks"].split(",")[0])
        async with SessionLocal() as session:
            product = await session.get(Product, product_id)
        if product is None:
            return Response("Товар не найден", status_code=404)
        return Response(
            qr_png(await product_link(product.qr_token)),
            media_type="image/png",
            headers={"Content-Disposition": f'attachment; filename="qr-product-{product_id}.png"'},
        )


async def fill_category_texts(session) -> None:
    """Пишет тексты для категорий, у которых их ещё нет."""
    products = list(await session.scalars(select(Product).where(Product.is_active)))
    for category in sorted({p.category for p in products if p.category}):
        if await session.get(CategoryText, category) is not None:
            continue
        if result := await write_category_text(category, [p for p in products if p.category == category]):
            session.add(CategoryText(category=category, title=result[0], text=result[1]))
            await session.commit()


class CategoryTextAdmin(ModelView, model=CategoryText):
    name = "Текст категории"
    name_plural = "Тексты категорий (сайт)"
    icon = "fa-solid fa-align-left"
    column_list = [CategoryText.category, CategoryText.title, CategoryText.text]
    column_labels = {CategoryText.category: "Категория", CategoryText.title: "Заголовок для поисковиков",
                     CategoryText.text: "Текст на странице"}
    column_formatters = {CategoryText.text: lambda m, a: m.text[:120] + ("…" if len(m.text) > 120 else "")}
    form_columns = [CategoryText.category, CategoryText.title, CategoryText.text]
    form_args = {
        "category": {"description": "Точно как в товарах, например «Брюки»."},
        "title": {"description": "До 60 символов — так страница выглядит в Google и Яндексе."},
    }
    form_widget_args = {"text": {"rows": 8}}

    @action(name="write_missing", label="✍️ Написать недостающие (AI)",
            confirmation_message="AI напишет тексты для категорий, у которых их ещё нет. Продолжить?")
    async def write_missing(self, request: Request) -> RedirectResponse:
        async with SessionLocal() as session:
            await fill_category_texts(session)
        return RedirectResponse(request.url_for("admin:list", identity=self.identity), status_code=302)


class SubscriberAdmin(ModelView, model=Subscriber):
    name = "Подписчик"
    name_plural = "Подписчики с сайта"
    icon = "fa-solid fa-envelope"
    column_list = [Subscriber.id, Subscriber.email, Subscriber.gender, Subscriber.created_at]
    column_labels = {Subscriber.email: "Email", Subscriber.gender: "Пол", Subscriber.created_at: "Подписался"}
    column_formatters = {
        Subscriber.gender: lambda m, a: {"female": "женский", "male": "мужской"}.get(m.gender, "—"),
        Subscriber.created_at: lambda m, a: _local(m, "created_at"),
    }
    column_searchable_list = [Subscriber.email]
    column_default_sort = (Subscriber.id, True)
    can_create = False
    can_edit = False
    can_export = True


class AddFromWbView(BaseView):
    name = "Добавить по артикулу WB"
    icon = "fa-solid fa-wand-magic-sparkles"

    @expose("/add-from-wb", methods=["GET", "POST"], identity="add_from_wb")
    async def page(self, request: Request) -> Response:
        if request.method == "GET":
            return await self.templates.TemplateResponse(request, "add_from_wb.html", {})
        form = await request.form()
        article_text, price_text = str(form.get("article", "")), str(form.get("price", ""))

        def fail(error: str):
            return self.templates.TemplateResponse(
                request, "add_from_wb.html", {"error": error, "article": article_text, "price": price_text}
            )

        # Артикул — первое длинное число: так подходит и ссылка вида wildberries.ru/catalog/1591647301/detail.aspx
        digits = re.search(r"\d{5,}", article_text)
        try:
            price = Decimal(price_text.replace(" ", "").replace(",", "."))
        except InvalidOperation:
            return await fail("Цена — число, например 2890")
        if digits is None or price <= 0:
            return await fail("Укажите артикул WB и цену больше нуля")
        article = int(digits.group())

        async with SessionLocal() as session:
            existing = await session.scalar(select(Product).where(Product.wb_article == article))
            if existing is not None:
                return await fail(f"Этот артикул уже есть в каталоге: «{existing.name}» (#{existing.id})")
            card = await fetch_card(article)
            if card is None:
                return await fail("Wildberries не отдал карточку — проверьте артикул")
            categories = sorted(set(filter(None, await session.scalars(select(Product.category).distinct()))))
            draft = await product_draft(card, categories)
            product = Product(
                name=draft.name, category=draft.category, description=draft.description, price=price,
                wb_article=article, specs=card.specs, size_chart=card.size_chart,
            )
            session.add(product)
            # Фото для сайта без надписей — сразу, чтобы новинка на сайте выглядела аккуратно
            await pick_site_photo(product)
            await session.commit()
        # Как и при создании вручную — AI пишет пост о новинке для канала
        await create_auto_post(product_id=product.id)
        return RedirectResponse(
            request.url_for("admin:edit", identity="product", pk=product.id), status_code=302
        )


class PurchaseAdmin(ModelView, model=Purchase):
    name = "Покупка"
    name_plural = "Покупки (QR)"
    icon = "fa-solid fa-qrcode"
    column_list = [Purchase.id, Purchase.client, Purchase.product, Purchase.created_at]
    column_labels = {Purchase.client: "Клиент", Purchase.product: "Товар", Purchase.created_at: "Сканирование"}
    column_filters = [OperationColumnFilter(Purchase.product_id, title="ID товара")]
    column_default_sort = (Purchase.id, True)
    column_formatters = {Purchase.created_at: lambda m, a: _local(m, "created_at")}
    # Покупки появляются только при сканировании QR
    can_create = False
    can_edit = False
    can_export = True


class DiscountAdmin(ModelView, model=Discount):
    name = "Промокод WB"
    name_plural = "Промокоды WB"
    icon = "fa-solid fa-percent"
    column_list = [
        Discount.id, Discount.code, Discount.percent, Discount.product, "status",
        Discount.expires_at, Discount.created_at,
    ]
    column_labels = {
        Discount.code: "Промокод", Discount.percent: "Скидка, %", Discount.product: "Только на товар",
        Discount.is_active: "Включён", "status": "Статус",
        Discount.expires_at: "Действует до", Discount.created_at: "Добавлен",
    }
    column_searchable_list = [Discount.code]
    column_default_sort = (Discount.id, True)
    column_formatters = {
        "status": lambda m, a: promo_status(m),
        Discount.expires_at: lambda m, a: _local(m, "expires_at"),
        Discount.created_at: lambda m, a: _local(m, "created_at"),
    }
    column_formatters_detail = column_formatters
    form_columns = [Discount.code, Discount.percent, Discount.product, Discount.expires_at, Discount.is_active]
    form_args = {
        "code": {
            "description": "Создайте промокод в кабинете продавца Wildberries и впишите его сюда. "
            "Бот выдаёт покупателям после сканирования QR самый новый включённый промокод."
        },
        "product": {"description": "Заполните, если в кабинете WB промокод действует только на один товар."},
        "expires_at": {"description": f"Время в часовом поясе {get_settings().timezone}. Пусто — бессрочно."},
    }

    async def on_model_change(self, data: dict, model: Discount, is_created: bool, request: Request) -> None:
        data["code"] = data["code"].strip().upper()
        if expires_at := data.get("expires_at"):
            data["expires_at"] = expires_at.replace(tzinfo=local_tz()).astimezone(timezone.utc).replace(tzinfo=None)

    async def after_model_change(self, data: dict, model: Discount, is_created: bool, request: Request) -> None:
        # Новый промокод — AI пишет пост о скидке для канала (сам код в пост не попадает)
        if is_created and model.is_active:
            await create_auto_post(discount_id=model.id)


class CampaignAdmin(ModelView, model=Campaign):
    name = "Кампания"
    name_plural = "Рекламные кампании"
    icon = "fa-solid fa-bullhorn"
    column_list = [Campaign.id, Campaign.name, Campaign.utm, Campaign.budget, Campaign.created_at]
    column_labels = {
        Campaign.name: "Название", Campaign.utm: "Метка (start=)",
        Campaign.budget: "Бюджет", Campaign.created_at: "Создана",
    }
    column_formatters = {Campaign.created_at: lambda m, a: _local(m, "created_at")}
    form_excluded_columns = [Campaign.created_at]


class MessageAdmin(ModelView, model=Message):
    name = "Сообщение"
    name_plural = "Диалоги с AI"
    icon = "fa-solid fa-comments"
    column_list = [Message.id, Message.client_id, Message.role, Message.text, Message.created_at]
    column_labels = {
        Message.client_id: "ID клиента", Message.role: "Кто",
        Message.text: "Текст", Message.created_at: "Время",
    }
    column_searchable_list = [Message.text]
    column_filters = [
        OperationColumnFilter(Message.client_id, title="ID клиента"),
        AllUniqueStringValuesFilter(Message.role, title="Кто"),
    ]
    column_default_sort = (Message.id, True)
    column_formatters = {
        Message.role: lambda m, a: {"user": "Клиент", "assistant": "AI", "event": "Событие"}.get(m.role, m.role),
        Message.text: lambda m, a: m.text if len(m.text) <= 120 else m.text[:120] + "…",
        Message.created_at: lambda m, a: _local(m, "created_at"),
    }
    # История переписки только для чтения
    can_create = False
    can_edit = False
    can_export = True


class BroadcastAdmin(ModelView, model=Broadcast):
    name = "Рассылка"
    name_plural = "Рассылки"
    icon = "fa-solid fa-paper-plane"
    column_list = [
        Broadcast.id, Broadcast.text, "audience", Broadcast.status,
        Broadcast.scheduled_at, Broadcast.sent_count, Broadcast.failed_count, Broadcast.finished_at,
    ]
    column_labels = {
        Broadcast.text: "Текст (HTML)", Broadcast.source: "Кампания (метка)",
        Broadcast.client: "Только клиенту", "audience": "Кому",
        Broadcast.status: "Статус", Broadcast.scheduled_at: "Отправка",
        Broadcast.sent_count: "Доставлено", Broadcast.failed_count: "Ошибок",
        Broadcast.finished_at: "Завершена",
    }
    column_default_sort = (Broadcast.id, True)
    column_formatters = {
        Broadcast.text: lambda m, a: m.text if len(m.text) <= 80 else m.text[:80] + "…",
        "audience": lambda m, a: _audience(m),
        Broadcast.scheduled_at: lambda m, a: _local(m, "scheduled_at"),
        Broadcast.finished_at: lambda m, a: _local(m, "finished_at"),
    }
    form_columns = [Broadcast.text, Broadcast.client, Broadcast.source, Broadcast.scheduled_at]
    # Поиск клиента по имени или @username, а не выпадающий список из всех клиентов
    form_ajax_refs = {"client": {"fields": ("full_name", "username"), "order_by": "id"}}
    form_args = {
        "client": {"description": "Заполните, чтобы написать одному клиенту. Пусто — рассылка по аудитории ниже."},
        "source": {
            "description": "Пусто — всем клиентам. Иначе — только тем, кто пришёл по ссылке с этой меткой "
            "(t.me/бот?start=метка; покупатели по QR — метка qr). Это не подпись и не имя клиента."
        },
        "scheduled_at": {
            "description": f"Время в часовом поясе {get_settings().timezone}. Пусто — отправить сразу."
        },
    }
    form_widget_args = {"text": {"rows": 6}}
    # Запущенную рассылку уже не изменить
    can_edit = False

    async def on_model_change(self, data: dict, model: Broadcast, is_created: bool, request: Request) -> None:
        # Пробелы вокруг метки («  qr ») не должны превращать рассылку в отправку «никому»
        data["source"] = (data.get("source") or "").strip() or None
        # Все рассылки из админки отправляет планировщик бота (в пределах 30 секунд)
        scheduled_at: datetime | None = data.get("scheduled_at")
        if scheduled_at is None:
            data["scheduled_at"] = utcnow()
        else:
            data["scheduled_at"] = scheduled_at.replace(tzinfo=local_tz()).astimezone(timezone.utc).replace(tzinfo=None)
        model.status = "scheduled"


def _audience(broadcast: Broadcast) -> str:
    if broadcast.client:
        return f"👤 {broadcast.client}"
    if broadcast.source:
        return f"метка «{broadcast.source}»"
    return "все клиенты"


class ChannelPostAdmin(ModelView, model=ChannelPost):
    name = "Пост"
    name_plural = "Посты и сторис"
    icon = "fa-solid fa-newspaper"
    column_list = [
        ChannelPost.id, ChannelPost.kind, ChannelPost.status, "about", ChannelPost.text,
        ChannelPost.scheduled_at, ChannelPost.published_at,
    ]
    column_labels = {
        ChannelPost.topic: "Задание для AI", ChannelPost.product: "Товар", ChannelPost.discount: "Промокод",
        ChannelPost.text: "Текст поста (HTML)", ChannelPost.status: "Статус", "about": "О чём",
        ChannelPost.scheduled_at: "Публикация", ChannelPost.published_at: "Опубликован",
        ChannelPost.error: "Ошибка", ChannelPost.message_id: "ID сообщения в канале",
        ChannelPost.instagram_media_id: "ID поста в Instagram", ChannelPost.instagram_error: "Ошибка Instagram",
        ChannelPost.kind: "Тип", ChannelPost.rubric: "Рубрика", ChannelPost.planned_at: "По плану",
    }
    column_default_sort = (ChannelPost.id, True)
    column_formatters = {
        ChannelPost.status: lambda m, a: STATUS_LABELS.get(m.status, m.status),
        ChannelPost.kind: lambda m, a: {"story": "📱 сторис", "reel": "🎬 Reels", "episode": "🎞 серия", "ad": "📣 реклама"}.get(m.kind, "📝 пост"),
        "about": lambda m, a: post_about(m),
        ChannelPost.text: lambda m, a: m.text if len(m.text) <= 100 else m.text[:100] + "…",
        ChannelPost.scheduled_at: lambda m, a: _local(m, "scheduled_at"),
        ChannelPost.published_at: lambda m, a: _local(m, "published_at"),
    }
    column_details_list = [
        ChannelPost.id, ChannelPost.kind, ChannelPost.rubric, ChannelPost.status, ChannelPost.topic,
        ChannelPost.product, ChannelPost.discount, ChannelPost.planned_at,
        ChannelPost.text, ChannelPost.scheduled_at, ChannelPost.published_at, ChannelPost.message_id, ChannelPost.error,
        ChannelPost.instagram_media_id, ChannelPost.instagram_error,
    ]
    column_formatters_detail = {
        ChannelPost.status: column_formatters[ChannelPost.status],
        ChannelPost.scheduled_at: column_formatters[ChannelPost.scheduled_at],
        ChannelPost.published_at: column_formatters[ChannelPost.published_at],
    }
    form_columns = [ChannelPost.topic, ChannelPost.product, ChannelPost.text, ChannelPost.scheduled_at]
    form_args = {
        "topic": {
            "description": "Что написать, например: «скидки чёрной пятницы на тёплые брюки». "
            "Текст поста оставьте пустым — AI напишет его и пришлёт вам в Telegram."
        },
        "product": {"description": "Необязательно. Под постом появится кнопка на этот товар на WB."},
        "text": {"description": "Пусто — напишет AI. Можно поправить готовый текст перед публикацией."},
        "scheduled_at": {
            "description": f"Время в часовом поясе {get_settings().timezone}. "
            "Пусто — пост останется черновиком, опубликуйте кнопкой «Опубликовать сейчас»."
        },
    }
    form_widget_args = {"topic": {"rows": 2}, "text": {"rows": 10}}

    async def on_model_change(self, data: dict, model: ChannelPost, is_created: bool, request: Request) -> None:
        if model.status in ("publishing", "published"):
            raise ValueError("Опубликованный пост уже не изменить: правки в канал не попадут.")
        data["text"] = (data.get("text") or "").strip()
        if scheduled_at := data.get("scheduled_at"):
            data["scheduled_at"] = scheduled_at.replace(tzinfo=local_tz()).astimezone(timezone.utc).replace(tzinfo=None)
        if model.kind in ("episode", "ad") and model.status in ("script_ready", "keyframes", "storyboard", "shooting"):
            # Серия идёт своим путём (сценарий → одобрение → съёмка): правка подписи статус не меняет
            return
        if not data["text"]:
            model.status = "generating"
        else:
            model.status = "scheduled" if data.get("scheduled_at") else "draft"

    async def after_model_change(self, data: dict, model: ChannelPost, is_created: bool, request: Request) -> None:
        if model.status == "generating":
            start_generation(model.id)

    async def _set_status(
        self, request: Request, values: dict, statuses: tuple[str, ...]
    ) -> tuple[RedirectResponse, list[int]]:
        """Меняет статус выбранных постов (только тех, что в одном из statuses) и возвращает их ID."""
        ids = [int(pk) for pk in request.query_params.get("pks", "").split(",") if pk]
        async with SessionLocal() as session:
            changed = (
                await session.scalars(
                    update(ChannelPost)
                    .where(ChannelPost.id.in_(ids), ChannelPost.status.in_(statuses))
                    .values(**values)
                    .returning(ChannelPost.id)
                )
            ).all()
            await session.commit()
        return RedirectResponse(request.url_for("admin:list", identity=self.identity), status_code=302), changed

    @action(name="publish", label="📢 Опубликовать сейчас", confirmation_message="Опубликовать выбранные посты в канал?")
    async def publish_now(self, request: Request) -> RedirectResponse:
        # Публикует планировщик бота в течение 30 секунд; итог придёт админам в Telegram
        response, _ = await self._set_status(
            request, {"status": "scheduled", "scheduled_at": utcnow()}, ("draft", "failed", "scheduled")
        )
        return response

    @action(name="rewrite", label="🔄 Переписать с AI")
    async def rewrite(self, request: Request) -> RedirectResponse:
        response, changed = await self._set_status(request, {"status": "generating"}, ("draft", "failed"))
        for post_id in changed:
            start_generation(post_id)
        return response


class ContentPlanView(BaseView):
    name = "Контент-план"
    icon = "fa-solid fa-calendar-week"

    @expose("/content-plan", methods=["GET", "POST"], identity="content_plan")
    async def page(self, request: Request) -> Response:
        today = datetime.now(local_tz()).date()
        try:
            day = date.fromisoformat(request.query_params.get("week", ""))
        except ValueError:
            day = today
        monday = day - timedelta(days=day.weekday())
        back = RedirectResponse(f"{request.url.path}?week={monday}", status_code=303)

        if request.method == "POST":
            form = await request.form()
            async with SessionLocal() as session:
                if form.get("action") == "prepare":
                    # Черновики на выбранный день: AI пишет их в фоне, они придут и в Telegram-бот
                    target = date.fromisoformat(str(form.get("day")))
                    plan = {d.day: d for d in await week_plan(session, target - timedelta(days=target.weekday()))}
                    if plan[target].can_prepare:
                        for post_id in await create_day_drafts(session, target):
                            start_generation(post_id)
                elif form.get("action") == "schedule":
                    # Одобрить черновик: выйдет во время по контент-плану
                    post = await session.get(ChannelPost, int(str(form.get("post_id"))))
                    if post and post.status in ("draft", "failed") and post.text and post.planned_at \
                            and post.planned_at > utcnow():
                        post.status, post.scheduled_at = "scheduled", post.planned_at
                        await session.commit()
            return back

        async with SessionLocal() as session:
            days = await week_plan(session, monday)
        settings = get_settings()
        return await self.templates.TemplateResponse(request, "content_plan.html", {
            "days": days, "monday": monday, "sunday": monday + timedelta(days=6),
            "prev_week": monday - timedelta(days=7), "next_week": monday + timedelta(days=7),
            "this_week": today - timedelta(days=today.weekday()),
            "about": post_about, "status_labels": STATUS_LABELS, "now": utcnow(),
            "time": lambda value: format_local(value, "%H:%M"),
            "auto": settings.content_plan_enabled, "drafts_time": settings.content_drafts_time,
            "post_time": settings.content_post_time, "story_time": settings.content_story_time,
            "reel_time": settings.content_reel_time,
        })


class CrmAdmin(Admin):
    @login_required
    async def index(self, request: Request) -> Response:
        """Главная «Сегодня»: цифры, черновики на одобрение, быстрые действия."""
        async with SessionLocal() as session:
            dashboard = await build_dashboard(session)
        return await self.templates.TemplateResponse(
            request, "dashboard.html",
            {"dashboard": dashboard, "about": post_about, "local": lambda value: format_local(value, "%d.%m %H:%M")},
        )


def setup_admin(app: FastAPI) -> None:
    admin = CrmAdmin(
        app,
        engine,
        title=f"{get_settings().shop_name or 'Telegram AI'} CRM",
        # Картинки бренда отдаёт сайт (app/site); меню админки тёмное — логотип светлый
        logo_url="/logo-light.png",
        logo_width=150,
        logo_height=56,
        favicon_url="/favicon.png?v=2",
        # Свои страницы админки (например, «Добавить по артикулу WB»)
        templates_dir=str(Path(__file__).parent / "admin_templates"),
        authentication_backend=AdminAuth(secret_key=get_settings().secret_key),
        i18n_config=I18nConfig(default_locale="ru"),
    )
    for view in (
        ClientAdmin, MessageAdmin, PurchaseAdmin, ProductAdmin, AddFromWbView,
        DiscountAdmin, CampaignAdmin, BroadcastAdmin, ChannelPostAdmin, ContentPlanView, StudioView, SubscriberAdmin,
        CategoryTextAdmin,
    ):
        admin.add_view(view)
