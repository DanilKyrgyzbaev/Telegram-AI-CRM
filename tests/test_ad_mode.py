"""Рекламный режим и кадры из фото WB (#32) — без сети и платных API."""

import asyncio
import io
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from app.ai import product_analyst, series as series_ai, studio as studio_ai
from app.services import series_video, studio, wb_keyframes
from app.services.reel_video import _end_card
from app.services.series_video import CastMember


def _jpeg(size=(900, 1200), color=(60, 90, 140)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "JPEG")
    return buffer.getvalue()


AD = {"format": "product_demo", "wb_photo": 2, "wearer": "anya", "outfit": "the garment from the product photos", "offer": "Тёплые",
      "caption": "Худи на зиму #худи", "scenes": [
          {"recipe": "problem_hook", "characters": ["anya"], "speaker": "anya", "line": "Опять мёрзну!", "duration": 4,
           "place": "street", "action": "shivers"},
          {"recipe": "product_reveal", "duration": 4},
          {"recipe": "detail_insert", "duration": 4},
          {"recipe": "usage_scene", "characters": ["anya"], "speaker": "anya", "line": "Теперь тепло.", "duration": 6,
           "place": "park", "action": "walks"},
          {"recipe": "cta_end", "duration": 4},
      ]}


def test_keyframe_source_follows_recipe_and_clean_photo():
    assert wb_keyframes.keyframe_source({"recipe": "product_reveal"}, {"wb_photo": 2}) == "wb_photo"
    assert wb_keyframes.keyframe_source({"recipe": "usage_scene"}, {"wb_photo": 2}) == "generated"
    assert wb_keyframes.keyframe_source({}) == "generated"
    # нет «чистого» фото без надписей — товарный кадр рисует модель, а не берётся с инфографики
    assert wb_keyframes.keyframe_source({"recipe": "product_reveal"}, {"wb_photo": 0}) == "generated"


@pytest.mark.parametrize("recipe", ["product_reveal", "detail_insert", "cta_end"])
def test_wb_keyframe_is_vertical_full_hd(recipe):
    frame = Image.open(io.BytesIO(wb_keyframes.compose(_jpeg(), recipe)))
    assert frame.size == (1080, 1920)


def test_without_clean_photo_product_frames_cost_money():
    assert studio.estimate_cost({**AD, "wb_photo": 0})["frames"] == pytest.approx(5 * 0.15)


def test_wb_frames_are_free_in_estimates():
    cost = studio.estimate_cost(AD)
    assert cost["frames"] == pytest.approx(2 * 0.15)  # рисуются только сцены с человеком
    assert series_video.shoot_price(AD) == pytest.approx(2 * 0.15 + 22 * 0.15)


def test_wb_frame_key_ignores_image_model_and_story(monkeypatch):
    cast = {"anya": CastMember("anya", "Аня", "look", "voice", b"p")}
    keys = series_video.frame_keys(AD, cast)
    monkeypatch.setattr(series_video.get_settings(), "studio_image_model", "google/nano-banana-2.1")
    other = series_video.frame_keys({**AD, "outfit": "something else"}, cast)
    assert keys[1] == other[1] and keys[2] == other[2]  # кадры из фото WB
    assert keys[0] != other[0]  # сгенерированный кадр зависит от модели и образа


def test_wb_scenes_drawn_without_image_model(tmp_path, monkeypatch):
    monkeypatch.setattr(series_video.get_settings(), "media_dir", str(tmp_path))
    drawn = []

    async def fake_run(endpoint, payload):
        drawn.append(endpoint)
        return {"images": [{"url": "img"}]}

    async def fake_download(url):
        return _jpeg((576, 1024))

    async def photos(article, n):
        return [_jpeg(), _jpeg(color=(120, 60, 60))]

    async def accept(*a, **k):
        from app.ai.qc import Verdict
        return Verdict()
    monkeypatch.setattr(series_video.fal, "run", fake_run)
    monkeypatch.setattr(series_video.fal, "download", fake_download)
    monkeypatch.setattr(series_video, "product_photos", photos)

    async def hero(article, number):
        assert number == 2  # «чистое» фото из карточки
        return _jpeg(color=(20, 20, 20))
    monkeypatch.setattr(series_video, "product_photo", hero)
    monkeypatch.setattr(series_video.qc, "check_keyframe", accept)
    post = NS(id=901, product=NS(name="Худи", price=2990, wb_article=1))
    cast = {"anya": CastMember("anya", "Аня", "look", "voice", b"p")}
    script = {**AD, "scenes": [dict(s) for s in AD["scenes"]]}
    paths = asyncio.run(series_video.draw_keyframes(post, script, cast))
    assert all(p.exists() for p in paths)
    assert len(drawn) == 2  # 3 товарных кадра — из фото, модель рисовала только 2 сцены с человеком
    assert script["spend"]["frames"] == pytest.approx(0.30)


def test_normalize_ad_without_people():
    script = {"format": "product_demo", "wearer": "", "scenes": [
        {"recipe": "product_reveal", "duration": 4}, {"recipe": "detail_insert", "duration": 4},
        {"recipe": "cta_end", "duration": 4}]}
    assert studio.normalize(script, {"anya"}) == []
    assert script["wearer"] == "" and len(script["scenes"]) == 3


def test_ad_caption_has_no_series_footer():
    caption = series_ai.episode_caption({**AD, "number": None})
    assert "серия" not in caption.lower() and "Видео создано с помощью AI" in caption
    episode = series_ai.episode_caption({"caption": "Серия", "number": 3})
    assert "серия 3" in episode


def test_writer_recipe_is_kept_over_director():
    brief = studio_ai._Brief(context="", style="", product="", library="", ad=True)
    story = {"scenes": [{"recipe": "product_reveal", "line": ""}, {"recipe": "", "line": "Эй"}]}
    direction = {"scenes": [{"recipe": "usage_scene", "shot": "wide", "duration": "6"},
                            {"recipe": "problem_hook", "shot": "medium", "duration": "4"}],
                 "music": {"track_id": 0, "mood": "", "generate_prompt": ""}}
    script = studio_ai._merge(brief, story, None, direction)
    assert [s["recipe"] for s in script["scenes"]] == ["product_reveal", "problem_hook"]


def test_end_card_with_offer():
    card = _end_card(_jpeg(), "Худи оверсайз", 2990, 123456, offer="Тёплые на всю зиму")
    assert card.size == (1080, 1920)


def test_facts_text_keeps_forbidden_claims():
    product = NS(name="Худи", category="Худи", price=2990, description="", specs="")
    text = product_analyst.facts_text({"what": "чёрное худи", "features": ["капюшон"], "material": "",
                                       "fit": "оверсайз", "season": "", "audience": "", "use_cases": ["прогулки"],
                                       "selling_points": ["тёплое"], "do_not_claim": ["водонепроницаемость"]}, product)
    assert "НЕЛЬЗЯ обещать" in text and "водонепроницаемость" in text and "2990" in text
    assert "Материал" not in text  # пустые факты не попадают в текст
