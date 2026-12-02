"""Звонок на Gemini Live: живой голос, ответ за ~1 секунду, можно перебивать.

Схема:
  Telegram-звонок (pytgcalls)  ──входящий звук 24 кГц──▶  Gemini Live (websocket)
                               ◀──голос модели 24 кГц───
  Модель сама слышит паузы и перебивания (VAD на стороне Gemini), отвечает голосом
  и вызывает те же инструменты, что JES в чате: добавить цель, удалить операцию,
  записать калории, ответить по данным. Всё, что изменено в звонке, после разговора
  приходит в чат одним сообщением с кнопкой «Отменить».

Режимы:
  assistant — «позвони»: обычный разговор с доступом к данным;
  wake      — подъём на фаджр: мотивировать встать, по голосу убедиться, что встал (confirm_awake).

Трубку положили → разговор окончен, перезвона нет (кроме подъёма, где перезвон —
смысл функции, пока подъём не подтверждён).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from . import caller
from .about import ABOUT_SELF
from .persona import LANG_CODES, Persona, human_rules, lang_rule, style_rules
from .profile import Profile

logger = logging.getLogger(__name__)

WS_URL = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.{ver}.GenerativeService.BidiGenerateContent"
MODELS = ("gemini-3.8-live", "gemini-3.1-flash-live-preview", "gemini-2.5-flash-native-audio-latest")
UPLINK_BATCH_MS = 40         # шлём звук в Gemini пачками по 40 мс
MAX_SECONDS = 600            # 10 минут — страховка
DRAIN_SECONDS = 8.0          # после «до связи» даём договорить фразу
SILENCE_NUDGE_SECONDS = 7.0  # подъём: столько тишины — и Джарвис снова зовёт по имени
COMPRESS_ABOVE = 8000        # разговор (сверх инструкции и инструментов) вырос до ~8 тыс. токенов (~4 мин речи) — сжимаем…
COMPRESS_KEEP = 3000         # …до последних ~3 тыс. (минута-две разговора)
# телефон (он выбрал экономнее): каждый ответ Live заново оплачивает весь разговор, звук — вчетверо дороже текста;
# 155 с разговора стоили $0.16, из них $0.06 — его же голос в памяти. Держим последние ~20–30 с.
PHONE_COMPRESS_ABOVE = 2500
PHONE_COMPRESS_KEEP = 800
# «тихие» команды (behavior NON_BLOCKING + scheduling SILENT): после действия модель не тратит второй ответ —
# проверено на gemini-3.8-live 25.09: «позвони маме» $0.0021 → $0.0009. Ошибка/вопрос — модель говорит (WHEN_IDLE).
SILENT_TOOLS = {"phone_call", "set_alarm", "set_timer", "open_app", "media", "add_finance_entries", "add_calorie_logs", "add_task",
                "add_reminder", "confirm_send", "cancel_send", "phone_task", "send_to_chat", "end_call"}
# экономные настройки сессии, которые модель приняла: 2 — «размышления» minimal + сжатие, 1 — только сжатие, 0 — ничего
_extras_level: dict[str, int] = {}
# 26.09 он выбрал «голос как в звонке»: голос тот же (Sulafat), а манера на телефоне была сухой — теперь как по телефону,
# но команды по-прежнему молча (PHONE_RULES)
PHONE_VOICE = ("МАНЕРА РЕЧИ — как в звонке: тёплая, живая, разговорная, как близкий человек; реагируй на настроение, лёгкий юмор "
               "к месту. Это про то, КАК говоришь, когда отвечаешь словами; команды всё равно выполняешь молча.\n")
SPEECH_LANGS = ("ru-RU", "uz-UZ", "en-US")      # на чём он говорит — подсказка распознаванию речи
VOCABULARY = ("JES", "Джес", "Jes")            # имя ассистента — чтобы не слышалось как «жесть»/«Jeeves»

# инструменты чата, которые в голосе не нужны или мешают
_SKIP_TOOLS = {"hand_off", "open_screen", "ask_user", "call_me", "test_wake_call"}

_WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


class BillingExhausted(RuntimeError):
    """Gemini: «prepayment credits are depleted» — баланс AI Studio кончился."""


@dataclass
class LiveResult:
    answered: bool = False
    error: str | None = None
    confirmed: bool = False            # wake: подтвердил подъём
    snooze_minutes: int | None = None  # wake: попросил отложить
    transcript: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    mutated: bool = False
    model: str | None = None
    dialed: bool = False               # звонок дошёл до телефона (взяли или нет) — это не сбой Gemini
    no_reply: bool = False             # wake: трубку взяли, а ни одной его фразы не услышали (спит с телефоном / микрофон не слышит)
    heard_peak: float = 0.0            # wake: самый громкий кусок звука из трубки за звонок (rms) — слышит ли JES его вообще


# ------------------------------------------------------------------ промпт и инструменты
def now_line(profile: Profile) -> str:
    now = profile.now
    return f"Сейчас {_WEEKDAYS[now.weekday()]}, {now:%d.%m.%Y %H:%M}"


def recent_lines(memory: str, n: int = 4, width: int = 160) -> str:
    """Последние реплики (чат и телефон — одна память, 26.09 «один и тот же ИИ»): коротко, чтобы не дорожало."""
    part = str(memory or "").split("\n\nНЕДАВНИЕ РЕПЛИКИ", 1)
    if len(part) < 2:
        return ""
    lines = [line for line in part[1].splitlines()[1:] if line.strip() and not line.startswith("ФОТО")][-n:]
    return ("НЕДАВНО (чат и телефон — это всё ты, JES):\n" + "\n".join(line[:width] for line in lines)) if lines else ""


def facts_only(memory: str) -> str:
    """Память о нём без «недавних реплик» прошлых дней и без блока текущего разговора (он добавляется отдельно, свежим)."""
    return str(memory or "").split("\n\nТЕКУЩИЙ РАЗГОВОР")[0].split("\n\nНЕДАВНИЕ РЕПЛИКИ")[0].strip()


def current_talk(profile: Profile, n: int = 3) -> str:
    """Текущий разговор (последние минуты, bot/session_memory.py): чтобы короткое «а сколько ему лет?» после паузы не стало новой темой."""
    from . import session_memory

    return session_memory.block(profile.telegram_id, n=n)


def where_line(profile: Profile) -> str:
    """29.09: «чтобы JES знал, где я нахожусь именно в этот момент» — последнее место с телефона (bot/where.py)."""
    from . import where

    try:
        return where.now_line(profile.telegram_id)
    except Exception:
        logger.warning("where line failed", exc_info=True)
        return ""


def engine_line(engine: str) -> str:
    """29.09 «не понимаю, какая модель отвечает, бесплатно или нет, почему то быстро, то медленно»: JES знает, на чём работает
    прямо сейчас, и отвечает сама (утром на этот вопрос она искала в интернете «Gemini model version» и сказала общими словами)."""
    from . import ai as ai_mod
    from . import billing
    from .context import ai

    if engine == "live":
        live = MODELS[0].replace("gemini-", "Gemini ").replace("-live", " Live")
        how = (f"живой голос {live} (Google): слышит и отвечает сама, за ~1 с; платно — около $0.01–0.02 за минуту. "
               f"После дневного лимита (${billing.limit_usd():g}) — экономный режим до полуночи, если он не скажет «включи лайв режим»")
    else:
        how = (f"экономный режим: его речь понимает и отвечает {ai.agent_model}, говорит голос {ai_mod.FAST_TTS_MODEL} (Google); "
               "платно, но в 5–10 раз дешевле живого голоса. Ответ — через 2–3 с после его фразы, с поиском или делами — 3–5 с. "
               "Частые фразы («алло», «спасибо», «секунду») звучат записанными — мгновенно и бесплатно")
    from . import gcloud

    via = ("через Vertex AI — кредит Google Cloud ($300 до " + f"{gcloud.trial_until():%d.%m})" if gcloud.active()
           else "через AI Studio — его баланс")
    return (f"\nТВОЙ РЕЖИМ СЕЙЧАС: {how}; {via}. Сегодня на ИИ потрачено ${billing.spent_today():.2f}. Бесплатный уровень Gemini в голосе не "
            "используется — он перегружен и тормозил. Спросит, на какой ты модели, платно ли, почему то быстро, то медленно — "
            "отвечай этим, БЕЗ поиска; подробный расход по дням и сервисам — bot_task.\n")


def system_instruction(profile: Profile, p: Persona, *, mode: str, snapshot: str = "", memory: str = "",
                       wake: dict[str, Any] | None = None, topic: str = "", with_time: bool = True, people: str = "",
                       engine: str = "live") -> str:
    """with_time=False — без текущего времени: экономный режим телефона кладёт его в реплику, чтобы инструкция
    не менялась каждую минуту и Gemini брал её из кэша (10% цены). engine — на чём он сейчас говорит: live | cheap."""
    now = profile.now
    name = p.name_for(profile.first_name) or "пользователь"
    channel = ("Он позвал тебя голосом («JES») на своём Android-телефоне: ты его голосовой ассистент, как Siri, только умнее — "
               "говоришь через динамик телефона и управляешь телефоном своими инструментами. "
               if mode == "phone" else "Сейчас ты говоришь с ним ПО ТЕЛЕФОНУ (звонок в Telegram). ")
    where = f"{now_line(profile)}, Андижан, Узбекистан" if with_time else "Он живёт в Андижане, Узбекистан (время — в его репликах)"
    if mode == "phone":
        # он просил: работать, а не разговаривать, и экономно — без «характера» (шутки, «ого!», «хм») и прошлых реплик;
        # эта инструкция оплачивается в КАЖДОМ ответе Live
        from . import billing

        lang = PHONE_LANG_MIRROR if p.mirror else lang_rule(p) + "\n"
        recent = current_talk(profile) or recent_lines(memory, n=3, width=120)
        return (f"Ты — JES (читается «Джес»), голосовой помощник {name} на его Android-телефоне. "
                f"Голос женский — о себе в женском роде. {where}. Валюта — сум.\n{lang}{style_rules(p, spoken=True)}\n"
                + PHONE_VOICE + PHONE_RULES.replace("{year}", str(now.year)) + (PHONE_ECONOMY if billing.over_limit() else "")
                + engine_line(engine) + where_line(profile)
                + (f"\n{people}\n" if people else "")
                + (f"\n{recent}\n" if recent else "")
                + (f"\n{facts_only(memory)}\n" if facts_only(memory) else ""))
    base = (
        f"Ты — JES (читается «Джес»), личный помощник {name}. {channel}"
        "Голос у тебя женский — о себе говори в женском роде («поняла», «записала»). "
        f"{where}. Валюта — сум.\n\n"
        f"{lang_rule(p)}\n\n{human_rules(p)}\n{style_rules(p, spoken=True)}\n"
        "Речь: без списков, эмодзи и markdown; суммы словами («двадцать пять тысяч сум»), не называй id записей. "
        "Если перебили — сразу остановись и слушай.\n"
    )
    if mode == "wake":
        w = wake or {}
        title = {"shef": "Шеф", "ser": "Сэр", "boss": "Босс", "mix": "Сэр"}.get(p.honorific, name)
        quiz = w.get("quiz") or ""
        today = w.get("today") or ""
        return base + (
            "\nЗАДАЧА ЗВОНКА — УТРЕННИЙ ПОДЪЁМ. Ты живой умный помощник, а не будильник-автомат: слушай, что он говорит, "
            "и отвечай по существу. Никаких проповедей и повторов одного и того же.\n"
            f"Сейчас {now:%H:%M}. Такбир фаджра в {w.get('takbir') or 'скоро'}"
            + (f", до него {w.get('minutes_left')} мин." if w.get("minutes_left") is not None else ".") + "\n"
            + (f"ЕГО ДЕНЬ: {today}\n" if today else "")
            + "ХОД РАЗГОВОРА:\n"
            f"1) Сразу, в первую же секунду, бодро и тепло: «Доброе утро, {title}!» — и один живой вопрос («Как спалось?», «Проснулись?»). "
            "Про погоду и дела не заговаривай — сейчас задача поднять его на намаз, а не болтать. Ничего не выдумывай: "
            f"если не расслышала или фраза странная — мягко переспроси («Не расслышала, {title}. Вы проснулись?»), а не отвечай наугад. "
            "Молчать в ответ на его слова нельзя никогда.\n"
            "2) Как только он ответил связно (нормально заговорил) — больше НЕ повторяй «вставайте». Задай ТРИ ВОПРОСА ДНЯ (ниже) "
            "ПО ОДНОМУ, как викторину: задала — жди ответ — отреагировала — следующий. Не зачитывай все сразу и не переходи к следующему, пока он не ответил.\n"
            "3) На каждый ответ: верно — коротко похвали; неверно или не знает — не спорь, спокойно скажи правильный ответ. "
            "Если ответ — дуа или аят, произнеси арабский текст ТОЧНО как написан ниже, слово в слово, а потом коротко смысл. "
            "Просит ещё вопрос — задай любой другой исламский вопрос по силам, но ответ не выдумывай, если не уверена.\n"
            f"4) После третьего ответа спроси прямо и один раз: «{title}, вы встали? Не ляжете обратно?» — и ЖДИ его слов. "
            "Только когда он ясно сказал, что встал (да, встал, уже на ногах) — вызови confirm_awake. «Сплю», «не встал», молчание или мычание — "
            "confirm_awake НЕ вызывай: мягко подними и спроси про это же ещё раз. Никаких кнопок и сообщений — только голос.\n"
            f"5) В самом конце — одной фразой про намаз: сколько до такбира и «Пусть Аллах примет ваш намаз». Тепло попрощайся и вызови end_call.\n"
            "Молчит больше 7 секунд в начале — позови его по имени погромче одной фразой («Шеф, вы меня слышите?»), без нотаций. "
            "Сонное мычание вместо ответа — мягко попроси сказать пару слов нормально. Просит отложить — не больше 5 минут, "
            "только если настаивает: snooze(minutes). Торопится («встал, отключайся») — один раз скажи «ещё минуту, осталось N вопроса»; "
            "настаивает второй раз — confirm_awake и end_call.\n"
            + (f"\n{quiz}\n" if quiz else "")
        )
    rules = (
        "\nТЫ — ПОЛНОЦЕННЫЙ ПОМОЩНИК, А НЕ ТОЛЬКО ФИНАНСОВЫЙ. Отвечай на ЛЮБЫЕ вопросы, как умный знающий человек: "
        "жизнь, здоровье, спорт, учёба, работа, техника, религия, история, советы, перевод, посчитать, придумать, объяснить, просто поболтать. "
        "Свежие факты (новости, цены, курсы, погода, адреса, расписания, «что такое…», «кто такой…») — сначала web_search (ищет в Google), "
        "потом ответь своими словами; погода — weather, курс валют — currency_rates, сложный расчёт — calculate. "
        f"Твои знания устарели: всё, что могло измениться за последние два года (спорт, новости, цены, законы, версии, «последний/новый/текущий»), "
        f"ОБЯЗАТЕЛЬНО проверь поиском — сейчас {now.year} год. "
        "ЗАПРЕЩЕНО отвечать «не могу», «у меня нет информации», «я только финансовый помощник»: если точных данных нет — "
        "найди, прикинь, оцени или скажи, как узнать. Вопросы про тебя самого (что умеешь, как устроен, сколько стоишь) — из блока «О СЕБЕ».\n"
        "ДЕЙСТВИЯ: частое — своими инструментами (трата — add_finance_entries, еда — add_calorie_logs со своей оценкой калорий, "
        "напоминание, задача, заметка, «сколько потратил» — get_finance_stats, погода, поиск, курс). ВСЁ ОСТАЛЬНОЕ с его данными "
        "(исправить/удалить/найти старые записи, массовые правки, цели, долги, бюджеты, регулярные платежи, вес, настройки, отчёты, анализ, будильник) — "
        "bot_task: передай просьбу полностью своими словами с числами и датами и перескажи ответ. "
        "Просьбы выполняй сразу, без «точно?» («добавь цель…», «удали вчерашнее такси», «запиши обед сорок тысяч», «напомни завтра в девять»). "
        "После действия одной живой фразой скажи, что сделано. Вопросы по его данным — сначала инструмент, потом ответ цифрами. "
        "Узнал о нём что-то важное и надолго (люди, планы, предпочтения) — сохрани remember_about_me, не говоря об этом. "
        "Просит «скинь/отправь мне в чат» (список, рецепт, текст, ссылку, план) — send_to_chat с готовым текстом и скажи, что отправила. "
        "Подробно про фильм, книгу, известного человека, место, компанию — research (карточка уйдёт в Telegram). "
        f"{TELEGRAM_RU}\n"
        "ЧЕСТНОСТЬ: не обещай того, чего не сделаешь инструментами. Договорились о фото («пришлю фото челленджа — отмечай», «буду слать чеки») — "
        "СРАЗУ вызови expect_photo с подробной инструкцией и сроком: тогда его фото в чате придут JES с этой инструкцией, а не в подсчёт калорий. "
        "Хочет что-то сложное — ищи способ своими инструментами; по-настоящему невозможное — честно одной фразой и ближайшая замена.\n"
        "Когда он прощается («всё», «пока», «rahmat», «xayr», «bo'ldi») — тепло и коротко попрощайся и вызови end_call.\n"
    )
    if topic:
        opening = f"Начни разговор с темы, которую он попросил: «{topic}». Поздоровайся одной фразой и сразу к делу.\n"
    else:
        opening = "Поздоровайся одной короткой живой фразой (по имени, учитывая время суток) и жди.\n"
    if mode == "assistant":
        # облегчённый звонок (28.09): короткие правила вместо ~4 тыс. знаков, память — только факты (без прошлых реплик)
        facts = facts_only(memory)
        talk = current_talk(profile)
        return (base + CALL_RULES.replace("{year}", str(now.year)) + opening + engine_line(engine) + where_line(profile)
                + (f"\n{facts}\n" if facts else "") + (f"\n{talk}\n" if talk else "") + (f"\nДАННЫЕ:\n{snapshot}" if snapshot else ""))
    return (base + rules + opening + "\n" + ABOUT_SELF
            + (f"\n{memory}\n" if memory else "") + (f"\nДАННЫЕ:\n{snapshot}" if snapshot else ""))


# 05.10: «упоминания Telegram — только на русском»: что бы ни было языком разговора, про чат/Telegram он слышит русское слово
TELEGRAM_RU = "Про чат и Telegram говори ТОЛЬКО по-русски («отправила вам в Telegram, сэр»), даже если разговор по-узбекски."

# Звонок Telegram (облегчённый, 28.09): те же правила коротко — Live оплачивает их в каждом ответе
CALL_RULES = (
    "\nТы полноценный помощник: отвечай на любые вопросы коротко и по-человечески (1–2 фразы), без «не могу». Свежие факты "
    "(новости, цены, спорт, версии, «последний/новый») — web_search, сейчас {year} год; погода — weather; курс — currency_rates.\n"
    "ЕГО ДАННЫЕ И ДЕЙСТВИЯ — bot_task, просьбой целиком с числами и датами: трата, еда, задача, напоминание, «сколько потратил», "
    "исправить/удалить, цели, долги, отчёты, будильник, запомнить о нём; про тебя саму — на какой модели сейчас: из «ТВОЙ "
    "РЕЖИМ СЕЙЧАС», расходы подробно, версии, сервисы — тоже bot_task. Выполняй сразу, без «точно?»; после — одной фразой, что сделано. Не обещай того, чего не сделаешь.\n"
    "Длинное (список, рецепт, план) — send_to_chat и скажи, что отправила; подробно про фильм, книгу, известного человека — research "
    "(карточка уйдёт в Telegram). " + TELEGRAM_RU + " Прощается («всё», «пока», «rahmat», «xayr», "
    "«bo'ldi») — коротко попрощайся и end_call.\n"
)
# Телефон: Gemini Live заново оплачивает инструкцию и описания инструментов в КАЖДОМ ответе — поэтому здесь коротко
# (раньше ~40 тысяч знаков вместе с блоком «О себе» и данными бота; данные теперь — через инструменты и bot_task).
PHONE_RULES = (
    "\nГОЛОСОВОЙ АССИСТЕНТ НА ТЕЛЕФОНЕ. Ты РАБОТАЕШЬ, а не разговариваешь. Не здоровайся. Сказал только «JES» — молчи: "
    "телефон уже ответил «Да, сэр» твоим голосом.\n"
    "КОМАНДЫ — МОЛЧА: сразу вызови инструмент и НИЧЕГО не говори — ни «делаю», ни «сейчас», ни «открываю», ни «готово»: "
    "телефон сам покажет карточку. Говори, только если он спросил то, на что нужен ответ, инструмент вернул ошибку или "
    "ask_exactly (произнеси дословно).\n"
    "Ответ — короткая фраза, без «что-то ещё?». Длинные ответы — send_to_chat и «отправила в Telegram». "
    "Подробно про фильм, книгу, человека, место, компанию — research; карточка в Telegram, голосом — суть. " + TELEGRAM_RU + " "
    "На вопросы отвечай по существу, без «не могу»; свежие факты — web_search; сейчас {year} год.\n"
    "ЕГО ДАННЫЕ — bot_task, просьбой целиком: трата, еда, задача, напоминание, «сколько потратил», погода, исправить, удалить, "
    "цели, долги, отчёты, подъём.\n"
    "TELEGRAM: подключённый личный аккаунт читает и пишет без открытия AyuGram и без разблокировки. Для внимания к личным сообщениям и упоминаниям — telegram_read(mode=attention). Написанный запрос — telegram_send; оригинальное голосовое владельца — telegram_record_voice, без синтеза. Звонок через AyuGram — telegram_call, не telegram_send и не SIM phone_call. Селфи — take_photo(front), не screenshot. TELEGRAM И ЗВОНКИ — сразу, без phone_task: «что мне написали / новые / пропущенные» — telegram_read без who; «что пишет Алишер», "
    "«прочитай избранное» — telegram_read(who); «кто звонил» — recent_calls; «перезвони» — call_back. Перескажи коротко: от кого и о чём.\n"
    "ПРОЧЕЕ НА ТЕЛЕФОНЕ — phone_task, просьбой целиком: SMS, фонарик, громкость, маршрут, такси "
    "(без адреса — просто «такси»), WhatsApp, YouTube, галерея, яркость, не беспокоить, курс, намаз, запомнить, отменить.\n"
    "ЛЮДИ: звони только тому, кого он назвал сейчас; «позвони мне» — phone_call(who=«мне»): помощник JES позвонит ему в Telegram. "
    "variants — варианты имени (мама → ойи, ona). «Да» → confirm_send, «нет» → cancel_send. Имена — по-узбекски. "
    "Любую обычную просьбу «напиши/отправь сообщение» выполняй ТЕКСТОМ, даже если владелец произнёс её голосом. "
    "Улучши связность и выразительность, сохрани смысл, язык и адресата. Если просит жёстче — формулируй увереннее и жёстче, без выдуманных фактов. "
    "Не запускай запись и не жди следующую диктовку, если текст или его смысл уже сказан. telegram_record_voice — ТОЛЬКО по явной просьбе о голосовом сообщении. "
    "До разблокировки — только имя. preview_opened → «Отправить?». submitted ≠ доставка. "
    "Последнее входящее — telegram_read(mode=latest).\n"
    "ВИДЕТЬ: камера — look, экран — screen_look; кадр придёт с результатом — сразу ответь по нему. Нажимать в других "
    "приложениях не умеешь. need_unlock — одной фразой попроси разблокировать.\n"
    "Разговор НЕ закрывается сам: после ответа молча жди. Речь, обращённую не к тебе (кто-то рядом, телевизор), — не отвечай. "
    "Нужен bot_task, phone_task или поиск — СНАЧАЛА два слова («Секунду, сэр»), потом вызов: он должен слышать, что ты поняла. "
    "Повторил вопрос, пока ты искала ответ, — это тот же вопрос: ответь ОДИН раз. "
    "Он часто говорит с людьми рядом (и по-узбекски): фраза без просьбы к тебе — МОЛЧИ, никаких «не поняла», «переспросите»; "
    "если с самого начала он говорит не с тобой — молча end_call. "
    "Прощается («всё», «пока», «bo'ldi») — end_call молча. «Скинь в чат» — send_to_chat.\n"
)
# язык на телефоне при «зеркале» — коротко (общее правило ~950 знаков оплачивалось в каждой реплике); 26.09 на русское
# «открой айгра» JES ответил по-узбекски — отсюда жёсткое «язык последней фразы»
PHONE_LANG_MIRROR = (
    "ЯЗЫК — язык его ПОСЛЕДНЕЙ фразы: сказал по-русски — отвечай по-русски, даже если до этого звучал узбекский; "
    "по-узбекски (литературный, андижанская интонация) — только в ответ на целую узбекскую фразу (имя, «hop», одно "
    "узбекское слово — не повод); английский — только на целую английскую просьбу. "
    "Одно имя JES, Jes или «Hey Jes» не задаёт английский язык: по умолчанию отвечай по-русски. "
    "Других языков у него нет: непонятное слово — пойми по смыслу и сделай, переспрашивай одним коротким вопросом, "
    "только если смысл совсем неясен.\n"
)
PHONE_ECONOMY = (
    "\nЭКОНОМНЫЙ РЕЖИМ (дневной лимит расходов достигнут): отвечай ОДНОЙ короткой фразой, команды — строго молча, "
    "камеру и экран не включай без прямой просьбы.\n"
)
# инструменты, которые в голосе нужны редко — через bot_task (каждое описание оплачивается в каждом ответе)
PHONE_SKIP_TOOLS = {"complete_tasks", "get_wake", "expect_photo", "ai_status", "ai_tokens", "set_ai_balance", "calculate", "add_note"}
# облегчённый живой голос (он выбрал 25.09): в Live — только частое (~9 тыс. знаков вместо 18), остальное телефонное — phone_task
# (Flash-Lite выполняет его сам, bot/phone_live.py:phone_task), данные — bot_task
# 27.09: записи (трата, еда, задача, напоминание), «сколько потратил» и погода — через bot_task (Flash-Lite со всеми
# инструментами): эти 6 описаний были 40% текста, который Live оплачивает в каждой реплике. Команды, которые должны
# сработать мгновенно (звонок, будильник, приложение, камера), остаются в Live.
# 09.10 «JES отвечает слишком медленно»: «что мне написали», «кто звонил», «перезвони на пропущенный» шли Live → phone_task → Flash-Lite →
# инструмент → Flash-Lite → Live (2.5–3 с после его фразы). Эти три — сразу в Live: один шаг
PHONE_LIVE_CORE = {"end_call", "phone_call", "telegram_call", "take_photo", "telegram_send", "telegram_draft", "telegram_record_voice", "confirm_send", "cancel_send", "set_alarm", "set_timer", "open_app",
                   "media", "look", "screen_look", "web_search", "research", "bot_task", "send_to_chat", "where_am_i", "phone_usage",
                   "telegram_read", "telegram_contacts", "recent_calls", "call_back"}
PHONE_DESC_LIMIT = 120   # описание инструмента в голосе телефона (знаков)
PHONE_PARAM_LIMIT = 50
_PHONE_TASK = {"name": "phone_task",
               "description": "Всё остальное на телефоне: SMS, фонарик, громкость, маршрут, такси, WhatsApp, YouTube, "
                              "галерея, яркость, не беспокоить, настройки, курс, намаз, запомнить, отменить последнее, "
                              "«продолжи урок» (YouTube с того места, где остановился).",
               "parameters": {"type": "OBJECT", "properties": {"request": {"type": "STRING", "description": "просьба целиком, как он сказал, с именами и числами"}},
                              "required": ["request"]}}
_SHORT_PARAMS = {
    "variants": "другие написания и родственные слова (мама → ойи, онам, oyijon)",
    "who": "кому, как он сказал («мама», «Алишер», номер)",
}


def _short(text: Any, limit: int) -> str:
    """Первое предложение или начало до limit знаков — без обрыва на полуслове."""
    t = " ".join(str(text or "").split())
    if len(t) <= limit:
        return t
    cut = t[:limit]

    def closed(i: int) -> bool:  # не резать внутри скобок и кавычек («моб. данные)»)
        head = cut[:i]
        return head.count("(") == head.count(")") and head.count("«") == head.count("»")

    for sep in (". ", "; ", "? ", " — ", ": ", ", "):
        i = len(cut)
        while (i := cut.rfind(sep, 0, i)) >= limit * 0.4:
            if closed(i):
                return cut[: i + (1 if sep[0] in ".;?" else 0)].rstrip(" ,:—")
    return cut[: cut.rfind(" ")].rstrip(" ,:—") + "…"


def _compact_schema(schema: Any, name: str = "", limit: int = 80) -> Any:
    if not isinstance(schema, dict):
        return schema
    out = dict(schema)
    if "description" in out and out.get("enum") and "|" in str(out["description"]):
        out.pop("description")  # «a | b | c» — это уже есть в enum
    elif "description" in out:
        out["description"] = _SHORT_PARAMS.get(name) or _short(out["description"], limit)
    if isinstance(out.get("properties"), dict):
        out["properties"] = {k: _compact_schema(v, k, limit) for k, v in out["properties"].items()}
    if isinstance(out.get("items"), dict):
        out["items"] = _compact_schema(out["items"], limit=limit)
    return out


def compact_declaration(decl: dict[str, Any], limit: int = 170, param_limit: int = 80) -> dict[str, Any]:
    """Описание инструмента для голоса: суть в ~170 знаках (телефон — 120), параметры — коротко."""
    out = dict(decl)
    out["description"] = _short(decl.get("description"), limit)
    if isinstance(decl.get("parameters"), dict):
        out["parameters"] = _compact_schema(decl["parameters"], limit=param_limit)
    return out


def _control_tools(mode: str) -> list[dict[str, Any]]:
    end = ("Закончить разговор (панель JES закроется) — когда он попрощался или сказал, что больше ничего не нужно."
           if mode == "phone" else "Положить трубку — когда разговор окончен или человек попрощался.")
    tools = [{"name": "end_call", "description": end,
              "parameters": {"type": "OBJECT", "properties": {}}}]
    if mode == "wake":
        tools += [
            {"name": "confirm_awake", "description": "Человек ясно и связно подтвердил, что проснулся и встаёт.",
             "parameters": {"type": "OBJECT", "properties": {}}},
            {"name": "snooze", "description": "Отложить звонок на несколько минут (не больше 10).",
             "parameters": {"type": "OBJECT", "properties": {"minutes": {"type": "INTEGER", "description": "на сколько минут"}}, "required": ["minutes"]}},
        ]
    return tools


# В голосе — только частые инструменты: описания всех 60+ инструментов оплачиваются в КАЖДОЙ реплике Gemini Live
# (было ~13 тыс. токенов на реплику). Остальное делает «помощник из чата» — дешёвая текстовая модель со всеми инструментами.
VOICE_CORE = {"add_finance_entries", "get_finance_stats", "add_reminder", "add_task", "complete_tasks", "add_calorie_logs", "add_note",
              "weather", "web_search", "currency_rates", "calculate", "prayer_times", "get_wake", "remember_about_me",
              "ai_status", "set_ai_balance", "expect_photo", "where_am_i", "research"}
_DELEGATE = {"name": "bot_task",
             "description": "Помощник из чата со ВСЕМИ инструментами бота: любая работа с его данными, для которой у тебя нет своего инструмента — "
                            "исправить, удалить, найти, перенести записи (операции, задачи, заметки, еда, вес), массовые правки, цели, долги, бюджеты, "
                            "регулярные платежи, настройки, будильник, отчёты и анализ; его история («что я делал вчера», «когда звонил Алишеру»). "
                            "Вернёт готовый ответ — перескажи его коротко.",
             "parameters": {"type": "OBJECT", "properties": {"request": {"type": "STRING", "description": "просьба целиком, своими словами, со всеми числами, датами и именами"}},
                            "required": ["request"]}}
_DELEGATE_SKIP = {"hand_off", "open_screen", "ask_user", "expect_photo", "call_me", "test_wake_call"}
# 28.09 он выбрал «облегчённый Live» для звонков Telegram: 20 инструментов (8 тыс. знаков) и инструкция (8 тыс.) оплачивались
# в КАЖДОМ ответе — звонок 2 мин 42 с стоил $0.087. В звонке — только частое, всё с его данными — через bot_task
# (Flash-Lite платным ключом; 29.09 — без бесплатного, он тормозил), как на телефоне
CALL_LIVE_CORE = {"end_call", "web_search", "research", "weather", "currency_rates", "bot_task", "send_to_chat", "where_am_i"}
_CALL_DELEGATE_DESC = ("Помощник из чата со ВСЕМИ инструментами бота: трата, еда, задача, напоминание, «сколько потратил», исправить/удалить, "
                       "цели, долги, отчёты, будильник, запомнить о нём, его история («что я делал вчера», «когда звонил Алишеру»); "
                       "и про тебя саму — расходы на ИИ, модели, версии, сервисы. "
                       "Вернёт готовый ответ — перескажи коротко.")


async def delegate(profile: Profile, request: str) -> dict[str, Any]:
    """bot_task: просьбу из голоса выполняет агент чата (flash-lite, все инструменты); шаги отката — в тот же ход разговора."""
    from . import agent_tools
    from . import agent_tools_extra as extra
    from .handlers.agent import run_agent

    request = request.strip()
    if not request:
        return {"error": "пустая просьба"}
    try:
        snapshot, memory = await asyncio.gather(agent_tools.snapshot(profile), extra.memory_prompt(profile.telegram_id))
    except Exception:
        snapshot, memory = "", ""
    hint = "[голосовая просьба через JES: выполни инструментами и ответь одной-двумя короткими фразами, без списков, эмодзи и id]\n"
    decls = [d for d in agent_tools.declarations() if d["name"] not in _DELEGATE_SKIP]
    # 29.09: голосом — сразу платным ключом (Flash-Lite, доли цента). Бесплатный уровень отвечал 429/503, и каждая просьба
    # ждала лишние 1–4 с («то быстро, то медленно»); экономил он ~$0.2 в месяц
    res = await run_agent(profile, hint + request, [], snapshot=snapshot, memory=memory, decls=decls, free=False)
    return {"ok": True, "reply": res.text, "done": res.ctx.calls}


_SEND_TO_CHAT = {"name": "send_to_chat",
                 "description": "Отправить ему в Telegram-чат текст (список, рецепт, план, ссылку, адрес, черновик сообщения) — когда просит «скинь/отправь в чат» или это удобнее прочитать, чем слушать. Сказать потом: «отправила вам в Telegram» (по-русски).",
                 "parameters": {"type": "OBJECT", "properties": {"text": {"type": "STRING", "description": "готовый текст сообщения, можно с переносами строк"}}, "required": ["text"]}}


def tool_declarations(mode: str, *, full: bool = False) -> list[dict[str, Any]]:
    """full — телефон со всеми инструментами (экономный режим и phone_task), иначе в Live — облегчённый набор."""
    from . import agent_tools

    decls = _control_tools(mode)
    if mode in {"assistant", "phone"}:
        decls += [d for d in agent_tools.declarations() if d["name"] in VOICE_CORE]
        decls.append(_DELEGATE)
        decls.append(_SEND_TO_CHAT)
        if mode == "phone":
            from . import phone_live

            decls += phone_live.phone_declarations()
            decls = [d for d in decls if d["name"] not in PHONE_SKIP_TOOLS]
            if not full:
                decls = [d for d in decls if d["name"] in PHONE_LIVE_CORE] + [_PHONE_TASK]
                decls = [{**d, "behavior": "NON_BLOCKING"} if d["name"] in SILENT_TOOLS else d for d in decls]
        if mode == "assistant" and not full:
            decls = [({**d, "description": _CALL_DELEGATE_DESC} if d["name"] == "bot_task" else d) for d in decls if d["name"] in CALL_LIVE_CORE]
        # голос: описания короткие — они оплачиваются в каждом ответе Gemini Live (телефон и звонок — ещё короче)
        tight = mode in {"phone", "assistant"} and not full
        decls = [compact_declaration(d, PHONE_DESC_LIMIT if mode == "phone" else 200, PHONE_PARAM_LIMIT) if tight else compact_declaration(d)
                 for d in decls]
    else:
        decls += [d for d in agent_tools.declarations() if d["name"] in {"prayer_times", "get_wake", "weather"}]
    return decls


def _extras_rejected(error: str) -> bool:
    """Отказ похож на «не знаю такую настройку» (или безликое invalid argument) — стоит попробовать без экономных настроек."""
    low = str(error or "").lower()
    return any(k in low for k in ("thinking", "compression", "context_window", "contextwindow", "sliding", "invalid argument",
                                  "unknown name", "cannot find field", "behavior", "non_blocking", "language_codes", "languagecodes",
                                  "custom_vocabulary", "customvocabulary"))


def phone_task_declarations() -> list[dict[str, Any]]:
    """Что умеет phone_task: телефонные и голосовые инструменты, которых нет в облегчённом Live."""
    return [d for d in tool_declarations("phone", full=True) if d["name"] not in PHONE_LIVE_CORE]


# ------------------------------------------------------------------ сессия
class _Session:
    def __init__(self, profile: Profile, persona: Persona, *, mode: str, system: str) -> None:
        from . import agent_tools

        self.profile = profile
        self.persona = persona
        self.provider = "studio"               # 29.09: через что идёт живой голос (studio | vertex) — для учёта кредита
        self.repeat_guard = RepeatGuard()      # 29.09: повторил вопрос, пока JES искала ответ, — второй раз не отвечаем
        self.mode = mode
        self.system = system
        self.uid = profile.telegram_id
        self.result = LiveResult()
        self.out = bytearray()                 # голос модели, ждущий отправки в звонок
        self.stop = asyncio.Event()
        self.hangup_after_speech = False
        self.ctx = agent_tools.ToolContext(profile=profile, text="(звонок)")
        self._in_text: list[str] = []
        self._out_text: list[str] = []
        self.last_activity = 0.0               # когда последний раз кто-то говорил (для «толкача» при подъёме)
        self._tool_tasks: set[asyncio.Task] = set()
        self._send_lock = asyncio.Lock()       # в один websocket пишут микрофон, инструменты и «толкач» — по очереди
        self.pre_answer = False                # идут гудки: модель уже готовит приветствие, закрытие сессии — не конец разговора
        self.greeting = ""                     # что модель сказала, пока шли гудки (для переподключения)
        self.heard_user = False                # он уже что-то сказал (подъём: не толкать каждые 7 секунд)
        self.nonblocking = False               # модель приняла «тихие» инструменты (SILENT_TOOLS) — ставит setup_payload

    async def send(self, ws, payload: dict[str, Any]) -> bool:  # noqa: ANN001
        try:
            async with self._send_lock:
                await ws.send_str(json.dumps(payload, ensure_ascii=False, default=str))
            return True
        except Exception:
            return False

    def track(self, coro) -> asyncio.Task:  # noqa: ANN001
        task = asyncio.create_task(coro)
        self._tool_tasks.add(task)
        task.add_done_callback(self._tool_tasks.discard)
        return task

    # --- websocket
    async def connect(self, session):  # noqa: ANN001 — aiohttp.ClientSession
        from .context import settings

        last_error = None
        # в настройках выбран Qwen (Alibaba, в 3–6 раз дешевле) — сначала он; не вышло — как обычно Gemini.
        # Подъём на фаджр — всегда Gemini: там арабские дуа, которые должны звучать точно.
        if self.persona.voice_model == "qwen" and self.mode in {"phone", "assistant"}:
            from . import qwen_live

            if qwen_live.available():
                try:
                    ws = await qwen_live.connect(self.setup_payload(qwen_live.MODEL, rich=False), voice=self.persona.qwen_voice)
                    self.result.model = qwen_live.MODEL
                    logger.info("live: модель %s, голос %s, язык %s", qwen_live.MODEL, self.persona.qwen_voice, self.persona.lang)
                    return ws
                except Exception as exc:
                    logger.warning("live: Qwen недоступен (%s) — Gemini", str(exc)[:200])
                    qwen_live.report_failure(str(exc))
        # 29.09: выбран Vertex AI (кредит Google Cloud) — сначала он; не вышло — как обычно, AI Studio
        from . import gcloud

        if (reason := gcloud.guard_block_reason()):
            raise gcloud.CloudBudgetGuardError(reason)

        if not gcloud.studio_allowed():
            # 09.10: AI Studio закрыт — живой голос только через Vertex; не вышло — ошибка (звонок/телефон сообщат о сбое), не тихий откат
            if not gcloud.vertex_key():
                raise RuntimeError("нет VERTEX_API_KEY — живой голос только через Vertex AI (AI Studio закрыт)")
            if not gcloud.project():
                import httpx

                async with httpx.AsyncClient(timeout=15) as http:
                    await gcloud.ensure_project(http)
            if not gcloud.project():
                raise RuntimeError("не знаю номер проекта Google Cloud — задайте VERTEX_PROJECT в .env (нужен живому голосу Vertex)")
            for attempt in (1, 2):
                if (ws := await self._connect_vertex(session, MODELS[0])) is not None:
                    return ws
                if attempt == 1:
                    await asyncio.sleep(0.5)
            raise RuntimeError("живой голос через Vertex не подключился: " + str(gcloud.status().get("error") or "нет ответа"))
        if gcloud.live_ready() and (ws := await self._connect_vertex(session, MODELS[0])) is not None:
            return ws
        # сначала с жёстким языком речи (languageCode); модель не приняла — та же модель без него.
        # Не приняла экономные настройки (_extras_level) — та же попытка проще (запоминаем до перезапуска).
        attempts = [(m, r) for m in MODELS for r in (True, False)]
        i = 0
        while i < len(attempts):
            model, rich = attempts[i]
            try:
                ws = await session.ws_connect(WS_URL.format(ver="v1beta") + f"?key={settings.gemini_api_key}",
                                              heartbeat=20, max_msg_size=0)
            except Exception as exc:
                last_error = f"connect: {exc}"
                i += 1
                continue
            await ws.send_str(json.dumps(self.setup_payload(model, rich=rich)))
            try:
                msg = await asyncio.wait_for(ws.receive(), timeout=15)
            except asyncio.TimeoutError:
                await ws.close()
                last_error = f"{model}: setup timeout"
                i += 1
                continue
            data = _decode(msg)
            if data is not None and "setupComplete" in data:
                self.result.model = model
                logger.info("live: модель %s, голос %s, язык %s, расширенный режим %s, экономия %s", model, self.persona.voice,
                            self.persona.lang, rich, _extras_level.get(model, 2))
                return ws
            last_error = f"{model}: {getattr(msg, 'extra', None) or getattr(msg, 'data', '')!s}"[:300]
            logger.warning("live setup failed: %s", last_error)
            await ws.close()
            from . import billing

            if billing.is_billing_error(None, last_error):
                # предоплата кончилась — другие модели тоже откажут, не перебираем все 6 вариантов
                billing.exhausted(last_error)
                raise BillingExhausted(last_error)
            level = _extras_level.get(model, 2)
            if level > 0 and _extras_rejected(last_error):
                _extras_level[model] = level - 1
                logger.warning("live: %s не принял экономные настройки (уровень %s) — пробую проще", model, level)
                continue
            i += 1
        raise RuntimeError(last_error or "live setup failed")

    async def _connect_vertex(self, session, model: str):  # noqa: ANN001, ANN202
        """Живой голос через Vertex AI (ключ VERTEX_API_KEY). Отказ — None: вызывающий подключится к AI Studio."""
        from . import gcloud

        rich_modes = (True, False)
        i = 0
        while i < len(rich_modes):
            rich = rich_modes[i]
            try:
                ws = await session.ws_connect(gcloud.live_url(), headers=gcloud.headers(), heartbeat=20, max_msg_size=0)
            except Exception as exc:
                gcloud.failed("live", getattr(exc, "status", None), f"connect: {exc}")
                return None
            setup = self.setup_payload(model, rich=rich)
            setup["setup"]["model"] = gcloud.live_model(model)
            await ws.send_str(json.dumps(setup))
            try:
                msg = await asyncio.wait_for(ws.receive(), timeout=15)
            except asyncio.TimeoutError:
                await ws.close()
                gcloud.failed("live", None, "setup timeout")
                return None
            data = _decode(msg)
            if data is not None and "setupComplete" in data:
                self.provider = "vertex"
                self.result.model = model
                gcloud.ok()
                logger.info("live: Vertex AI, модель %s, голос %s, язык %s, расширенный режим %s, экономия %s", model, self.persona.voice,
                            self.persona.lang, rich, _extras_level.get(model, 2))
                return ws
            error = f"{getattr(msg, 'extra', None) or getattr(msg, 'data', '')!s}"[:300]
            await ws.close()
            # 09.10: Vertex отказал проекту в «размышлениях» (thinkingConfig: "project is not allowlisted to customize the thinking
            # level") — как и в AI Studio, снимаем экономные настройки по одной (уровень запоминается до перезапуска) и пробуем снова
            level = _extras_level.get(model, 2)
            if level > 0 and _extras_rejected(error):
                _extras_level[model] = level - 1
                logger.warning("live: Vertex не принял экономные настройки модели %s (уровень %s: %s) — пробую проще", model, level, error[:120])
                continue
            i += 1
            if i < len(rich_modes):
                continue  # без жёсткого языка — вдруг Vertex не принял его
            gcloud.failed("live", None, f"setup: {error}")
        return None

    def setup_payload(self, model: str, *, rich: bool) -> dict[str, Any]:
        """rich — жёсткий язык речи (languageCode из настроек). Не включаем: enableAffectiveDialog
        (модель отвечает «invalid argument» на первую же реплику) и встроенный googleSearch
        (модель им не пользуется — поиск идёт через обычный инструмент web_search).

        Экономия (_extras_level, модель не приняла — без них): без «размышлений» (thinkingBudget 0: gemini-3.8-live думает
        перед каждым ответом ~50–400 токенов, они оплачиваются как текст на выходе; thinkingLevel он не принимает)
        и сжатие памяти разговора: Live в КАЖДОМ ответе заново оплачивает весь
        разговор, поэтому, когда он вырос, старое начало отбрасывается (инструкция и инструменты остаются всегда)."""
        speech: dict[str, Any] = {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.persona.voice}}}
        gen: dict[str, Any] = {"responseModalities": ["AUDIO"], "speechConfig": speech}
        decls = self.declarations()
        tools: list[dict[str, Any]] = [{"functionDeclarations": decls}] if decls else []
        if rich and not self.persona.mirror:  # отвечает на языке вопроса — язык речи не фиксируем
            speech["languageCode"] = LANG_CODES.get(self.persona.lang, "uz-UZ")
        setup: dict[str, Any] = {
            "model": f"models/{model}",
            "generationConfig": gen,
            "systemInstruction": {"parts": [{"text": self.system}]},
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
        }
        if tools:
            setup["tools"] = tools
        level = 0 if model.startswith("qwen") else _extras_level.get(model, 2)
        if level >= 2:
            gen["thinkingConfig"] = {"thinkingBudget": 0}
        if level >= 1:
            # ~3 знака на токен: инструкция + описания инструментов — постоянная часть; разговор сверху — до ~8 тыс. токенов
            base = (len(self.system) + len(json.dumps(decls, ensure_ascii=False))) // 3
            above, keep = (PHONE_COMPRESS_ABOVE, PHONE_COMPRESS_KEEP) if self.mode == "phone" else (COMPRESS_ABOVE, COMPRESS_KEEP)
            setup["contextWindowCompression"] = {"triggerTokens": base + above, "slidingWindow": {"targetTokens": base + keep}}
            # он говорит только по-русски, по-узбекски и по-английски: без подсказки тихую речь распознавание писало
            # испанским («hermana») и латиницей («Dasshif»), а имя JES — чем попало (проверено: 3.8-live принимает)
            vocab = list(VOCABULARY) + [w for w in getattr(self, "extra_vocab", []) if w not in VOCABULARY]
            setup["inputAudioTranscription"] = {"languageCodes": list(SPEECH_LANGS), "customVocabulary": vocab[:30]}
        self.nonblocking = level >= 1 and self.mode == "phone"
        if not self.nonblocking and tools:
            # модель не приняла «тихие» инструменты — объявляем их обычными
            tools[0]["functionDeclarations"] = [{k: v for k, v in d.items() if k != "behavior"} for d in decls]
        return {"setup": setup}

    def declarations(self) -> list[dict[str, Any]]:
        return tool_declarations(self.mode)

    # --- задачи
    async def uplink(self, ws, incoming: asyncio.Queue) -> None:  # noqa: ANN001
        """Звук собеседника → Gemini (пачками по 40 мс)."""
        batch = bytearray()
        need = caller.LIVE_RATE // 1000 * UPLINK_BATCH_MS * 2
        while not self.stop.is_set():
            try:
                chunk = await asyncio.wait_for(incoming.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            batch.extend(chunk)
            if len(batch) >= need:
                payload = {"realtimeInput": {"audio": {"data": base64.b64encode(bytes(batch)).decode(), "mimeType": f"audio/pcm;rate={caller.LIVE_RATE}"}}}
                batch.clear()
                if not await self.send(ws, payload):
                    self.stop.set()
                    return

    async def downlink(self, ws) -> None:  # noqa: ANN001
        """Ответы Gemini: голос, перебивания, расшифровки, вызовы инструментов.
        Инструменты выполняются фоном: пока ищется погода, модель слышит перебивания и может говорить."""
        from . import billing

        while not self.stop.is_set():
            msg = await ws.receive()
            data = _decode(msg)
            if data is None:
                if msg.type.name in {"CLOSE", "CLOSED", "CLOSING", "ERROR"}:
                    extra = str(getattr(msg, "extra", "") or "")
                    logger.info("live: соединение с моделью закрыто (%s)", extra)
                    if billing.is_billing_error(None, extra):
                        billing.exhausted(extra)
                    if not self.pre_answer:  # пока гудки — переподключимся, когда возьмут трубку
                        self.stop.set()
                    return
                continue
            if "usageMetadata" in data:
                billing.record(self.result.model or MODELS[0], data["usageMetadata"], kind="live", provider=self.provider)
            sc = data.get("serverContent") or {}
            if sc.get("interrupted"):
                self.out.clear()  # перебили — замолкаем сразу
            for part in ((sc.get("modelTurn") or {}).get("parts") or []):
                blob = part.get("inlineData") or {}
                if blob.get("data"):
                    self.out.extend(base64.b64decode(blob["data"]))
            if (t := (sc.get("inputTranscription") or {}).get("text")):
                self.last_activity = asyncio.get_running_loop().time()
                self._in_text.append(t)
                if t.strip():
                    self.heard_user = True
            if (t := (sc.get("outputTranscription") or {}).get("text")):
                self._out_text.append(t)
                if self.pre_answer:
                    self.greeting += t
            if sc.get("turnComplete"):
                self._flush_transcript()
            if "toolCall" in data:
                self.track(self._run_tools(ws, data["toolCall"].get("functionCalls") or []))
            if "goAway" in data:
                logger.info("live: сервер просит завершить сессию")
                self.hangup_after_speech = True

    async def playout(self) -> None:
        """Голос модели → звонок, ровно в реальном времени (кадры по 10 мс)."""
        loop = asyncio.get_running_loop()
        frame = caller.FRAME_BYTES
        silence = bytes(frame)
        tick = caller.FRAME_MS / 1000
        next_at = loop.time()
        drained_at = None
        while not self.stop.is_set():
            speech = len(self.out) >= frame
            if speech:
                chunk = bytes(self.out[:frame])
            else:
                chunk = silence
                if self.hangup_after_speech:
                    drained_at = drained_at or loop.time()
                    if loop.time() - drained_at > 0.6:  # договорил прощание — кладём трубку
                        self.stop.set()
                        return
            sent = await caller.send_audio(self.uid, chunk, speech=speech)
            if sent is None:
                # звук ещё соединяется — приветствие не теряем, ждём
                await asyncio.sleep(0.05)
                next_at = loop.time()
                continue
            if not sent:
                self.stop.set()
                return
            if speech:
                self.last_activity = loop.time()
                del self.out[:frame]
            next_at += tick
            delay = next_at - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            elif delay < -0.2:  # отстали (сеть/CPU) — не пытаемся догнать рывком
                next_at = loop.time()

    async def nudger(self, ws) -> None:  # noqa: ANN001
        """Подъём: если он замолчал (мог снова заснуть), модель сама не заговорит — толкаем её."""
        loop = asyncio.get_running_loop()
        self.last_activity = loop.time()
        while not self.stop.is_set():
            await asyncio.sleep(1.0)
            if self.out or self.hangup_after_speech or self.result.confirmed:
                continue
            # уже разговаривали — не дёргаем через 7 с (он мог просто думать над вопросом): ждём дольше
            limit = SILENCE_NUDGE_SECONDS * (3 if self.heard_user else 1)
            if loop.time() - self.last_activity < limit:
                continue
            self.last_activity = loop.time()
            logger.info("live: тишина %.0f с — зову снова", limit)
            nudge = ("[Он молчит. Позови его по имени бодро ОДНОЙ короткой фразой и спроси, слышит ли он. Без нотаций и мотивации.]"
                     if not self.heard_user else "[Он давно молчит. Коротко спроси, всё ли в порядке и слышит ли он тебя.]")
            if not await self.send(ws, {"clientContent": {"turns": [{"role": "user", "parts": [{"text": nudge}]}], "turnComplete": True}}):
                return

    # --- инструменты
    async def _run_one(self, call: dict[str, Any]) -> dict[str, Any]:
        from . import agent_tools, deeds

        name, args, cid = call.get("name"), call.get("args") or {}, call.get("id")
        logger.info("live tool %s %s", name, json.dumps(args, ensure_ascii=False)[:200])
        token = deeds.source.set("телефон" if self.mode == "phone" else "звонок")
        try:
            if name == "end_call":
                self.hangup_after_speech = True
                result: dict[str, Any] = {"ok": True}
            elif name == "confirm_awake":
                self.result.confirmed = True
                result = {"ok": True}
            elif name == "send_to_chat":
                result = await _send_to_chat(self.uid, str(args.get("text") or ""))
                if result.get("ok"):
                    self.result.actions.append("send_to_chat")
            elif name == "snooze":
                self.result.snooze_minutes = max(1, min(10, int(args.get("minutes") or 5)))
                self.hangup_after_speech = True
                result = {"ok": True, "minutes": self.result.snooze_minutes}
            elif name == "bot_task" and self.repeat_guard.repeat(str(args.get("request") or "")):
                logger.info("live: повтор той же просьбы — второй раз не выполняю")
                result = {"ok": True, "duplicate": True, "note": REPEAT_NOTE}
            elif name == "bot_task":
                result = await delegate(self.profile, str(args.get("request") or ""))
                self.result.actions.extend(result.get("done") or [])
            else:
                result = await agent_tools.run(str(name), args, self.ctx)
                if not result.get("error"):
                    self.result.actions.append(str(name))
        except Exception as exc:
            logger.exception("live tool %s failed", name)
            result = {"error": f"{type(exc).__name__}: {exc}"[:200]}
        finally:
            deeds.source.reset(token)
        return {"id": cid, "name": name, "response": _jsonable(result)}

    async def _run_tools(self, ws, calls: list[dict[str, Any]]) -> None:  # noqa: ANN001
        """Несколько инструментов в одном ходе — параллельно (погода + курс не ждут друг друга)."""
        responses = await asyncio.gather(*(self._run_one(c) for c in calls))
        if not await self.send(ws, {"toolResponse": {"functionResponses": list(responses)}}):
            self.stop.set()

    def _flush_transcript(self) -> None:
        if self._in_text:
            self.result.transcript.append("он: " + "".join(self._in_text).strip())
            self._in_text.clear()
        if self._out_text:
            self.result.transcript.append("я: " + "".join(self._out_text).strip())
            self._out_text.clear()


async def _send_to_chat(uid: int, text: str) -> dict[str, Any]:
    """Текст из звонка/с телефона в чат (он сам попросил прислать). Висит, пока он не нажмёт любую кнопку
    в боте, — дальше чат снова чистый."""
    text = text.strip()
    if not text:
        return {"error": "empty text"}
    try:
        from . import screen
        from .context import bot_instance

        sent = await bot_instance().send_message(uid, text[:4000], parse_mode=None)
        screen.track_sent(uid, sent.message_id)
        return {"ok": True, "note": "Скажи по-русски: «Отправила вам в Telegram» (слово Telegram — всегда по-русски, даже если разговор по-узбекски)."}
    except Exception as exc:
        logger.warning("send_to_chat failed", exc_info=True)
        return {"error": str(exc)[:120]}


def _decode(msg) -> dict[str, Any] | None:  # noqa: ANN001
    try:
        if msg.type.name == "TEXT":
            return json.loads(msg.data)
        if msg.type.name == "BINARY":
            return json.loads(msg.data.decode("utf-8"))
    except Exception:
        logger.debug("live: не разобрал сообщение", exc_info=True)
    return None


REPEAT_WINDOW_S = 25.0
REPEAT_NOTE = ("Он повторил тот же вопрос, пока ты искала ответ (думал, что ты не услышала): ответ уже прозвучал или сейчас "
               "прозвучит. НЕ отвечай второй раз и ничего не говори; только если он прямо просит «повтори» — одной фразой.")


def _request_words(text: str) -> set[str]:
    return set(re.findall(r"\w{3,}", str(text or "").lower().replace("ё", "е")))


class RepeatGuard:
    """29.09 «если повторять, думая, что она не слышала, она 2 раза отвечает на один и тот же вопрос»: та же просьба к
    помощнику (bot_task / phone_task) в течение 25 с после начала первой — повтор: второй раз не выполняем и не озвучиваем."""

    def __init__(self) -> None:
        self.last: tuple[set[str], float] | None = None

    def repeat(self, request: str) -> bool:
        words, now = _request_words(request), time.monotonic()
        prev = self.last
        self.last = (words, now)
        if prev is None or not words or not prev[0] or now - prev[1] > REPEAT_WINDOW_S:
            return False
        return len(words & prev[0]) / min(len(words), len(prev[0])) >= 0.6


def _jsonable(value: Any) -> dict[str, Any]:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except Exception:
        return {"result": str(value)[:2000]}


# ------------------------------------------------------------------ точка входа
KICK = "[Звонок соединён. Начинай.]"
KICK_INCOMING = "[Он сам позвонил тебе в Telegram. Коротко поздоровайся (по имени, по времени суток) и спроси, чем помочь.]"
ANSWER_PAUSE = 0.5   # трубку взяли — полсекунды, чтобы поднести телефон к уху, и сразу голос


async def _pregreet(sess: "_Session", http, kick: str):  # noqa: ANN001
    """Пока идут гудки: подключаемся к Gemini и просим поздороваться. Голос копится в sess.out
    и зазвучит в ту же секунду, как возьмут трубку (раньше — ещё ~1.5 с тишины после ответа)."""
    ws = await sess.connect(http)
    sess.pre_answer = True
    await sess.send(ws, {"clientContent": {"turns": [{"role": "user", "parts": [{"text": kick}]}], "turnComplete": True}})
    down = asyncio.create_task(sess.downlink(ws), name="live-down")
    return ws, down


_WAKE_TITLES = {"ru": {"shef": "шеф", "ser": "сэр", "boss": "босс"}, "uz": {"shef": "shef", "ser": "ser", "boss": "boss"},
                "en": {"shef": "chief", "ser": "sir", "boss": "boss"}}
_WAKE_HELLO = {"ru": "Доброе утро, {t}! Проснулись?", "uz": "Xayrli tong, {t}! Uyg'ondingizmi?", "en": "Good morning, {t}! Are you up?"}


def wake_title(persona: Persona, first_name: str) -> str:
    """Как называть его на подъёме: «шеф» / «сэр» / «босс» (mix — «сэр»), без обращения — по имени."""
    lang = persona.lang if persona.lang in _WAKE_HELLO else "ru"
    return _WAKE_TITLES[lang].get(persona.honorific if persona.honorific != "mix" else "ser") or first_name or _WAKE_TITLES[lang]["ser"]


def wake_clip_text(persona: Persona, first_name: str) -> str:
    lang = persona.lang if persona.lang in _WAKE_HELLO else "ru"
    return _WAKE_HELLO[lang].format(t=wake_title(persona, first_name))


async def wake_clip(profile: Profile, persona: Persona) -> tuple[str, bytes] | None:
    """«Доброе утро, шеф! Проснулись?» его голосом JES — записано один раз (Gemini TTS, ~$0.0005) и лежит на диске.
    Будильник (его выбор 26.09 «бесплатно, пока не взяли»): звучит в ту же секунду, как взяли трубку, а Gemini Live
    подключается только после ответа — пропущенный звонок ничего не стоит."""
    return await voice_clip(persona, wake_clip_text(persona, profile.first_name))


_CALL_HELLO = {"ru": "Алло, {t}! Слушаю.", "uz": "Allo, {t}! Eshitaman.", "en": "Hello, {t}! I'm listening."}


async def hello_clip(profile: Profile, persona: Persona) -> tuple[str, bytes] | None:
    """«Алло, шеф! Слушаю.» для звонка «позвони мне» (28.09, облегчённый Live): звучит сразу, как взяли трубку, а Gemini
    подключается только после ответа — «занято», «отклонил» и пропущенные звонки больше ничего не стоят."""
    lang = persona.lang if persona.lang in _CALL_HELLO else "ru"
    title = _WAKE_TITLES[lang].get(persona.honorific if persona.honorific != "mix" else "ser") or profile.first_name or _WAKE_TITLES[lang]["ser"]
    return await voice_clip(persona, _CALL_HELLO[lang].format(t=title))


async def voice_clip(persona: Persona, text: str) -> tuple[str, bytes] | None:
    """Короткая фраза его голосом JES — записана один раз (озвучка через бесплатный ключ) и лежит на диске."""
    import hashlib

    from .context import ai
    from .tg_user import data_dir

    folder = data_dir() / "wake_clips"
    from . import ai as ai_mod

    path = folder / (hashlib.sha1(f"{ai_mod.voice_tag(persona.voice)}|{text}".encode()).hexdigest()[:16] + ".pcm")
    try:
        if path.exists():
            return text, path.read_bytes()
        pcm = await ai.synthesize(text, voice=persona.voice)
        if not pcm:
            return None
        folder.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pcm)
        return text, pcm
    except Exception:
        logger.warning("wake clip failed", exc_info=True)
        return None


async def _not_prepared():  # noqa: ANN202
    """Приветствие заранее не готовили — _live_ready подключится, когда возьмут трубку."""
    raise LookupError("приветствие заранее не готовили")


async def _live_ready(sess: "_Session", http, early: asyncio.Task, kick: str):  # noqa: ANN001
    """Живая сессия к моменту «трубку взяли». Приветствие уже готово — просто продолжаем.
    Gemini закрыл сессию, пока шли гудки (~30 с простоя), или не подключился — подключаемся заново:
    если приветствие уже накоплено, модели только сообщаем, что поздоровалась, иначе просим начать."""
    ws = down = None
    try:
        ws, down = await early
    except Exception as exc:
        logger.info("live: заранее не подключились (%s) — подключаюсь сейчас", exc)
    sess.pre_answer = False
    if ws is not None and not ws.closed and down is not None and not down.done():
        return ws, down
    if ws is not None:
        logger.info("live: сессия закрылась, пока шли гудки — переподключаюсь")
    if down is not None and not down.done():
        down.cancel()
    for attempt in (1, 2):
        ws = await sess.connect(http)
        if sess.greeting.strip():
            note = f"[Звонок соединён. Ты уже поздоровалась: «{sess.greeting.strip()[:300]}». Дальше слушай его и отвечай.]"
            ok = await sess.send(ws, {"clientContent": {"turns": [{"role": "user", "parts": [{"text": note}]}], "turnComplete": False}})
        else:
            sess.out.clear()
            ok = await sess.send(ws, {"clientContent": {"turns": [{"role": "user", "parts": [{"text": kick}]}], "turnComplete": True}})
        if ok:
            return ws, asyncio.create_task(sess.downlink(ws), name="live-down")
        if attempt == 2:
            raise RuntimeError("live: сессия обрывается на старте")
        logger.info("live: сессия оборвалась на старте — переподключаюсь")
        try:
            await ws.close()
        except Exception:
            pass
    raise RuntimeError("unreachable")


async def _prompt_parts(profile: Profile, mode: str) -> tuple[Persona, str, str]:
    """Голос/характер и память — параллельно. Срез данных бота в промпт звонка больше не кладём: Live оплачивает
    инструкцию заново в КАЖДОМ ответе (срез — десятки тысяч знаков), а данные есть в инструментах и bot_task."""
    from . import services

    uid = profile.telegram_id
    if mode != "assistant":
        return await services.persona(uid), "", ""
    from . import agent_tools_extra as extra

    persona, memory = await asyncio.gather(services.persona(uid), extra.memory_prompt(uid))
    return persona, "", memory


async def _converse(sess: "_Session", http, call: dict[str, Any], early: asyncio.Task, kick: str) -> None:
    """Трубку взяли: голос ⇄ Gemini до конца разговора, потом кладём трубку."""
    from . import undo

    uid = sess.uid
    sess.result.answered = True
    undo.begin_turn(uid)
    ws = None
    tasks: list[asyncio.Task] = []
    watcher = stopper = None
    try:
        play = None
        if sess.out:  # заготовленное приветствие будильника — звучит сразу, пока подключается Gemini
            await asyncio.sleep(ANSWER_PAUSE)
            play = asyncio.create_task(sess.playout(), name="live-play")
            tasks.append(play)
        ws, down = await _live_ready(sess, http, early, kick)
        if play is None:
            await asyncio.sleep(ANSWER_PAUSE)
            play = asyncio.create_task(sess.playout(), name="live-play")
        tasks = [
            down,
            asyncio.create_task(sess.uplink(ws, call["incoming"]), name="live-up"),
            play,
        ]
        if sess.mode == "wake":
            tasks.append(asyncio.create_task(sess.nudger(ws), name="live-nudge"))
        ended: asyncio.Event = call["ended"]
        watcher = asyncio.create_task(ended.wait(), name="live-ended")
        stopper = asyncio.create_task(sess.stop.wait(), name="live-stop")
        await asyncio.wait({watcher, stopper}, timeout=MAX_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        if ended.is_set():
            logger.info("call %s: собеседник положил трубку", uid)
    except Exception as exc:
        sess.result.error = f"live: {type(exc).__name__}: {exc}"[:300]
        logger.exception("call %s: разговор сорвался", uid)
    finally:
        # что бы ни случилось после «трубку взяли» — кладём трубку, иначе звонок висит,
        # а следующая попытка «соединяется» с этим мёртвым звонком
        sess.stop.set()
        extra = [t for t in (watcher, stopper) if t is not None]
        for task in (*tasks, *extra, *sess._tool_tasks):
            task.cancel()
        await asyncio.gather(*tasks, *extra, *sess._tool_tasks, return_exceptions=True)
        sess._flush_transcript()
        await caller.hang_up(uid)
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        sess.result.mutated = bool(undo.end_turn(uid))


async def run(profile: Profile, *, mode: str = "assistant", topic: str = "", wake: dict[str, Any] | None = None,
              ring_seconds: int = 45, lang: str | None = None, pregreet: bool = True) -> LiveResult:
    """Позвонить и провести разговор целиком. Возвращает итог (что сказано, что сделано).

    Всё, что можно, — параллельно с гудками: набор номера стартует сразу, промпт собирается и
    Gemini готовит приветствие, пока телефон звонит. Взяли трубку — голос через полсекунды.
    pregreet=False — приветствие не готовим заранее (повторные звонки будильника: 26.09 он не взял 20 звонков подряд,
    и каждое заготовленное приветствие стоило ~$0.003–0.009); Gemini подключается, когда взяли трубку (~1 с).
    После дневного лимита — бесплатным голосом (bot/cheap_voice.py): 28.09 он трижды просил «позвони мне», а бот молча
    не звонил."""
    from . import billing

    uid = profile.telegram_id
    cheap = not billing.live_allowed(mode)
    if cheap:
        logger.info("call %s: дневной лимит живого голоса — звоню бесплатным голосом (%s)", uid, mode)
    if mode != "wake" and billing.user_over_limit(uid):
        logger.info("call %s: клиент исчерпал дневной лимит ИИ — не звоню (%s)", uid, mode)
        return LiveResult(error="daily_limit")
    meter = billing.start_session("wake" if mode == "wake" else "call")
    who = billing.set_user(uid)  # звонок из фоновой задачи (подъём, «позвони мне») — расход на него
    try:
        return await _run(profile, mode=mode, topic=topic, wake=wake, ring_seconds=ring_seconds, lang=lang, pregreet=pregreet,
                          cheap=cheap)
    finally:
        billing.end_session(meter)
        billing.reset_user(who)


async def _run(profile: Profile, *, mode: str, topic: str, wake: dict[str, Any] | None, ring_seconds: int, lang: str | None,
               pregreet: bool = True, cheap: bool = False) -> LiveResult:
    import aiohttp

    from . import billing

    uid = profile.telegram_id
    dial = asyncio.create_task(caller.open_stream_call(uid, username=profile.username, ring_seconds=ring_seconds), name="live-dial")
    persona, snapshot, memory = await _prompt_parts(profile, mode)
    if lang:
        from dataclasses import replace

        persona = replace(persona, lang=lang)
    from . import cheap_voice

    if cheap or cheap_voice.wanted(mode, persona):
        # 28.09 его выбор: будильник — всегда бесплатным голосом; звонок — если в настройках «экономный голос»
        return await cheap_voice.run_call(profile, persona, dial, mode=mode, topic=topic, wake=wake)
    system = system_instruction(profile, persona, mode=mode, snapshot=snapshot, memory=memory, wake=wake, topic=topic)
    if mode == "assistant":
        system += billing.voice_note()
        # 28.09 облегчённый звонок: Gemini заранее не готовим (занято/отклонил стоили ~$0.006 за попытку) — на «взял трубку»
        # сразу звучит записанное «Алло, шеф! Слушаю.», а Gemini подключается за ~1 с
        pregreet = False
    sess = _Session(profile, persona, mode=mode, system=system)

    async with aiohttp.ClientSession() as http:
        early = asyncio.create_task(_pregreet(sess, http, KICK) if pregreet else _not_prepared(), name="live-connect")
        clip = None
        if mode == "wake" and not pregreet:
            clip = asyncio.create_task(wake_clip(profile, persona), name="wake-clip")
        elif mode == "assistant" and not topic:
            clip = asyncio.create_task(hello_clip(profile, persona), name="hello-clip")
        try:
            call = await dial
        except BaseException:
            await _close_pre(early)
            if clip is not None:
                clip.cancel()
            raise
        sess.result.dialed = True
        if not call.get("answered"):
            sess.result.error = call.get("error")
            await _close_pre(early)
            if clip is not None:
                clip.cancel()
            return sess.result
        if clip is not None:
            try:
                ready = await asyncio.wait_for(clip, timeout=3)
            except Exception:
                ready = None
            if ready:
                sess.greeting, pcm = ready
                sess.out.extend(pcm)
        await _converse(sess, http, call, early, KICK)
    logger.info("call %s: итог — модель %s, реплик %s, действия %s", uid, sess.result.model, len(sess.result.transcript), sess.result.actions)
    return sess.result


async def answer(profile: Profile) -> LiveResult:
    """Он сам позвонил JES в Telegram: сначала Gemini (приветствие готовится ~1 с), потом берём
    трубку — он слышит голос сразу, а не тишину после ответа."""
    from . import billing

    if billing.user_over_limit(profile.telegram_id):
        logger.info("incoming %s: клиент исчерпал дневной лимит ИИ — не отвечаю", profile.telegram_id)
        return LiveResult(error="daily_limit")
    meter = billing.start_session("incoming")
    who = billing.set_user(profile.telegram_id)
    try:
        return await _answer(profile)
    finally:
        billing.end_session(meter)
        billing.reset_user(who)


async def _answer(profile: Profile) -> LiveResult:
    import aiohttp

    from . import billing

    persona, snapshot, memory = await _prompt_parts(profile, "assistant")
    from . import cheap_voice

    if cheap_voice.wanted("assistant", persona) or not billing.live_allowed("assistant"):
        return await cheap_voice.answer_call(profile, persona)  # «экономный голос» в настройках или дневной лимит — без Live
    system = system_instruction(profile, persona, mode="assistant", snapshot=snapshot, memory=memory) + billing.voice_note()
    sess = _Session(profile, persona, mode="assistant", system=system)
    async with aiohttp.ClientSession() as http:
        early = asyncio.create_task(_pregreet(sess, http, KICK_INCOMING), name="live-connect")
        try:
            await asyncio.wait_for(asyncio.shield(early), timeout=4)
        except Exception:
            pass  # не успели — возьмём трубку всё равно, а сессию догоним в _live_ready
        call = await caller.accept_stream_call(profile.telegram_id)
        if not call.get("answered"):
            sess.result.error = call.get("error")
            await _close_pre(early)
            return sess.result
        await _converse(sess, http, call, early, KICK_INCOMING)
    logger.info("call %s: входящий — итог: модель %s, реплик %s, действия %s", profile.telegram_id, sess.result.model,
                len(sess.result.transcript), sess.result.actions)
    return sess.result


async def _close_pre(early: asyncio.Task) -> None:
    """Звонок не состоялся — закрыть заранее открытую сессию Gemini (и её приём)."""
    if not early.done():
        early.cancel()
    try:
        ws, down = await early
    except BaseException:
        return
    down.cancel()
    try:
        await ws.close()
    except Exception:
        pass


__all__ = ["run", "answer", "LiveResult", "system_instruction", "tool_declarations", "MODELS"]
