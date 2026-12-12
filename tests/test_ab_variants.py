"""A/B-варианты ролика (#35): предложения AI в варианты, выбор площадок, монтаж и публикация — без платных API."""

import asyncio
import io
import json
import shutil
import subprocess
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from app.ai import ab
from app.models import ChannelPost
from app.services import ab_variants, assembly, channel_posts, jobs, series_video


def _scene(n, line="Реплика", recipe=""):
    return {"place": f"p{n}", "action": f"a{n}", "characters": ["anya"], "speaker": "anya", "line": line,
            "recipe": recipe, "duration": 4, "shot": "medium"}


SCRIPT = {"number": 4, "title": "Лифт", "scenes": [_scene(1, "Раз"), _scene(2, "Два"), _scene(3, "Три")]}
PROPOSALS = [
    {"order": [2, 1, 3], "hook": "Ты тоже опаздываешь?", "caption": "Утро <b>не задалось</b>", "idea": "холодное открытие"},
    # последняя сцена должна остаться последней — порядок заменится исходным, крючок и подпись останутся
    {"order": [3, 1, 2], "hook": "Секрет тёплого утра", "caption": "", "idea": "интрига"},
]


def _with_variants():
    return {**SCRIPT, "variants": ab_variants.build(SCRIPT, PROPOSALS)}


def test_build_keeps_original_and_fixes_bad_order():
    variants = ab_variants.build(SCRIPT, PROPOSALS)
    assert [v["id"] for v in variants] == ["A", "B", "C"]
    assert variants[0]["order"] == [1, 2, 3] and variants[0]["hook"] == ""
    assert variants[1]["order"] == [2, 1, 3]
    assert variants[2]["order"] == [1, 2, 3] and variants[2]["hook"] == "Секрет тёплого утра"
    assert not ab_variants.valid_order([1, 1, 3], 3) and not ab_variants.valid_order([1, 2], 3)


def test_variant_script_reorders_scenes_and_puts_hook_instead_of_title():
    script = _with_variants()
    variant = ab_variants.variant_script(script, ab_variants.get(script, "B"))
    segments = assembly.plan(variant)
    assert [s.subtitle for s in segments] == ["Два", "Раз", "Три"]
    assert segments[0].hook == "Ты тоже опаздываешь?" and segments[0].title is None
    assert [s.fade_in for s in segments] == [False, True, True]
    assert assembly.plan(script)[0].title is not None  # у исходного — титр серии
    png = assembly.title_overlay(segments[0])
    assert Image.open(io.BytesIO(png)).size == (1080, 1920)


def test_choice_defaults_to_a_and_validates_letters():
    script = _with_variants()
    assert ab_variants.choice(script) == {"telegram": "A", "instagram": "A"}
    assert ab_variants.choose(script, instagram="b") == {"telegram": "A", "instagram": "B"}
    with pytest.raises(ValueError):
        ab_variants.choose(script, telegram="D")
    with pytest.raises(ValueError):
        ab_variants.choose(dict(SCRIPT), telegram="B")  # вариантов ещё нет
    ab_variants.drop(script)
    assert ab_variants.choice(script) == {"telegram": "A", "instagram": "A"}


def test_caption_per_platform_is_escaped_and_falls_back_to_post_text():
    script = _with_variants()
    ab_variants.choose(script, telegram="C", instagram="B")
    assert ab_variants.caption(script, "<b>пост</b>", "instagram") == "Утро &lt;b&gt;не задалось&lt;/b&gt;"
    assert ab_variants.caption(script, "<b>пост</b>", "telegram") == "<b>пост</b>"  # у C нет своей подписи
    text = ab_variants.text(script)
    assert "B — холодное открытие (сцены 2-1-3)" in text and "→ Instagram" in text


def test_ai_proposals_become_variants(monkeypatch):
    async def fake_ask(role, system, prompt, schema, effort="medium", max_tokens=8192):
        assert "Раз" in prompt and "исходная подпись" in prompt.lower()
        return {"variants": PROPOSALS + [PROPOSALS[0]]}
    monkeypatch.setattr(ab, "_ask", fake_ask)
    variants = asyncio.run(ab.propose(SCRIPT, "подпись", "Костюм"))
    assert [v["id"] for v in variants] == ["A", "B", "C"]

    async def silent(*args, **kwargs):
        return None
    monkeypatch.setattr(ab, "_ask", silent)
    assert asyncio.run(ab.propose(SCRIPT, "подпись", "Костюм")) is None


def test_variants_job_is_registered():
    assert "variants" in jobs.default_handlers() and jobs.MAX_ATTEMPTS["variants"] == 2


