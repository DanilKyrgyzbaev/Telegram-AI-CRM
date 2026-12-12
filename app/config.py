from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Значения из .env.example: с ними запускаться нельзя — они известны всем, кто видел репозиторий
INSECURE_SECRETS = {"", "change-me"}
MIN_SECRET_LENGTH = 16


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    bot_token: str
    channel_url: str = ""
    # @username или числовой ID канала (-100...). Бот должен быть админом канала
    channel_id: str = ""
    # True — AI-менеджер отвечает только подписчикам канала
    require_subscription: bool = False
    # True — посты, которые AI написал сам (новый товар, промокод), публикуются в канал без подтверждения
    channel_autopublish: bool = False
    # Ежедневный контент-план: утром AI готовит пост (канал + Instagram) и сторис (Instagram),
    # черновики приходят админам на одобрение. Время — в часовом поясе TIMEZONE, формат ЧЧ:ММ
    content_plan_enabled: bool = False
    content_drafts_time: str = "08:00"
    content_post_time: str = "10:00"
    content_story_time: str = "18:00"
    # Reels (видео из фото товара) в контент-плане: время публикации ЧЧ:ММ; пусто — Reels не готовятся
    content_reel_time: str = ""
    # Куда складывать готовые видео Reels (в Docker — общий том для бота и сайта)
    media_dir: str = "var/media"
    # Название бренда для постов в канал и ссылка на все его товары на WB (кнопка под постом)
    shop_name: str = ""
    shop_url: str = ""
    # Владелец магазина и почта для обращений — на странице политики конфиденциальности
    shop_legal_name: str = ""
    contact_email: str = ""
    # Instagram магазина — кнопка под постами в канале
    instagram_url: str = ""
    # Коды подтверждения сайта в Google Search Console и Яндекс Вебмастере (только сам код из meta-тега)
    google_site_verification: str = ""
    yandex_verification: str = ""
    # Домен сервера (тот же, что для HTTPS админки). Нужен Instagram: он сам скачивает фото для постов
    domain: str = ""
    # Instagram API (вход через Instagram). Пусто — интеграция выключена
    instagram_account_id: str = ""
    instagram_access_token: str = ""
    # App Secret приложения Meta — им проверяем, что webhook прислал именно Meta
    instagram_app_secret: str = ""
    # Любая строка; та же вписывается в настройках webhook в кабинете Meta
    instagram_verify_token: str = ""
    instagram_api_version: str = "v23.0"
    # graph.instagram.com — токен входа через Instagram (60 дней, продлевается сам);
    # graph.facebook.com — бессрочный токен системного пользователя (единый вход, новые приложения Meta)
    instagram_graph_host: str = "graph.instagram.com"
    # WhatsApp Cloud API (то же приложение Meta). Пусто — интеграция выключена
    whatsapp_phone_number_id: str = ""
    whatsapp_access_token: str = ""
    # Любая строка; та же вписывается в настройках webhook WhatsApp в кабинете Meta
    whatsapp_verify_token: str = ""
    # Номер для покупателей в международном формате (+996…) — ссылка wa.me на сайте и в ответах AI
    whatsapp_number: str = ""
    # fal.ai — генерация видео для AI-сериала (кадры и ролики со звуком). Пусто — сериал выключен
    fal_key: str = ""
    # AI-студия: потолок цены серии в долларах и длины в секундах — режиссёр укладывается в них
    studio_budget_usd: float = 5.0
    studio_max_seconds: int = 30
    # Модель кадров и портретов на fal.ai (для правки по образцам к ней добавляется /edit)
    studio_image_model: str = "fal-ai/nano-banana-pro"
    # Модель кадров для быстрого режима (#33), например google/nano-banana-2.1 ($0,08); пусто — та же, что выше
    studio_fast_image_model: str = ""
    # Модель музыки на fal.ai: fal-ai/lyria2 ($0,10 за 30 с, выбрана на слух) или cassetteai/music-generator
    # (дешевле — $0,02 за минуту)
    studio_music_model: str = "fal-ai/lyria2"
    database_url: str = "postgresql+asyncpg://crm:crm@localhost:5432/crm"
    ai_model: str = "claude-opus-5-5"
    admin_api_key: str = ""
    # Вход в веб-админку /admin. Пустой пароль — вход запрещён
    admin_username: str = "admin"
    admin_password: str = ""
    # Ключ для подписи cookie сессии админки
    secret_key: str = ""
    # Telegram ID админов, которым доступны команды бота вроде /broadcast
    admin_ids: list[int] = []
    # Часовой пояс, в котором админ вводит время отложенных рассылок в боте
    timezone: str = "UTC"
    # Сколько сообщений клиента AI-менеджер обрабатывает за минуту и за сутки. 0 — без лимита
    ai_messages_per_minute: int = 5
    ai_messages_per_day: int = 50
    # Повторный скан QR того же товара в течение стольких дней не считается новой покупкой
    qr_repeat_days: int = 30
    # Сколько разных QR один клиент может отсканировать за сутки. 0 — без лимита
    qr_scans_per_day: int = 5

    @property
    def site_url(self) -> str | None:
        """Адрес сайта магазина (каталог, размеры, доставка) — для бота и AI."""
        return f"https://{self.domain}" if self.domain else None

    def shop_links(self) -> str:
        """Где ещё найти магазин — строки для промптов AI (консультант и помощник владельца)."""
        lines = []
        if site := self.site_url:
            lines += [
                f"- Сайт: {site} — каталог с фото и ценами, кнопки «Купить на Wildberries»",
                f"  - таблицы размеров: {site}/sizes; доставка и оплата: {site}/delivery; "
                f"обмен и возврат: {site}/returns; о бренде: {site}/about; контакты: {site}/contacts",
                f"  - страница товара: {site}/product/<номер товара #>",
            ]
        if self.shop_url:
            lines.append(f"- Все товары на Wildberries: {self.shop_url}")
        if self.channel_url:
            lines.append(f"- Telegram-канал: {self.channel_url}")
        if self.instagram_url:
            lines.append(f"- Instagram: {self.instagram_url}")
        if url := self.whatsapp_url:
            lines.append(f"- WhatsApp: {url}")
        return "\n".join(lines) or "—"

    @property
    def whatsapp_url(self) -> str | None:
        digits = "".join(c for c in self.whatsapp_number if c.isdigit())
        return f"https://wa.me/{digits}" if digits else None

    @property
    def whatsapp_enabled(self) -> bool:
        return bool(self.whatsapp_phone_number_id and self.whatsapp_access_token)

    @property
    def series_enabled(self) -> bool:
        return bool(self.fal_key)

    @property
    def instagram_enabled(self) -> bool:
        return bool(self.instagram_account_id and self.instagram_access_token)

    @model_validator(mode="after")
    def _check_secrets(self) -> "Settings":
        for name in ("secret_key", "admin_api_key"):
            value = getattr(self, name)
            if value in INSECURE_SECRETS or len(value) < MIN_SECRET_LENGTH:
                raise ValueError(
                    f"{name.upper()} в .env не задан или слишком простой. "
                    f"Сгенерируйте свой (не короче {MIN_SECRET_LENGTH} символов): openssl rand -hex 32"
                )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
