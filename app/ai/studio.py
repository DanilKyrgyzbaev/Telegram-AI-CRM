"""Команда агентов AI-студии: сценарий серии пишут четыре роли Claude, прежде чем тратить деньги на съёмку.

1. Шоураннер — сюжет и реплики: продолжает библию сериала и прошлые серии, решает, кто носит нашу вещь.
2. Кастинг — если шоураннеру нужен новый герой: внешность, характер и голос; актёр сохраняется в базе навсегда.
3. Арт-директор — визуал серии по стилю сериала: образ (палитра, свет), одежда каждого героя на всю серию,
   список «избегать» для генераторов — чтобы картинка и вещь не менялись от кадра к кадру.
4. Режиссёр-оператор — как снимать каждую сцену: план, камера, свет, место, длительность 4/6/8 с.
5. Продюсер — строгая оценка до съёмки; замечания возвращаются шоураннеру, арт-директору или режиссёру
   (до MAX_ROUNDS кругов).
Готовые кадры и ролики проверяет QC (app/ai/qc.py) — уже во время съёмки.
Длину и цену проверяет код (app/services/studio.py), а не AI: в бюджет серия укладывается всегда.
"""

import copy
import re
import json
import logging
from dataclasses import dataclass, field
from typing import Any

import anthropic
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.manager import client
from app.ai.series import LINE_LIMIT, current_series, episode_number, parse_script, previous_episodes
from app.config import get_settings
from app.models import ChannelPost, StudioActor
from app.services import music, quality, shot_recipes, studio
from app.services.music import MUSIC_PRICE
from app.services.studio import DURATIONS, MIN_SCENES, SHOTS, VIDEO_PRICE_SEC

logger = logging.getLogger(__name__)

# Сколько кругов «написали → продюсер проверил» (каждый круг — 2–3 вызова Claude, около минуты)
MAX_ROUNDS = 3
# Продюсер одобряет сценарий с этой оценки
APPROVE_SCORE = 7

FILTER_RULES = """- Фильтры видеомодели отклоняют физический контакт и «аварии»: никаких столкновений, падений, толчков,
  пролитых напитков на людей, объятий и поцелуев. Драма — в репликах, взглядах и ситуациях, а не в действиях.
- Без насилия, алкоголя, курения, интимных сцен, чужих брендов и реальных людей."""

SHOWRUNNER_PROMPT = f"""Ты — шоураннер и сценарист короткого сериала для Reels магазина одежды{{shop}} (название и суть — в библии).
Серия — {MIN_SCENES}–{{max_scenes}} сцен, всего до {{seconds}} секунд (жёсткий предел съёмки: даже если владелец просит
длиннее — уложи лучшую историю в эти рамки, лишние сцены код всё равно обрежет). Сериал смотрят ради героев и сюжета,
а наша вещь живёт в кадре.

Как пишешь:
- Первая сцена цепляет за 2 секунды (неожиданная реплика или ситуация), последняя — крючок или обрыв, чтобы ждали
  следующую серию. Середина — развитие.
- Сюжет продолжает библию сериала и прошлые серии: развивай линии, не повторяй ситуации.
- Если в библии есть план сезона по сериям — пиши серию с этим номером строго по её плану: события, крючок
  в начале, обрыв в конце и вещь в кадре. Реплики, детали и юмор придумывай сам. План — в рамках правил ниже:
  что фильтры запрещают (объятия, поцелуи, падения), передай взглядами и репликами.
- В каждой сцене ровно одна реплика по-русски, до {LINE_LIMIT} символов. Чем короче, тем живее:
  реплика до 35 символов звучит 4 секунды — так серия дешевле и динамичнее.
- Говорят и появляются только актёры из списка (по slug). Если сюжету нужен новый второстепенный герой
  (бариста, начальница, бывший) — опиши его в new_characters (slug латиницей, например boss_irina) и используй
  этот slug в сценах. Не больше одного нового героя за серию; без нужды не заводи.
- wearer — slug героя, который в этой серии носит нашу вещь; он в большинстве сцен. Вещь можно заметить или
  похвалить в диалоге, но без рекламных фраз, цен, названий магазина и маркетплейса.
- wears_garment — одет ли wearer в нашу вещь в этой сцене. Обычно true. false — только если по сюжету он ещё не
  переоделся или уже переоделся (например, в деловом костюме до переодевания); тогда own_outfit — во что он одет,
  по-английски, одинаково во всех таких сценах («grey business suit with a pencil skirt and beige heels»).
  В остальных сценах own_outfit — пустая строка. Хотя бы в половине сцен с wearer он в нашей вещи.
- В сцене не больше двух героев, говорящий всегда в кадре.
{FILTER_RULES}
- place, action, sound и outfit пиши по-английски: коротко и конкретно, что видно и слышно в кадре.
- sound — только звуки сцены (шаги, город, лифт), без музыки.
- outfit — как wearer носит нашу вещь и с чем (простые базовые вещи: белая футболка, белые кеды и т. п.).
  Нашу вещь называй только «the garment from the product photos»: НЕ пиши её цвет, ткань и фасон — их возьмут
  с фото, и любое твоё слово о цвете исказит товар. Остальные вещи образа — нейтральные (белое, серое, джинсы).
- title — название серии в 1–4 слова, без номера и не название сериала. logline — суть серии одним предложением по-русски.
- caption — подпись к Reels по-русски: 1–3 коротких предложения с интригой, 1–2 эмодзи, 3–5 хэштегов в конце.
- summary — что случилось в серии, 1–2 предложения по-русски.
- bible_patch — что изменилось в сюжетных линиях и отношениях героев, 1–2 строки по-русски: после публикации
  это попадёт в библию сериала."""

