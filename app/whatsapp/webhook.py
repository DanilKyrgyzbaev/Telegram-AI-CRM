"""Webhook WhatsApp: Meta присылает сюда сообщения покупателей, AI-менеджер отвечает."""

import hmac
import json
import logging

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from app.ai import manager
from app.config import get_settings
from app.db import SessionLocal
from app.instagram.webhook import _first_time, _valid_signature
from app.services.clients import get_or_create_whatsapp_client
from app.services.limits import AI_LIMIT_TEXT, ai_limit_exceeded
from app.whatsapp import api

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/whatsapp", tags=["whatsapp"])

NOT_TEXT_REPLY = "Пока я понимаю только текст 🙏 Напишите, пожалуйста, вопрос словами — подскажу с выбором и размером."


@router.get("/webhook", response_class=PlainTextResponse)
async def verify(
    mode: str = Query("", alias="hub.mode"),
    token: str = Query("", alias="hub.verify_token"),
    challenge: str = Query("", alias="hub.challenge"),
) -> str:
    """Проверка при подключении webhook в кабинете Meta."""
    expected = get_settings().whatsapp_verify_token
    if mode == "subscribe" and expected and hmac.compare_digest(token, expected):
        return challenge
    raise HTTPException(status_code=403)


@router.post("/webhook")
async def receive(request: Request, background: BackgroundTasks) -> dict[str, str]:
    body = await request.body()
    # То же приложение Meta, что и для Instagram, — тот же App Secret
    if not _valid_signature(body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status_code=403)
    # Meta ждёт ответ быстро, иначе повторит событие — AI отвечает уже в фоне
    background.add_task(_dispatch, json.loads(body))
    return {"status": "ok"}


async def _dispatch(payload: dict) -> None:
    if not get_settings().whatsapp_enabled:
        return
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value") or {}
            if change.get("field") != "messages":
                continue
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in value.get("contacts", [])}
            # statuses (доставлено/прочитано) приходят без messages — их пропускаем
            for message in value.get("messages", []):
                wa_id = message.get("from")
                if not wa_id or not _first_time(f"wa:{message.get('id', '')}"):
                    continue
                text = (message.get("text") or {}).get("body") if message.get("type") == "text" else None
                await _safe(_on_message(wa_id, names.get(wa_id), message.get("id", ""), text))


async def _safe(coro) -> None:
    try:
        await coro
    except Exception:
        logger.exception("WhatsApp webhook handling failed")


async def _on_message(wa_id: str, name: str | None, message_id: str, text: str | None) -> None:
    try:
        await api.mark_read(message_id)
    except api.WhatsAppError:
        logger.warning("WhatsApp: не удалось отметить сообщение прочитанным")
    if not text:
        await api.send_text(wa_id, NOT_TEXT_REPLY)
        return
    async with SessionLocal() as session:
        crm_client = await get_or_create_whatsapp_client(session, wa_id, name or f"+{wa_id}")
        # Каждый ответ AI платный — те же лимиты, что и в Telegram
        if limit := await ai_limit_exceeded(session, crm_client):
            await api.send_text(wa_id, AI_LIMIT_TEXT[limit])
            return
        answer = await manager.reply(session, crm_client, text)
    await api.send_text(wa_id, answer.text)
    if answer.products:
        await api.send_products(wa_id, answer.products)