def test_telegram_sends_chosen_variant_with_its_caption(tmp_path, monkeypatch):
    monkeypatch.setattr(series_video.get_settings(), "media_dir", str(tmp_path))
    script = _with_variants()
    ab_variants.choose(script, telegram="B")
    post = ChannelPost(id=9, kind="ad", status="draft", text="<b>исходная</b>", script=json.dumps(script))
    series_video.episodes_dir().mkdir(parents=True, exist_ok=True)
    series_video.episode_path(post).write_bytes(b"A-video")
    series_video.variant_path(post, "B").write_bytes(b"B-video")
    sent = {}

    class Bot:
        async def send_video(self, chat_id, video, caption, **kwargs):
            sent.update(data=video.data, caption=caption)
    asyncio.run(channel_posts._send_episode(Bot(), 1, post))
    assert sent == {"data": b"B-video", "caption": "Утро &lt;b&gt;не задалось&lt;/b&gt;"}
    series_video.delete_variants(post)
    assert not series_video.variant_path(post, "B").exists() and series_video.episode_path(post).exists()


def test_draft_keyboard_offers_ab_only_for_shot_studio_draft(tmp_path, monkeypatch):
    monkeypatch.setattr(series_video.get_settings(), "media_dir", str(tmp_path))
    post = ChannelPost(id=11, kind="episode", status="draft", text="t", script=json.dumps(SCRIPT), planned_at=None)

    def buttons():
        return [b.callback_data for row in channel_posts.admin_keyboard(post).inline_keyboard for b in row]
    assert "post:ab:11" not in buttons()  # видео ещё нет
    series_video.episodes_dir().mkdir(parents=True, exist_ok=True)
    series_video.episode_path(post).write_bytes(b"v")
    assert "post:ab:11" in buttons()
    post.script = json.dumps(_with_variants())
    rows = channel_posts.variants_keyboard(post).inline_keyboard
    assert [b.text for b in rows[0]] == ["✓ Telegram: A", "Telegram: B", "Telegram: C"]
    assert rows[1][1].callback_data == "post:abset:11:instagram:B"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="нет ffmpeg")
def test_render_variant_from_shot_clips(tmp_path, monkeypatch):
    monkeypatch.setattr(series_video.get_settings(), "media_dir", str(tmp_path))
    post = ChannelPost(id=12, kind="ad", status="draft", text="t")
    post.product = NS(name="Костюм", price=3313, wb_article=1)
    clips = []
    for n, color in enumerate(("red", "green", "blue"), 1):
        clip = tmp_path / f"clip{n}.mp4"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"color=c={color}:size=360x640:rate=24:duration=2", "-f", "lavfi", "-i",
                        "sine=f=330:duration=2", "-shortest", "-c:v", "libx264", "-c:a", "aac", str(clip)], check=True)
        clips.append(clip)
    photo = io.BytesIO()
    Image.new("RGB", (600, 800), "white").save(photo, "JPEG")

    async def photos(post, script):
        return [photo.getvalue()]
    monkeypatch.setattr(series_video, "clip_paths", lambda post, script, cast: clips)
    monkeypatch.setattr(series_video, "_product_photos", photos)
    script = _with_variants()
    output = asyncio.run(series_video.render_variant(post, script, {}, ab_variants.get(script, "B")))
    assert output == series_video.variant_path(post, "B") and output.exists()
    first = subprocess.run(["ffmpeg", "-v", "error", "-ss", "1", "-i", str(output), "-frames:v", "1", "-vf",
                            "crop=10:10:0:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                           capture_output=True).stdout
    assert first[1] > 100 and first[0] < 100  # вариант B начинается со сцены 2 (зелёной)
    assert not (series_video.parts_dir(post) / "ab-B").exists()  # временная папка убрана


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="нет ffmpeg")
def test_render_episode_returns_the_assembled_video(tmp_path, monkeypatch):
    """Склейка серии целиком из уже снятых сцен (без генераторов): возвращает путь готового видео."""
    monkeypatch.setattr(series_video.get_settings(), "media_dir", str(tmp_path))
    post = ChannelPost(id=13, kind="episode", status="shooting", text="t")
    post.product = NS(name="Костюм", price=3313, wb_article=1)
    script = {"scenes": [_scene(1, "Раз"), _scene(2, "Два")], "wearer": "anya", "outfit": "o"}
    photo = io.BytesIO()
    Image.new("RGB", (600, 800), "white").save(photo, "JPEG")

    async def photos(post, script):
        return [photo.getvalue()]

    async def ready_clip(shoot, path, n, scene, frame):
        return path.read_bytes()
    monkeypatch.setattr(series_video, "_product_photos", photos)
    monkeypatch.setattr(series_video, "_clip", ready_clip)
    cast = {}
    keys = series_video.frame_keys(script, cast)
    series_video.parts_dir(post).mkdir(parents=True)
    for key in keys:
        series_video.frame_path(post, key).write_bytes(photo.getvalue())
    for clip in series_video.clip_paths(post, script, cast):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        "color=c=gray:size=360x640:rate=24:duration=2", "-f", "lavfi", "-i", "sine=f=330:duration=2",
                        "-shortest", "-c:v", "libx264", "-c:a", "aac", str(clip)], check=True)
    output = asyncio.run(series_video.render_episode(post, script, cast))
    assert output == series_video.episode_path(post) and output.exists()
