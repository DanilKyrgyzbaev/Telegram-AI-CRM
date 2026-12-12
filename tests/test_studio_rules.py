"""Нормализация, урезание длительностей и правки сценария — с рецептами и без (старые сценарии)."""

import pytest

from app.services import studio


def test_normalize_keeps_legacy_script(legacy_script, budget):
    issues = studio.normalize(legacy_script, {"anya", "max", "liza"})
    assert issues == []
    assert legacy_script["format"] == "series"
    assert [s["duration"] for s in legacy_script["scenes"]] == [8, 8, 8]
    assert legacy_script["wearer"] == "anya"


def test_normalize_drops_invalid_recipes_and_snaps_durations(legacy_script):
    scenes = legacy_script["scenes"]
    scenes[0].update(recipe="hook_line", duration=8)  # рецепт допускает 4/6 → 8 станет 6
    scenes[1].update(recipe="flying_drone")  # нет такого — убирается
    scenes[2].update(recipe="product_reveal")  # не для серии — убирается
    studio.normalize(legacy_script, {"anya", "max", "liza"})
    assert scenes[0]["recipe"] == "hook_line" and scenes[0]["duration"] == 6
    assert scenes[0]["camera"] and scenes[0]["purpose"]
    assert scenes[1]["recipe"] == "" and scenes[2]["recipe"] == ""


def test_normalize_keeps_silent_product_scenes():
    script = {"format": "product_demo", "wearer": "anya", "scenes": [
        {"recipe": "problem_hook", "characters": ["anya"], "speaker": "anya", "line": "Опять мёрзну!", "duration": 4},
        {"recipe": "product_reveal", "duration": 4},
        {"recipe": "usage_scene", "characters": ["anya"], "speaker": "anya", "line": "Теперь тепло.", "duration": 6},
    ]}
    issues = studio.normalize(script, {"anya"})
    assert len(script["scenes"]) == 3
    assert script["scenes"][1]["line"] == "" and script["scenes"][1]["speaker"] == ""
    assert issues == []


def test_clamp_respects_recipe_minimum_and_budget(budget):
    budget.studio_budget_usd = 4.0
    script = {"scenes": [
        {"recipe": "walk_and_talk", "line": "Коротко", "characters": ["anya"], "duration": 8},  # не короче 6 с
        {"line": "Коротко", "characters": ["anya"], "duration": 8},
        {"line": "Коротко", "characters": ["anya"], "duration": 8},
        {"line": "Коротко", "characters": ["anya"], "duration": 8},
    ]}
    studio.clamp_durations(script)
    durations = [s["duration"] for s in script["scenes"]]
    assert durations[0] >= 6
    assert studio.estimate_cost(script)["total"] <= 4.0
    assert studio.total_seconds(script) <= 30


def test_clamp_never_cuts_below_the_line_length(budget):
    budget.studio_budget_usd = 1.0  # недостижимо — но реплики должны успеть прозвучать
    long_line = "Это очень длинная реплика, которой нужно восемь секунд, чтобы прозвучать"
    script = {"scenes": [{"line": long_line[:70], "characters": ["anya"], "duration": 8}] * 1}
    studio.clamp_durations(script)
    assert script["scenes"][0]["duration"] == 8


def test_estimate_cost_matches_prices():
    script = {"scenes": [{"duration": 6}, {"duration": 4}, {"duration": 8}]}
    cost = studio.estimate_cost(script, missing=1)
    assert cost["frames"] == pytest.approx(3 * 0.15)
    assert cost["video"] == pytest.approx(18 * 0.15)
    assert cost["portraits"] == pytest.approx(0.15)
    assert cost["total"] == pytest.approx(0.45 + 2.7 + 0.15)


def test_edits_respect_recipe_durations():
    scene = {"recipe": "reaction_closeup", "duration": 4}
    with pytest.raises(ValueError, match="подходит 4 с"):
        studio._fits_recipe({"format": "series"}, scene, "duration", 8)
    studio._fits_recipe({"format": "series"}, scene, "duration", 4)


def test_recipe_change_checks_format_and_resets_duration():
    with pytest.raises(ValueError, match="не для формата"):
        studio._fits_recipe({"format": "series"}, {"duration": 4}, "recipe", "product_reveal")
    scene = {"duration": 8}
    studio._fits_recipe({"format": "series"}, scene, "recipe", "hook_line")
    assert scene["duration"] == 4
    with pytest.raises(ValueError, match="неизвестный рецепт"):
        studio._value("recipe", "flying_drone", set())


def test_producer_knows_mode_limits_and_checks_previous_notes(monkeypatch):
    """Продюсер не требует длиннее рамок режима и сверяет свои прошлые замечания (доработка сходится)."""
    import asyncio
    from app.ai import studio as agents
    from app.services import quality

    seen = {}

    async def fake_ask(role, system, prompt, schema, effort="medium", max_tokens=8192):
        seen.update(system=system, prompt=prompt)
        return {"score": 8, "verdict": "approve", "strengths": "", "issues": []}
    monkeypatch.setattr(agents, "_ask", fake_ask)
    brief = agents._Brief(context="ctx", style="", product="p", library="", mode=quality.FAST)
    previous = {"score": 6, "issues": [{"target": "story", "text": "нет благодарности Максу", "blocking": False}]}
    asyncio.run(agents._producer(brief, {"scenes": []}, [], previous))
    assert "не больше 3 сцен, до 20 секунд" in seen["prompt"] and "только 4, 6, 8 с" in seen["prompt"]
    assert "нет благодарности Максу" in seen["prompt"] and "6/10" in seen["prompt"]
    assert "НЕ замечание" in seen["system"]
