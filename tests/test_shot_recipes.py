import pytest

from app.services import shot_recipes
from app.services.shot_recipes import DURATIONS, RecipeError, ShotRecipe


def test_registry_is_valid_and_covers_both_formats():
    assert len(shot_recipes.REGISTRY) == len(shot_recipes.RECIPES)
    for fmt in shot_recipes.FORMATS:
        assert shot_recipes.for_format(fmt), f"нет рецептов для формата {fmt}"
    for recipe in shot_recipes.RECIPES:
        assert set(recipe.durations) <= set(DURATIONS)
        assert recipe.default_duration in recipe.durations


def test_lookup_known_and_unknown():
    assert shot_recipes.get("product_reveal").needs_product
    with pytest.raises(RecipeError, match="неизвестный рецепт «flying_drone»"):
        shot_recipes.get("flying_drone")


def _recipe(**overrides) -> ShotRecipe:
    fields = dict(id="test_shot", title="Тест", purpose="тест", formats=("series",), durations=(4, 6),
                  default_duration=4, shot="medium", camera="static", rules="rules")
    return ShotRecipe(**{**fields, **overrides})


@pytest.mark.parametrize("overrides, message", [
    ({"durations": (5,), "default_duration": 5}, "длительности"),
    ({"default_duration": 8}, "по умолчанию"),
    ({"formats": ("cartoon",)}, "формат"),
    ({"shot": "drone"}, "план"),
    ({"id": "Bad-Id"}, "id"),
    ({"keyframe_source": "wb_photo"}, "фото WB"),
])
def test_catalog_validation_rejects_bad_recipes(overrides, message):
    with pytest.raises(RecipeError, match=message):
        shot_recipes._build((_recipe(**overrides),))


def test_catalog_rejects_duplicates():
    with pytest.raises(RecipeError, match="дважды"):
        shot_recipes._build((_recipe(), _recipe()))


def test_catalog_text_lists_only_format_recipes():
    text = shot_recipes.catalog_text("series")
    assert "hook_line" in text and "product_reveal" not in text
    assert "product_reveal" in shot_recipes.catalog_text("product_demo")