BEAT_SCHEMA = {
    "type": "object",
    "properties": {
        "place": {"type": "string"},
        "action": {"type": "string"},
        "characters": {"type": "array", "items": {"type": "string"}},
        "speaker": {"type": "string"},
        "line": {"type": "string"},
        "sound": {"type": "string"},
        "wears_garment": {"type": "boolean"},
        "own_outfit": {"type": "string"},
    },
    "required": ["place", "action", "characters", "speaker", "line", "sound", "wears_garment", "own_outfit"],
    "additionalProperties": False,
}
NEW_CHARACTER_SCHEMA = {
    "type": "object",
    "properties": {"slug": {"type": "string"}, "name": {"type": "string"}, "brief": {"type": "string"}},
    "required": ["slug", "name", "brief"],
    "additionalProperties": False,
}
STORY_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "logline": {"type": "string"},
        "summary": {"type": "string"},
        "outfit": {"type": "string"},
        "wearer": {"type": "string"},
        "scenes": {"type": "array", "items": BEAT_SCHEMA},
        "new_characters": {"type": "array", "items": NEW_CHARACTER_SCHEMA},
        "bible_patch": {"type": "string"},
        "caption": {"type": "string"},
    },
    "required": ["title", "logline", "summary", "outfit", "wearer", "scenes", "new_characters", "bible_patch",
                 "caption"],
    "additionalProperties": False,
}
STORY_FIELDS = tuple(STORY_SCHEMA["properties"])

AD_WRITER_PROMPT = f"""Ты — сценарист коротких рекламных роликов (Reels, 9:16) для магазина одежды{{shop}}. Ролик продаёт ОДНУ вещь:
{MIN_SCENES}–{{max_scenes}} сцен, всего до {{seconds}} секунд. Цель — чтобы зритель захотел купить.
Структура (выбирай рецепт каждой сцене из каталога ниже, по смыслу):
- первая сцена — крючок за 2 секунды: узнаваемая проблема или ситуация (problem_hook) — или сразу эффектный показ;
- показ вещи целиком (product_reveal) и, если есть интересная деталь, — деталь (detail_insert): эти кадры берутся
  с настоящих фото товара, в них нет людей и реплик (line пустой, characters пустой);
- вещь в деле на человеке (usage_scene) и эффект (effect_result);
- финал — призыв (cta_end) без реплики; offer — короткий текст призыва для финальной карточки (до 40 символов,
  без выдуманных скидок: «Ищите на Wildberries», «Тёплые на всю зиму» и т. п.).
Правила:
- ТОЛЬКО факты о товаре из блока «Факты» ниже; ничего из «НЕЛЬЗЯ обещать». Без выдуманных цифр, скидок и составов.
- Реплики — короткие и живые, по-русски, до {LINE_LIMIT} символов, их говорит человек в кадре. Без цен в репликах.
- Люди в кадре — только актёры из списка (slug). Если нужен новый человек (модель) — опиши его в new_characters.
  wearer — slug того, кто носит вещь в сценах с людьми; если людей нет — пустая строка.
- В сцене не больше двух человек, говорящий в кадре.
{FILTER_RULES}
- place, action, sound, outfit — по-английски. outfit: вещь называй только «the garment from the product photos».
- title — название ролика в 1–4 слова; logline — суть одной фразой; summary — пусто; bible_patch — пусто.
- caption — подпись к Reels: 1–2 предложения с пользой вещи, 1–2 эмодзи, 3–5 хэштегов."""
AD_BEAT_SCHEMA = {
    "type": "object",
    "properties": {**BEAT_SCHEMA["properties"],
                   "recipe": {"type": "string", "enum": [r.id for r in shot_recipes.for_format("product_demo")]}},
    "required": [*BEAT_SCHEMA["required"], "recipe"],
    "additionalProperties": False,
}
AD_STORY_SCHEMA = {
    "type": "object",
    "properties": {**STORY_SCHEMA["properties"], "scenes": {"type": "array", "items": AD_BEAT_SCHEMA},
                   "offer": {"type": "string"}},
    "required": [*STORY_SCHEMA["required"], "offer"],
    "additionalProperties": False,
}

CASTING_PROMPT = """Ты — директор по кастингу реалистичного сериала. Для каждого нового героя придумай актёра:
- appearance — внешность по-английски для модели, которая рисует кадры: возраст, волосы, глаза, телосложение,
  особые приметы. Конкретно и узнаваемо, но непохоже на уже существующих актёров (они ниже).
- personality — характер и роль в сюжете по-русски, 1–2 предложения.
- voice — голос по-английски: пол, тембр, темп, манера (например: «middle-aged woman, low husky voice, slow
  confident speech»).
slug и name оставь как в запросе."""
CASTING_SCHEMA = {
    "type": "object",
    "properties": {"actors": {"type": "array", "items": {
        "type": "object",
        "properties": {"slug": {"type": "string"}, "name": {"type": "string"}, "appearance": {"type": "string"},
                       "personality": {"type": "string"}, "voice": {"type": "string"}},
        "required": ["slug", "name", "appearance", "personality", "voice"],
        "additionalProperties": False,
    }}},
    "required": ["actors"],
    "additionalProperties": False,
}

