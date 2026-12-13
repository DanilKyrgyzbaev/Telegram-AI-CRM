"""QC AI-студии: Claude смотрит дубли, как выпускающий редактор, — до того как за них заплачено дальше.

- Кадр сцены (до видео, кадр стоит $0,15, ролик — $0,6–1,2): лица как на портретах актёров, наша вещь как на фото
  с WB, анатомия, артефакты, текст и водяные знаки, план и число людей как в сцене.
- Готовый ролик: три кадра из начала, середины и конца — лица и вещь не «поплыли», нет морфинга и надписей.
Брак возвращается с причинами и подсказкой по-английски для перегенерации. Если проверить не удалось
(сбой API) — дубль принимается: QC не должен останавливать съёмку.
"""

import base64
import json
import logging
from dataclasses import dataclass, field
from typing import Any

import anthropic

from app.ai.manager import client
from app.ai.photo_picker import _thumb
from app.config import get_settings

logger = logging.getLogger(__name__)

PROBLEM_TYPES = ["garment", "face", "anatomy", "artifact", "text", "composition"]
PROBLEM_LABELS = {"garment": "вещь", "face": "лицо", "anatomy": "анатомия", "artifact": "артефакты",
                  "text": "надписи", "composition": "композиция"}

QC_SCHEMA = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean"},
        "problems": {"type": "array", "items": {
            "type": "object",
            "properties": {"type": {"type": "string", "enum": PROBLEM_TYPES}, "text": {"type": "string"}},
            "required": ["type", "text"],
            "additionalProperties": False,
        }},
        "fix": {"type": "string"},
    },
    "required": ["ok", "problems", "fix"],
    "additionalProperties": False,
}

RULES = """Брак — то, что заметит зритель Reels:
- garment: наша вещь на герое не совпадает с фото товара — другой тип вещи, цвет, силуэт или длина, или её нет.
  Мелкие детали кроя (драпировка, сборки, форма выреза) на среднем и общем плане — не брак, если вещь узнаётся;
- face: лицо или причёска героя заметно не похожи на его портрет;
- anatomy: лишние или сросшиеся пальцы, руки, ноги; искажённое лицо; неестественная поза;
- artifact: размытые пятна, двоящиеся предметы, «плывущие» формы, морфинг; предмет в руках исчез или появился
  из ниоткуда по ходу ролика (телефон, пакет, стакан) — если это не задумано действием сцены;
- text: надписи, субтитры, логотипы, водяные знаки (логотип Moodelle, если он задуман в описании сцены, — не брак,
  брак — только если он искажён до нечитаемого);
- composition: план или число людей не как в описании сцены; коллаж или сетка из нескольких кадров вместо одного
  кадра — брак (кроме листа персонажа, если так сказано в описании);
Мелочи (складки ткани, свет, фон) — не брак. ok = true, если брака нет.
problems — по-русски, коротко и конкретно. fix — одна-две фразы по-английски: что добавить в промпт при
перегенерации, чтобы исправить (пусто, если ok)."""


@dataclass
class Verdict:
    ok: bool = True
    problems: list[dict[str, str]] = field(default_factory=list)
    fix: str = ""

    @property
    def garment(self) -> bool:
        return any(p["type"] == "garment" for p in self.problems)

    @property
    def face(self) -> bool:
        return any(p["type"] == "face" for p in self.problems)

    def summary(self) -> str:
        return "; ".join(f"{PROBLEM_LABELS.get(p['type'], p['type'])}: {p['text']}" for p in self.problems)


def _image(label: str, jpeg: bytes) -> list[dict[str, Any]]:
    return [
        {"type": "text", "text": label},
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": _thumb(jpeg)}},
    ]


async def _review(content: list[dict[str, Any]], what: str) -> Verdict:
    try:
        response = await client.beta.messages.create(
            model=get_settings().ai_model,
            max_tokens=2048,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": QC_SCHEMA}},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[{"role": "user", "content": content}],
        )
        data = json.loads("".join(b.text for b in response.content if b.type == "text"))
        return Verdict(ok=bool(data["ok"]) or not data["problems"], problems=data["problems"], fix=data["fix"])
    except (anthropic.APIError, json.JSONDecodeError, KeyError, TypeError):
        logger.exception("QC of %s failed — accepting it", what)
        return Verdict()


def _references(portraits: dict[str, bytes], product: bytes | None) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = []
    for name, portrait in portraits.items():
        content += _image(f"Портрет актёра — {name}:", portrait)
    if product is not None:
        content += _image("Фото нашего товара (вещь, которую носит герой; человек на фото не важен):", product)
    return content


async def check_garment(reference: bytes, product: bytes) -> Verdict:
    """Образец вещи без модели (#60): та же вещь, что на фото товара, и в кадре нет человека."""
    content = _image("Фото товара с Wildberries (на модели):", product)
    content += _image("Образец вещи, который проверяем:", reference)
    content.append({"type": "text", "text": (
        "Ты — QC магазина одежды. Образец нужен генератору кадров: он должен показывать ТОЛЬКО вещь, без человека.\n"
        "Брак: garment — вещь отличается от товара (тип, цвет, ткань, крой, длина, вырез, детали); artifact — видно "
        "лицо, волосы, кожу, руки или человека; text — надписи, логотипы. Невидимый манекен и фон — норма.\n"
        "ok = true, если брака нет. problems — по-русски, коротко. fix — одна-две фразы по-английски для перерисовки."
    )})
    return await _review(content, "garment reference")


