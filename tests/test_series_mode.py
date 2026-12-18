"""Серия сериала на 2+ минуты и новый сериал: режим, смета, название, нумерация и прошлые серии. Без платных API."""

from datetime import timedelta

from app.ai import series
from app.models import ChannelPost, StudioActor
from app.services import quality, series_video, studio
from app.services.broadcasts import utcnow


def _scene(duration: int = 8) -> dict:
    return {"duration": duration, "characters": ["dasha"], "speaker": "dasha", "line": "Реплика героини", "shot": "medium"}


def test_series_mode_fits_two_minutes():
    mode = quality.get("series")
    assert quality.parse("сериал") == "series" and "series" in quality.IDS
    assert mode.max_seconds >= 120 and mode.max_scenes >= 15
    # 16 сцен по 8 с — 128 секунд: смета влезает в бюджет съёмки, запас на брак остаётся
    script = {"quality": "series", "scenes": [_scene() for _ in range(16)]}
    studio.clamp_durations(script)
    assert studio.total_seconds(script) == 128
    assert studio.estimate_cost(script)["total"] <= mode.shoot_budget
    assert not studio.budget_issues(script)


def test_series_title_kept_in_script():
    assert series.series_title({}) == series.SERIES_TITLE  # старые серии — первый сериал
    assert series.series_title({"series": "Отгрузка"}) == "Отгрузка"
    caption = series.episode_caption({"caption": "Подпись", "number": 1, "series": "Отгрузка"})
    assert "«Отгрузка» · серия 1" in caption


def test_end_card_offer_without_ads(monkeypatch):
    monkeypatch.setattr(series_video.get_settings(), "domain", "moodelle.store")
    assert series_video._offer({"format": "series"}) == "Вещи из серии — moodelle.store"
    assert series_video._offer({"format": "product_demo"}) == ""
    assert series_video._offer({"offer": "Тёплые на всю зиму"}) == "Тёплые на всю зиму"


def test_season_plan_reaches_writer_whole():
    plan = "План сезона. " + "Серия: события и крючок. " * 500  # ~12 500 символов
    bible = plan + "\n" + "Серия N: что изменилось.\n" * 1000
    text = studio.bible_for_prompt(bible)
    assert len(text) <= studio.BIBLE_PROMPT_LIMIT + 10
    assert text.startswith(plan) and text.rstrip().endswith("что изменилось.")


def test_new_series_restarts_numbering(db):
    async def body(factory):
        async with factory() as session:
            old = StudioActor(slug="anya", name="Аня", role="main", appearance="girl")
            session.add_all([old, ChannelPost(kind="episode", status="published", published_at=utcnow() - timedelta(days=3),
                                              script='{"number": 7, "title": "Старая", "summary": "было"}')])
            await session.commit()
            post = ChannelPost(kind="episode", status="generating")
            session.add(post)
            await session.commit()
            assert await series.episode_number(session, post) == 2

            answers = await studio.start_series(
                session, "Отгрузка", "Сериал «Отгрузка». План сезона…",
                {"dasha": {"name": "Даша", "role": "main", "appearance": "young woman, bangs, freckles",
                           "personality": "острая на язык", "voice": "light alto"}},
            )
            assert answers and "Даша" in answers[0]
            assert (await series.current_series(session)).title == "Отгрузка"
            # Серии прошлого сериала не считаются, его актёры убраны из списка
            assert await series.episode_number(session, post) == 1
            assert await series.previous_episodes(session, post) == []
            assert [a.slug for a in await studio.active_cast(session)] == ["dasha"]
            assert "Сериал «Отгрузка»" in await studio.get_bible(session)

    db(body)


def test_new_series_archives_old_portrait_of_same_slug(db, monkeypatch, tmp_path):
    monkeypatch.setattr(studio.get_settings(), "media_dir", str(tmp_path))

    async def body(factory):
        async with factory() as session:
            session.add(StudioActor(slug="timur", name="Тимур", role="secondary", appearance="old guy", portrait_at=utcnow()))
            await session.commit()
            (studio.cast_dir() / "timur.jpg").write_bytes(b"old face")
            await studio.start_series(session, "Отгрузка", "Библия", {
                "timur": {"name": "Тимур", "role": "main", "appearance": "28-year-old founder with stubble"}})
            assert studio.portrait_path("timur") is None  # новый портрет нарисуется перед съёмкой
            assert [p.name for p in studio.cast_dir().glob("timur-old-*.jpg")]
            actor = await studio.actor_by_slug(session, "timur")
            assert actor.portrait_at is None and actor.role == "main"

    db(body)


def test_series_too_short_goes_back_to_writers():
    mode = quality.get("series")
    assert "НЕ МЕНЬШЕ 120" in mode.length_rule and quality.get("standard").length_rule == ""
    # Как серия #43: 15 сцен, 78 секунд — для режима «Сериал» это замечание, продюсер вернёт на доработку
    script = {"quality": "series", "scenes": [_scene(6) for _ in range(9)] + [_scene(4) for _ in range(6)]}
    assert studio.total_seconds(script) == 78
    assert any("короче 120" in i for i in studio.budget_issues(script))
    assert not studio.budget_issues({"quality": "standard", "scenes": [_scene(4) for _ in range(3)]})
