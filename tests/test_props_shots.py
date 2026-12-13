"""Предметы в руках (#62) и режиссура без слайд-шоу (#63) — без платных API."""

import asyncio

from app.ai import studio as agents
from app.services import series_video
from app.services.series_video import CastMember

CAST = {"anya": CastMember("anya", "Аня", "look", "voice", b"portrait")}


def _scene(**extra):
    return {"place": "hall", "action": "talks", "characters": ["anya"], "speaker": "anya", "line": "Привет",
            "shot": "medium", "duration": 6, **extra}


def test_director_must_plan_props_and_vary_shots():
    assert "props" in agents.DIRECTION_SCHEMA["properties"]["scenes"]["items"]["required"]
    assert "props" in agents.DIRECTION_FIELDS
    prompt = agents.DIRECTOR_PROMPT.format(budget="5", seconds=30, frame_price="0.15", recipes="")
    assert "не больше" in prompt and "слайд-шоу" in prompt and "static — не больше чем в одной сцене" in prompt


def test_medium_shot_is_no_longer_full_body():
    assert "head to shoes" not in series_video.SHOT_PROMPTS["medium"]


def test_props_reach_frame_and_video_prompts_and_qc(monkeypatch):
    seen = {}

    async def run(endpoint, payload):
        seen[endpoint] = payload
        return {"images": [{"url": "u"}], "video": {"url": "v"}}

    async def download(url):
        return b"x"
    monkeypatch.setattr(series_video.fal, "run", run)
    monkeypatch.setattr(series_video.fal, "download", download)
    scene = _scene(props="Anya: phone in her right hand the whole shot")
    shoot = series_video._shoot_for({"scenes": [scene], "wearer": "liza"}, CAST, [])
    asyncio.run(series_video._draw(shoot, scene, None, ""))
    asyncio.run(series_video._generate_clip(shoot, series_video.Path("c.mp4"), 1, scene, b"f", ""))
    frame = next(p for e, p in seen.items() if "veo" not in e)["prompt"]
    video = next(p for e, p in seen.items() if "veo" in e)["prompt"]
    assert "Props in hands at the start of the shot: Anya: phone" in frame
    assert "Props never vanish or appear from nowhere" in video
    assert "предметы в руках: Anya: phone" in shoot.describe(scene)


def test_props_change_frame_key_only_when_set():
    shoot = series_video._shoot_for({"scenes": [_scene()]}, CAST, [])
    before = series_video._frame_key(shoot, _scene(), "")
    assert series_video._frame_key(shoot, _scene(props=""), "") == before
    assert series_video._frame_key(shoot, _scene(props="Anya: phone"), "") != before
