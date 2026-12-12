"""Каталог шот-рецептов AI-студии: проверенные типы кадров для серий и товарной рекламы.

Рецепт — не «красивый кадр», а цельный набор: зачем кадр в ролике (purpose), сколько он длится, какой план и движение
камеры, что обязано быть в кадре и правила для генераторов. Режиссёр выбирает рецепт для сцены, код подставляет
его настройки по умолчанию и проверяет длительность и формат (app/services/storyboard.py).

Каталог — данные: новый рецепт добавляется сюда без изменения логики; при загрузке модуля он проверяется.
"""

from dataclasses import dataclass
from typing import Literal

# Форматы роликов. Первая итерация — серия и товарная сцена; остальные форматы эпика (#27) добавятся рецептами
Format = Literal["series", "product_demo"]
FORMATS: tuple[str, ...] = ("series", "product_demo")
FORMAT_LABELS = {"series": "серия", "product_demo": "товарная реклама"}

# Что умеет видеомодель (Veo 3.1): длительность сцены в секундах и планы
DURATIONS = (4, 6, 8)
SHOTS = ("wide", "medium", "close_up", "over_shoulder", "insert")
# Откуда берётся ключевой кадр: генерируется по референсам или берётся с фото WB (задача #32)
KeyframeSource = Literal["generated", "wb_photo"]


@dataclass(frozen=True)
class ShotRecipe:
    id: str
    title: str  # по-русски — для владельца
    purpose: str  # зачем кадр в ролике, по-русски
    formats: tuple[str, ...]
    durations: tuple[int, ...]  # допустимые длительности, подмножество DURATIONS
    default_duration: int
    shot: str  # план из SHOTS
    camera: str  # движение камеры по умолчанию, по-английски
    rules: str  # правила для генераторов, по-английски
    needs_product: bool = False  # наша вещь обязана быть видна целиком или крупно
    needs_actor: bool = True  # в кадре нужен хотя бы один герой
    speech: bool = True  # в сцене звучит реплика
    overlay: bool = False  # в кадр можно добавить текст поверх (оффер, цена) — накладывает код при сборке
    keyframe_source: str = "generated"


RECIPES: tuple[ShotRecipe, ...] = (
    # ── Серия ──────────────────────────────────────────────────────────
    ShotRecipe(
        id="hook_line", title="Крючок-реплика", purpose="Цепляет в первые 2 секунды: неожиданная реплика героя",
        formats=("series",), durations=(4, 6), default_duration=4, shot="medium", camera="slow push-in",
        rules="Start mid-action, the speaker faces the camera three-quarter, expressive emotion from the first frame.",
    ),
    ShotRecipe(
        id="two_shot_dialogue", title="Диалог вдвоём", purpose="Два героя в одном кадре обмениваются репликами",
        formats=("series",), durations=(4, 6, 8), default_duration=6, shot="medium", camera="static",
        rules="Both characters fully in frame, no physical contact, clear eye-lines, the speaker slightly closer.",
    ),
    ShotRecipe(
        id="walk_and_talk", title="Разговор на ходу", purpose="Движение и динамика: герой идёт и говорит",
        formats=("series",), durations=(6, 8), default_duration=6, shot="wide", camera="handheld follow",
        rules="Characters walk toward the camera at a calm pace, whole figures visible, simple background.",
        needs_product=True,
    ),
    ShotRecipe(
        id="reaction_closeup", title="Реакция крупно", purpose="Эмоция героя на событие — без длинной реплики",
        formats=("series",), durations=(4,), default_duration=4, shot="close_up", camera="static",
        rules="Face and shoulders, one clear emotion, minimal movement.",
    ),
    ShotRecipe(
        id="outfit_reveal", title="Образ целиком", purpose="Наша вещь видна целиком на герое — естественно, в сюжете",
        formats=("series",), durations=(4, 6), default_duration=6, shot="wide", camera="slow pan",
        rules="Full figure head to shoes, the garment from the product photos unobstructed, natural pose.",
        needs_product=True,
    ),
    ShotRecipe(
        id="cliffhanger", title="Обрыв", purpose="Финал серии: интрига, чтобы ждали следующую",
        formats=("series",), durations=(4, 6), default_duration=4, shot="close_up", camera="slow push-in",
        rules="Hold on the surprised or thoughtful face, end on a still moment.",
    ),
    # ── Товарная реклама ───────────────────────────────────────────────
    ShotRecipe(
        id="problem_hook", title="Проблема клиента", purpose="Крючок: узнаваемая ситуация, которую решает вещь",
        formats=("product_demo",), durations=(4, 6), default_duration=4, shot="medium", camera="handheld follow",
        rules="Relatable everyday moment, one person, clear emotion; the problem is visible without words.",
    ),
    ShotRecipe(
        id="product_reveal", title="Показ товара", purpose="Вещь крупно и целиком: цвет, фактура, силуэт",
        formats=("product_demo",), durations=(4, 6), default_duration=4, shot="medium", camera="slow orbit",
        rules="The garment from the product photos is the hero of the frame, exact color and details, clean "
              "neutral background, no text.",
        needs_product=True, needs_actor=False, speech=False, keyframe_source="wb_photo",
    ),
    ShotRecipe(
        id="detail_insert", title="Деталь", purpose="Крупно деталь вещи: ткань, молния, карман, шов",
        formats=("product_demo",), durations=(4,), default_duration=4, shot="insert", camera="slow push-in",
        rules="Macro close-up of one garment detail exactly as on the product photos, shallow depth of field.",
        needs_product=True, needs_actor=False, speech=False, keyframe_source="wb_photo",
    ),
    ShotRecipe(
        id="usage_scene", title="Сцена использования", purpose="Человек носит вещь в реальной ситуации",
        formats=("product_demo",), durations=(6, 8), default_duration=6, shot="wide", camera="handheld follow",
        rules="Whole figure in motion in a real setting, the garment from the product photos clearly visible.",
        needs_product=True,
    ),
    ShotRecipe(
        id="effect_result", title="Эффект", purpose="Результат: уверенность, комфорт, комплимент окружающих",
        formats=("product_demo",), durations=(4, 6), default_duration=4, shot="medium", camera="slow push-in",
        rules="Confident smile or relaxed pose, the garment visible, warm light.",
        needs_product=True,
    ),
    ShotRecipe(
        id="cta_end", title="Призыв", purpose="Финал: вещь и оффер — текст и цену накладывает код",
        formats=("product_demo",), durations=(4,), default_duration=4, shot="medium", camera="static",
        rules="Calm hero frame of the garment with empty space at the top for an overlay, no text in the image.",
        needs_product=True, needs_actor=False, speech=False, overlay=True, keyframe_source="wb_photo",
    ),
)


