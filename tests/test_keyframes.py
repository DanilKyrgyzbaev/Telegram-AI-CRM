"""Одобрение раскадровки (#28): переходы состояний, сброс одобрения при правке сцены, запрет анимации без одобрения.

Без платных API: генераторы не вызываются, кадры — пустые файлы.
"""

import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from app.models import ChannelPost, StudioJob
from app.services import channel_posts, jobs, keyframes, series_video
from app.services.series_video import CastMember, EpisodeError


# ── Переходы одобрения (без базы) ─────────────────────────────────────

KEYS = ["aaa111aaa111", "bbb222bbb222", "ccc333ccc333"]


def test_new_storyboard_waits_and_missing_frames_are_marked():
    script = {}
    states = keyframes.states(script, KEYS, drawn={KEYS[0], KEYS[1]})
    assert [s["status"] for s in states] == ["pending", "pending", "missing"]
    assert not keyframes.all_approved(script, KEYS, set(KEYS))


def test_approve_only_drawn_frames():
    script = {}
    assert keyframes.approve(script, KEYS, drawn={KEYS[0], KEYS[2]}) == [1, 3]
    assert not keyframes.all_approved(script, KEYS, {KEYS[0], KEYS[2]})
    keyframes.approve(script, KEYS, drawn=set(KEYS), scenes=[2])
    assert keyframes.all_approved(script, KEYS, set(KEYS))


def test_reject_with_note_then_redraw_keeps_other_approvals():
    script = {}
    keyframes.approve(script, KEYS, set(KEYS))
    key = keyframes.reject(script, KEYS, 2, "Anya with bangs, no helmet")
    assert key == KEYS[1]
    drawn = {KEYS[0], KEYS[2]}  # файл отклонённого кадра удалён
    assert [s["status"] for s in keyframes.states(script, KEYS, drawn)] == ["approved", "rejected", "approved"]
    assert keyframes.redraw_notes(script, KEYS) == {KEYS[1]: "Anya with bangs, no helmet"}
    keyframes.after_drawing(script, KEYS, set(KEYS))  # перерисован
    states = keyframes.states(script, KEYS, set(KEYS))
    assert [s["status"] for s in states] == ["approved", "pending", "approved"]
    assert states[1]["note"] == "Anya with bangs, no helmet"
    assert not keyframes.all_approved(script, KEYS, set(KEYS))


def test_reject_unknown_scene():
    with pytest.raises(ValueError, match="3 сцен"):
        keyframes.reject({}, KEYS, 5)


def test_after_drawing_drops_approvals_of_old_frames():
    script = {}
    keyframes.approve(script, KEYS, set(KEYS))
    new_keys = [KEYS[0], "ddd444ddd444", KEYS[2]]  # сцену 2 поправили
    keyframes.after_drawing(script, new_keys, set(new_keys))
    assert set(script["keyframes"]) == {KEYS[0], KEYS[2]}


def _cast():
    return {s: CastMember(s, s.title(), f"{s} look", "voice", b"portrait") for s in ("anya", "max")}


def _script():
    scene = lambda n: {"place": f"p{n}", "location": f"l{n}", "action": "a", "characters": ["anya"], "speaker": "anya",
                       "line": f"Реплика {n}", "sound": "", "shot": "medium", "camera": "", "lighting": "", "duration": 6}
    return {"wearer": "anya", "outfit": "o", "scenes": [scene(1), scene(2), scene(3)]}


def test_editing_a_scene_resets_only_its_approval():
    script, cast = _script(), _cast()
    keys = series_video.frame_keys(script, cast)
    keyframes.approve(script, keys, set(keys))
    script["scenes"][2]["action"] = "runs to the door"
    new_keys = series_video.frame_keys(script, cast)
    assert new_keys[:2] == keys[:2] and new_keys[2] != keys[2]
    states = keyframes.states(script, new_keys, set(keys) | {new_keys[2]})
    assert [s["status"] for s in states] == ["approved", "approved", "pending"]
    # реплика на кадр не влияет — одобрение кадра остаётся (переснимется только ролик)
    script["scenes"][0]["line"] = "Новая реплика"
    assert series_video.frame_keys(script, cast)[0] == new_keys[0]


