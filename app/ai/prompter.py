"""Промпт-инженер AI-студии: перед съёмкой превращает каждую сцену в точные промпты для генераторов.

Для каждой сцены — три части (по схеме студии):
- keyframe — ключевой кадр для Nano Banana: композиция, поза, эмоция, окружение, свет;
- motion — движение для Veo: камера, действие по секундам, игра актёров;
- sfx — звуки сцены (без музыки — её подмешивают при склейке).
Жёсткие «якоря» агенту не доверяются — их добавляет код (app/services/series_video.py): наша вещь «как на фото
товара», портреты, реплика слово в слово и голос актёра, костюмы и «избегать» арт-директора, подсказки QC.

Промпты хранятся в сцене вместе с «отпечатком» её содержимого: досъёмка берёт те же промпты (и снятые кадры
остаются в силе), а после правки сцены промпт пишется заново только для неё.
"""

import hashlib
import json
import logging
from typing import Any

from app.ai.studio import FILTER_RULES, GARMENT, _ask, _dump
from app.services import shot_recipes, storyboard
from app.services.series_video import CastMember

logger = logging.getLogger(__name__)

PROMPTER_PROMPT = f"""Ты — промпт-инженер реалистичного вертикального сериала (9:16). Для каждой сцены напиши по-английски:
- keyframe — первый кадр сцены для модели картинок: композиция и план, где и в какой позе герои, эмоция и взгляд,
  что вокруг, свет и цвет в духе образа серии. Конкретно, 2–4 предложения.
- motion — что происходит за длительность сцены для видеомодели: одно простое движение камеры (как у режиссёра),
  действие героев по времени («0–2 s …, 2–5 s …»), игра актёра, кто говорит и когда. 2–4 предложения.
- sfx — звуки сцены: окружение и действия (шаги, город, лифт). Без музыки.
Правила:
- Называй героев по именам; внешность не описывай — её дают портреты.
- Нашу вещь называй только «{GARMENT}»: НЕ пиши её цвет, ткань и фасон. Ничем её не закрывай.
- Одежду остальных героев не меняй — она задана арт-директором.
- Предметы в руках (props) — ровно как у режиссёра: в keyframe — что у кого в руках, в motion — предметы не
  появляются и не исчезают; лишних предметов не добавляй.
- Без противоречий: если камера статична — никаких облётов; движение должно успеть за длительность сцены.
- Реплику дословно не пиши — её добавят отдельно; просто укажи, кто и в какой момент говорит.
- Без текста, надписей и чужих брендов в кадре. Если у сцены есть brand (продакт-плейсмент Moodelle: пакеты,
  вывеска) — покажи эти предметы в кадре там, где сказано; сам логотип добавит код, не описывай его буквы.
{FILTER_RULES}
Верни сцены в том же порядке, столько же, сколько получил."""
PROMPTS_SCHEMA = {
    "type": "object",
    "properties": {"scenes": {"type": "array", "items": {
        "type": "object",
        "properties": {"keyframe": {"type": "string"}, "motion": {"type": "string"}, "sfx": {"type": "string"}},
        "required": ["keyframe", "motion", "sfx"],
        "additionalProperties": False,
    }}},
    "required": ["scenes"],
    "additionalProperties": False,
}
# Поля сцены и серии, от которых зависят промпты: изменилось что-то из них — промпт пишется заново
SCENE_FIELDS = ("recipe", "place", "location", "action", "characters", "speaker", "line", "sound", "wears_garment",
                "own_outfit", "shot", "camera",
                "lighting", "duration")
EPISODE_FIELDS = ("look", "outfit", "wearer", "costumes", "avoid")


def scene_hash(script: dict[str, Any], scene: dict[str, Any]) -> str:
    """Отпечаток содержимого сцены, для которого написаны промпты."""
    data = [{f: scene.get(f) for f in SCENE_FIELDS}, {f: script.get(f) for f in EPISODE_FIELDS}]
    if scene.get("brand"):
        # Бренд — только если есть: промпты прежних сцен без бренда остаются в силе
        data.append({"brand": scene["brand"]})
    if scene.get("props"):
        data.append({"props": scene["props"]})
    return hashlib.sha1(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


def has_prompts(script: dict[str, Any], scene: dict[str, Any]) -> bool:
    prompts = scene.get("prompts") or {}
    return prompts.get("for") == scene_hash(script, scene) and bool(prompts.get("keyframe"))


async def ensure_prompts(script: dict[str, Any], cast: dict[str, CastMember]) -> None:
    """Пишет промпты для сцен, у которых их нет или содержимое изменилось. Если агент не ответил —
    сцены снимаются по шаблону (как до промпт-инженера), съёмка не останавливается."""
    scenes = script.get("scenes") or []
    todo = [i for i, scene in enumerate(scenes) if not has_prompts(script, scene)]
    if not todo:
        return
    # Устаревшие промпты (сцену поправили) не должны попасть в съёмку, даже если агент не ответит
    for i in todo:
        scenes[i].pop("prompts", None)
    names = {slug: member.name for slug, member in cast.items()}
    brief = {
        "look": script.get("look", ""),
        "wearer": names.get(script.get("wearer", ""), script.get("wearer", "")),
        "wearer_outfit": script.get("outfit", ""),
        "costumes": {names.get(slug, slug): outfit for slug, outfit in (script.get("costumes") or {}).items()},
        "avoid": script.get("avoid") or [],
    }
    shots = [{
        "n": i + 1, "shot": s.get("shot"), "camera": s.get("camera"), "lighting": s.get("lighting"),
        "location": s.get("location") or s.get("place"), "action": s.get("action"), "duration_s": s.get("duration"),
        "characters": [names.get(c, c) for c in s.get("characters") or []],
        "speaker": names.get(s.get("speaker", ""), s.get("speaker", "")), "line_length": len(s.get("line", "")),
        "sound": s.get("sound"),
        # До переодевания герой не в нашей вещи — промпт не должен одевать его в неё
        "wearer_in_product": storyboard.wears_garment(script, s), "wearer_own_outfit": s.get("own_outfit") or "",
        # Правила проверенного типа кадра (app/services/shot_recipes.py)
        "recipe_rules": recipe.rules if (recipe := shot_recipes.REGISTRY.get(s.get("recipe") or "")) else "",
    } for i, s in ((i, scenes[i]) for i in todo)]
    result = await _ask("prompter", PROMPTER_PROMPT, f"Серия:\n{_dump(brief)}\n\nСцены:\n{_dump(shots)}",
                        PROMPTS_SCHEMA, max_tokens=8192)
    written = (result or {}).get("scenes") or []
    if len(written) != len(todo):
        logger.warning("Prompter returned %s scenes instead of %s — shooting by template", len(written), len(todo))
        return
    for i, prompts in zip(todo, written):
        scenes[i]["prompts"] = {"for": scene_hash(script, scenes[i]), **{k: prompts[k].strip() for k in prompts}}