GARMENT = "the garment from the product photos"
ART_PROMPT = f"""Ты — арт-директор реалистичного сериала. По стилю сериала и сценарию серии зафиксируй
визуал серии, чтобы он не менялся от кадра к кадру:
- look — образ серии по-английски, 1–2 фразы: палитра, контраст, настроение света — в рамках стиля сериала.
- outfit — во что одет герой, который носит нашу вещь (wearer), по-английски. Нашу вещь называй только
  «{GARMENT}»: НЕ пиши её цвет, ткань и фасон — их возьмут с фото. Остальное — простые нейтральные вещи,
  которые не спорят с нашей вещью и не закрывают её (никакого длинного пальто поверх брюк и т. п.).
- costumes — во что одеты остальные герои серии (по slug), по-английски; одинаково во всех сценах серии,
  без логотипов и чужих брендов, без вещей, похожих на нашу.
- avoid — 4–8 коротких пунктов по-английски: чего генераторы не должны делать в этой серии — из Don't стиля
  и риски именно этой серии (например, «coat covering the trousers», «readable text on signs»).
Внешность героев не придумывай — она в описаниях актёров; ты отвечаешь за одежду, цвет, свет и запреты."""
BRAND_PROMPT = f"""Ты — бренд-менеджер магазина одежды Moodelle. В сериале вплети бренд в сюжет так,
как делают продакт-плейсмент в кино: естественно, по ходу действия, без рекламы в репликах.
Что можно показать (только предметы с логотипом Moodelle):
- бумажные пакеты Moodelle (cream paper shopping bag with the black Moodelle logo) — в руках у героев или у прохожих;
- пакет Moodelle дома или в офисе: на стуле, на столе, у двери;
- витрину или вывеску магазина Moodelle на улице, мимо которой идут герои;
- фирменную коробку Moodelle.
Правила:
- {{count}} сцен(ы) с брендом, не в каждой; выбирай те, где это логично по сюжету (героиня с покупками, улица
  с прохожими, дом после магазина);
- не на нашей вещи и не закрывая её; не в сценах с планом close_up и insert (там бренд не разглядеть);
- никаких других брендов и надписей;
- brand — одна фраза ПО-АНГЛИЙСКИ для генератора кадров: что с логотипом и где в кадре («two passers-by in the
  background carry cream paper shopping bags with the black Moodelle logo»). Без описания внешности героев."""
BRAND_SCHEMA = {
    "type": "object",
    "properties": {"placements": {"type": "array", "items": {
        "type": "object",
        "properties": {"scene": {"type": "integer"}, "brand": {"type": "string"}},
        "required": ["scene", "brand"],
        "additionalProperties": False,
    }}},
    "required": ["placements"],
    "additionalProperties": False,
}
# В сценах с таким планом логотип не разглядеть
NO_BRAND_SHOTS = ("close_up", "insert")
ART_SCHEMA = {
    "type": "object",
    "properties": {
        "look": {"type": "string"},
        "outfit": {"type": "string"},
        "costumes": {"type": "array", "items": {
            "type": "object",
            "properties": {"slug": {"type": "string"}, "outfit": {"type": "string"}},
            "required": ["slug", "outfit"],
            "additionalProperties": False,
        }},
        "avoid": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["look", "outfit", "costumes", "avoid"],
    "additionalProperties": False,
}

DIRECTOR_PROMPT = f"""Ты — режиссёр и оператор реалистичного вертикального сериала (9:16) для Reels.
Сюжет и реплики не меняй — реши, как снять каждую сцену сценария (в том же порядке, столько же сцен):
- recipe — проверенный тип кадра из каталога (ниже): его назначение должно совпадать с ролью сцены в серии;
  длительность бери из допустимых для рецепта. Если ни один не подходит — пустая строка.
- shot — план: {", ".join(SHOTS)}. Снимай как кино, а не как слайд-шоу:
  диалог — medium (по середину бедра), close_up и over_shoulder попеременно; wide (в полный рост) — не больше
  двух сцен за серию: проход, новое место или показ вещи целиком. Первая сцена — самый цепляющий кадр.
  Наша вещь должна читаться: хотя бы в одной сцене с героем, который её носит, — wide для брюк, платьев
  и костюмов, medium для верха (на close_up и insert вещи не видно).
- camera — одно простое движение камеры по-английски (slow push-in, handheld follow, slow pan, slow dolly…);
  static — не больше чем в одной сцене: в кадре всегда что-то живёт.
- props — кто что держит в руках от начала до конца сцены, по-английски («Anya: phone in her right hand the
  whole shot; Liza: nothing»). Предметы — только нужные по сюжету: видеомодель теряет мелкие предметы. Предмет
  не появляется и не исчезает внутри сцены; если героиня кладёт телефон — так и напиши.
- lighting — свет по-английски (soft morning window light, warm evening street lights…), единый по настроению.
- location — подробное место по-английски: что в кадре, время суток, детали интерьера или улицы.
- duration — {", ".join(map(str, DURATIONS))} секунд: реплике до 35 символов хватит 4 с, до 55 — 6 с,
  длиннее — 8 с; паузы и действие добавляют время.
Бюджет: секунда видео ${VIDEO_PRICE_SEC:.2f}, кадр сцены ${{frame_price}}; вся серия — не дороже ${{budget}}
и не длиннее {{seconds}} с. Лучше короткие динамичные сцены, чем длинные.
Каталог рецептов (id: назначение):
{{recipes}}
Музыка (music) — тихий фон под репликами на всю серию:
- track_id — номер подходящего по настроению трека из библиотеки (ниже), mood — настроение по-русски;
- если в библиотеке ничего не подходит — track_id 0 и generate_prompt: какую музыку сочинить, по-английски
  (жанр, темп, инструменты, настроение; без голоса), это стоит до ${MUSIC_PRICE:.2f};
- если серии лучше без музыки — track_id 0 и пустой generate_prompt.
{FILTER_RULES}"""
DIRECTION_SCHEMA = {
    "type": "object",
    "properties": {"scenes": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "recipe": {"type": "string", "enum": ["", *shot_recipes.REGISTRY]},
            "shot": {"type": "string", "enum": list(SHOTS)},
            "camera": {"type": "string"},
            "lighting": {"type": "string"},
            "location": {"type": "string"},
            "duration": {"type": "string", "enum": [str(d) for d in DURATIONS]},
            "props": {"type": "string"},
        },
        "required": ["recipe", "shot", "camera", "lighting", "location", "duration", "props"],
        "additionalProperties": False,
    }}, "music": {
        "type": "object",
        "properties": {"track_id": {"type": "integer"}, "mood": {"type": "string"},
                       "generate_prompt": {"type": "string"}},
        "required": ["track_id", "mood", "generate_prompt"],
        "additionalProperties": False,
    }},
    "required": ["scenes", "music"],
    "additionalProperties": False,
}
DIRECTION_FIELDS = ("recipe", "shot", "camera", "lighting", "location", "duration", "props")

