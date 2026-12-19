"""Образцы для кадров AI-студии: вещь без модели (#60) и листы персонажей (#59).

Почему: в серии #24 каждая сцена рисовалась по тексту и портрету лица, и генератор каждый раз заново придумывал
одежду и причёску — Лиза меняла костюм между сценами, Тимур становился другим человеком, а Аня получала длинные
волосы модели с фото WB. Теперь перед раскадровкой один раз рисуются образцы, и все кадры рисуются по ним:
- вещь без модели — наш товар на невидимом манекене, без лица и волос; кэшируется на товар и годится для всех серий;
- лист персонажа — каждый герой серии в полный рост в костюме этой серии (спереди, вполоборота, лицо крупно),
  по его портрету; переодеть героя — значит нарисовать новый лист с другим костюмом.
Каждый образец проверяет QC; не прошёл после попыток — остаётся с замечанием (решает владелец в раскадровке).

Включено у сценариев, где есть script["refs"] = {"product": id} (новые сценарии). Отпечатки образцов входят
в отпечатки кадров только у таких серий — серии, начатые раньше, рисуются как прежде, их кадры и одобрения целы.
Модуль не импортирует series_video (тот импортирует его): актёр — любой объект с slug, name, appearance, portrait.
"""

import asyncio
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable

from app.ai import qc
from app.config import get_settings
from app.services import fal, quality
from app.services.storyboard import wears_garment

logger = logging.getLogger(__name__)

VERSION = 1  # меняется вместе с промптами образцов: старые образцы перерисуются
ATTEMPTS = 2

GARMENT_PROMPT = (
    "Studio product photo of ONLY this garment on an invisible ghost mannequin: front view, centered, plain light-grey "
    "seamless background, soft even light. Exactly the same garment as in the photos: same color, fabric, cut, "
    "length, neckline, sleeves and details. No person, no face, no hair, no skin, no hands, no text, no logos."
)
SHEET_PROMPT = (
    "Photorealistic character reference sheet of one person on a plain light-grey studio background, laid out side by "
    "side: full body front view, full body three-quarter view, and a head-and-shoulders close-up. The same person in "
    "every view: face, ethnicity, skin tone, hair (length, color, texture, bangs) and build exactly as in the portrait. "
    "Same clothes in every view. Neutral pose, natural light, 35mm photo look. No text, no labels, no captions."
)


def enabled(script: dict[str, Any]) -> bool:
    return bool((script.get("refs") or {}).get("product"))


