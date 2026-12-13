"""Режимы качества (#33): бюджеты с перерисовками, длина и сцены, строгость QC — без сети и платных API."""

import asyncio
import io
import json
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from app.ai.qc import Verdict
from app.models import ChannelPost
from app.services import quality, series_video, studio
from app.services.series_video import CastMember


def _scene(n, duration=8, line="Реплика"):
    return {"place": f"p{n}", "location": f"l{n}", "action": "a", "characters": ["anya"], "speaker": "anya",
            "line": line, "sound": "", "shot": "medium", "camera": "", "lighting": "", "duration": duration}


def test_modes_and_aliases(budget):
    assert quality.get("fast").budget == 3.0 and quality.get("cinematic").budget == 10.0
    assert quality.get(None).id == "standard" and quality.get("weird").id == "standard"
    assert quality.get("standard").budget == budget.studio_budget_usd
    assert quality.parse("Быстрый") == "fast" and quality.parse("кино") == "cinematic"
    assert quality.parse("стандартный") == "standard" and quality.parse("что-то") is None
    assert quality.CINEMATIC.shoot_budget == 7.5  # $2.50 — запас на брак


def test_fast_can_use_cheaper_image_model(monkeypatch, budget):
    assert quality.frame_price(quality.FAST) == 0.15
    monkeypatch.setattr(budget, "studio_fast_image_model", "google/nano-banana-2.1")
    assert quality.image_model(quality.FAST) == "google/nano-banana-2.1"
    assert quality.frame_price(quality.FAST) == 0.08
    assert quality.image_model(quality.CINEMATIC) == budget.studio_image_model
    script = {"quality": "fast", "scenes": [_scene(1, 4), _scene(2, 4), _scene(3, 4)]}
    assert studio.estimate_cost(script)["frames"] == pytest.approx(3 * 0.08)


def test_fast_mode_limits_scenes_and_length(budget):
    script = {"quality": "fast", "scenes": [_scene(n, 8, "Коротко") for n in range(1, 6)]}
    issues = studio.normalize(script, {"anya"})
    assert len(script["scenes"]) == 3 and any("оставлены первые 3" in i for i in issues)
    studio.clamp_durations(script)
    assert studio.total_seconds(script) <= 20
    assert studio.estimate_cost(script)["total"] <= 3.0


def test_cinematic_leaves_a_reserve_for_retakes(budget):
    script = {"quality": "cinematic", "scenes": [_scene(n, 8, "Коротко") for n in range(1, 6)]}
    studio.clamp_durations(script)
    cost = studio.estimate_cost(script)["total"]
    assert cost <= 7.5 and studio.total_seconds(script) <= 30
    assert series_video.headroom(script) >= 10.0 - cost - 1e-9


def test_headroom_counts_portraits_music_and_earlier_retakes(budget):
    script = {"quality": "standard", "scenes": [_scene(1, 6), _scene(2, 6), _scene(3, 6)],
              "spend": {"portraits": 0.15, "music": 0.10, "extra": 0.30}}
    planned = series_video.shoot_price(script)  # 3 кадра + 18 с видео
    assert series_video.headroom(script) == pytest.approx(5.0 - planned - 0.55)


def test_budget_issue_names_the_mode(budget):
    script = {"quality": "fast", "scenes": [_scene(n, 8) for n in range(1, 4)]}
    issues = studio.budget_issues(script)
    assert any("«Быстрый»" in i for i in issues)


# ── Строгость QC и запас на брак при съёмке (подставные fal и QC) ───────

def _jpeg():
    buffer = io.BytesIO()
    Image.new("RGB", (300, 400), "gray").save(buffer, "JPEG")
    return buffer.getvalue()


@pytest.fixture
def fake_studio(tmp_path, monkeypatch, budget):
    monkeypatch.setattr(series_video.get_settings(), "media_dir", str(tmp_path))
    calls = {"frames": 0, "clips": 0, "clip_qc": 0}

    async def run(endpoint, payload):
        if "veo" in endpoint:
            calls["clips"] += 1
            return {"video": {"url": "clip"}}
        calls["frames"] += 1
        return {"images": [{"url": "img"}]}

    async def download(url):
        return _jpeg()

    async def photos(article, n):
        return [_jpeg()]
    monkeypatch.setattr(series_video.fal, "run", run)
    monkeypatch.setattr(series_video.fal, "download", download)
    monkeypatch.setattr(series_video, "product_photos", photos)
    return calls


