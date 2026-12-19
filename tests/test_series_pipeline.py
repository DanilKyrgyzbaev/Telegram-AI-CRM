"""Сценарий серии на 18 сцен от начала до конца: подставные агенты вместо Claude, настоящая проверка кодом.

Ловит то, что ломается только на длинной серии: обрезка сцен, смета, план сезона в контексте, текст для владельца.
"""

import json

from app.ai import studio as ai_studio
from app.models import ChannelPost, Product
from app.services import quality, studio

SEASON = json.load(open("app/assets/series/otgruzka.json", encoding="utf-8"))
PAIRS = [["dasha", "timur"], ["dasha", "galina"], ["dasha", "zarina"], ["dasha"], ["timur", "leva"]]
LINES = ["Мам, в банке всё отлично!", "340 заказов до шести.", "Складывай как в магазине.",
         "Банкирша, ты серьёзно?", "Разложим по цветам!", "Успели. Все до одного."]


def _fake_agents(calls: list[tuple[str, str]], scenes: int):
    async def ask(role, system, prompt, schema, effort="medium", max_tokens=8192):
        calls.append((role, prompt if isinstance(prompt, str) else json.dumps(prompt, ensure_ascii=False)))
        if role == "showrunner":
            return {
                "title": "Первый день", "logline": "Даша выходит на склад.", "summary": "Даша спасла отгрузку.",
                "outfit": "the garment from the product photos with a white tee", "wearer": "dasha",
                "new_characters": [], "bible_patch": "Даша прижилась.", "caption": "Первый день #сериал",
                "scenes": [{"place": "warehouse", "action": "packing", "characters": PAIRS[i % len(PAIRS)],
                            "speaker": PAIRS[i % len(PAIRS)][0], "line": LINES[i % len(LINES)], "sound": "tape"}
                           for i in range(scenes)],
            }
        if role == "art_director":
            return {"look": "warm warehouse light", "outfit": "the garment from the product photos, white tee",
                    "costumes": [{"slug": "timur", "outfit": "black fleece zip suit"}], "avoid": ["text on boxes"]}
        if role == "director":
            shots = ["medium", "close_up", "over_shoulder", "wide"]
            return {"scenes": [{"recipe": "", "shot": shots[i % 4], "camera": "slow push-in", "lighting": "warm",
                                "location": "small clothing warehouse", "duration": "8" if i % 3 else "6",
                                "props": "nothing"} for i in range(scenes)],
                    "music": {"track_id": 0, "mood": "лёгкое", "generate_prompt": ""}}
        if role == "brand_manager":
            return {"placements": [{"scene": 2, "brand": "Moodelle tape on boxes in the background"}]}
        if role == "producer":
            return {"score": 8, "verdict": "approve", "strengths": "живо", "issues": []}
        return None
    return ask


def test_eighteen_scene_episode_by_season_plan(db, monkeypatch, tmp_path):
    monkeypatch.setattr(studio.get_settings(), "media_dir", str(tmp_path))
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(ai_studio, "_ask", _fake_agents(calls, 18))

    async def body(factory):
        async with factory() as session:
            await studio.start_series(session, SEASON["title"], SEASON["bible"], SEASON["actors"])
            product = Product(name="Брюки палаццо — серый меланж", category="Брюки", price=2294, wb_article=1)
            session.add(product)
            await session.commit()
            post = ChannelPost(kind="episode", status="generating", product_id=product.id, quality="series",
                               topic="Серия 1 по плану сезона")
            session.add(post)
            await session.commit()
            await session.refresh(post, ["product"])
            script = await ai_studio.make_script(session, post)

            assert script is not None
            assert len(script["scenes"]) == 18 and script["number"] == 1 and script["series"] == "Отгрузка"
            assert script["quality"] == "series"
            assert not studio.budget_issues(script, 4)
            assert studio.total_seconds(script) >= 120
            # Сценарист видит название сериала и план своей серии целиком
            context = next(p for role, p in calls if role == "showrunner")
            assert "Сериал «Отгрузка». Пишем серию 1." in context
            assert "Серия 1 «Первый день»" in context and "Серия 10 «Распродано»" in context
            # Смета для владельца: дороже стандартной серии, но в бюджете режима
            cost = studio.estimate_cost(script, 4)["total"]
            assert 18 < cost <= quality.get("series").shoot_budget

            post.script = json.dumps(script, ensure_ascii=False)
            await session.commit()
            return await studio.script_text(session, post)

    text = db(body)
    # Все 18 сцен попадают в текст для владельца
    assert "\n18) " in text, text[-500:]
    # Смета в сообщении совпадает с подогнанной: никаких «дороже бюджета режима»
    assert "дороже бюджета" not in text, text[-500:]