def test_render_refuses_without_keyframes(tmp_path, monkeypatch):
    monkeypatch.setattr(series_video.get_settings(), "media_dir", str(tmp_path))

    async def photos(article, n):
        return [b"jpeg"]
    monkeypatch.setattr(series_video, "product_photos", photos)

    async def no_fal(*a, **k):
        raise AssertionError("видео не должно сниматься без кадров")
    monkeypatch.setattr(series_video.fal, "run", no_fal)
    post = NS(id=777, product=NS(name="Брюки", price=1, wb_article=1))
    with pytest.raises(EpisodeError, match="нет одобренных кадров"):
        asyncio.run(series_video.render_episode(post, _script(), _cast()))


# ── «Снимать» выбирает шаг, задача съёмки проверяет одобрение (база crm_test) ──

async def _episode(factory, status="script_ready", script=None):
    async with factory() as session:
        post = ChannelPost(kind="episode", status=status, script=json.dumps(script or _script(), ensure_ascii=False))
        session.add(post)
        await session.commit()
        return post.id


@pytest.fixture
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(series_video.get_settings(), "media_dir", str(tmp_path))

    async def no_actors(session, script):
        return _cast()
    monkeypatch.setattr(channel_posts.studio, "cast_members", no_actors)
    return tmp_path


def test_shoot_button_draws_storyboard_first_and_does_not_duplicate(db, media):
    async def test(factory):
        post_id = await _episode(factory)
        async with factory() as session:
            post, kind = await channel_posts.start_shooting(session, post_id)
            assert post.status == "keyframes" and kind == "frames"
            again, _ = await channel_posts.start_shooting(session, post_id)
            assert again is None  # двойное нажатие
            job = await jobs.active_job(session, post_id)
            assert job.kind == "frames"
    db(test)


def test_shoot_button_animates_only_when_all_frames_approved(db, media):
    async def test(factory):
        script = _script()
        keys = series_video.frame_keys(script, _cast())
        keyframes.approve(script, keys, set(keys))
        post_id = await _episode(factory, status="storyboard", script=script)
        async with factory() as session:
            post = await session.get(ChannelPost, post_id)
            for key in keys[:2]:  # кадр третьей сцены не нарисован
                series_video.frame_path(post, key).parent.mkdir(parents=True, exist_ok=True)
                series_video.frame_path(post, key).write_bytes(b"jpeg")
            _, kind = await channel_posts.start_shooting(session, post_id)
            assert kind == "frames"
            await session.execute(StudioJob.__table__.delete())
            post = await session.get(ChannelPost, post_id, populate_existing=True)
            post.status = "storyboard"
            await session.commit()
            series_video.frame_path(post, keys[2]).write_bytes(b"jpeg")
            post, kind = await channel_posts.start_shooting(session, post_id)
            assert kind == "shoot" and post.status == "shooting"
    db(test)


def test_shoot_job_refuses_unapproved_storyboard(db, media, monkeypatch):
    async def test(factory):
        monkeypatch.setattr(channel_posts, "SessionLocal", factory)

        async def no_render(*a, **k):
            raise AssertionError("оживление без одобренной раскадровки")
        monkeypatch.setattr(channel_posts, "render_episode", no_render)
        sent = []

        async def notify(bot, text, *a, **k):
            sent.append(text)
        monkeypatch.setattr(channel_posts, "_notify_admins", notify)
        post_id = await _episode(factory, status="shooting")
        job = NS(post_id=post_id, kind="shoot")

        async def stage(name):
            pass
        await channel_posts.run_shoot_job(object(), job, stage)
        async with factory() as session:
            post = await session.get(ChannelPost, post_id)
        assert post.status == "storyboard" and "не все кадры одобрены" in sent[0]
    db(test)
