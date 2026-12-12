import secrets
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import BigInteger, ForeignKey, Index, Numeric, String, Text, func, text, true
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def new_qr_token() -> str:
    """Случайный код для QR на упаковке: его нельзя подобрать перебором, в отличие от номера товара."""
    return secrets.token_hex(6)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Client(Base):
    __tablename__ = "clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Клиент пишет в Telegram, Instagram Direct или WhatsApp — заполнен один из ID
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, unique=True, index=True)
    # Instagram-scoped ID (IGSID) — по нему отвечаем в Direct
    instagram_id: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    # Номер WhatsApp (wa_id, только цифры) — по нему отвечаем в WhatsApp
    whatsapp_id: Mapped[str | None] = mapped_column(String(32), unique=True, index=True)
    username: Mapped[str | None] = mapped_column(String(64))
    full_name: Mapped[str] = mapped_column(String(255))
    # Метка рекламной кампании из deep-link: t.me/bot?start=<utm>; клиенты из Instagram — «instagram»
    source: Mapped[str | None] = mapped_column(String(64), index=True)
    subscribed: Mapped[bool] = mapped_column(default=False)
    # Клиент заблокировал бота — рассылки ему не отправляются
    is_blocked: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    def __str__(self) -> str:
        return f"{self.full_name} (@{self.username})" if self.username else self.full_name