def test_long_script_is_split_not_cut():
    from app.services.channel_posts import split_message

    scenes = "\n".join(f"{n}) средний план · 8 с · small cluttered clothing warehouse with cardboard boxes\n"
                       f"   Галина Петровна: «{'Складывай как в магазине, а не как дома, сколько раз говорить!'}»"
                       for n in range(1, 21))
    text = f"🎞 Серия 1 «Первый день»\n\n{scenes}\n\n💰 ~$24.00 (кадры …)\n⚠️ Замечания: нет"
    parts = split_message(text, 1000)
    assert len(parts) >= 3 and all(len(p) <= 1000 for p in parts)
    assert "\n".join(parts) == text  # ничего не потеряно
    assert parts[-1].endswith("⚠️ Замечания: нет")
    assert split_message("x" * 9000, 4000) == ["x" * 4000, "x" * 4000, "x" * 1000]


def test_storyboard_albums_fit_telegram():
    from app.services.channel_posts import albums

    assert [len(a) for a in albums(list(range(18)))] == [10, 8]
    assert [len(a) for a in albums(list(range(11)))] == [9, 2]
    assert [len(a) for a in albums(list(range(5)))] == [5]
    assert albums([]) == []
    assert sum(albums(list(range(20))), []) == list(range(20))


def test_long_episode_is_compressed_to_fit_telegram(tmp_path):
    from app.services import series_video

    def crf(durations):
        steps = series_video._ffmpeg_steps(tmp_path, [tmp_path / f"c{i}.mp4" for i in range(len(durations))],
                                           tmp_path / "out.mp4", durations)
        return {step[step.index("-crf") + 1] for step in steps if "-crf" in step}

    assert crf([8.0] * 4) == {"21"}  # короткий ролик — как раньше
    assert crf([7.0] * 18) == {"24"}  # серия на 2 минуты — сильнее, чтобы влезть в 50 МБ бота


def test_draft_with_long_qc_report_still_reaches_owner(monkeypatch):
    import asyncio
    import json as _json

    from app.models import ChannelPost
    from app.services import channel_posts, studio as studio_service

    sent: list[str] = []

    class FakeBot:
        async def send_message(self, chat_id, text, **_):
            assert len(text) <= 4096, len(text)
            sent.append(text)

    async def send_post(bot, chat_id, post):
        sent.append("VIDEO")

    monkeypatch.setattr(channel_posts, "_send_post", send_post)
    monkeypatch.setattr(channel_posts, "admin_keyboard", lambda post: None)
    monkeypatch.setattr(channel_posts.get_settings(), "admin_ids", [1])
    monkeypatch.setattr(studio_service, "qc_text", lambda script: "⚠️ сцена: замечание QC очень длинное. " * 200)
    post = ChannelPost(id=43, kind="episode", script=_json.dumps({"number": 1, "title": "Первый день"}))
    asyncio.run(channel_posts.send_draft_to_admins(FakeBot(), post))
    assert "VIDEO" in sent and len(sent) >= 4  # отчёт частями, потом видео и кнопки
