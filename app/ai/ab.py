"""AI для A/B-вариантов (#35): по готовому сценарию предлагает две другие версии того же ролика.

Новые сцены не снимаются — вариант можно собрать только из уже снятых: другой порядок (сильная сцена в начало),
крючок крупной надписью первые секунды и другая подпись к посту. Один дешёвый вызов Claude.
"""

from typing import Any

from app.ai.studio import _ask
from app.services import ab_variants

AB_PROMPT = """Ты — монтажёр и SMM магазина одежды Moodelle. Есть готовый короткий вертикальный ролик (Reels / Telegram)
из нескольких снятых сцен. Предложи ДВА других варианта ЭТОГО ЖЕ ролика для A/B-теста — чтобы понять, что лучше
останавливает ленту. Новые сцены снимать нельзя, можно только:
- order — порядок сцен (номера с 1, каждая сцена ровно один раз). Можно вынести самую яркую сцену в начало
  («холодное открытие»), но ПОСЛЕДНЯЯ сцена остаётся последней (там призыв или клиффхэнгер). Если перестановка
  ломает смысл диалога — оставь порядок как есть;
- hook — крючок: крупная надпись на первые 2–3 секунды, до 50 знаков, по-русски, живо и без кликбейта-лжи
  (вопрос зрителю, интрига, узнаваемая ситуация). Нельзя обещать того, чего нет в товаре;
- caption — подпись к посту: 2–4 коротких строки, по-русски, другой заход, чем у исходной; HTML не нужен;
- idea — в 3–6 словах, чем вариант отличается («интрига с вопросом», «начинаем с примерки»).
Два варианта должны отличаться друг от друга подходом, а не только словами."""
AB_SCHEMA = {
    "type": "object",
    "properties": {
        "variants": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "order": {"type": "array", "items": {"type": "integer"}},
                    "hook": {"type": "string"},
                    "caption": {"type": "string"},
                    "idea": {"type": "string"},
                },
                "required": ["order", "hook", "caption", "idea"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["variants"],
    "additionalProperties": False,
}


def _brief(script: dict[str, Any], caption: str, product: str) -> str:
    scenes = "\n".join(
        f"{n}. {s.get('place', '')}: {s.get('action', '')}" + (f" — реплика: «{s['line']}»" if s.get("line") else "")
        for n, s in enumerate(script.get("scenes") or [], 1)
    )
    return (f"Ролик: {script.get('title', '')}\nТовар: {product}\nСцены по порядку:\n{scenes}\n\n"
            f"Исходная подпись к посту:\n{caption}")


async def propose(script: dict[str, Any], caption: str, product: str) -> list[dict[str, Any]] | None:
    """Варианты A, B, C (A — исходный) или None, если AI не ответил."""
    raw = await _ask("ab_variants", AB_PROMPT, _brief(script, caption, product), AB_SCHEMA, effort="low",
                     max_tokens=4096)
    if not raw or not raw.get("variants"):
        return None
    return ab_variants.build(script, raw["variants"][:2])
