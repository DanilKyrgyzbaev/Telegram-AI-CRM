"""Детерминированный монтаж (#50): план текста, картинки субтитров и титра, команды ffmpeg — без платных API."""

import io
import shutil
import subprocess

import pytest
from PIL import Image

from app.services import assembly, series_video, studio


def _scene(n, line="Реплика", recipe=""):
    return {"place": f"p{n}", "action": "a", "characters": ["anya"], "speaker": "anya", "line": line,
            "recipe": recipe, "duration": 4, "shot": "medium"}


EPISODE = {"number": 3, "title": "Лифт на седьмом", "scenes": [_scene(1, "В девять собес!"), _scene(2, "Лифт"), _scene(3, "")]}


def test_plan_subtitles_title_and_cuts():
    segments = assembly.plan(EPISODE)
    assert [s.subtitle for s in segments] == ["В девять собес!", "Лифт", ""]
    assert segments[0].title == ("«Своя в городе» · серия 3", "Лифт на седьмом")
    assert segments[1].title is None and segments[2].title is None
    assert [s.fade_in for s in segments] == [False, True, True]  # первая сцена начинается без затемнения


def test_subtitles_can_be_turned_off():
    assert all(not s.subtitle for s in assembly.plan({**EPISODE, "subtitles": False}))


def test_ad_has_offer_plate_on_cta_and_no_series_title():
    ad = {"format": "product_demo", "offer": "Мягкий флис на межсезонье",
          "scenes": [_scene(1, "Опять мёрзну!", "problem_hook"), {**_scene(2, "", "cta_end"), "characters": []}]}
    segments = assembly.plan(ad)
    assert segments[0].title is None and segments[0].plate == ""
    assert segments[1].plate == "Мягкий флис на межсезонье" and segments[1].subtitle == ""
    # текст сцены (overlay) важнее оффера
    ad["scenes"][1]["overlay"] = "Ищите на Wildberries"
    assert assembly.plan(ad)[1].plate == "Ищите на Wildberries"


def test_overlays_are_transparent_full_frames():
    segment = assembly.plan(EPISODE)[0]
    for png in (assembly.static_overlay(segment), assembly.title_overlay(segment)):
        image = Image.open(io.BytesIO(png))
        assert image.size == (1080, 1920) and image.mode == "RGBA"
        assert image.getpixel((5, 5))[3] == 0  # угол прозрачный — видео под текстом видно
    assert assembly.static_overlay(assembly.Segment(n=1)) is None


def test_segment_step_overlays_text_then_fades(tmp_path):
    segment = assembly.plan(EPISODE)[1]
    step = series_video._segment_step(tmp_path, 1, tmp_path / "c.mp4", 4.0, segment,
                                      tmp_path / "t.png", None)
    graph = step[step.index("-filter_complex") + 1]
    assert graph.index("overlay=0:0") < graph.index("fade=t=out")  # текст уходит вместе с кадром
    assert "fade=t=in" in graph and "afade=t=out" in graph
    first = series_video._segment_step(tmp_path, 0, tmp_path / "c.mp4", 4.0, assembly.plan(EPISODE)[0],
                                       tmp_path / "s.png", tmp_path / "title.png")
    assert "enable='lt(t,2.5)'" in first[first.index("-filter_complex") + 1]


def test_subtitles_field_defaults_to_on():
    assert studio._value("subtitles", "нет", set()) is False
    assert studio._value("subtitles", "да", set()) is True


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="нет ffmpeg")
def test_real_assembly_with_text(tmp_path, monkeypatch):
    monkeypatch.setattr(series_video.get_settings(), "media_dir", str(tmp_path))
    clip = tmp_path / "c.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=gray:size=360x640:rate=24:duration=3",
                    "-f", "lavfi", "-i", "sine=f=330:duration=3", "-shortest", "-c:v", "libx264", "-c:a", "aac",
                    str(clip)], check=True)
    folder = tmp_path / "parts"
    folder.mkdir()
    Image.new("RGB", (1080, 1920), "white").save(folder / "end.jpg")
    output = tmp_path / "out.mp4"
    steps = series_video._ffmpeg_steps(folder, [clip, clip], output, [3.0, 3.0], assembly.plan(
        {"number": 1, "title": "Т", "scenes": [_scene(1, "Привет"), _scene(2, "Пока")]}))
    for step in steps:
        subprocess.run(step, check=True)
    duration = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                     str(output)], capture_output=True, text=True).stdout)
    assert 8.5 < duration < 9.5  # 2 сцены по 3 с + карточка 3 с
