"""Одобрение раскадровки AI-студии: ключевые кадры сцен — до платной анимации (Veo).

Решение владельца хранится в сценарии (script["keyframes"]) по отпечатку кадра, а не по номеру сцены:
- поправили сцену — у неё новый отпечаток, и её кадр нужно нарисовать и одобрить заново; остальные одобрения целы;
- отклонили кадр с пожеланием — он перерисовывается с этим пожеланием, одобренные кадры не трогаются.
Анимация начинается, только когда одобрены все кадры (all_approved) — это проверяют и кнопки, и сама задача съёмки.

Функции здесь не ходят ни в базу, ни в генераторы: какие кадры уже нарисованы (drawn), передаёт вызывающий.
"""

from typing import Any

APPROVED, REJECTED, PENDING = "approved", "rejected", "pending"
LABELS = {APPROVED: "одобрен", REJECTED: "на перерисовку", PENDING: "ждёт решения", "missing": "не нарисован"}


def _reviews(script: dict[str, Any]) -> dict[str, dict[str, str]]:
    return script.setdefault("keyframes", {})


def states(script: dict[str, Any], keys: list[str], drawn: set[str]) -> list[dict[str, Any]]:
    """Состояние кадра каждой сцены: approved / rejected / pending / missing (ещё не нарисован) и пожелание."""
    reviews = script.get("keyframes") or {}
    result = []
    for n, key in enumerate(keys, 1):
        review = reviews.get(key) or {}
        status = review.get("status", PENDING)
        if key not in drawn and status != REJECTED:
            status = "missing"
        result.append({"n": n, "key": key, "status": status, "note": review.get("note", "")})
    return result


def all_approved(script: dict[str, Any], keys: list[str], drawn: set[str]) -> bool:
    """Можно ли оживлять: у каждой сцены нарисован и одобрен кадр текущего отпечатка."""
    return bool(keys) and all(s["status"] == APPROVED for s in states(script, keys, drawn))


def approve(script: dict[str, Any], keys: list[str], drawn: set[str], scenes: list[int] | None = None) -> list[int]:
    """Одобряет нарисованные кадры (scenes — номера сцен; None — все). Возвращает одобренные номера."""
    reviews = _reviews(script)
    done = []
    for n, key in enumerate(keys, 1):
        if (scenes is None or n in scenes) and key in drawn:
            reviews[key] = {"status": APPROVED, "note": (reviews.get(key) or {}).get("note", "")}
            done.append(n)
    return done


def reject(script: dict[str, Any], keys: list[str], scene: int, note: str = "") -> str:
    """Отправляет кадр сцены на перерисовку (с пожеланием). Возвращает его отпечаток — файл кадра удаляет вызывающий.
    ValueError — нет такой сцены."""
    if not 1 <= scene <= len(keys):
        raise ValueError(f"в раскадровке {len(keys)} сцен(ы)")
    key = keys[scene - 1]
    _reviews(script)[key] = {"status": REJECTED, "note": note.strip()}
    return key


def redraw_notes(script: dict[str, Any], keys: list[str]) -> dict[str, str]:
    """Пожелания к кадрам на перерисовку: отпечаток → текст (для рисования)."""
    reviews = script.get("keyframes") or {}
    return {k: reviews[k].get("note", "") for k in keys if (reviews.get(k) or {}).get("status") == REJECTED}


def after_drawing(script: dict[str, Any], keys: list[str], drawn: set[str]) -> None:
    """Кадры нарисованы: перерисованные снова ждут решения; одобрения старых отпечатков (сцены поправили) убираются."""
    reviews = _reviews(script)
    for key in list(reviews):
        if key not in keys:
            del reviews[key]
        elif reviews[key].get("status") == REJECTED and key in drawn:
            reviews[key] = {"status": PENDING, "note": reviews[key].get("note", "")}