PRODUCER_PROMPT = f"""Ты — продюсер короткого сериала. Оцени сценарий серии ДО платной съёмки, строго, как для
Reels, где решают первые 2 секунды. Критерии:
- крючок в первой сцене и обрыв в последней;
- сюжет продолжает прошлые серии и библию, не повторяет их;
- реплики живые и короткие, характеры героев узнаваемы;
- наша вещь естественно в кадре, без рекламы; хотя бы в одной сцене она видна целиком (план wide или medium);
- бренд Moodelle (поле brand: пакеты, вывеска) — естественно по сюжету, не навязчиво;
- реплика успевает прозвучать за длительность сцены; планы и камера разнообразны — это кино, а не слайд-шоу
  из людей в полный рост; предметы в руках (props) не появляются и не исчезают внутри сцены;
- правила видеомодели соблюдены:
{FILTER_RULES}
score — от 1 до 10. verdict approve — если {APPROVE_SCORE}+ и нет блокирующих проблем, иначе revise.
issues — что исправить: target story (сюжет, реплики, герои — шоураннеру), art (одежда, цвет, образ серии —
арт-директору) или direction (планы, камера, свет, длительность — режиссёру); blocking — с этим нельзя снимать. Замечания автоматической проверки (если есть)
всегда блокирующие. strengths — что удалось, одной фразой. Пиши по-русски.
{{PRODUCER_RULES}}"""
AD_PRODUCER_PROMPT = f"""Ты — продюсер рекламы магазина одежды. Оцени сценарий рекламного ролика (Reels) ДО платной съёмки,
строго, по конверсии. Критерии:
- первые 2 секунды цепляют (проблема, ситуация или эффектный кадр);
- вещь видна целиком и узнаваемо (показ товара), есть понятная польза;
- все утверждения о товаре следуют из фактов; ничего из «НЕЛЬЗЯ обещать» — иначе это блокирующая проблема;
- реплики короткие и естественные, ролик не перегружен; финал — понятный призыв;
- длительности успевают за действие и реплики; правила видеомодели соблюдены:
{FILTER_RULES}
score 1–10; verdict approve — если {APPROVE_SCORE}+ и нет блокирующих проблем. issues — target story (сценарий, реплики,
утверждения), art (одежда, цвет, образ) или direction (планы, камера, длительность); blocking — нельзя снимать.
Замечания автоматической проверки — всегда блокирующие. strengths — что удалось. Пиши по-русски.
{{PRODUCER_RULES}}"""
# Чтобы доработка сходилась: продюсер не требует невозможного и не двигает планку от круга к кругу
PRODUCER_RULES = """Как оценивать:
- Рамки режима (сцен, секунд, бюджет) — жёсткий предел съёмки, команда не может его превысить: код обрежет лишнее.
  Если пожелание владельца просит длиннее или больше сцен, чем позволяют рамки, — это НЕ замечание и не повод
  снижать оценку; оценивай лучший сценарий в этих рамках.
- Если даны замечания прошлого круга — сначала проверь, исправлены ли они. Исправленное не повторяй и оценку
  за него подними. Не придумывай новых мелочей вместо исправленных.
- blocking — только то, с чем съёмка правда выйдет с браком или не по фактам; вкусовые советы — не blocking.
- Оценка — за то, насколько ролик хорош для Reels в этих рамках, а не за идеал."""
PRODUCER_PROMPT = PRODUCER_PROMPT.replace("{PRODUCER_RULES}", PRODUCER_RULES)
AD_PRODUCER_PROMPT = AD_PRODUCER_PROMPT.replace("{PRODUCER_RULES}", PRODUCER_RULES)
VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "score": {"type": "integer"},
        "verdict": {"type": "string", "enum": ["approve", "revise"]},
        "strengths": {"type": "string"},
        "issues": {"type": "array", "items": {
            "type": "object",
            "properties": {"target": {"type": "string", "enum": ["story", "art", "direction"]}, "text": {"type": "string"},
                           "blocking": {"type": "boolean"}},
            "required": ["target", "text", "blocking"],
            "additionalProperties": False,
        }},
    },
    "required": ["score", "verdict", "strengths", "issues"],
    "additionalProperties": False,
}


