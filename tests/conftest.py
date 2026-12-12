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


# ── Тестовая база для очереди задач ────────────────────────────────────
# Отдельная база crm_test на том же сервере Postgres (рабочую базу тесты не трогают).
# Её нет — тесты очереди пропускаются: createdb -O crm crm_test

import asyncio  # noqa: E402
import os  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402


def _test_db_url() -> str:
    from app.config import get_settings

    return os.environ.get("TEST_DATABASE_URL") or get_settings().database_url.rsplit("/", 1)[0] + "/crm_test"


@asynccontextmanager
async def _test_db():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.db import Base

    engine = create_async_engine(_test_db_url())
    try:
        async with engine.begin() as conn:
            # Схема — с нуля по текущим моделям: новые поля появляются в тестовой базе сами
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
def db():
    """Запускает async-тест с фабрикой сессий тестовой базы: db(lambda factory: coroutine)."""
    async def probe():
        async with _test_db():
            return True
    try:
        asyncio.run(probe())
    except Exception as e:  # нет базы или нет доступа
        pytest.skip(f"нет тестовой базы ({_test_db_url()}): {e}")

    def run(test):
        async def body():
            async with _test_db() as factory:
                return await test(factory)
        return asyncio.run(body())
    return run