class RecipeError(ValueError):
    """Ошибка в каталоге рецептов (при загрузке) или неизвестный рецепт."""


def _check(recipe: ShotRecipe) -> None:
    if not recipe.id or not recipe.id.replace("_", "").isalnum() or recipe.id != recipe.id.lower():
        raise RecipeError(f"рецепт «{recipe.id}»: id — латиница в нижнем регистре и _")
    if not recipe.formats or any(f not in FORMATS for f in recipe.formats):
        raise RecipeError(f"рецепт «{recipe.id}»: неизвестный формат {recipe.formats}")
    if not recipe.durations or any(d not in DURATIONS for d in recipe.durations):
        raise RecipeError(f"рецепт «{recipe.id}»: длительности {recipe.durations} — только из {DURATIONS}")
    if recipe.default_duration not in recipe.durations:
        raise RecipeError(f"рецепт «{recipe.id}»: длительность по умолчанию не из списка допустимых")
    if recipe.shot not in SHOTS:
        raise RecipeError(f"рецепт «{recipe.id}»: план «{recipe.shot}» — один из {SHOTS}")
    if recipe.keyframe_source not in ("generated", "wb_photo"):
        raise RecipeError(f"рецепт «{recipe.id}»: источник кадра «{recipe.keyframe_source}»")
    if recipe.keyframe_source == "wb_photo" and not recipe.needs_product:
        raise RecipeError(f"рецепт «{recipe.id}»: кадр из фото WB имеет смысл только для товарного плана")


def _build(recipes: tuple[ShotRecipe, ...]) -> dict[str, ShotRecipe]:
    registry: dict[str, ShotRecipe] = {}
    for recipe in recipes:
        _check(recipe)
        if recipe.id in registry:
            raise RecipeError(f"рецепт «{recipe.id}» описан дважды")
        registry[recipe.id] = recipe
    return registry


REGISTRY = _build(RECIPES)


def get(recipe_id: str) -> ShotRecipe:
    """Рецепт по id. RecipeError — такого рецепта нет."""
    try:
        return REGISTRY[recipe_id]
    except KeyError:
        raise RecipeError(f"неизвестный рецепт «{recipe_id}»") from None


def for_format(fmt: str) -> list[ShotRecipe]:
    return [r for r in RECIPES if fmt in r.formats]


def catalog_text(fmt: str) -> str:
    """Рецепты формата для агента-режиссёра: id, назначение, длительности, план."""
    return "\n".join(
        f"- {r.id}: {r.purpose} ({'/'.join(map(str, r.durations))} с, план {r.shot}"
        f"{', вещь обязательно в кадре' if r.needs_product else ''}{', без реплики' if not r.speech else ''})"
        for r in for_format(fmt)
    )