async def check_sheet(sheet: bytes, name: str, portrait: bytes, costume: str, product: bytes | None) -> Verdict:
    """Лист персонажа (#59): тот же человек, что на портрете, в костюме серии — несколько ракурсов задуманы."""
    content = _references({name: portrait}, product)
    content += _image("Лист персонажа, который проверяем:", sheet)
    content.append({"type": "text", "text": (
        f"Ты — QC реалистичного сериала. Это лист персонажа {name}: один и тот же человек в нескольких ракурсах "
        "(в полный рост спереди, вполоборота, лицо крупно) — несколько ракурсов задуманы, это не брак.\n"
        f"Костюм серии: {costume or 'любой повседневный'}.\n"
        "Брак: face — лицо, этническая внешность или причёска не как на портрете, или ракурсы показывают разных людей; "
        "garment — одежда не как в костюме (а наша вещь — не как на фото товара, если оно дано) или разная в ракурсах; "
        "anatomy — искажённые руки, лицо, поза; text — надписи и подписи.\n"
        "ok = true, если брака нет. problems — по-русски, коротко. fix — одна-две фразы по-английски для перерисовки."
    )})
    return await _review(content, f"character sheet {name}")


async def check_keyframe(frame: bytes, scene: str, portraits: dict[str, bytes], product: bytes | None) -> Verdict:
    """Кадр сцены перед видео. portraits — имя актёра в кадре → портрет; product — фото товара, если вещь
    должна быть видна (иначе вещь не проверяется)."""
    content = _references(portraits, product)
    content += _image("Кадр, который проверяем:", frame)
    content.append({"type": "text", "text": (
        f"Ты — QC выпускающий редактор реалистичного сериала. Проверь кадр сцены перед анимацией.\n"
        f"Сцена: {scene}\n{RULES}" + ("" if product else "\nВещь в этом кадре не проверяй.")
    )})
    return await _review(content, "keyframe")


async def check_clip(stills: list[bytes], scene: str, portraits: dict[str, bytes], product: bytes | None) -> Verdict:
    """Готовый ролик по трём кадрам: начало, середина, конец."""
    content = _references(portraits, product)
    for n, still in enumerate(stills, 1):
        content += _image(f"Кадр {n} из ролика:", still)
    content.append({"type": "text", "text": (
        f"Ты — QC выпускающий редактор реалистичного сериала. Это кадры из начала, середины и конца "
        f"сгенерированного ролика сцены. Проверь, что лица и вещь не «поплыли» по ходу ролика и нет брака.\n"
        f"Сцена: {scene}\n{RULES}" + ("" if product else "\nВещь в этом ролике не проверяй.")
    )})
    return await _review(content, "clip")


# ── Финальный QC собранного ролика (#34) ───────────────────────────────

FINAL_TYPES = ["garment", "face", "costume", "color", "text", "end_card", "other"]
FINAL_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "issues": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": FINAL_TYPES},
                "scene": {"type": "integer"},
                "severity": {"type": "string", "enum": ["critical", "minor"]},
                "text": {"type": "string"},
            },
            "required": ["type", "scene", "severity", "text"],
            "additionalProperties": False,
        }},
    },
    "required": ["summary", "issues"],
    "additionalProperties": False,
}
FINAL_RULES = """Ты — выпускающий редактор. Перед тобой раскадровка ГОТОВОГО ролика: кадры из начала, середины и конца
каждой сцены (подписи «сц.N нач/сер/кон») и финальная карточка. Проверь ролик целиком, а не кадры по отдельности:
- garment: наша вещь на герое во всех сценах та же, что на фото товара (тип, цвет, крой) — critical, если не та;
- face: лицо и причёска героя одинаковы во всех сценах и похожи на портрет — critical, если в какой-то сцене другой
  человек;
- costume: одежда остальных героев не меняется между сценами одной серии; color: цвет и свет не скачут на стыках;
- text: мусорный или искажённый текст, нарисованный моделью (вывески, табло), водяные знаки. Наши субтитры внизу
  кадра (белый текст на тёмной плашке), титр серии и плашка оффера сверху — это норма, не брак; логотип Moodelle на пакетах, вывеске или коробке — наш
  продакт-плейсмент, не брак (брак — только если он искажён до нечитаемого);
- end_card: на финальной карточке название, цена и артикул как ниже (ожидаемые значения);
- other: что-то ещё, что испортит ролик для зрителя.
scene — номер сцены (0 — весь ролик или карточка). severity critical — с этим публиковать нельзя, minor — заметно,
но не катастрофа. Мелочи (складки, лёгкий шум) не пиши. summary — общий вывод одной-двумя фразами. По-русски."""


async def check_final(sheet: bytes, end_card: bytes, portraits: dict[str, bytes], product: bytes | None,
                      expected: str) -> dict[str, Any] | None:
    """Финальный QC: раскадровка готового ролика целиком. None — проверить не удалось (это не блокирует)."""
    content = _references(portraits, product)
    content.append({"type": "text", "text": "Раскадровка готового ролика:"})
    content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                "data": base64.b64encode(sheet).decode()}})
    content += _image("Финальная карточка:", end_card)
    content.append({"type": "text", "text": f"{FINAL_RULES}\nОжидаемо на карточке: {expected}"})
    try:
        response = await client.beta.messages.create(
            model=get_settings().ai_model,
            max_tokens=4096,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": FINAL_SCHEMA}},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[{"role": "user", "content": content}],
        )
        return json.loads("".join(b.text for b in response.content if b.type == "text"))
    except (anthropic.APIError, json.JSONDecodeError, KeyError, TypeError):
        logger.exception("Final QC failed")
        return None
