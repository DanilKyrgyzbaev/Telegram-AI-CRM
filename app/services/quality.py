"""Режимы качества AI-студии (#33): быстрый, стандартный, кинематографичный, длинный (до минуты) ролик
и полноценная серия сериала (2–2,5 минуты).

Режим задаёт всё, что влияет на цену и строгость: бюджет вместе с перерисовками и пересъёмками, длину и число сцен,
сколько раз QC может перерисовать кадр, считать ли несходство лица с портретом браком, пересъёмку бракованных
роликов и проверку роликов вообще. Режим хранится в серии (ChannelPost.quality) и в сценарии (script["quality"]).

Главное правило: перерисовки кадров и пересъёмки роликов тратят деньги только из запаса режима (budget минус цена
съёмки по смете) — итог не выходит за бюджет режима.
"""

from dataclasses import dataclass

from app.config import get_settings

DEFAULT = "standard"


@dataclass(frozen=True)
class QualityMode:
    id: str
    title: str  # по-русски — для владельца
    emoji: str
    budget: float  # потолок всей серии вместе с перерисовками и пересъёмками, $
    reserve: float  # часть бюджета, которую смета оставляет на брак (перерисовки и пересъёмки), $
    max_seconds: int
    max_scenes: int
    frame_attempts: int  # сколько раз можно нарисовать кадр, если QC нашёл брак
    face_blocking: bool  # лицо не похоже на портрет — брак (перерисовать), а не замечание
    clip_retakes: bool  # переснимать бракованный ролик, если хватает запаса
    check_clips: bool  # QC смотрит готовые ролики (Claude по трём кадрам)
    # Серия не короче (с): без этого агенты экономят и пишут ролик на минуту вместо серии на две (серия #43 — 78 с)
    min_seconds: int = 0

    @property
    def length_rule(self) -> str:
        """Требование к длине для сценариста и режиссёра; пусто — короче можно."""
        if not self.min_seconds:
            return ""
        scenes = -(-self.min_seconds // 7)  # сцены в среднем по 7 с
        return (f"Режим «{self.title}»: это полноценная серия, а не короткий ролик — общая длина НЕ МЕНЬШЕ "
                f"{self.min_seconds} с (до {self.max_seconds} с): {scenes}–{self.max_scenes} сцен, сцены в основном "
                "по 6–8 с (4 с — только быстрая реакция или ответная реплика). Не экономь на длине: бюджет "
                "режима рассчитан на две минуты.")

    @property
    def shoot_budget(self) -> float:
        """Сколько смета может потратить на саму съёмку — остальное остаётся на брак."""
        return self.budget - self.reserve

    @property
    def label(self) -> str:
        return f"{self.emoji} {self.title}"


def _standard() -> QualityMode:
    settings = get_settings()
    return QualityMode(
        id="standard", title="Стандарт", emoji="🎞", budget=settings.studio_budget_usd, reserve=0.0,
        max_seconds=settings.studio_max_seconds, max_scenes=5, frame_attempts=2, face_blocking=False,
        clip_retakes=True, check_clips=True,
    )


FAST = QualityMode(id="fast", title="Быстрый", emoji="⚡", budget=3.0, reserve=0.0, max_seconds=20, max_scenes=3,
                   frame_attempts=1, face_blocking=False, clip_retakes=False, check_clips=False)
CINEMATIC = QualityMode(id="cinematic", title="Кино", emoji="🎬", budget=10.0, reserve=2.5, max_seconds=30,
                        max_scenes=5, frame_attempts=3, face_blocking=True, clip_retakes=True, check_clips=True)
# Длинная серия — до минуты: одно видео стоит ~$9 (60 с × $0.15), поэтому свой бюджет
# Запас $3: в серии #24 запаса $0.5 не хватило — замечания QC к кадрам и роликам остались неисправленными (#65)
LONG = QualityMode(id="long", title="Длинный", emoji="📺", budget=15.0, reserve=3.0, max_seconds=60, max_scenes=10,
                   frame_attempts=3, face_blocking=False, clip_retakes=True, check_clips=True)
# Серия сериала на 2–2,5 минуты: видео ~$18–22 (120–150 с × $0.15) + кадры ~$3, запас $4 на брак.
# Сцен до 20: при 6–8 с на сцену это и есть две минуты живого действия
SERIES = QualityMode(id="series", title="Сериал", emoji="🍿", budget=28.0, reserve=4.0, max_seconds=150,
                     max_scenes=20, frame_attempts=2, face_blocking=False, clip_retakes=True, check_clips=True,
                     min_seconds=120)
IDS = ("fast", "standard", "cinematic", "long", "series")
# Как владелец называет режим словами (команды бота, AI-помощник)
ALIASES = {"быстр": "fast", "fast": "fast", "дешев": "fast", "стандарт": "standard", "обычн": "standard",
           "standard": "standard", "кино": "cinematic", "кинемат": "cinematic", "cinematic": "cinematic",
           "дорог": "cinematic", "качеств": "cinematic", "длин": "long", "long": "long", "минут": "long",
           "сериал": "series", "series": "series", "полн": "series"}

# Цена кадра на fal.ai, $ — по модели картинок (неизвестная модель — по самой дорогой)
FRAME_PRICES = {"fal-ai/nano-banana-pro": 0.15, "fal-ai/nano-banana-2": 0.08, "google/nano-banana-2.1": 0.08}
DEFAULT_FRAME_PRICE = 0.15


def get(mode_id: str | None) -> QualityMode:
    """Режим по id; неизвестный — стандартный."""
    return {"fast": FAST, "cinematic": CINEMATIC, "long": LONG, "series": SERIES}.get(mode_id or DEFAULT) or _standard()


def of(script: dict) -> QualityMode:
    return get(script.get("quality"))


def parse(word: str) -> str | None:
    """Режим по слову владельца («быстрый», «кино»…) или None."""
    word = word.strip().lower()
    return next((mode for prefix, mode in ALIASES.items() if word.startswith(prefix)), None)


def image_model(mode: QualityMode) -> str:
    """Модель кадров режима: у быстрого может быть своя, более дешёвая (STUDIO_FAST_IMAGE_MODEL)."""
    settings = get_settings()
    if mode.id == "fast" and settings.studio_fast_image_model:
        return settings.studio_fast_image_model
    return settings.studio_image_model


def frame_price(mode: QualityMode) -> float:
    return FRAME_PRICES.get(image_model(mode), DEFAULT_FRAME_PRICE)