@dataclass
class _Brief:
    """Что о серии знают все агенты и что не меняется между кругами доработки."""

    context: str  # библиотека, актёры, прошлые серии, товар, пожелание владельца
    style: str  # стиль сериала — для арт-директора
    product: str
    library: str  # музыкальная библиотека — для режиссёра
    track_ids: set[int] = field(default_factory=set)
    ad: bool = False  # рекламный ролик товара, а не серия
    mode: quality.QualityMode = field(default_factory=lambda: quality.get(None))  # режим качества (#33)
    # Листы персонажей и образец вещи (#59, #60): с ними считается смета, поэтому они в сценарии до её подгонки
    refs: dict[str, Any] = field(default_factory=dict)


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1)


async def _ask(role: str, system: str, prompt: str | list[dict[str, Any]], schema: dict[str, Any], effort: str = "medium",
               max_tokens: int = 8192) -> dict[str, Any] | None:
    """Один вызов агента: JSON по схеме или None, если AI не ответил."""
    try:
        response = await client.beta.messages.create(
            model=get_settings().ai_model,
            max_tokens=max_tokens,
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
            # При отказе модели запрос автоматически повторяется на резервной модели
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=system,
            messages=[{"role": "user", "content": prompt}],
        )
    except anthropic.APIError:
        logger.exception("Claude API error in studio agent %s", role)
        return None
    text = "".join(b.text for b in response.content if b.type == "text").strip()
    if response.stop_reason == "refusal" or not text:
        logger.warning("Studio agent %s returned nothing (%s)", role, response.stop_reason)
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        logger.warning("Studio agent %s returned invalid JSON", role)
        return None


async def _context(session: AsyncSession, post: ChannelPost, cast: list[StudioActor], number: int) -> str:
    """Всё, что шоураннер и продюсер должны знать о сериале перед серией."""
    history = "\n".join(f"Серия {s.get('number', '?')} «{s.get('title', '')}»: {s.get('summary', '')}"
                        for s in await previous_episodes(session, post))
    product = post.product
    series = await current_series(session)
    parts = [
        f"Сериал «{series.title}». Пишем серию {number}.",
        f"Библия сериала:\n{studio.bible_for_prompt(await studio.get_bible(session))}",
        f"Актёры (slug — имя: характер):\n{studio.cast_text(cast)}",
        f"Последние серии:\n{history or '— это первая серия: познакомь зрителя с героями.'}",
        f"Наша вещь в этой серии: «{product.name}» ({product.category}). {product.description}",
    ]
    if post.topic.strip():
        parts.append(f"Пожелание владельца к серии: {post.topic.strip()}")
    return "\n\n".join(parts)


async def _showrunner(context: str, previous: dict[str, Any] | None, request: str,
                      mode: quality.QualityMode | None = None) -> dict[str, Any] | None:
    settings = get_settings()
    prompt = context
    if previous:
        story = {k: previous.get(k) for k in STORY_FIELDS if k != "scenes"}
        story["scenes"] = [{k: s.get(k) for k in BEAT_SCHEMA["properties"]} for s in previous.get("scenes") or []]
        prompt += f"\n\nПрошлый вариант сценария:\n{_dump(story)}\n\nЧто исправить:\n{request}\n" \
                  "Перепиши сценарий с учётом этого; удачное сохрани."
    shop = f" {settings.shop_name}" if settings.shop_name else ""
    mode = mode or quality.get(None)
    system = SHOWRUNNER_PROMPT.format(shop=shop, seconds=mode.max_seconds, max_scenes=mode.max_scenes)
    if mode.length_rule:
        system += "\n" + mode.length_rule
    return await _ask("showrunner", system, prompt, STORY_SCHEMA)


async def _ad_writer(context: str, previous: dict[str, Any] | None, request: str,
                     mode: quality.QualityMode | None = None) -> dict[str, Any] | None:
    """Сценарий рекламного ролика по фактам о товаре (вместо шоураннера серии)."""
    settings = get_settings()
    prompt = f"{context}\n\nКаталог рецептов (id: назначение):\n{shot_recipes.catalog_text('product_demo')}"
    if previous:
        story = {k: previous.get(k) for k in AD_STORY_SCHEMA["properties"] if k != "scenes"}
        story["scenes"] = [{k: s.get(k) for k in AD_BEAT_SCHEMA["properties"]} for s in previous.get("scenes") or []]
        prompt += f"\n\nПрошлый вариант сценария:\n{_dump(story)}\n\nЧто исправить:\n{request}\n" \
                  "Перепиши сценарий с учётом этого; удачное сохрани."
    elif request:
        prompt += f"\n\nПожелание владельца: {request}"
    shop = f" {settings.shop_name}" if settings.shop_name else ""
    mode = mode or quality.get(None)
    story = await _ask("ad_writer", AD_WRITER_PROMPT.format(shop=shop, seconds=mode.max_seconds,
                                                            max_scenes=mode.max_scenes),
                       prompt, AD_STORY_SCHEMA)
    if story:
        story["format"] = "product_demo"
    return story


