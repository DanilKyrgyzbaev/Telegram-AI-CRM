"""Надёжная очередь задач AI-студии: сценарий серии и её съёмка переживают перезапуск и временные сбои.

Как это работает:
- кнопки бота, админка и AI-помощник только ставят задачу в очередь (enqueue) — сами ничего не снимают;
- один исполнитель (run_worker) в процессе бота атомарно забирает задачу (FOR UPDATE SKIP LOCKED — два экземпляра
  бота не возьмут одну задачу) и выполняет её, отмечая этап и «пульс»;
- временный сбой (сеть, таймаут, 5xx/429 у fal или Claude) — повтор с паузой 30 с → 1 мин → 2 мин, пока есть попытки;
  постоянный (модерация, брак QC, неверные данные) — сразу ошибка серии и сообщение владельцу, без слепых повторов;
- исполнитель упал посреди задачи — «пульс» пропадает, задача снова ставится в очередь и продолжается: готовые
  кадры, ролики и промпты берутся из кэша сцен, второй раз за них не платим.
"""

import asyncio
import logging
import os
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import aiohttp
import anthropic
from aiogram import Bot
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db import SessionLocal
from app.models import StudioJob
from app.services import fal
from app.services.broadcasts import utcnow

logger = logging.getLogger(__name__)

# Сколько попыток у задачи каждого вида (повторяются только временные сбои)
MAX_ATTEMPTS = {"script": 2, "frames": 3, "shoot": 3, "variants": 2}
BACKOFF_SECONDS = 30  # пауза перед повтором: 30 с, 60 с, 120 с…
HEARTBEAT_SECONDS = 20
# Столько без «пульса» — исполнитель считается упавшим, задача продолжится заново
STALE_AFTER = timedelta(minutes=2)
IDLE_SECONDS = 5  # как часто исполнитель смотрит в очередь, когда она пуста
STAGE_LABELS = {
    "writing": "агенты пишут сценарий", "portraits": "рисуются портреты", "music": "сочиняется музыка",
    "prompts": "промпт-инженер пишет промпты", "frames": "рисуются кадры", "clips": "снимаются ролики",
    "assembly": "склейка", "final_qc": "финальная проверка ролика", "variants": "AI предлагает A/B-варианты",
    "references": "рисуются листы персонажей и образец вещи",
}
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"[:64]


class Retryable(Exception):
    """Временная неудача, о которой задача сообщает сама (например, AI не ответил) — стоит повторить позже."""


def is_transient(error: BaseException) -> bool:
    """Временный ли сбой: такую задачу повторяем позже, постоянный — сразу ошибка и сообщение владельцу."""
    if isinstance(error, Retryable):
        return True
    if isinstance(error, fal.FalError):
        return error.transient
    if isinstance(error, (anthropic.APIConnectionError, anthropic.RateLimitError, anthropic.InternalServerError)):
        return True
    return isinstance(error, (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError))


def backoff(attempt: int) -> timedelta:
    """Пауза перед следующей попыткой после неудачной попытки номер attempt (1, 2, …)."""
    return timedelta(seconds=BACKOFF_SECONDS * 2 ** max(0, attempt - 1))


# ── Очередь ─────────────────────────────────────────────────────────────


async def enqueue(session: AsyncSession, post_id: int, kind: str, request: str = "") -> StudioJob | None:
    """Ставит задачу в очередь. None — у этой серии уже есть активная задача (повторное нажатие ничего не дублирует)."""
    job = StudioJob(post_id=post_id, kind=kind, request=request, max_attempts=MAX_ATTEMPTS.get(kind, 3),
                    run_after=utcnow())
    session.add(job)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        logger.info("Job for post %s is already queued or running", post_id)
        return None
    return job


async def active_job(session: AsyncSession, post_id: int) -> StudioJob | None:
    return await session.scalar(
        select(StudioJob).where(StudioJob.post_id == post_id, StudioJob.status.in_(("queued", "running")))
    )


async def last_job(session: AsyncSession, post_id: int) -> StudioJob | None:
    return await session.scalar(
        select(StudioJob).where(StudioJob.post_id == post_id).order_by(StudioJob.id.desc()).limit(1)
    )


async def claim(session: AsyncSession, worker: str = WORKER_ID) -> StudioJob | None:
    """Атомарно забирает следующую готовую задачу. Две параллельные попытки не получат одну и ту же задачу."""
    now = utcnow()
    job_id = await session.scalar(
        text(
            "UPDATE studio_jobs SET status = 'running', attempts = attempts + 1, started_at = :now, "
            "heartbeat_at = :now, worker = :worker "
            "WHERE id = (SELECT id FROM studio_jobs WHERE status = 'queued' AND run_after <= :now "
            "ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING id"
        ),
        {"now": now, "worker": worker},
    )
    await session.commit()
    return await session.get(StudioJob, job_id, populate_existing=True) if job_id else None


async def set_stage(session_factory: async_sessionmaker, job_id: int, stage: str) -> None:
    async with session_factory() as session:
        await session.execute(update(StudioJob).where(StudioJob.id == job_id)
                              .values(stage=stage, heartbeat_at=utcnow()))
        await session.commit()


async def _beat(session_factory: async_sessionmaker, job_id: int) -> None:
    """«Пульс» выполняющейся задачи — пока он есть, никто не считает её брошенной."""
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        async with session_factory() as session:
            await session.execute(update(StudioJob).where(StudioJob.id == job_id, StudioJob.status == "running")
                                  .values(heartbeat_at=utcnow()))
            await session.commit()


async def finish(session: AsyncSession, job: StudioJob) -> None:
    job.status, job.error, job.finished_at = "done", None, utcnow()
    await session.commit()


