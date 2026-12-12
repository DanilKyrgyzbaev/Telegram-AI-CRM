import pytest

from app.services.storyboard import Storyboard, StoryboardScene, apply_recipe, check, nearest_duration
from app.services import shot_recipes


def test_legacy_script_parses_with_defaults(legacy_script):
    board = Storyboard.from_script(legacy_script)
    assert board.format == "series"
    assert [s.duration for s in board.scenes] == [8, 8, 8]
    assert all(s.recipe == "" for s in board.scenes)
    assert check(board) == []


def test_round_trip_keeps_unknown_fields(legacy_script):
    legacy_script["scenes"][0]["prompts"] = {"for": "abc", "keyframe": "kf"}
    legacy_script["scenes"][1]["duration"] = "6"  # старые ответы агентов — строкой
    script = Storyboard.from_script(legacy_script).to_script()
    assert script["critic"] == {"score": 7, "issues": []}
    assert script["title"] == "Опаздываю"
    assert script["scenes"][0]["prompts"]["keyframe"] == "kf"
    assert script["scenes"][1]["duration"] == 6


def test_product_demo_board_without_actors_or_lines():
    board = Storyboard(format="product_demo", scenes=[
        StoryboardScene(recipe="problem_hook", characters=["anya"], speaker="anya", line="Опять мёрзну!", duration=4),
        StoryboardScene(recipe="product_reveal", duration=4),
        StoryboardScene(recipe="detail_insert", duration=4),
        StoryboardScene(recipe="cta_end", duration=4, overlay="−20% до воскресенья"),
    ])
    assert check(board) == []
    assert board.scenes[3].recipe_obj.overlay


@pytest.mark.parametrize("scene, fmt, expected", [
    (StoryboardScene(recipe="flying_drone", duration=4), "series", "неизвестный рецепт «flying_drone»"),
    (StoryboardScene(recipe="reaction_closeup", duration=8, characters=["anya"], line="Что?!"), "series",
     "не подходит рецепту «reaction_closeup» (можно: 4 с)"),
    (StoryboardScene(recipe="hook_line", duration=5, characters=["anya"], line="Ну и?"), "series",
     "видеомодель умеет только 4, 6, 8 с"),
    (StoryboardScene(recipe="product_reveal", duration=4), "series", "не для формата «series»"),
    (StoryboardScene(recipe="hook_line", duration=4, line="Эй!"), "series", "нужен герой"),
    (StoryboardScene(recipe="two_shot_dialogue", duration=6, characters=["anya", "max"]), "series",
     "звучит реплика"),
])
def test_check_reports_problems_explicitly(scene, fmt, expected):
    issues = check(Storyboard(format=fmt, scenes=[scene]))
    assert any(expected in issue for issue in issues), issues


def test_check_unknown_format():
    assert any("неизвестный формат" in i for i in check(Storyboard(format="cartoon")))


def test_check_product_shot_needs_the_wearer_in_frame():
    scene = StoryboardScene(recipe="outfit_reveal", duration=6, characters=["max"], line="Ну как?")
    issues = check(Storyboard(scenes=[scene]), wearer="anya")
    assert any("владельца нет в кадре" in i for i in issues)
    assert check(Storyboard(scenes=[scene]), wearer="max") == []


def test_check_duration_and_budget_limits():
    scenes = [StoryboardScene(duration=8, characters=["anya"], line="Реплика") for _ in range(4)]
    issues = check(Storyboard(scenes=scenes), budget=5.0, max_seconds=30, frame_price=0.15, second_price=0.15)
    assert any("длиннее 30 с" in i for i in issues)
    assert any("дороже бюджета $5.00" in i for i in issues)
    assert check(Storyboard(scenes=scenes[:3]), budget=5.0, max_seconds=30, frame_price=0.15,
                 second_price=0.15) == []


def test_apply_recipe_fills_defaults_and_snaps_duration():
    scene = StoryboardScene(duration=8, shot="wide", camera="")
    apply_recipe(scene, shot_recipes.get("reaction_closeup"))
    assert (scene.recipe, scene.duration, scene.camera) == ("reaction_closeup", 4, "static")
    assert scene.shot == "wide"  # план режиссёра не перетирается
    assert scene.purpose


def test_nearest_duration_prefers_cheaper_on_tie():
    assert nearest_duration(5, (4, 6)) == 4
    assert nearest_duration(8, (4, 6)) == 6
    assert nearest_duration(7, (6, 8)) == 6