async def _ad_context(post: ChannelPost, cast: list[StudioActor], facts: dict[str, Any] | None) -> tuple[str, Any]:
    """Контекст рекламы: факты о товаре (аналитик по фото и карточке WB — один раз на ролик), актёры, пожелание."""
    from app.ai import product_analyst
    from app.services.wb_images import product_photos

    if facts is None and post.product.wb_article:
        facts = await product_analyst.analyze(post.product, await product_photos(post.product.wb_article, 3))
    parts = [f"Товар: «{post.product.name}» ({post.product.category})",
             f"Факты о товаре:\n{product_analyst.facts_text(facts, post.product)}",
             f"Актёры (slug — имя: характер):\n{studio.cast_text(cast)}"]
    if post.topic.strip():
        parts.append(f"Пожелание владельца к ролику: {post.topic.strip()}")
    return "\n\n".join(parts), facts


async def _casting(session: AsyncSession, story: dict[str, Any], cast: list[StudioActor]) -> None:
    """Заводит актёров для новых героев сценария (портрет нарисуется перед съёмкой) и приводит их slug в сценах
    к сохранённому в базе. Уже известных актёров не трогает."""
    active = {a.slug for a in cast}
    taken = set(await session.scalars(select(StudioActor.slug)))
    renames, wanted = {}, []
    for character in story.get("new_characters") or []:
        raw = character["slug"].strip().lower()
        # slug кириллицей не очистится до пустого — такой герой станет guest
        slug = studio.clean_slug(raw) or "guest"
        if slug in active:
            renames[raw] = slug
            continue
        # slug занят убранным актёром — новому герою свой
        base, n = slug[:29], 2
        while slug in taken:
            slug, n = f"{base}_{n}", n + 1
        taken.add(slug)
        renames[raw] = slug
        wanted.append({**character, "slug": slug})
    for scene in story.get("scenes") or []:
        scene["characters"] = [renames.get(c.strip().lower(), c) for c in scene.get("characters") or []]
        scene["speaker"] = renames.get(scene.get("speaker", "").strip().lower(), scene.get("speaker", ""))
    story["wearer"] = renames.get(story.get("wearer", "").strip().lower(), story.get("wearer", ""))
    if not wanted:
        return
    existing = [{"slug": a.slug, "appearance": a.appearance} for a in cast]
    result = await _ask("casting", CASTING_PROMPT,
                        f"Новые герои:\n{_dump(wanted)}\n\nУже есть актёры:\n{_dump(existing)}",
                        CASTING_SCHEMA, effort="low", max_tokens=4096)
    by_slug = {w["slug"]: w for w in wanted}
    for actor in (result or {}).get("actors") or []:
        if (character := by_slug.pop(actor["slug"].strip().lower(), None)) is None:
            continue
        member = StudioActor(slug=character["slug"], name=character["name"].strip()[:64], role="secondary",
                             created_by="ai", appearance=actor["appearance"], personality=actor["personality"],
                             voice=actor["voice"])
        session.add(member)
        cast.append(member)
    await session.commit()


async def _art_director(style: str, story: dict[str, Any], cast: list[StudioActor], product: str,
                       notes: str) -> dict[str, Any] | None:
    looks = {a.slug: {"name": a.name, "appearance": a.appearance} for a in cast}
    prompt = (f"Стиль сериала:\n{style}\n\nНаша вещь: {product}\n\nСценарий:\n{_dump(story)}\n\n"
              f"Актёры:\n{_dump(looks)}")
    if notes:
        prompt += f"\n\nПродюсер просит исправить:\n{notes}"
    return await _ask("art_director", ART_PROMPT, prompt, ART_SCHEMA, max_tokens=6144)


def brand_count(scenes: int) -> int:
    """Сколько сцен с брендом: примерно треть серии, от одной до пяти."""
    return max(1, min(5, round(scenes / 3)))


async def _brand_manager(script: dict[str, Any], notes: str) -> None:
    """Бренд-менеджер расставляет Moodelle по сценам (поле brand). Не ответил — серия без бренда, не без сценария."""
    scenes = script["scenes"]
    for scene in scenes:
        scene.pop("brand", None)
    if not scenes:
        return
    prompt = f"Сценарий серии (сцены по порядку, с номерами с 1):\n{_dump(scenes)}"
    if notes:
        prompt += f"\n\nПродюсер сказал про бренд:\n{notes}"
    count = brand_count(len(scenes))
    raw = await _ask("brand_manager", BRAND_PROMPT.replace("{count}", f"1–{count}"), prompt, BRAND_SCHEMA,
                     effort="low", max_tokens=2048)
    placed = 0
    for item in (raw or {}).get("placements") or []:
        n, brand = item.get("scene"), (item.get("brand") or "").strip()
        if not brand or not isinstance(n, int) or not 1 <= n <= len(scenes) or placed >= count:
            continue
        scene = scenes[n - 1]
        if scene.get("shot") in NO_BRAND_SHOTS or scene.get("brand"):
            continue
        scene["brand"] = brand[:300]
        placed += 1


