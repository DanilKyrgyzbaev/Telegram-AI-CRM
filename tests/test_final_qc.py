"""Финальный QC собранного ролика (#34): кадры по сценам, вердикт, защита публикации — без платных API."""

import asyncio
import json
import shutil
import subprocess

import pytest

from app.models import ChannelPost
from app.services import channel_posts, final_qc


def test_plan_takes_start_middle_end_of_each_scene_and_end_card():
    shots = final_qc.plan([6.0, 4.0])
    labels = [label for label, _ in shots]
    assert labels == ["сц.1 нач", "сц.1 сер", "сц.1 кон", "сц.2 нач", "сц.2 сер", "сц.2 кон", "карточка"]
    times = [t for _, t in shots]
    assert times == sorted(times)
    assert times[2] < 6.0 < times[3]  # стык сцен 1 и 2 — между «кон» и «нач»
    assert times[-1] > 10.0  # карточка — после всех сцен


@pytest.mark.parametrize("raw, verdict", [
    (None, "unknown"),
    ({"summary": "чисто", "issues": []}, "pass"),
    ({"summary": "", "issues": [{"type": "color", "scene": 2, "severity": "minor", "text": "свет скачет"}]}, "warn"),
    # критичный «цвет» — замечание, а не блок: блокируют только вещь и лицо
    ({"summary": "", "issues": [{"type": "text", "scene": 3, "severity": "critical", "text": "мусорный текст"}]}, "warn"),
    ({"summary": "", "issues": [{"type": "face", "scene": 3, "severity": "critical", "text": "другая Аня"}]}, "critical"),
    ({"summary": "", "issues": [{"type": "garment", "scene": 1, "severity": "critical", "text": "не те брюки"}]}, "critical"),
])
def test_aggregate_verdicts(raw, verdict):
    assert final_qc.aggregate(raw)["verdict"] == verdict


def test_only_critical_product_or_face_blocks_and_override_unblocks():
    report = {**final_qc.aggregate({"summary": "", "issues": [
        {"type": "face", "scene": 3, "severity": "critical", "text": "другая Аня"},
        {"type": "color", "scene": 2, "severity": "minor", "text": "свет"},
    ]}), "override": False}
    script = {"final_qc": report}
    assert final_qc.blocking_reasons(script) == ["сцена 3: лицо — другая Аня"]
    assert "⛔ критично" in final_qc.text(script)
    report["override"] = True
    assert final_qc.blocking_reasons(script) == []
    assert final_qc.blocking_reasons({}) == []  # ещё не проверялся — не блокирует


def _video(tmp_path, name, seconds, color):
    path = tmp_path / name
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"color=c={color}:size=360x640:rate=24:duration={seconds}", "-c:v", "libx264", str(path)], check=True)
    return path


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="нет ffmpeg")
def test_review_samples_the_assembled_video(tmp_path, monkeypatch):
    clips = [_video(tmp_path, "c1.mp4", 4, "red"), _video(tmp_path, "c2.mp4", 6, "blue")]
    episode = _video(tmp_path, "ep.mp4", 13, "green")  # 4 + 6 + карточка 3 с
    seen = {}

    async def fake_check(sheet, end_card, portraits, product, expected):
        seen.update(sheet=sheet, card=end_card, expected=expected)
        return {"summary": "ок", "issues": []}
    monkeypatch.setattr(final_qc.qc, "check_final", fake_check)
    report = asyncio.run(final_qc.review(episode, clips, {"Аня": b"p"}, None, "цена 2990 ₽"))
    assert report["verdict"] == "pass" and report["override"] is False and report["checked"]
    assert seen["sheet"][:2] == b"\xff\xd8" and seen["card"][:2] == b"\xff\xd8"  # JPEG
    assert seen["expected"] == "цена 2990 ₽"


def test_review_failure_does_not_block(tmp_path):
    report = asyncio.run(final_qc.review(tmp_path / "missing.mp4", [], {}, None, ""))
    assert report["verdict"] == "unknown" and final_qc.blocking_reasons({"final_qc": report}) == []


# ── Защита публикации (база crm_test) ──────────────────────────────────

def _blocked_script(override=False):
    report = {**final_qc.aggregate({"summary": "", "issues": [
        {"type": "garment", "scene": 1, "severity": "critical", "text": "не те брюки"}]}), "override": override}
    return json.dumps({"caption": "c", "final_qc": report})


@pytest.fixture
def publishing(monkeypatch):
    sent, published = [], []

    async def notify(bot, text, markup=None):
        sent.append((text, markup))

    async def publish(bot, session, post):
        published.append(post.id)
        post.status = "published"
        await session.commit()
        return True

    async def no_instagram(session, post):
        return None
    monkeypatch.setattr(channel_posts, "_notify_admins", notify)
    monkeypatch.setattr(channel_posts, "publish", publish)
    monkeypatch.setattr(channel_posts, "publish_instagram", no_instagram)
    return sent, published


def test_blocked_video_is_not_published_even_when_scheduled(db, publishing, monkeypatch):
    sent, published = publishing

    async def test(factory):
        monkeypatch.setattr(channel_posts, "SessionLocal", factory)
        async with factory() as session:
            post = ChannelPost(kind="ad", status="scheduled", text="подпись", script=_blocked_script())
            session.add(post)
            await session.commit()
        await channel_posts.publish_and_report(object(), post.id, ("scheduled",))
        async with factory() as session:
            post = await session.get(ChannelPost, post.id)
        assert post.status == "draft" and published == []
        text, markup = sent[0]
        assert "критичный брак" in text and "не те брюки" in text
        assert markup.inline_keyboard[0][0].callback_data == f"post:pubforce:{post.id}"
    db(test)


def test_override_allows_publishing(db, publishing, monkeypatch):
    sent, published = publishing

    async def test(factory):
        monkeypatch.setattr(channel_posts, "SessionLocal", factory)
        async with factory() as session:
            post = ChannelPost(kind="ad", status="draft", text="подпись", script=_blocked_script())
            session.add(post)
            await session.commit()
            await channel_posts.allow_despite_qc(session, post)
        await channel_posts.publish_and_report(object(), post.id, ("draft", "failed"))
        assert published == [post.id]
    db(test)


def test_draft_keyboard_offers_publish_despite_qc():
    post = ChannelPost(id=7, kind="episode", status="draft", text="t", script=_blocked_script(), planned_at=None)
    buttons = [b.callback_data for row in channel_posts.admin_keyboard(post).inline_keyboard for b in row]
    assert "post:pubforce:7" in buttons and "post:publish:7" not in buttons