def _fingerprint(*parts: Any) -> str:
    return hashlib.sha1(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


def _portrait_id(member: Any) -> str:
    return hashlib.sha1(member.portrait).hexdigest()[:8] if member.portrait else ""


# ── Вещь без модели (#60) ──────────────────────────────────────────────────

def _redraws(script: dict[str, Any], name: str) -> int:
    return int(((script.get("refs") or {}).get("redraw") or {}).get(name, 0))


def redraw(script: dict[str, Any], name: str) -> None:
    """Владелец просит перерисовать образец (slug героя или "garment"): новый отпечаток — образец и кадры
    с ним перерисуются при следующей раскадровке."""
    counts = script.setdefault("refs", {}).setdefault("redraw", {})
    counts[name] = int(counts.get(name, 0)) + 1


def garment_key(script: dict[str, Any]) -> str:
    """Отпечаток образца вещи: товар и модель картинок. Пусто — образцы выключены."""
    if not enabled(script):
        return ""
    return _fingerprint("garment", VERSION, script["refs"]["product"], quality.image_model(quality.of(script)),
                        _redraws(script, "garment"))


def garments_dir() -> Path:
    return Path(get_settings().media_dir) / "garments"


def garment_path(script: dict[str, Any]) -> Path | None:
    key = garment_key(script)
    return garments_dir() / f"{key}.jpg" if key else None


# ── Листы персонажей (#59) ─────────────────────────────────────────────────

def costume(script: dict[str, Any], slug: str) -> str:
    """Костюм героя в этой серии: у того, кто носит нашу вещь, — образ с вещью, у остальных — от арт-директора."""
    if slug == script.get("wearer"):
        return str(script.get("outfit") or "")
    return str((script.get("costumes") or {}).get(slug) or "")


def sheet_key(script: dict[str, Any], member: Any) -> str:
    """Отпечаток листа: актёр (портрет и внешность), костюм серии и — у носящего вещь — образец вещи."""
    wears = member.slug == script.get("wearer")
    return _fingerprint("sheet", VERSION, member.slug, _portrait_id(member), member.appearance,
                        costume(script, member.slug), garment_key(script) if wears else "",
                        quality.image_model(quality.of(script)), _redraws(script, member.slug))


def sheet_path(parts: Path, key: str) -> Path:
    return parts / f"sheet-{key}.jpg"


def characters(script: dict[str, Any], cast: dict[str, Any]) -> list[str]:
    """Герои серии, которым нужен лист: все, кто есть в сценах и у кого есть портрет."""
    seen: list[str] = []
    for scene in script.get("scenes") or []:
        for slug in scene.get("characters") or []:
            if slug in cast and cast[slug].portrait and slug not in seen:
                seen.append(slug)
    return seen


def scene_key(script: dict[str, Any], cast: dict[str, Any], scene: dict[str, Any]) -> list[str]:
    """Что из образцов влияет на кадр сцены — для отпечатка кадра. Пусто, если образцы выключены."""
    if not enabled(script):
        return []
    keys = [sheet_key(script, cast[c]) for c in scene.get("characters") or [] if c in cast and cast[c].portrait]
    if wears_garment(script, scene):
        keys.append(garment_key(script))
    return keys


def planned(script: dict[str, Any]) -> int:
    """Сколько образцов понадобится серии (герои в сценах и вещь) — для сметы до раскадровки."""
    if not enabled(script):
        return 0
    slugs = {c for s in script.get("scenes") or [] for c in s.get("characters") or []}
    return len(slugs) + 1


def to_draw(script: dict[str, Any], cast: dict[str, Any], parts: Path) -> int:
    """Сколько образцов ещё не нарисовано — для сметы раскадровки. Герой без портрета тоже считается: портрет
    нарисуется перед раскадровкой, и лист ему понадобится (в серии #43 смета не увидела 5 листов)."""
    if not enabled(script):
        return 0
    slugs = {c for s in script.get("scenes") or [] for c in s.get("characters") or [] if c in cast}
    missing = sum(1 for slug in slugs
                  if not cast[slug].portrait or not sheet_path(parts, sheet_key(script, cast[slug])).exists())
    path = garment_path(script)
    return missing + (1 if path is not None and not path.exists() else 0)


# ── Рисование ──────────────────────────────────────────────────────────────

Spend = Callable[[str, float], None]


async def _generate(images: list[bytes], prompt: str, mode: quality.QualityMode) -> bytes:
    model = quality.image_model(mode)
    result = await fal.run(f"{model}/edit", {
        "prompt": prompt, "image_urls": [fal.data_uri(i) for i in images],
        "aspect_ratio": "9:16", "resolution": "1K", "output_format": "jpeg", "num_images": 1,
    })
    out = result.get("images") or []
    if not out:
        raise fal.FalError("модель не нарисовала образец", moderated=True)
    return await fal.download(out[0]["url"])


async def _draw_checked(images: list[bytes], prompt: str, check: Callable[[bytes], Awaitable[qc.Verdict]],
                        mode: quality.QualityMode, spend: Spend, kind: str) -> tuple[bytes, str]:
    """Рисует образец и проверяет QC; брак перерисовывается с подсказкой. Возвращает образец и замечание."""
    image, verdict, price = b"", qc.Verdict(), quality.frame_price(mode)
    for attempt in range(ATTEMPTS):
        hint = f"\nImportant: {verdict.fix}" if attempt and verdict.fix else ""
        image = await _generate(images, prompt + hint, mode)
        spend(kind, price)
        verdict = await check(image)
        if verdict.ok:
            return image, ""
        logger.warning("Reference %s rejected by QC: %s", kind, verdict.summary())
    return image, verdict.summary()


async def ensure(script: dict[str, Any], cast: dict[str, Any], photos: list[bytes], parts: Path,
                 spend: Spend) -> dict[str, Any]:
    """Дорисовывает недостающие образцы. Возвращает {"garment": bytes|None, "sheets": {slug: bytes}};
    замечания QC — в script["refs"]["notes"]. Образцы выключены — пустой результат.
    Фильтр модели отклонил образец — его нет (кадры нарисуются по портрету и фото товара), раскадровка идёт дальше;
    временный сбой fal — наверх, очередь повторит."""
    result: dict[str, Any] = {"garment": None, "sheets": {}}
    if not enabled(script):
        return result
    mode = quality.of(script)
    notes = script["refs"].setdefault("notes", {})
    path = garment_path(script)
    if path is not None and photos:
        if not path.exists():
            try:
                garment, notes["garment"] = await _draw_checked(
                    photos[:3], GARMENT_PROMPT, lambda image: qc.check_garment(image, photos[0]), mode, spend,
                    "garment")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(garment)
            except fal.FalError as e:
                if e.transient:
                    raise
                notes["garment"] = f"не нарисован ({e}) — кадры рисуются по фото товара"
        if path.exists():
            result["garment"] = path.read_bytes()
    parts.mkdir(parents=True, exist_ok=True)

    async def sheet_for(slug: str) -> None:
        member, sheet = cast[slug], sheet_path(parts, sheet_key(script, cast[slug]))
        if not sheet.exists():
            wears = slug == script.get("wearer")
            outfit = costume(script, slug)
            images = [member.portrait] + ([result["garment"]] if wears and result["garment"] else [])
            prompt = (f"{SHEET_PROMPT}\nImage 1 — the portrait of {member.name}: {member.appearance}."
                      + (" Image 2 — the garment they wear: copy it exactly." if len(images) > 1 else "")
                      + f"\nClothes: {outfit or 'simple casual clothes that suit the character'}.")
            product = photos[0] if wears and photos else None
            try:
                drawn, notes[slug] = await _draw_checked(
                    images, prompt, lambda image: qc.check_sheet(image, member.name, member.portrait, outfit, product),
                    mode, spend, "sheets")
            except fal.FalError as e:
                if e.transient:
                    raise
                notes[slug] = f"не нарисован ({e}) — кадры рисуются по портрету"
                return
            sheet.write_bytes(drawn)
        result["sheets"][slug] = sheet.read_bytes()

    # Листы героев независимы — рисуются параллельно (образец вещи уже готов)
    await asyncio.gather(*(sheet_for(slug) for slug in characters(script, cast)))
    return result


def load(script: dict[str, Any], cast: dict[str, Any], parts: Path) -> dict[str, Any]:
    """Уже нарисованные образцы (без генерации) — для кадров досъёмки."""
    result: dict[str, Any] = {"garment": None, "sheets": {}}
    if not enabled(script):
        return result
    path = garment_path(script)
    if path is not None and path.exists():
        result["garment"] = path.read_bytes()
    for slug in characters(script, cast):
        sheet = sheet_path(parts, sheet_key(script, cast[slug]))
        if sheet.exists():
            result["sheets"][slug] = sheet.read_bytes()
    return result