class Product(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    # Куртки, шапки, обувь… — помогает AI подбирать похожие товары
    category: Mapped[str | None] = mapped_column(String(64), index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    # Артикул на Wildberries — по нему кнопка под рекомендацией ведёт на карточку товара
    wb_article: Mapped[int | None] = mapped_column(BigInteger)
    # С карточки WB (app/services/wb_cards.py): состав, сезон и т. п., таблица размеров — по ним AI подбирает размер
    specs: Mapped[str] = mapped_column(Text, default="", server_default="")
    size_chart: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Номер фото карточки WB для сайта: без надписей-инфографики (выбирает AI, можно поменять). 0 — первое фото
    site_photo: Mapped[int] = mapped_column(default=0, server_default="0")
    # На этом фото нет надписей — такие фото ставим на видные места сайта (первый экран, плитки категорий)
    site_photo_clean: Mapped[bool] = mapped_column(default=False, server_default="false")
    # Подробное описание для страницы товара на сайте (и для поисковиков): пишет AI по карточке WB, можно править
    seo_text: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Код в ссылке QR на упаковке: t.me/<bot>?start=q<код>
    qr_token: Mapped[str] = mapped_column(String(16), unique=True, default=new_qr_token)
    is_active: Mapped[bool] = mapped_column(default=True)

    def __str__(self) -> str:
        return self.name

    @property
    def wb_url(self) -> str | None:
        if self.wb_article is None:
            return None
        return f"https://www.wildberries.ru/catalog/{self.wb_article}/detail.aspx"


class Purchase(Base):
    """Покупка, подтверждённая сканированием QR-кода с упаковки товара."""

    __tablename__ = "purchases"

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    # SET NULL — удаление товара из каталога не стирает историю покупок
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    client: Mapped[Client] = relationship(lazy="selectin")
    product: Mapped[Product | None] = relationship(lazy="selectin")


class Discount(Base):
    """Промокод Wildberries, созданный в кабинете продавца.

    Бот выдаёт покупателям самый новый активный промокод после сканирования QR.
    """

    __tablename__ = "discounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True)
    percent: Mapped[int]
    # Заполнено — промокод действует только на этот товар (так настроено в кабинете WB)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id", ondelete="SET NULL"))
    is_active: Mapped[bool] = mapped_column(default=True, server_default=true())
    expires_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    product: Mapped[Product | None] = relationship(lazy="selectin")

    def __str__(self) -> str:
        return f"{self.code} (−{self.percent}%)"


class Campaign(Base):
    __tablename__ = "campaigns"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    # Совпадает с Client.source — так считаем, сколько клиентов привела кампания
    utm: Mapped[str] = mapped_column(String(64), unique=True)
    budget: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Message(Base):
    """История диалога клиента с AI-менеджером."""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    # user | assistant | event (служебное событие для AI, например «клиент отсканировал QR»)
    role: Mapped[str] = mapped_column(String(16))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Broadcast(Base):
    __tablename__ = "broadcasts"

    id: Mapped[int] = mapped_column(primary_key=True)
    text: Mapped[str] = mapped_column(Text)  # HTML-разметка Telegram
    # Если задано — только клиентам из этой рекламной кампании (Client.source)
    source: Mapped[str | None] = mapped_column(String(64))
    # Если задано — только этому клиенту (личное сообщение от магазина)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(16), default="pending")
    # scheduled → pending → sending → done; interrupted — старая незавершённая рассылка, не возобновляется
    # Время отправки в UTC; None — отправить сразу
    scheduled_at: Mapped[datetime | None] = mapped_column(index=True)
    sent_count: Mapped[int] = mapped_column(default=0)
    failed_count: Mapped[int] = mapped_column(default=0)
    # ID последнего клиента, которому уже отправляли: с него рассылка продолжится после перезапуска
    last_client_id: Mapped[int] = mapped_column(default=0, server_default="0")
    # «Пульс» рассылки (UTC): обновляется с каждым сообщением. Давно не обновлялся — отправка оборвалась
    updated_at: Mapped[datetime] = mapped_column(default=_utcnow, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]

    client: Mapped[Client | None] = relationship(lazy="selectin")


class ChannelPost(Base):
    """Пост в Telegram-канал магазина. Текст пишет AI (или админ), публикует бот."""

    __tablename__ = "channel_posts"

    id: Mapped[int] = mapped_column(primary_key=True)
    # post — пост в канал и Instagram; story — сторис только в Instagram (картинка 9:16 с текстом);
    # reel — видео из фото товара; episode — серия AI-сериала с нашим товаром (канал и Reels)
    kind: Mapped[str] = mapped_column(String(16), default="post", server_default="post")
    # Рубрика ежедневного контент-плана (RUBRICS в app/ai/posts.py); пусто — пост создан вручную
    rubric: Mapped[str | None] = mapped_column(String(32))
    # Когда (UTC) выпустить по контент-плану: админ подтверждает черновик кнопкой «Запланировать»
    planned_at: Mapped[datetime | None]
    # Задание для AI: «пост про скидки чёрной пятницы». Пусто — пост про товар или промокод ниже
    topic: Mapped[str] = mapped_column(Text, default="", server_default="")
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id", ondelete="SET NULL"))
    discount_id: Mapped[int | None] = mapped_column(ForeignKey("discounts.id", ondelete="SET NULL"))
    text: Mapped[str] = mapped_column(Text, default="", server_default="")  # HTML-разметка Telegram
    # Режим качества серии или ролика (app/services/quality.py): fast, standard, cinematic
    quality: Mapped[str] = mapped_column(String(16), default="standard", server_default="standard")
    # Серия AI-сериала (kind="episode"): сценарий в JSON — номер, сцены, реплики (app/ai/series.py)
    script: Mapped[str] = mapped_column(Text, default="", server_default="")
    # generating → draft → scheduled → publishing → published | failed
    # Серия: generating (агенты пишут) → script_ready (сценарий ждёт одобрения) → shooting (снимается) → draft → …
    status: Mapped[str] = mapped_column(String(16), default="draft", index=True)
    # Время публикации в UTC; заполняется, когда пост поставлен в очередь
    scheduled_at: Mapped[datetime | None] = mapped_column(index=True)
    published_at: Mapped[datetime | None]
    # ID сообщения в канале — по нему пост можно найти в канале
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    error: Mapped[str | None] = mapped_column(Text)
    # Копия поста в Instagram (только посты про товар: Instagram публикует лишь с фото)
    instagram_media_id: Mapped[str | None] = mapped_column(String(64))
    instagram_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    product: Mapped[Product | None] = relationship(lazy="selectin")
    discount: Mapped[Discount | None] = relationship(lazy="selectin")

    def __str__(self) -> str:
        return f"Пост #{self.id}"


class StudioActor(Base):
    """Актёр AI-студии: постоянный герой сериала. Одна внешность, характер и голос из серии в серию."""

    __tablename__ = "studio_actors"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Латиницей (anya, max): так герой назван в сценарии
    slug: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(64))  # имя по-русски
    # main — главный герой, secondary — второстепенный (их заводит кастинг-агент)
    role: Mapped[str] = mapped_column(String(16), default="secondary", server_default="secondary")
    # Внешность по-английски — для модели, которая рисует кадры
    appearance: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Характер и история по-русски — для сценариста
    personality: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Голос по-английски (тембр, манера) — видеомодель озвучивает реплики по этому описанию
    voice: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Когда сохранён портрет (var/media/cast/<slug>.jpg); пусто — портрета нет, нарисуется перед съёмкой
    portrait_at: Mapped[datetime | None]
    is_active: Mapped[bool] = mapped_column(default=True, server_default=true())
    # owner — завёл владелец, ai — придумал кастинг-агент
    created_by: Mapped[str] = mapped_column(String(8), default="owner", server_default="owner")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    def __str__(self) -> str:
        return self.name


class StudioTrack(Base):
    """Трек из музыкальной библиотеки AI-студии: загрузил владелец или сочинил AI. Файл — var/media/music/<id>.mp3."""

    __tablename__ = "studio_tracks"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(128))
    # Настроение словами («лёгкий, ироничный, утро») — по нему режиссёр подбирает трек к серии
    mood: Mapped[str] = mapped_column(Text, default="", server_default="")
    # upload — загрузил владелец, ai — сгенерирован
    source: Mapped[str] = mapped_column(String(8), default="upload", server_default="upload")
    # Запрос, по которому AI сочинил трек
    prompt: Mapped[str] = mapped_column(Text, default="", server_default="")
    duration: Mapped[float] = mapped_column(default=0, server_default="0")
    is_active: Mapped[bool] = mapped_column(default=True, server_default=true())
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    def __str__(self) -> str:
        return self.title


