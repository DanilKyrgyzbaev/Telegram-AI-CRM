"""A/B-варианты ролика AI-студии (#35): несколько версий одного снятого ролика — бесплатно, из готовых сцен.

Вариант A — исходный ролик и подпись поста. Варианты B и C предлагает AI (app/ai/ab.py) и собирает монтаж
(series_video.render_variant) из уже снятых роликов сцен — fal.ai не вызывается. Вариант отличается:
- порядком сцен: сильная сцена может открыть ролик («холодное открытие»), последняя сцена (призыв, клиффхэнгер)
  остаётся последней;
- крючком — крупной надписью первые секунды вместо титра серии;
- подписью к посту.
Владелец выбирает вариант для каждой площадки: один везде или разные (Telegram A, Instagram B), чтобы сравнить.

Всё хранится в сценарии: script["variants"] = [{id, order, hook, caption, idea}], script["ab"] = {telegram,
instagram} — какой вариант куда уходит (по умолчанию A). Функции здесь не ходят ни в базу, ни в генераторы.
"""

import html
from typing import Any

LETTERS = ("A", "B", "C")
PLATFORMS = ("telegram", "instagram")
PLATFORM_LABELS = {"telegram": "Telegram", "instagram": "Instagram"}
HOOK_LIMIT = 60


def variants(script: dict[str, Any]) -> list[dict[str, Any]]:
    return script.get("variants") or []


def get(script: dict[str, Any], letter: str) -> dict[str, Any] | None:
    return next((v for v in variants(script) if v.get("id") == letter), None)


def valid_order(order: Any, count: int) -> bool:
    """Порядок сцен варианта: все сцены по одному разу (номера с 1), последняя остаётся последней."""
    return (isinstance(order, list) and sorted(order) == list(range(1, count + 1))
            and (count == 0 or order[-1] == count))


def build(script: dict[str, Any], proposals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Варианты A (исходный) + B, C из предложений AI. Неверный порядок сцен заменяется исходным —
    вариант остаётся, но отличается только крючком и подписью."""
    count = len(script.get("scenes") or [])
    result = [{"id": "A", "order": list(range(1, count + 1)), "hook": "", "caption": "", "idea": "исходный ролик"}]
    for letter, proposal in zip(LETTERS[1:], proposals):
        order = proposal.get("order")
        result.append({
            "id": letter,
            "order": order if valid_order(order, count) else list(range(1, count + 1)),
            "hook": str(proposal.get("hook") or "").strip()[:HOOK_LIMIT],
            "caption": str(proposal.get("caption") or "").strip(),
            "idea": str(proposal.get("idea") or "").strip(),
        })
    return result


def variant_script(script: dict[str, Any], variant: dict[str, Any]) -> dict[str, Any]:
    """Сценарий для монтажа варианта: сцены в его порядке и его крючок (вместо титра серии)."""
    scenes = script.get("scenes") or []
    return {**script, "scenes": [scenes[n - 1] for n in variant["order"]], "hook": variant.get("hook", "")}


def choice(script: dict[str, Any]) -> dict[str, str]:
    """Какой вариант на какую площадку (по умолчанию A; вариант, которого больше нет, — тоже A)."""
    chosen = script.get("ab") or {}
    return {p: chosen.get(p) if get(script, chosen.get(p, "")) else "A" for p in PLATFORMS}


def choose(script: dict[str, Any], telegram: str | None = None, instagram: str | None = None) -> dict[str, str]:
    """Запоминает выбор владельца. ValueError — такого варианта нет (варианты ещё не собраны)."""
    current = choice(script)
    for platform, letter in (("telegram", telegram), ("instagram", instagram)):
        if not letter:
            continue
        letter = letter.strip().upper()
        if get(script, letter) is None:
            raise ValueError(f"варианта {letter} нет — сначала соберите A/B-варианты")
        current[platform] = letter
    script["ab"] = current
    return current


def caption(script: dict[str, Any], post_text: str, platform: str) -> str:
    """Подпись для площадки (HTML, как текст поста): у A и у варианта без своей подписи — текст поста."""
    variant = get(script, choice(script)[platform]) or {}
    return html.escape(variant["caption"]) if variant.get("caption") else post_text


def drop(script: dict[str, Any]) -> None:
    """Ролик пересняли — старые варианты собраны из других сцен."""
    script.pop("variants", None)
    script.pop("ab", None)


def text(script: dict[str, Any]) -> str:
    """Варианты и выбор для владельца; пусто — вариантов нет."""
    if not variants(script):
        return ""
    chosen = choice(script)
    lines = ["🧪 A/B-варианты:"]
    for v in variants(script):
        where = [PLATFORM_LABELS[p] for p in PLATFORMS if chosen[p] == v["id"]]
        lines.append(f"{v['id']} — {v['idea']}" + (f" (сцены {'-'.join(map(str, v['order']))})" if v["id"] != "A" else "")
                     + (f"\n   крючок: «{v['hook']}»" if v.get("hook") else "")
                     + (f"\n   → {', '.join(where)}" if where else ""))
    return "\n".join(lines)