def _brand_notes(verdict: dict[str, Any] | None) -> str:
    return "\n".join(f"- {i['text']}" for i in (verdict or {}).get("issues") or []
                     if re.search(r"moodelle|бренд|пакет|вывеск|логотип", i["text"], re.IGNORECASE))


async def _director(brief: _Brief, story: dict[str, Any], cast: list[StudioActor], art: dict[str, Any] | None,
                    notes: str) -> dict[str, Any] | None:
    settings = get_settings()
    looks = {a.slug: {"name": a.name, "appearance": a.appearance} for a in cast}
    prompt = (f"Сценарий:\n{_dump(story)}\n\nАктёры:\n{_dump(looks)}\n\n"
              f"Музыкальная библиотека:\n{brief.library}")
    if art:
        prompt += f"\n\nОбраз серии от арт-директора (свет и цвет держи в нём): {art['look']}"
    if notes:
        prompt += f"\n\nПродюсер просит исправить в съёмке:\n{notes}"
    system = DIRECTOR_PROMPT.format(budget=f"{brief.mode.shoot_budget:.2f}", seconds=brief.mode.max_seconds,
                                    frame_price=f"{quality.frame_price(brief.mode):.2f}",
                                    recipes=shot_recipes.catalog_text(story.get("format", "series")))
    if brief.mode.length_rule:
        system += "\n" + brief.mode.length_rule
    # Серия на 20 сцен — длинный ответ: 4096 токенов не хватает
    return await _ask("director", system, prompt, DIRECTION_SCHEMA, max_tokens=8192)


def _merge(brief: _Brief, story: dict[str, Any], art: dict[str, Any] | None,
           direction: dict[str, Any] | None) -> dict[str, Any]:
    """Сценарий шоураннера + визуал арт-директора + решения режиссёра по каждой сцене.
    Кто из них не ответил — снимаем без его части (образ шоураннера, средний план)."""
    script = copy.deepcopy(story)
    # Режим — в каждом варианте сценария (сценарист при доработке его не возвращает)
    script["quality"] = brief.mode.id
    shots = (direction or {}).get("scenes") or []
    for i, scene in enumerate(script["scenes"]):
        shot = shots[i] if i < len(shots) else {"shot": "medium", "duration": "8"}
        for field in DIRECTION_FIELDS:
            # Рецепт рекламной сцены выбирает сценарист (это структура ролика) — режиссёр его не меняет
            if field == "recipe" and scene.get("recipe"):
                continue
            scene[field] = shot.get(field, "")
    script.update(look="", costumes={}, avoid=[])
    if art:
        script["look"] = art["look"].strip()
        # Образ без «нашей вещи» исказил бы товар — тогда остаётся образ шоураннера
        if GARMENT in art["outfit"].lower():
            script["outfit"] = art["outfit"].strip()
        script["costumes"] = {c["slug"].strip().lower(): c["outfit"].strip() for c in art["costumes"]
                              if c["outfit"].strip()}
        script["avoid"] = [a.strip() for a in art["avoid"] if a.strip()][:8]
    chosen = (direction or {}).get("music") or {}
    track_id = chosen.get("track_id") if chosen.get("track_id") in brief.track_ids else 0
    script["music"] = {"track_id": track_id, "mood": chosen.get("mood", "").strip(),
                       "generate_prompt": "" if track_id else chosen.get("generate_prompt", "").strip()}
    return script


def _limits(mode: quality.QualityMode) -> str:
    durations = ", ".join(map(str, DURATIONS))
    least = f"не короче {mode.min_seconds} и " if mode.min_seconds else ""
    return (f"Рамки режима «{mode.title}»: не больше {mode.max_scenes} сцен, {least}до {mode.max_seconds} секунд, "
            f"бюджет ${mode.budget:.0f} (секунда видео ${VIDEO_PRICE_SEC:.2f}, кадр ~${quality.frame_price(mode):.2f}). "
            f"Длительность сцены — только {durations} с (другую видеомодель не снимет): советуя удлинить сцену, "
            "скажи, какую укоротить, чтобы уложиться в секунды и бюджет.")


async def _producer(brief: _Brief, script: dict[str, Any], issues: list[str],
                    previous: dict[str, Any] | None = None) -> dict[str, Any] | None:
    prompt = (f"{brief.context}\n\n{_limits(brief.mode)}\n\n"
              f"Сценарий {'ролика' if brief.ad else 'серии'}:\n{_dump(script)}")
    if previous and previous.get("issues"):
        prompt += (f"\n\nЗамечания прошлого круга (оценка была {previous.get('score')}/10) — проверь, исправлены ли:\n"
                   + "\n".join(f"- {i['text']}" for i in previous["issues"]))
    if issues:
        prompt += "\n\nАвтоматическая проверка нашла:\n" + "\n".join(f"- {i}" for i in issues)
    system = AD_PRODUCER_PROMPT if brief.ad else PRODUCER_PROMPT
    return await _ask("producer", system, prompt, VERDICT_SCHEMA, effort="low", max_tokens=4096)


def _notes(verdict: dict[str, Any], target: str) -> str:
    return "\n".join(f"- {i['text']}" for i in verdict["issues"] if i["target"] == target)


