"""Надёжная очередь AI-студии: атомарный захват, дубли, временные и постоянные сбои, продолжение после падения.

Без платных API: вместо съёмки — подставные обработчики задач.
"""

import asyncio
from datetime import timedelta

import aiohttp
import pytest

from app.models import ChannelPost, StudioJob
from app.services import fal, jobs
from app.services.broadcasts import utcnow
from app.services.series_video import EpisodeError


# ── Классификация и паузы (без базы) ───────────────────────────────────

@pytest.mark.parametrize("error, transient", [
    (aiohttp.ClientConnectionError("reset"), True),
    (asyncio.TimeoutError(), True),
    (fal.FalError("503", transient=True), True),
    (fal.FalError("timeout 15 min", transient=True), True),
    (fal.FalError("content_policy_violation", moderated=True), False),
    (fal.FalError("422 bad payload"), False),
    (EpisodeError("вещь не похожа на товар"), False),
    (jobs.Retryable("AI не ответил"), True),
    (ValueError("bug"), False),
])
def test_transient_vs_permanent(error, transient):
    assert jobs.is_transient(error) is transient


def test_backoff_doubles():
    assert [jobs.backoff(n).total_seconds() for n in (1, 2, 3)] == [30, 60, 120]


def test_fal_marks_overload_as_temporary():
    assert fal._temporary(503) and fal._temporary(429)
    assert not fal._temporary(422) and not fal._temporary(400)


# ── Очередь в базе ────────────────────────────────────────────────────

async def _post(factory, status="shooting") -> int:
    async with factory() as session:
        post = ChannelPost(kind="episode", status=status, script="{}")
        session.add(post)
        await session.commit()
        return post.id


class FakeBot:
    pass


def _handlers(run, calls):
    async def fail(bot, job, reason):
        calls.append(("fail", reason))

    async def notify(bot, job, reason, when):
        calls.append(("retry", reason))

    return {"shoot": jobs.Handler(run, fail, notify), "script": jobs.Handler(run, fail, notify)}


def test_duplicate_jobs_are_refused(db):
    async def test(factory):
        post_id = await _post(factory)
        async with factory() as session:
            first = await jobs.enqueue(session, post_id, "shoot")
            second = await jobs.enqueue(session, post_id, "shoot")
        assert first is not None and second is None
    db(test)


def test_concurrent_workers_claim_a_job_once(db):
    async def test(factory):
        post_id = await _post(factory)
        async with factory() as session:
            await jobs.enqueue(session, post_id, "shoot")

        async def claim():
            async with factory() as session:
                return await jobs.claim(session, worker="w")
        got = await asyncio.gather(*(claim() for _ in range(5)))
        claimed = [j for j in got if j is not None]
        assert len(claimed) == 1 and claimed[0].attempts == 1 and claimed[0].status == "running"
    db(test)


def test_retry_waits_for_its_time(db):
    async def test(factory):
        post_id = await _post(factory)
        async with factory() as session:
            job = await jobs.enqueue(session, post_id, "shoot")
            job.run_after = utcnow() + timedelta(minutes=5)
            await session.commit()
            assert await jobs.claim(session) is None
    db(test)


def test_success_marks_done_and_records_stages(db):
    async def test(factory):
        post_id = await _post(factory)
        async with factory() as session:
            await jobs.enqueue(session, post_id, "shoot")
        calls = []

        async def run(bot, job, stage):
            await stage("frames")
            await stage("clips")
            calls.append("ran")
        assert await jobs.run_once(FakeBot(), _handlers(run, calls), factory)
        async with factory() as session:
            job = await jobs.last_job(session, post_id)
        assert (job.status, job.stage, calls) == ("done", "clips", ["ran"])
        assert not await jobs.run_once(FakeBot(), _handlers(run, calls), factory)  # очередь пуста
    db(test)