async def retry_later(session: AsyncSession, job: StudioJob, error: str) -> datetime:
    """Временный сбой: задача снова в очереди после паузы. Возвращает время следующей попытки (UTC)."""
    job.status, job.error = "queued", error
    job.run_after = utcnow() + backoff(job.attempts)
    await session.commit()
    return job.run_after


async def give_up(session: AsyncSession, job: StudioJob, error: str) -> None:
    job.status, job.error, job.finished_at = "failed", error, utcnow()
    await session.commit()


INTERRUPTED = "работу прервал перезапуск — продолжаю"


async def recover_stale(session: AsyncSession, now: datetime | None = None) -> tuple[list[int], list[StudioJob]]:
    """Задачи, чей исполнитель упал (давно нет «пульса»). Пока попытки не исчерпаны (плюс одна сверху — падение
    исполнителя не вина задачи), они снова в очереди и продолжатся с кэша сцен; иначе — ошибка.
    Возвращает продолженные id и окончательно неудавшиеся задачи (о них надо сообщить владельцу)."""
    now = now or utcnow()
    stale = (StudioJob.status == "running") & (StudioJob.heartbeat_at < now - STALE_AFTER)
    resumed = (await session.scalars(
        update(StudioJob).where(stale, StudioJob.attempts <= StudioJob.max_attempts)
        .values(status="queued", run_after=now, error=INTERRUPTED).returning(StudioJob.id)
    )).all()
    failed = list((await session.scalars(
        update(StudioJob).where(stale)
        .values(status="failed", finished_at=now, error="работу несколько раз прерывал перезапуск сервера")
        .returning(StudioJob)
    )).all())
    await session.commit()
    if resumed or failed:
        logger.warning("Studio jobs resumed: %s, given up: %s", list(resumed), [j.id for j in failed])
    return list(resumed), failed


# ── Исполнитель ─────────────────────────────────────────────────────────


@dataclass
class Handler:
    """Как выполнить задачу вида kind и что делать, если она не удалась окончательно."""

    run: Callable[[Bot, StudioJob, Callable[[str], Awaitable[None]]], Awaitable[None]]
    fail: Callable[[Bot, StudioJob, str], Awaitable[None]]
    # Сообщение владельцу о временном сбое и повторе
    notify_retry: Callable[[Bot, StudioJob, str, datetime], Awaitable[None]] | None = None


def default_handlers() -> dict[str, Handler]:
    from app.services import channel_posts

    return {
        "script": Handler(channel_posts.run_script_job, channel_posts.fail_script_job, channel_posts.notify_job_retry),
        "frames": Handler(channel_posts.run_frames_job, channel_posts.fail_shoot_job, channel_posts.notify_job_retry),
        "shoot": Handler(channel_posts.run_shoot_job, channel_posts.fail_shoot_job, channel_posts.notify_job_retry),
        "variants": Handler(channel_posts.run_variants_job, channel_posts.fail_variants_job,
                            channel_posts.notify_job_retry),
    }


def failure_reason(error: BaseException) -> str:
    """Причина неудачи словами — для владельца."""
    from app.services.series_video import EpisodeError

    if isinstance(error, (EpisodeError, fal.FalError, Retryable)):
        return str(error)
    return f"непредвиденная ошибка ({type(error).__name__}: {str(error)[:200]})"


async def run_once(bot: Bot, handlers: dict[str, Handler] | None = None,
                   session_factory: async_sessionmaker = SessionLocal) -> bool:
    """Выполняет одну задачу из очереди. False — очередь пуста."""
    handlers = handlers or default_handlers()
    async with session_factory() as session:
        job = await claim(session)
    if job is None:
        return False
    handler = handlers.get(job.kind)
    logger.info("Studio job %s (%s, post %s), attempt %s/%s", job.id, job.kind, job.post_id, job.attempts,
                job.max_attempts)
    beat = asyncio.create_task(_beat(session_factory, job.id))

    async def stage(name: str) -> None:
        await set_stage(session_factory, job.id, name)

    try:
        if handler is None:
            raise ValueError(f"неизвестный вид задачи «{job.kind}»")
        await handler.run(bot, job, stage)
    except Exception as e:
        reason = failure_reason(e)
        async with session_factory() as session:
            job = await session.get(StudioJob, job.id, populate_existing=True)
            if is_transient(e) and job.attempts < job.max_attempts:
                logger.warning("Studio job %s transient failure, will retry: %s", job.id, reason)
                when = await retry_later(session, job, reason)
                if handler and handler.notify_retry:
                    await handler.notify_retry(bot, job, reason, when)
                return True
            if is_transient(e):
                reason = f"{reason} — попытки исчерпаны ({job.attempts} из {job.max_attempts})"
            else:
                logger.exception("Studio job %s failed: %s", job.id, reason)
            await give_up(session, job, reason)
        if handler:
            await handler.fail(bot, job, reason)
        return True
    finally:
        beat.cancel()
    async with session_factory() as session:
        job = await session.get(StudioJob, job.id, populate_existing=True)
        await finish(session, job)
    return True


async def run_worker(bot: Bot) -> None:
    """Исполнитель очереди в процессе бота: продолжает брошенные задачи и выполняет новые по одной
    (сервер с 1 ГБ памяти — съёмки не идут параллельно)."""
    handlers = default_handlers()
    while True:
        try:
            async with SessionLocal() as session:
                _, failed = await recover_stale(session)
            for job in failed:
                if handler := handlers.get(job.kind):
                    await handler.fail(bot, job, job.error or "")
            if await run_once(bot, handlers):
                continue
        except Exception:
            logger.exception("Studio worker iteration failed")
        await asyncio.sleep(IDLE_SECONDS)
