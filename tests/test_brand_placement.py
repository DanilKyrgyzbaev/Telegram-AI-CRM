"""Продакт-плейсмент Moodelle и длинный режим: агент расставляет бренд, кадр получает логотип — без платных API."""

import asyncio
import io

from PIL import Image

from app.ai import studio as agents
from app.services import quality, series_video, studio


def _script(shots):
    return {"scenes": [{"place": f"p{n}", "action": "a", "characters": ["anya"], "shot": shot, "duration": 6}
                       for n, shot in enumerate(shots, 1)]}


def test_brand_manager_skips_close_ups_bad_scenes_and_caps_count(monkeypatch):
    async def fake_ask(role, system, prompt, schema, effort="medium", max_tokens=8192):
        assert role == "brand_manager" and "1–2" in system
        return {"placements": [
            {"scene": 2, "brand": "close-up bag"},  # крупный план — пропуск
            {"scene": 9, "brand": "nope"},  # нет такой сцены
            {"scene": 1, "brand": "passers-by carry Moodelle bags"},
            {"scene": 4, "brand": "Moodelle storefront behind them"},
            {"scene": 5, "brand": "third one is too many"},
        ]}
    monkeypatch.setattr(agents, "_ask", fake_ask)
    script = _script(["wide", "close_up", "medium", "medium", "wide", "medium"])
    script["scenes"][3]["brand"] = "old"  # прошлый плейсмент стирается
    asyncio.run(agents._brand_manager(script, ""))
    assert [s.get("brand") for s in script["scenes"]] == [
        "passers-by carry Moodelle bags", None, None, "Moodelle storefront behind them", None, None]


def test_brand_manager_silence_leaves_episode_without_brand(monkeypatch):
    async def silent(*args, **kwargs):
        return None
    monkeypatch.setattr(agents, "_ask", silent)
    script = _script(["wide", "medium", "medium"])
    asyncio.run(agents._brand_manager(script, ""))
    assert not any(s.get("brand") for s in script["scenes"])


def test_brand_count_scales_with_episode_length():
    assert [agents.brand_count(n) for n in (3, 5, 10)] == [1, 2, 3]


def test_brand_notes_pick_only_brand_remarks():
    verdict = {"issues": [{"text": "Пакет Moodelle слишком навязчив"}, {"text": "Реплика длинная"}]}
    assert agents._brand_notes(verdict) == "- Пакет Moodelle слишком навязчив"


def test_frame_with_brand_gets_logo_reference_and_allows_only_our_logo(monkeypatch):
    seen = {}

    async def fake_run(endpoint, payload):
        seen.update(endpoint=endpoint, payload=payload)
        return {"images": [{"url": "u"}]}

    async def fake_download(url):
        return b"jpeg"
    monkeypatch.setattr(series_video.fal, "run", fake_run)
    monkeypatch.setattr(series_video.fal, "download", fake_download)
    script = {"scenes": [{"place": "street", "action": "walks", "characters": [], "shot": "wide",
                          "brand": "passers-by carry Moodelle bags"}], "wearer": "anya"}
    shoot = series_video._shoot_for(script, {}, [])
    asyncio.run(series_video._draw(shoot, script["scenes"][0], None, ""))
    prompt = seen["payload"]["prompt"]
    assert "the only logo is the Moodelle logo" in prompt and "No text, no captions, no logos" not in prompt
    assert "Brand placement: passers-by carry Moodelle bags" in prompt
    assert len(seen["payload"]["image_urls"]) == 1 and "the Moodelle logo" in prompt
    logo = Image.open(io.BytesIO(series_video._logo_jpeg()))
    assert logo.mode == "RGB" and logo.getpixel((5, 5)) == (255, 255, 255)


def test_brand_changes_frame_key_only_when_present():
    scene = {"place": "street", "action": "walks", "characters": [], "shot": "wide"}
    shoot = series_video._shoot_for({"scenes": [scene]}, {}, [])
    before = series_video._frame_key(shoot, scene, "")
    assert series_video._frame_key(shoot, {**scene, "brand": ""}, "") == before  # прежние кадры в силе
    assert series_video._frame_key(shoot, {**scene, "brand": "bags"}, "") != before


def test_long_mode_allows_a_minute_within_budget():
    mode = quality.get("long")
    assert (mode.max_seconds, mode.max_scenes) == (60, 10) and quality.parse("длинный") == "long"
    script = {"quality": "long", "scenes": [{"duration": 6, "characters": [], "line": "x"} for _ in range(10)]}
    studio.clamp_durations(script, 0)
    seconds = sum(int(s["duration"]) for s in script["scenes"])
    assert 50 <= seconds <= 60
    assert studio.estimate_cost(script, 0)["total"] <= mode.budget


def test_every_frame_prompt_forbids_collages():
    assert "no collage" in series_video.FRAME_STYLE and "no collage" in series_video.BRAND_FRAME_STYLE
