"""Единый формат раскадровки AI-студии — для серии и для товарной рекламы.

Раскадровка хранится там же, где сценарий серии (ChannelPost.script, JSON), и совместима со старыми сценариями:
у них нет формата и рецептов — тогда это серия, а сцены без рецепта проверяются по общим правилам.
Неизвестные поля (оценка продюсера, отчёт QC, промпты) сохраняются как есть.

Здесь только «контракт» и проверки без побочных эффектов: модели (Storyboard, StoryboardScene), подстановка
настроек рецепта (apply_recipe) и проверка раскадровки (check) — с явными сообщениями о неизвестных рецептах,
недопустимых длительностях, формате, длине и бюджете.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services import shot_recipes
from app.services.shot_recipes import DURATIONS, FORMATS, SHOTS, RecipeError, ShotRecipe


def wears_garment(script: dict[str, Any], scene: dict[str, Any]) -> bool:
    """В сцене есть герой, который носит нашу вещь, и по сюжету он в ней. До переодевания (Даша в деловом костюме
    в серии #43) — нет: тогда генератор не одевает героя в вещь, а QC не ищет её в кадре."""
    return bool(script.get("wearer")) and script["wearer"] in (scene.get("characters") or []) \
        and scene.get("wears_garment", True) is not False


class StoryboardScene(BaseModel):
    """Сцена раскадровки. Поля сцены серии (место, действие, реплика…) + рецепт, назначение и текст поверх кадра."""

    model_config = ConfigDict(extra="allow")

    recipe: str = ""
    purpose: str = ""
    place: str = ""
    location: str = ""
    action: str = ""
    characters: list[str] = Field(default_factory=list)
    speaker: str = ""
    line: str = ""
    sound: str = ""
    shot: str = "medium"
    camera: str = ""
    lighting: str = ""
    duration: int = 8
    # Текст поверх кадра (оффер, цена) — накладывает код при сборке, не генератор
    overlay: str = ""

    @field_validator("duration", mode="before")
    @classmethod
    def _duration(cls, value: Any) -> int:
        # Старые сценарии и ответы агентов хранят длительность строкой («8»)
        try:
            return int(value)
        except (TypeError, ValueError):
            return 8

    @field_validator("characters", mode="before")
    @classmethod
    def _characters(cls, value: Any) -> list[str]:
        return [str(c) for c in value] if isinstance(value, list) else []

    @property
    def recipe_obj(self) -> ShotRecipe | None:
        return shot_recipes.REGISTRY.get(self.recipe) if self.recipe else None


class Storyboard(BaseModel):
    """Раскадровка ролика: формат и сцены. Прочие поля сценария (название, подпись, критик…) сохраняются как есть."""

    model_config = ConfigDict(extra="allow")

    format: str = "series"
    scenes: list[StoryboardScene] = Field(default_factory=list)

    @classmethod
    def from_script(cls, script: dict[str, Any]) -> "Storyboard":
        """Из JSON сценария (в том числе старого, без формата и рецептов)."""
        return cls.model_validate(script or {})

    def to_script(self) -> dict[str, Any]:
        """Обратно в JSON сценария. Старый сценарий после разбора и сборки остаётся тем же (плюс поля по умолчанию)."""
        return self.model_dump()

    @property
    def seconds(self) -> int:
        return sum(s.duration for s in self.scenes)


def apply_recipe(scene: StoryboardScene, recipe: ShotRecipe) -> None:
    """Подставляет настройки рецепта туда, где их не задал режиссёр, и приводит длительность к допустимой."""
    scene.recipe = recipe.id
    scene.purpose = scene.purpose or recipe.purpose
    scene.shot = recipe.shot if scene.shot not in SHOTS else scene.shot
    scene.camera = scene.camera or recipe.camera
    if scene.duration not in recipe.durations:
        scene.duration = nearest_duration(scene.duration, recipe.durations)


def nearest_duration(duration: int, allowed: tuple[int, ...]) -> int:
    """Ближайшая допустимая длительность (при равенстве — меньшая: так дешевле)."""
    return min(allowed, key=lambda d: (abs(d - duration), d))


def allowed_durations(scene: StoryboardScene) -> tuple[int, ...]:
    recipe = scene.recipe_obj
    return recipe.durations if recipe else DURATIONS


def check(board: Storyboard, *, budget: float | None = None, max_seconds: int | None = None,
          frame_price: float = 0.0, second_price: float = 0.0, wearer: str = "") -> list[str]:
    """Проблемы раскадровки — по-русски, для агентов и владельца. Пусто — всё в порядке.

    Проверяются формат, рецепты (существует ли, подходит ли формату), длительности (из DURATIONS и из рецепта),
    обязательные элементы рецепта (герой, реплика, наша вещь на герое) и, если заданы, длина и бюджет.
    """
    issues: list[str] = []
    if board.format not in FORMATS:
        issues.append(f"неизвестный формат «{board.format}» — допустимы: {', '.join(FORMATS)}")
    for n, scene in enumerate(board.scenes, 1):
        where = f"сцена {n}"
        if scene.duration not in DURATIONS:
            issues.append(f"{where}: длительность {scene.duration} с — видеомодель умеет только "
                          f"{', '.join(map(str, DURATIONS))} с")
        if scene.shot not in SHOTS:
            issues.append(f"{where}: неизвестный план «{scene.shot}»")
        if not scene.recipe:
            continue
        try:
            recipe = shot_recipes.get(scene.recipe)
        except RecipeError as e:
            issues.append(f"{where}: {e}")
            continue
        if board.format not in recipe.formats:
            issues.append(f"{where}: рецепт «{recipe.id}» не для формата «{board.format}»")
        if scene.duration not in recipe.durations:
            issues.append(f"{where}: длительность {scene.duration} с не подходит рецепту «{recipe.id}» "
                          f"(можно: {', '.join(map(str, recipe.durations))} с)")
        if recipe.needs_actor and not scene.characters:
            issues.append(f"{where}: рецепту «{recipe.id}» нужен герой в кадре")
        if recipe.speech and not scene.line.strip():
            issues.append(f"{where}: в рецепте «{recipe.id}» звучит реплика, а её нет")
        if recipe.needs_product and recipe.needs_actor and wearer and wearer not in scene.characters:
            issues.append(f"{where}: рецепт «{recipe.id}» показывает нашу вещь, а её владельца нет в кадре")
    if max_seconds is not None and board.seconds > max_seconds:
        issues.append(f"ролик {board.seconds} с — длиннее {max_seconds} с")
    if budget is not None:
        cost = len(board.scenes) * frame_price + board.seconds * second_price
        if cost > budget:
            issues.append(f"съёмка стоит ${cost:.2f} — дороже бюджета ${budget:.2f}")
    return issues