def test_transient_failure_is_retried_with_backoff(db):
    async def test(factory):
        post_id = await _post(factory)
        async with factory() as session:
            await jobs.enqueue(session, post_id, "shoot")
        calls, attempts = [], []

        async def run(bot, job, stage):
            attempts.append(job.attempts)
            if job.attempts == 1:
                raise fal.FalError("fal: 503 overloaded", transient=True)
        await jobs.run_once(FakeBot(), _handlers(run, calls), factory)
        async with factory() as session:
            job = await jobs.last_job(session, post_id)
            assert job.status == "queued" and job.attempts == 1 and job.run_after > utcnow()
            assert calls == [("retry", "fal: 503 overloaded")]
            job.run_after = utcnow()  # пауза прошла
            await session.commit()
        await jobs.run_once(FakeBot(), _handlers(run, calls), factory)
        async with factory() as session:
            job = await jobs.last_job(session, post_id)
        assert job.status == "done" and attempts == [1, 2]
    db(test)


def test_transient_failures_are_bounded(db):
    async def test(factory):
        post_id = await _post(factory)
        async with factory() as session:
            job = await jobs.enqueue(session, post_id, "script")  # 2 попытки
        calls = []

        async def run(bot, job, stage):
            raise jobs.Retryable("AI не написал сценарий")
        for _ in range(2):
            await jobs.run_once(FakeBot(), _handlers(run, calls), factory)
            async with factory() as session:
                job = await jobs.last_job(session, post_id)
                job.run_after = utcnow()
                await session.commit()
        assert job.status == "failed" and job.attempts == 2
        assert calls[0][0] == "retry" and calls[-1][0] == "fail" and "попытки исчерпаны" in calls[-1][1]
    db(test)


def test_permanent_failure_is_not_retried(db):
    async def test(factory):
        post_id = await _post(factory)
        async with factory() as session:
            await jobs.enqueue(session, post_id, "shoot")
        calls = []

        async def run(bot, job, stage):
            raise EpisodeError("на кадре сцены 1 вещь не похожа на товар")
        await jobs.run_once(FakeBot(), _handlers(run, calls), factory)
        async with factory() as session:
            job = await jobs.last_job(session, post_id)
        assert job.status == "failed" and job.attempts == 1
        assert calls == [("fail", "на кадре сцены 1 вещь не похожа на товар")]
    db(test)


def test_interrupted_job_resumes_after_restart(db):
    async def test(factory):
        post_id = await _post(factory)
        async with factory() as session:
            await jobs.enqueue(session, post_id, "shoot")
            crashed = await jobs.claim(session, worker="old-process")  # исполнитель упал посреди работы
        assert crashed.status == "running"
        later = utcnow() + jobs.STALE_AFTER + timedelta(seconds=5)
        async with factory() as session:
            resumed, failed = await jobs.recover_stale(session, now=utcnow())  # «пульс» ещё свежий
            assert resumed == [] and failed == []
            resumed, failed = await jobs.recover_stale(session, now=later)
        assert resumed == [crashed.id] and failed == []
        calls = []

        async def run(bot, job, stage):
            calls.append(job.attempts)
        async with factory() as session:  # run_after = later — сдвигаем на «сейчас»
            job = await session.get(StudioJob, crashed.id)
            job.run_after = utcnow()
            await session.commit()
        await jobs.run_once(FakeBot(), _handlers(run, calls), factory)
        async with factory() as session:
            job = await jobs.last_job(session, post_id)
        assert job.status == "done" and calls == [2]
    db(test)


def test_job_crashing_the_worker_again_and_again_gives_up(db):
    async def test(factory):
        post_id = await _post(factory)
        async with factory() as session:
            job = await jobs.enqueue(session, post_id, "script")  # 2 попытки + 1 на падение исполнителя
        for _ in range(3):
            async with factory() as session:
                claimed = await jobs.claim(session)
                assert claimed is not None
                later = utcnow() + jobs.STALE_AFTER + timedelta(seconds=5)
                resumed, failed = await jobs.recover_stale(session, now=later)
                if not failed:
                    (await session.get(StudioJob, claimed.id)).run_after = utcnow()
                    await session.commit()
        assert failed and failed[0].id == claimed.id and failed[0].status == "failed"
    db(test)
