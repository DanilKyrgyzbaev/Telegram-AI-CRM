"""Сцену отклонил фильтр видеомодели (#64): остальные ролики сохранены, сцену можно убрать — без платных API."""

import asyncio
import io
import json
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from app.models import ChannelPost
from app.services import channel_posts, series_video
from app.services.series_video import CastMember, SceneModerated


def _jpeg():
    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), "gray").save(buffer, "JPEG")
    return buffer.getvalue()


def _scene(n):
    return {"place": f"p{n}", "action": "a", "characters": ["anya"], "speaker": "anya", "line": f"реплика {n}",
            "shot": "medium", "duration": 4}


def test_moderated_scene_keeps_other_clips_and_refunds_spend(tmp_path, monkeypatch):
    monkeypatch.setattr(series_video.get_settings(), "media_dir", str(tmp_path))
    cast = {"anya": CastMember("anya", "Аня", "look", "voice", b"portrait")}
    script = {"wearer": "anya", "outfit": "o", "scenes": [_scene(1), _scene(2), _scene(3)]}
    post = NS(id=77, product=NS(name="Костюм", price=1, wb_article=1))

    async def photos(post, script):
        return [_jpeg()]

    async def run(endpoint, payload):
        if "реплика 2" in payload["prompt"]:
            raise series_video.fal.FalError("flagged", moderated=True)
        return {"video": {"url": "clip"}}

    async def download(url):
        return b"mp4"

    async def ok(*args, **kwargs):
        return series_video.qc.Verdict()

    async def no_stills(clip, path):
        return []
    monkeypatch.setattr(series_video, "_product_photos", photos)
    monkeypatch.setattr(series_video.fal, "run", run)
    monkeypatch.setattr(series_video.fal, "download", download)
    monkeypatch.setattr(series_video.qc, "check_clip", ok)
    monkeypatch.setattr(series_video, "_stills", no_stills)
    series_video.parts_dir(post).mkdir(parents=True)
    for key in series_video.frame_keys(script, cast):
        series_video.frame_path(post, key).write_bytes(_jpeg())
    with pytest.raises(SceneModerated) as error:
        asyncio.run(series_video.render_episode(post, script, cast))
    assert error.value.scenes == [2] and script["moderated"] == [2]
    clips = series_video.clip_paths(post, script, cast)
    assert clips[0].exists() and clips[2].exists() and not clips[1].exists()
    # Отклонённые попытки сцены 2 (обычная и спокойная) не считаются тратами
    assert script["spend"]["scenes"].get("2", 0) == 0 and script["spend"]["video"] == pytest.approx(2 * 4 * 0.15)


def test_drop_scene_shifts_qc_and_keeps_minimum(db, monkeypatch):
    async def test(factory):
        async with factory() as session:
            script = {"scenes": [_scene(n) for n in range(1, 5)], "moderated": [2],
                      "qc": {"1": {"notes": ["a"]}, "2": {"notes": ["b"]}, "4": {"notes": ["d"]}}}
            post = ChannelPost(kind="episode", status="failed", text="t", script=json.dumps(script))
            session.add(post)
            await session.commit()
            assert await channel_posts.drop_scene(session, post, 2) is None
            script = json.loads(post.script)
            assert [s["line"] for s in script["scenes"]] == ["реплика 1", "реплика 3", "реплика 4"]
            assert script["qc"] == {"1": {"notes": ["a"]}, "3": {"notes": ["d"]}} and script["moderated"] == []
            assert "меньше 3" in await channel_posts.drop_scene(session, post, 1)
    db(test)
