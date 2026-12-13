"""Листы персонажей (#59) и вещь без модели (#60): отпечатки, рисование с QC, кадры по образцам — без платных API."""

import asyncio
import io

import pytest
from PIL import Image

from app.ai.qc import Verdict
from app.services import references, series_video, studio
from app.services.series_video import CastMember


def _jpeg(color="gray"):
    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buffer, "JPEG")
    return buffer.getvalue()


CAST = {"anya": CastMember("anya", "Аня", "chestnut wavy bob", "voice", b"anya-portrait"),
        "liza": CastMember("liza", "Лиза", "black high ponytail", "voice", b"liza-portrait")}


def _script(refs=True):
    script = {"wearer": "anya", "outfit": "the garment with jeans", "costumes": {"liza": "grey t-shirt"},
              "scenes": [{"place": "p1", "action": "a", "characters": ["anya", "liza"], "shot": "medium"},
                         {"place": "p2", "action": "b", "characters": ["liza"], "shot": "medium"}]}
    if refs:
        script["refs"] = {"product": 7}
    return script


def test_old_episodes_keep_their_frame_keys():
    old = _script(refs=False)
    assert references.scene_key(old, CAST, old["scenes"][0]) == []
    assert series_video.frame_keys(old, CAST) != series_video.frame_keys(_script(), CAST)


def test_sheet_key_follows_costume_portrait_and_owner_redraw():
    script = _script()
    base = references.sheet_key(script, CAST["liza"])
    script["costumes"]["liza"] = "black dress"
    changed = references.sheet_key(script, CAST["liza"])
    assert changed != base
    references.redraw(script, "liza")
    assert references.sheet_key(script, CAST["liza"]) != changed
    assert references.sheet_key(script, CAST["anya"]) == references.sheet_key(_script(), CAST["anya"])


def test_garment_reference_only_in_scenes_with_the_wearer():
    script = _script()
    garment = references.garment_key(script)
    assert garment in references.scene_key(script, CAST, script["scenes"][0])
    assert garment not in references.scene_key(script, CAST, script["scenes"][1])
    assert references.planned(script) == 3  # два героя и вещь


@pytest.fixture
def studio_fakes(tmp_path, monkeypatch):
    monkeypatch.setattr(series_video.get_settings(), "media_dir", str(tmp_path))
    calls = {"images": [], "prompts": []}

    async def run(endpoint, payload):
        calls["images"].append(len(payload.get("image_urls") or []))
        calls["prompts"].append(payload["prompt"])
        return {"images": [{"url": "u"}]}

    async def download(url):
        return _jpeg()
    monkeypatch.setattr(references.fal, "run", run)
    monkeypatch.setattr(references.fal, "download", download)
    return calls


def test_ensure_draws_garment_and_sheets_once_with_qc_notes(studio_fakes, tmp_path, monkeypatch):
    async def garment_ok(image, product):
        return Verdict()

    async def liza_bad(sheet, name, portrait, costume, product):
        if name != "Лиза":
            return Verdict()
        return Verdict(False, [{"type": "face", "text": "другая причёска"}], "high ponytail")
    monkeypatch.setattr(references.qc, "check_garment", garment_ok)
    monkeypatch.setattr(references.qc, "check_sheet", liza_bad)
    script, spent = _script(), []
    parts = tmp_path / "parts"
    refs = asyncio.run(references.ensure(script, CAST, [_jpeg("navy")], parts, lambda k, a: spent.append(k)))
    assert refs["garment"] and set(refs["sheets"]) == {"anya", "liza"}
    assert spent == ["garment", "sheets", "sheets", "sheets"]  # лист Лизы перерисован один раз
    assert script["refs"]["notes"]["liza"].startswith("лицо") and script["refs"]["notes"]["anya"] == ""
    assert references.to_draw(script, CAST, parts) == 0
    # Лист Ани рисуется по портрету и образцу вещи, Лизы — только по портрету
    assert studio_fakes["images"][1:3] == [2, 1]
    asyncio.run(references.ensure(script, CAST, [_jpeg()], parts, lambda k, a: spent.append(k)))
    assert len(spent) == 4  # второй раз ничего не рисуется


def test_frame_uses_garment_and_sheets_instead_of_wb_photos_and_portraits(monkeypatch):
    seen = {}

    async def run(endpoint, payload):
        seen.update(payload)
        return {"images": [{"url": "u"}]}

    async def download(url):
        return b"jpeg"
    monkeypatch.setattr(series_video.fal, "run", run)
    monkeypatch.setattr(series_video.fal, "download", download)
    script = _script()
    shoot = series_video._shoot_for(script, CAST, [_jpeg("red"), _jpeg("blue")])
    shoot.garment, shoot.sheets = _jpeg("navy"), {"anya": _jpeg("white"), "liza": _jpeg("black")}
    asyncio.run(series_video._draw(shoot, script["scenes"][0], None, ""))
    assert len(seen["image_urls"]) == 3  # вещь + два листа, без фото WB и портретов
    assert "the product garment alone" in seen["prompt"] and "Аня's character sheet" in seen["prompt"]
    assert "product photo, use ONLY" not in seen["prompt"]


def test_estimate_includes_references():
    cost = studio.estimate_cost(_script())
    assert cost["references"] > 0 and cost["total"] >= cost["references"]
    assert studio.estimate_cost(_script(refs=False))["references"] == 0


def test_moderated_sheet_falls_back_to_portrait(studio_fakes, tmp_path, monkeypatch):
    async def moderated(endpoint, payload):
        if "character reference sheet" in payload["prompt"]:
            raise references.fal.FalError("flagged", moderated=True)
        return {"images": [{"url": "u"}]}

    async def ok(*args, **kwargs):
        return Verdict()
    monkeypatch.setattr(references.fal, "run", moderated)
    monkeypatch.setattr(references.qc, "check_garment", ok)
    script = _script()
    refs = asyncio.run(references.ensure(script, CAST, [_jpeg()], tmp_path / "parts", lambda k, a: None))
    assert refs["garment"] and refs["sheets"] == {}
    assert "по портрету" in script["refs"]["notes"]["liza"]
