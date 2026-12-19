"""Уроки пилота «Отгрузки» (серия #43): переодевание по сюжету, причёска и честная смета раскадровки.

Без платных API: проверяются промпты, описание сцены для QC и расчёты.
"""

from app.services import quality, references, series_video, storyboard, studio
from app.services.series_video import CastMember

CAST = {
    "dasha": CastMember("dasha", "Даша", "wavy chestnut hair with curtain bangs", "alto", b"dasha-portrait"),
    "timur": CastMember("timur", "Тимур", "short black hair", "baritone", b"timur-portrait"),
}
SUIT = "grey business suit with a pencil skirt"


def _script() -> dict:
    return {
        "quality": "series", "wearer": "dasha", "outfit": "the garment from the product photos with a white tee",
        "scenes": [
            {"characters": ["dasha", "timur"], "speaker": "timur", "line": "340 заказов.", "shot": "medium",
             "wears_garment": False, "own_outfit": SUIT, "duration": 6},
            {"characters": ["dasha"], "speaker": "dasha", "line": "Я переоделась.", "shot": "wide", "duration": 6},
        ],
    }


def test_outfit_change_scene_is_not_dressed_in_garment():
    script = _script()
    before, after = script["scenes"]
    assert not storyboard.wears_garment(script, before) and storyboard.wears_garment(script, after)
    # Старые сценарии без поля — герой в вещи, как раньше
    assert storyboard.wears_garment({"wearer": "dasha"}, {"characters": ["dasha"]})

    shoot = series_video._shoot_for(script, CAST, [b"photo"])
    prompt = series_video._frame_prompt(shoot, before, [], "")
    assert SUIT in prompt and "NOT wearing the product garment" in prompt
    assert "must look EXACTLY like in those photos" not in prompt
    assert "must look EXACTLY like in those photos" in series_video._frame_prompt(shoot, after, [], "")
    # QC знает про костюм и не пишет «нашей вещи нет»
    assert "НЕ в нашей вещи" in shoot.describe(before) and SUIT in shoot.describe(before)
    assert "НЕ в нашей вещи" not in shoot.describe(after)


def test_outfit_change_gives_its_own_frame():
    script = _script()
    before = dict(script["scenes"][0])
    key = series_video.frame_keys(script, CAST)[0]
    script["scenes"][0]["own_outfit"] = "black office dress"
    assert series_video.frame_keys(script, CAST)[0] != key  # другая одежда — другой кадр
    script["scenes"][0] = before


def test_hairstyle_is_locked_in_frames_and_clips():
    shoot = series_video._shoot_for(_script(), CAST, [b"photo"])
    prompt = series_video._frame_prompt(shoot, _script()["scenes"][1], [], "")
    assert series_video.HAIR_RULE in prompt and "bun" in series_video.HAIR_RULE
    assert "hairstyle" in series_video.VIDEO_NEGATIVE and "hairstyles stay" in series_video.VIDEO_STYLE


def test_writer_must_dress_wearer_at_least_once():
    script = _script()
    for scene in script["scenes"]:
        scene["wears_garment"] = False
    issues = studio.normalize(script, set(CAST))
    assert any("ни в одной сцене не одет" in i for i in issues)


def test_storyboard_estimate_counts_sheets_and_redraws(tmp_path):
    # Как в пилоте: 5 героев ещё без портретов — их листы тоже в смете
    cast = {slug: CastMember(slug, slug, "", "", None) for slug in ("dasha", "timur", "zarina", "galina", "leva")}
    script = {"quality": "series", "wearer": "dasha", "refs": {"product": 55},
              "scenes": [{"characters": [slug]} for slug in cast]}
    assert references.to_draw(script, cast, tmp_path) == 6  # 5 листов + образец вещи

    price = quality.frame_price(quality.get("series"))
    base = studio.keyframes_cost(19 + 6, 5, script)
    assert round(base, 2) == round(19 * price + 6 * price + 5 * 0.15, 2)  # $4.50 вместо $3.75 в пилоте
    upto = base + studio.keyframes_redraws(19, 6, script)
    # Пилот реально потратил $7.05 — граница его покрывает, но не раздута
    assert 7.05 <= upto <= base + quality.get("series").reserve + 6 * price
