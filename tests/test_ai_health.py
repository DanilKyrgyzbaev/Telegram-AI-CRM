"""Сторож ключа Claude: какие ошибки чинит владелец и когда его предупреждать. Без сети и без базы."""

import asyncio

import anthropic
import httpx2 as httpx
import pytest

from app.services import ai_health


def _error(cls, status: int, message: str = "error"):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(status, request=request)
    return cls(message, response=response, body=None)


def test_key_problems_are_recognized():
    assert "недействителен" in ai_health.key_problem(_error(anthropic.AuthenticationError, 401)).text
    assert "нет доступа" in ai_health.key_problem(_error(anthropic.PermissionDeniedError, 403)).text
    low_balance = _error(anthropic.BadRequestError, 400, "Your credit balance is too low to access the API")
    assert ai_health.key_problem(low_balance).fix == ai_health.BALANCE_FIX


def test_temporary_errors_do_not_bother_owner():
    assert ai_health.key_problem(_error(anthropic.RateLimitError, 429)) is None
    assert ai_health.key_problem(_error(anthropic.InternalServerError, 529)) is None
    assert ai_health.key_problem(_error(anthropic.BadRequestError, 400, "max_tokens too large")) is None


class _Models:
    def __init__(self, error: Exception | None):
        self.error = error
        self.calls = 0

    async def list(self, **_):
        self.calls += 1
        if self.error:
            raise self.error


@pytest.fixture
def watchdog(monkeypatch):
    """Подменяет запрос к Claude и отправку сообщений: видно, что сторож решил сделать."""
    calls = {"report": [], "resolved": []}

    async def report(bot, problem):
        calls["report"].append(problem)
        return True

    async def resolved(bot, checked_for_free=False):
        calls["resolved"].append(checked_for_free)

    monkeypatch.setattr(ai_health, "report", report)
    monkeypatch.setattr(ai_health, "resolved", resolved)
    monkeypatch.setattr(ai_health, "_last_check", None)

    def use(error):
        models = _Models(error)
        monkeypatch.setattr(ai_health.client, "models", models)
        return models

    return calls, use


def test_dead_key_is_reported_once_per_hour(watchdog):
    calls, use = watchdog
    models = use(_error(anthropic.AuthenticationError, 401))
    asyncio.run(ai_health.check_if_due(bot=None))
    asyncio.run(ai_health.check_if_due(bot=None))  # Через 30 секунд — ещё рано проверять снова
    assert models.calls == 1
    assert len(calls["report"]) == 1 and not calls["resolved"]


def test_network_glitch_is_not_reported(watchdog):
    calls, use = watchdog
    use(_error(anthropic.InternalServerError, 529))
    asyncio.run(ai_health.check_if_due(bot=None))
    assert not calls["report"] and not calls["resolved"]


def test_working_key_clears_alert(watchdog):
    calls, use = watchdog
    use(None)
    asyncio.run(ai_health.check_if_due(bot=None))
    assert calls["resolved"] == [True] and not calls["report"]