def _shoot(script):
    cast = {"anya": CastMember("anya", "Аня", "look", "voice", b"portrait")}
    post = NS(id=555, product=NS(name="Брюки", price=1, wb_article=1))
    return asyncio.run(series_video.draw_keyframes(post, script, cast))


def test_cinematic_face_mismatch_goes_to_owner_with_warning_after_three_attempts(fake_studio, monkeypatch):
    async def bad_face(*a, **k):
        return Verdict(False, [{"type": "face", "text": "не похожа на портрет"}], "keep her bob")
    monkeypatch.setattr(series_video.qc, "check_keyframe", bad_face)
    script = {"quality": "cinematic", "wearer": "anya", "outfit": "o", "scenes": [_scene(1, 4), _scene(2, 4), _scene(3, 4)]}
    _shoot(script)  # раскадровка не падает — кадр с пометкой решает владелец
    assert fake_studio["frames"] >= 3
    assert all(r["notes"][0].startswith("⚠️ кадр: лицо") for r in script["qc"].values())


def test_standard_face_mismatch_is_only_a_note(fake_studio, monkeypatch):
    async def bad_face(*a, **k):
        return Verdict(False, [{"type": "face", "text": "не похожа на портрет"}], "keep her bob")
    monkeypatch.setattr(series_video.qc, "check_keyframe", bad_face)
    script = {"quality": "standard", "wearer": "anya", "outfit": "o", "scenes": [_scene(1, 4), _scene(2, 4), _scene(3, 4)]}
    _shoot(script)
    assert all(r["notes"] for r in script["qc"].values())
    assert fake_studio["frames"] == 6  # 2 попытки на кадр


def test_redraws_stop_when_the_reserve_is_spent(fake_studio, monkeypatch):
    async def bad(*a, **k):
        return Verdict(False, [{"type": "artifact", "text": "пятно"}], "clean")
    monkeypatch.setattr(series_video.qc, "check_keyframe", bad)
    # смета почти съела бюджет: на брак осталось ~$0.20 — хватит на одну перерисовку из трёх возможных
    script = {"quality": "standard", "wearer": "anya", "outfit": "o",
              "scenes": [_scene(1, 8), _scene(2, 8), _scene(3, 8)], "spend": {"extra": 5.0 - 4.05 - 0.20}}
    _shoot(script)
    assert fake_studio["frames"] == 4  # 3 кадра + 1 перерисовка
    assert script["spend"]["extra"] <= 5.0 - 4.05 + 1e-9
    notes = [n for r in script["qc"].values() for n in r["notes"]]
    assert any("не хватило запаса" in n for n in notes)


def test_fast_mode_does_not_check_or_retake_clips(fake_studio, monkeypatch, tmp_path):
    async def must_not_run(*a, **k):
        raise AssertionError("быстрый режим не проверяет ролики")
    monkeypatch.setattr(series_video.qc, "check_clip", must_not_run)
    shoot = series_video._Shoot(script={"quality": "fast", "wearer": "anya"}, cast={}, photos=[_jpeg()], headroom=1.0)
    clip = asyncio.run(series_video._clip(shoot, tmp_path / "c.mp4", 1, _scene(1, 4), _jpeg()))
    assert clip and fake_studio["clips"] == 1


def test_changing_mode_reclamps_the_script(db, budget):
    async def test(factory):
        script = {"quality": "standard", "wearer": "anya", "caption": "c", "number": 1,
                  "scenes": [_scene(n, 8, "Коротко") for n in range(1, 4)]}
        async with factory() as session:
            post = ChannelPost(kind="episode", status="script_ready", script=json.dumps(script))
            session.add(post)
            await session.commit()
            assert await studio.apply_edits(session, post, [(0, "quality", "быстрый")]) == []
            saved = json.loads(post.script)
        assert post.quality == "fast" and saved["quality"] == "fast"
        assert studio.total_seconds(saved) <= 20
    db(test)


def test_long_mode_has_reserve_for_fixes_and_owner_sees_budget_overrun():
    from app.services import channel_posts
    mode = quality.get("long")
    assert mode.reserve >= 3 and mode.frame_attempts == 3
    assert channel_posts.budget_note({"quality": "long", "spend": {"total": 4.0}}, 9.0) == ""
    note = channel_posts.budget_note({"quality": "long", "spend": {"total": 14.0}}, 2.7)
    assert "Уже потрачено $14.00" in note and "$16.70" in note