class StudioMessage(Base):
    """Реплика переписки владельца с AI-помощником (студией) — общая для Telegram-бота и чата в админке."""

    __tablename__ = "studio_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    role: Mapped[str] = mapped_column(String(12))  # user — владелец, assistant — помощник
    text: Mapped[str] = mapped_column(Text)
    # Откуда написал владелец: telegram или admin
    source: Mapped[str] = mapped_column(String(12), default="telegram", server_default="telegram")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class StudioJob(Base):
    """Задача AI-студии в надёжной очереди: написать сценарий серии или снять её (app/services/jobs.py).

    Переживает перезапуск: задача с пропавшим «пульсом» снова ставится в очередь и продолжает с того места,
    где остановилась (готовые кадры и ролики берутся из кэша). На одну серию — не больше одной активной задачи.
    """

    __tablename__ = "studio_jobs"
    __table_args__ = (
        Index("uq_studio_jobs_active_post", "post_id", unique=True,
              postgresql_where=text("status IN ('queued', 'running')")),
        Index("ix_studio_jobs_queue", "status", "run_after"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("channel_posts.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))  # script — написать сценарий, shoot — снять серию
    # queued — ждёт (в том числе повтора), running — выполняется, done — готово, failed — не вышло
    status: Mapped[str] = mapped_column(String(16), default="queued", server_default="queued")
    # Где сейчас задача: writing, portraits, music, prompts, frames, clips, assembly
    stage: Mapped[str] = mapped_column(String(16), default="", server_default="")
    request: Mapped[str] = mapped_column(Text, default="", server_default="")  # правка владельца к сценарию
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(default=3, server_default="3")
    error: Mapped[str | None] = mapped_column(Text)
    # Не раньше этого времени (UTC) — пауза перед повтором после временного сбоя
    run_after: Mapped[datetime] = mapped_column(default=_utcnow, server_default=func.now())
    # «Пульс» выполняющейся задачи: если давно не обновлялся — исполнитель упал, задачу можно продолжить
    heartbeat_at: Mapped[datetime | None]
    worker: Mapped[str] = mapped_column(String(64), default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class AppSetting(Base):
    """Значения, которые приложение меняет само (например, обновлённый токен Instagram)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(default=_utcnow, onupdate=_utcnow)


class Subscriber(Base):
    """Подписчик рассылки с сайта: оставил email в форме «Подпишись и получи скидку»."""

    __tablename__ = "subscribers"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True)
    # female / male / none — как в форме
    gender: Mapped[str] = mapped_column(String(8), default="none", server_default="none")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    def __str__(self) -> str:
        return self.email


class CategoryText(Base):
    """Текст о категории для её страницы на сайте — помогает поисковикам понять, что здесь продаётся."""

    __tablename__ = "category_texts"

    category: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Заголовок страницы для поисковиков (title); пусто — «<Категория> — <магазин>»
    title: Mapped[str] = mapped_column(String(160), default="", server_default="")
    text: Mapped[str] = mapped_column(Text, default="", server_default="")

    def __str__(self) -> str:
        return self.category