async def _one_round(session: AsyncSession, brief: _Brief, story: dict[str, Any], cast: list[StudioActor],
                     art: dict[str, Any] | None, notes: dict[str, str], previous: dict[str, Any] | None = None,
                     ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Один круг студии: кастинг → арт-директор (если сюжет или его образ надо менять) → режиссёр → проверка кодом
    (длина, цена) → продюсер. Возвращает сценарий, вердикт и визуал арт-директора (для следующего круга)."""
    await _casting(session, story, cast)
    if art is None or notes.get("art"):
        art = await _art_director(brief.style, story, cast, brief.product, notes.get("art", "")) or art
    script = _merge(brief, story, art, await _director(brief, story, cast, art, notes.get("direction", "")))
    # Без отметки об образцах смета не видит их цену, и серия выходила дороже бюджета режима
    script["refs"] = copy.deepcopy(brief.refs)
    issues = studio.normalize(script, {a.slug for a in cast})
    if not brief.ad:
        # Продакт-плейсмент Moodelle — после режиссёра: бренд не ставится в крупные планы
        await _brand_manager(script, _brand_notes(previous))
    missing = len(await studio.missing_portraits(session, script))
    studio.clamp_durations(script, missing)
    issues += studio.budget_issues(script, missing)
    verdict = await _producer(brief, script, issues, previous) or {
        "score": 0, "verdict": "approve", "strengths": "", "issues": []
    }
    # Проблемы, которые код не смог починить, — тоже в замечания (их видит владелец)
    mentioned = {i["text"] for i in verdict["issues"]}
    verdict["issues"] += [{"target": "story", "text": i, "blocking": True} for i in issues if i not in mentioned]
    if len(script["scenes"]) < MIN_SCENES:
        verdict["verdict"] = "revise"
    return script, verdict, art


async def make_script(session: AsyncSession, post: ChannelPost, request: str = "") -> dict[str, Any] | None:
    """Сценарий серии от команды агентов или None, если шоураннер не ответил.

    request — правка владельца к текущему сценарию серии («сделай финал смешнее»); пусто — новый сюжет.
    """
    if post.product is None:
        return None
    ad = post.kind == "ad"
    cast = await studio.active_cast(session)
    current = parse_script(post) if request else None
    facts = None
    if ad:
        # Реклама: без библии и номера серии — по фактам о товаре (их разбирают один раз на ролик)
        number = None
        context, facts = await _ad_context(post, cast, (current or {}).get("product_facts"))
    else:
        number = await episode_number(session, post)
        context = await _context(session, post, cast, number)
    tracks = await music.library(session)
    brief = _Brief(context=context, style=await studio.get_style(session),
                   product=f"«{post.product.name}» ({post.product.category})",
                   library=music.library_text(tracks), track_ids={t.id for t in tracks}, ad=ad,
                   mode=quality.get(post.quality),
                   # Счётчики перерисовок владельца переживают переписывание сценария
                   refs={**((current or {}).get("refs") or {}), "product": post.product.id})
    writer = _ad_writer if ad else _showrunner
    notes: dict[str, str] = {}
    if current and (critic := current.get("critic")):
        # Владелец может сослаться на советы продюсера («перепиши с учётом советов») — агенты их видят
        critic.setdefault("issues", [])
        if story_notes := _notes(critic, "story"):
            request += f"\n\nЗамечания продюсера к этому варианту:\n{story_notes}"
        notes = {"art": _notes(critic, "art"), "direction": _notes(critic, "direction")}
    story = await writer(brief.context, current, request, brief.mode)
    if story is None:
        return None

    best: dict[str, Any] | None = None
    art: dict[str, Any] | None = None
    # Правка по замечаниям: продюсер сверяет со своими прошлыми замечаниями, а не оценивает с нуля
    previous = (current or {}).get("critic")
    for round_no in range(1, MAX_ROUNDS + 1):
        script, verdict, art = await _one_round(session, brief, story, cast, art, notes, previous)
        previous = verdict
        script["critic"], script["number"] = {**verdict, "rounds": round_no}, number
        if not ad:
            # Название сериала — в сценарии: титр и подпись не изменятся, если потом начнётся новый сериал
            script["series"] = (await current_series(session)).title
        if ad:
            script["product_facts"] = facts
            # Товарные кадры — из «чистого» фото карточки WB (без надписей), если AI его нашёл для сайта (#32)
            script["wb_photo"] = (post.product.site_photo or 1) if post.product.site_photo_clean else 0
        if best is None or verdict["score"] >= best["critic"]["score"]:
            best = script
        approved = verdict["verdict"] == "approve" and not any(i["blocking"] for i in verdict["issues"])
        if approved or round_no == MAX_ROUNDS:
            break
        logger.info("Episode %s: producer returned script (score %s)", post.id, verdict["score"])
        notes = {"art": _notes(verdict, "art"), "direction": _notes(verdict, "direction")}
        if story_notes := _notes(verdict, "story"):
            story = await writer(brief.context, script, "Продюсер вернул на доработку — исправь КАЖДЫЙ пункт, "
                                 "остальное удачное сохрани:\n" + story_notes, brief.mode) or story
            # Новый сюжет — арт-директор заново одевает героев
            art = None
    return best if len(best["scenes"]) >= MIN_SCENES else None
