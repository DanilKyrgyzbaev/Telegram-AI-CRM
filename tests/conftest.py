"""Общие данные тестов. Тесты не ходят в сеть и в платные API: проверяется только логика студии."""

import copy

import pytest

# Сценарий серии в старом формате (до рецептов и раскадровки) — как серия #13 на сервере
LEGACY_SCRIPT = {
    "number": 1, "title": "Опаздываю", "summary": "Аня проспала собеседование.",
    "outfit": "the garment from the product photos zipped up", "caption": "Подпись #сериал",
    "scenes": [
        {"place": "bedroom", "action": "Anya jumps up", "characters": ["anya"], "speaker": "anya",
         "line": "Восемь сорок?! У меня же собеседование в девять!", "sound": "alarm"},
        {"place": "hallway", "action": "Liza laughs", "characters": ["anya", "liza"], "speaker": "liza",
         "line": "Опять худи вместо пиджака?", "sound": "steps"},
        {"place": "elevator", "action": "Max smiles", "characters": ["anya", "max"], "speaker": "max",
         "line": "Классное худи.", "sound": "elevator ding"},
    ],
    "critic": {"score": 7, "issues": []},
}
CAST = {"anya", "max", "liza"}


@pytest.fixture
def legacy_script() -> dict:
    return copy.deepcopy(LEGACY_SCRIPT)


@pytest.fixture
def budget(monkeypatch):
    """Бюджет и длина серии как в настройках по умолчанию — независимо от локального .env."""
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "studio_budget_usd", 5.0)
    monkeypatch.setattr(settings, "studio_max_seconds", 30)
    return settings
