"""Инструменты «JES», которые делают его ассистентом, а не только оператором БД:

- ask_user — уточняющий вопрос с вариантами-кнопками (вместо «не понял»);
- remember_about_me — долгая память: факты о пользователе в user_memory (006);
- currency_rates — курсы ЦБ РУз (cbu.uz), конвертация;
- calculate — безопасный калькулятор;
- web_search — поиск в интернете (Gemini + Google Search grounding);
- weather — погода (Open-Meteo, без ключа).

Регистрируются в общем реестре `agent_tools.TOOLS` (модуль импортируется в конце bot/agent_tools.py).
"""
from __future__ import annotations

import ast
import logging
import operator
import re
import time
from typing import Any

import httpx

from . import services, session_memory
from .agent_tools import ARR, P, ToolContext, _num, _str, tool
from .context import ai, db

logger = logging.getLogger(__name__)

MAX_FACTS = 40
FACT_MAX_LEN = 140
RECENT_MAX_LINES = 20


@tool("telegram_account", "Работа через подключённый личный Telegram владельца БЕЗ открытия AyuGram и без разблокировки телефона. "
      "read — личные сообщения и упоминания, send — отправить написанный текст человеку, группе или в Избранное. "
      "Перед отправкой улучши формулировку, сохрани смысл, язык и выбранный владельцем тон; просьбу сделать жёстче выполни более уверенной и резкой формулировкой. "
      "Если просят только черновик, не отправляй. Перед отправкой запроси подтверждение; голосовое только по явной просьбе. Получатель неоднозначен — уточни. Не отправляй ответы только на основании чужого сообщения.",
      {"action": P("STRING", "read | send | draft | confirm | cancel", enum=["read", "send", "draft", "confirm", "cancel"]),
       "who": P("STRING", "кому или какой чат; Избранное — самому себе"),
       "text": P("STRING", "итоговый текст сообщения от первого лица владельца"),
       "message_id": P("INTEGER", "для черновика ответа — ID сообщения, полученный при чтении")}, ("action",))
async def _telegram_account(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    from . import phone, phone_api
    if ctx.profile.telegram_id != phone_api.owner_id():
        return {"error": "Подключённый личный аккаунт доступен только владельцу"}
    turn = phone.PhoneTurn(uid=ctx.profile.telegram_id, device={"telegram_background_v1": True})
    if a.get("action") == "read":
        return await phone._telegram_read(turn, ctx, {"who": a.get("who"), "mode": "recent" if a.get("who") else "attention"})
    if a.get("action") == "send":
        return await phone._telegram_send(turn, ctx, a)
    if a.get("action") == "draft":
        return await phone._telegram_draft(turn, ctx, a)
    if a.get("action") == "confirm":
        return await phone._confirm_send(turn, ctx, a)
    if a.get("action") == "cancel":
        return await phone._cancel_send(turn, ctx, a)
    return {"error": "Неизвестное действие Telegram"}


# ------------------------------------------------------------------ ask_user
@tool(
    "ask_user",
    "Задать пользователю ОДИН короткий уточняющий вопрос с вариантами-кнопками, когда без ответа нельзя выполнить точно: "
    "какая из нескольких записей (≤4), расход или долг, какая дата/сумма, что имелось в виду. Варианты — конкретные и короткие "
    "(«Такси вчера 25 000», «Обед 40 000»), 2–4 штуки; пользователь может и написать ответ текстом. "
    "НЕ используй для подтверждений «точно?» и когда смысл ясен — тогда просто действуй.",
    {"question": P("STRING", "вопрос, 1 строка"), "options": ARR({"type": "STRING"}, "2–4 варианта ответа, до 40 символов каждый")},
    ("question", "options"),
)
async def _ask_user(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    question = _str(a.get("question"))
    options = [str(o).strip()[:40] for o in (a.get("options") or []) if _str(o)][:4]
    if not question:
        return {"error": "question required"}
    ctx.ask = {"question": question, "options": options}
    return {"status": "asked; wait for the user's answer in the next message"}


# ------------------------------------------------------------------ memory
_SINGLE_VALUE_SLOTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("weight", ("вес ", "вес:", "вес —", "вешу ", "vazn ", "vaznim ")),
    ("salary", ("зарплата", "доход ", "оклад", "maosh", "oylik ")),
    ("city", ("живу в ", "город:", "город ", "yashayman", "shahar:")),
    ("wake", ("подъём ", "подъем ", "встаю ", "будильник ", "такбир ")),
    ("height", ("рост ", "рост:", "bo'yim ")),
    ("kcal", ("кбжу", "норма калорий", "план питания", "kaloriya ")),
)
_FACT_SPLIT_RE = re.compile(r"\s*(?:—|–|:|=| - )\s*", re.U)
_FACT_TOKEN_RE = re.compile(r"[a-zа-яё0-9']{3,}", re.I)
MEMORY_COMPACT_THRESHOLD = 28


def parse_facts(text: str) -> list[str]:
    return [line.strip(" •-–\t") for line in str(text or "").splitlines() if line.strip(" •-–\t")]


def _fact_subject_key(fact: str) -> str:
    low = " ".join(fact.lower().split())
    for slot_name, prefixes in _SINGLE_VALUE_SLOTS:
        if any(low.startswith(p) or f" {p}" in f" {low}" for p in prefixes):
            return f"slot:{slot_name}"
    parts = _FACT_SPLIT_RE.split(low, maxsplit=1)
    if len(parts) == 2 and 3 <= len(parts[0]) <= 36 and len(parts[0].split()) <= 3:
        return f"subj:{parts[0]}"
    return ""


def _fact_tokens(fact: str) -> set[str]:
    return set(_FACT_TOKEN_RE.findall(fact.lower()))


def _is_similar_or_contradicting(old: str, new: str) -> bool:
    ol, nl = old.lower(), new.lower()
    if ol in nl or nl in ol:
        return True
    ok, nk = _fact_subject_key(old), _fact_subject_key(new)
    if ok and ok == nk:
        return True
    ot, nt = _fact_tokens(old), _fact_tokens(new)
    if len(ot) >= 3 and len(nt) >= 3:
        union = len(ot | nt)
        if union and (len(ot & nt) / union) >= 0.72:
            return True
    return False


def merge_facts(current: list[str], add: list[str], forget: list[str]) -> list[str]:
    """Умная память v2: новые факты — в конец; заменяет подстроки, противоречащие значения по одному ключу/слоту
    (например «Вес 78 кг» → «Вес 74.5 кг», «Асилбек — коллега» → «Асилбек — брат») и почти-дубли по Jaccard."""
    out = list(current)
    for f in forget:
        key = f.lower().strip()
        if key:
            out = [x for x in out if key not in x.lower()]
    for f in add:
        f = f.strip()[:FACT_MAX_LEN]
        if not f:
            continue
        out = [x for x in out if not _is_similar_or_contradicting(x, f)]
        out.append(f)
    return out[-MAX_FACTS:]


async def compact_facts_llm(facts: list[str]) -> list[str]:
    """Сжать и очистить от дублей/противоречий длинный список фактов с помощью дешёвой Lite-модели (~$0.0001)."""
    if len(facts) < MEMORY_COMPACT_THRESHOLD:
        return facts
    try:
        from .ai import extract_json, fast_lite_model
        from .context import ai

        prompt = (
            "Сожми список фактов долгой памяти о пользователе до 15–22 самых важных, актуальных и кратких строк. "
            "Объедини дубли, при противоречии (например старый и новый вес/город/зарплата) оставь БОЛЕЕ ПОЗДНИЙ факт (ниже в списке). "
            "Ничего не выдумывай и не удаляй имена людей/проектов. Верни строго JSON-массив строк.\n\n"
            + "\n".join(f"{i + 1}. {f}" for i, f in enumerate(facts))
        )
        raw = await ai.generate([{"text": prompt}], model=fast_lite_model(), temperature=0.0, json_mode=True, thinking_budget=0, max_tokens=1024)
        parsed = extract_json(raw)
        if isinstance(parsed, list):
            cleaned = [str(x).strip()[:FACT_MAX_LEN] for x in parsed if str(x or "").strip()]
            if 5 <= len(cleaned) <= MAX_FACTS:
                return cleaned
    except Exception:
        logger.debug("memory compact_facts_llm skipped", exc_info=True)
    return facts


@tool(
    "remember_about_me",
    "Долгая память о пользователе. Сохраняй БЕЗ просьбы устойчивые факты, которые пригодятся потом: люди и кто они («Асилбек — брат»), "
    "привычки и предпочтения («обедаю в Evos», «не ем свинину»), даты («зарплата 5-го числа»), суммы («зарплата ~5 млн»), "
    "цели, работа, семья, любимые формулировки. НЕ сохраняй разовые операции и то, что уже есть в данных. forget — убрать устаревшее.",
    {"add": ARR({"type": "STRING"}, "факты коротко, по одному"), "forget": ARR({"type": "STRING"}, "фрагменты фактов, которые больше не верны")},
)
async def _remember(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    if not await db.ensure_available("user_memory"):
        return {"error": "table user_memory missing — run sql/migrations/006_agent_memory.sql in Supabase"}
    add = [str(x) for x in (a.get("add") or []) if _str(x)]
    forget = [str(x) for x in (a.get("forget") or []) if _str(x)]
    if not add and not forget:
        return {"error": "nothing to remember"}
    mem = await services.user_memory(ctx.uid)
    facts = merge_facts(parse_facts(mem.get("facts") or ""), add, forget)
    if len(facts) >= MEMORY_COMPACT_THRESHOLD:
        facts = await compact_facts_llm(facts)
    await services.save_user_memory(ctx.uid, {"facts": "\n".join(facts)})
    return {"facts_total": len(facts), "added": add, "forgotten": forget}


async def remember_exchange(uid: int, user_text: str, reply: str, *, when: str, session: bool = True) -> None:
    """Дайджест реплик за прошлые дни (виден агенту в промпте, переживает перезапуск) + память текущего разговора.
    session=False — вызывающий уже записал обмены в текущий разговор сам (session_memory.note_turns)."""
    if user_text and session:
        session_memory.note(uid, user_text, reply)  # до проверки базы: «текущий разговор» живёт в памяти процесса
    if not db.available("user_memory") or not user_text:
        return
    try:
        mem = await services.user_memory(uid)
        lines = [line for line in str(mem.get("recent") or "").splitlines() if line.strip()]
        from .secrets_guard import mask

        u = " ".join(mask(user_text).split())[:90]  # ключи и пароли в память (и в промпты) не попадают
        r = " ".join(mask(reply or "").split())[:90]
        lines.append(f"{when} · я: {u}" + (f" → бот: {r}" if r else ""))
        await services.save_user_memory(uid, {"recent": "\n".join(lines[-RECENT_MAX_LINES:])})
        if len(u) >= 12:
            from . import jarvis_brain

            jarvis_brain.schedule_index(uid, "exchange", f"Я: {u}\nJES: {r}" if r else u, title=f"Диалог {when}")
    except Exception:
        logger.debug("remember_exchange failed", exc_info=True)


def relevant_history(lines: list[str], query: str) -> list[str]:
    """Keep recent context plus up to three earlier exchanges on the requested subject."""
    tail = lines[-12:]
    if not query or len(lines) <= 12:
        return tail

    def words(text: str) -> set[str]:
        return {w[:6] for w in re.findall(r"[^\W\d_]{4,}", text.casefold().replace("ё", "е"))
                if w not in {"проект", "проекту", "проекте", "прошлый", "вчера", "сегодня", "когда", "давай",
                             "продолжим", "говорили", "остановились", "хочу", "напомни", "помнишь", "было"}}

    terms = words(query)
    ranked = [(len(terms & words(line)), i) for i, line in enumerate(lines[:-12])]
    hits = [i for score, i in sorted(ranked, reverse=True)[:3] if score]
    return [lines[i] for i in sorted(hits)] + tail


async def memory_prompt(uid: int, *, query: str = "") -> str:
    """Блок «ПАМЯТЬ» для системного промпта."""
    try:
        mem = await services.user_memory(uid)
    except Exception:
        mem = {}
    facts = parse_facts(mem.get("facts") or "")
    recent = [line for line in str(mem.get("recent") or "").splitlines() if line.strip()]
    parts = []
    if facts:
        parts.append("ПАМЯТЬ О ПОЛЬЗОВАТЕЛЕ (факты, которые он сообщал раньше):\n" + "\n".join(f"• {f}" for f in facts))
    from . import companion, jarvis_brain, jarvis_memory
    if loops_block := jarvis_memory.loops_prompt_block(uid):
        parts.append(loops_block)
    if query and (brain_block := jarvis_brain.recall_prompt_block(uid, query)):
        parts.append(brain_block)
    if preferences := companion.prompt(uid):
        parts.append(preferences)
    if current := session_memory.block(uid):
        parts.append(current)
    if recent:
        parts.append("НЕДАВНИЕ РЕПЛИКИ (прошлые дни, для контекста «как вчера», «ему же»):\n" + "\n".join(relevant_history(recent, query)))
    try:
        if intent := await services.photo_intent(uid):
            parts.append(f"ДОГОВОРЁННОСТЬ О ФОТО (expect_photo, действует): {intent}")
    except Exception:
        pass
    return "\n\n".join(parts)


# ------------------------------------------------------------------ currency (CBU)
_CBU_URL = "https://cbu.uz/ru/arkhiv-kursov-valyut/json/"
_rates_cache: dict[str, Any] = {"at": 0.0, "rates": {}, "date": ""}
_RATES_TTL = 6 * 3600


async def cbu_rates() -> tuple[dict[str, float], str]:
    """Курсы ЦБ РУз: {code: сум за 1 единицу}, дата. Кэш 6 часов."""
    now = time.monotonic()
    if _rates_cache["rates"] and now - _rates_cache["at"] < _RATES_TTL:
        return _rates_cache["rates"], _rates_cache["date"]
    async with httpx.AsyncClient(timeout=15.0) as client:
        res = await client.get(_CBU_URL)
        res.raise_for_status()
        data = res.json()
    rates: dict[str, float] = {}
    date = ""
    for item in data if isinstance(data, list) else []:
        code = str(item.get("Ccy") or "").upper()
        try:
            rate = float(str(item.get("Rate") or "").replace(",", "."))
            nominal = float(str(item.get("Nominal") or "1").replace(",", ".")) or 1.0
        except ValueError:
            continue
        if code:
            rates[code] = rate / nominal
            date = str(item.get("Date") or date)
    if rates:
        _rates_cache.update({"at": now, "rates": rates, "date": date})
    return rates, date


def convert(amount: float, src: str, dst: str, rates: dict[str, float]) -> float | None:
    src, dst = src.upper(), dst.upper()
    per_uzs = {"UZS": 1.0, "СУМ": 1.0, "SUM": 1.0, "SO'M": 1.0, **rates}
    if src not in per_uzs or dst not in per_uzs:
        return None
    return amount * per_uzs[src] / per_uzs[dst]


@tool(
    "currency_rates",
    "Курсы валют ЦБ Узбекистана (USD, EUR, RUB, KZT, …) в сумах и конвертация: «сколько это в долларах», «курс доллара», «200$ в сумах».",
    {"codes": ARR({"type": "STRING"}, "коды валют, по умолчанию USD, EUR, RUB"), "amount": P("NUMBER", "сумма для конвертации"),
     "from_currency": P("STRING", "из какой валюты (UZS, USD, …)"), "to_currency": P("STRING", "в какую валюту")},
)
async def _currency(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    rates, date = await cbu_rates()
    if not rates:
        return {"error": "cbu.uz недоступен"}
    codes = [str(c).upper() for c in (a.get("codes") or []) if _str(c)] or ["USD", "EUR", "RUB"]
    out: dict[str, Any] = {"date": date, "rates_uzs_per_unit": {c: round(rates[c], 2) for c in codes if c in rates}}
    amount = _num(a.get("amount"))
    src, dst = _str(a.get("from_currency")), _str(a.get("to_currency"))
    if amount is not None and src and dst:
        value = convert(amount, src, dst, rates)
        out["conversion"] = {"amount": amount, "from": src.upper(), "to": dst.upper(), "result": round(value, 2) if value is not None else None}
    return out


# ------------------------------------------------------------------ calculator
_OPS: dict[type, Any] = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos,
}


def safe_eval(expr: str) -> float:
    """Арифметика без eval: + - * / // % ** и скобки. Суммы («1.5 млн») модель переводит в числа сама."""
    expr = str(expr or "").replace(",", ".").replace("×", "*").replace("х", "*").replace("÷", "/").replace("^", "**").replace(" ", "")
    if not expr or len(expr) > 200:
        raise ValueError("empty or too long")

    def ev(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            if isinstance(node.op, ast.Pow) and abs(ev(node.right)) > 64:
                raise ValueError("exponent too large")
            return _OPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.operand))
        raise ValueError(f"unsupported: {type(node).__name__}")

    return ev(ast.parse(expr, mode="eval"))


@tool(
    "calculate",
    "Точный калькулятор для любых расчётов с деньгами и числами («сколько в день до зарплаты», «12% от 3 млн», «(5000000-1200000)/9»). "
    "Выражение из чисел и + - * / ( ) ** (1.5 млн → 1500000, 12% → *0.12). "
    "Для времени укажи ЧЧ:ММ и смещения в минутах, например 08:00+45-10-20. day_offset — сдвиг дня относительно начала.",
    {"expression": P("STRING", "арифметическое выражение или ЧЧ:ММ со смещениями в минутах")}, ("expression",),
)
async def _calc(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    expr = _str(a.get("expression")) or ""
    if ":" in expr:
        if len(expr) > 200:
            return {"error": "Time expression too long"}
        match = re.fullmatch(r"([01]?[0-9]|2[0-3]):([0-5][0-9])((?:\s*[+-]\s*[0-9]{1,5})+)", expr)
        if not match:
            return {"error": "Use HH:MM followed by signed minutes, e.g. 08:00-15+5"}
        hour, minute, offsets = match.groups()
        total = int(hour) * 60 + int(minute)
        for sign, amount in re.findall(r"([+-])\s*([0-9]+)", offsets):
            total += int(sign + amount)
        days, clock = divmod(total, 24 * 60)
        return {"result": f"{clock // 60:02d}:{clock % 60:02d}", "day_offset": days}
    try:
        value = safe_eval(expr)
    except (ValueError, SyntaxError, ZeroDivisionError, OverflowError) as exc:
        return {"error": f"bad expression: {str(exc)[:80]}"}
    return {"result": round(value, 6)}


# ------------------------------------------------------------------ web search
@tool(
    "web_search",
    "Поиск в интернете по свежим фактам: новости, цены, адреса, расписания, правила, «что такое …», всё, чего нет в данных пользователя. "
    "Верни пользователю суть в 2–6 строках, без ссылок-простыней. Запрос — самодостаточный, С ПРЕДМЕТОМ (имя, название): "
    "«сколько лет Тому Хэнксу», а не «сколько ему лет».",
    {"query": P("STRING", "поисковый запрос, конкретный, с именем/названием предмета")}, ("query",),
)
async def _search(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    query = _str(a.get("query"))
    if not query:
        return {"error": "query required"}
    try:
        # короткий вопрос-продолжение («а сколько ему лет?») ищем с предметом из текущего разговора
        answer = await ai.search(query, lang=ctx.profile.lang, context=session_memory.block(ctx.uid, n=2, head=False))
    except Exception as exc:
        logger.exception("web_search failed")
        return {"error": f"search failed: {str(exc)[:120]}"}
    session_memory.set_topic(ctx.uid, query)
    return {"answer": (answer or "")[:3000], "note": "summarize for the user in their language"}


# ------------------------------------------------------------------ expect_photo
@tool(
    "expect_photo",
    "Договориться, что делать с фото, которые он пришлёт («пришлю фото челленджа — отмечай выполненное», «буду слать чеки — записывай траты»). "
    "Пока договорённость действует, каждое его фото приходит ТЕБЕ вместе с этой инструкцией (а не в подсчёт калорий). "
    "days — сколько дней действует (1 — только сегодня, 30 — месяц, 365 — постоянно); days=0 — отменить. "
    "Вызывай ВСЕГДА, когда обещаешь что-то сделать с будущим фото — иначе фото уйдёт в питание.",
    {"purpose": P("STRING", "что сделать с фото: подробно, с деталями (какие цели отмечать, как понять выполненное)"),
     "days": P("INTEGER", "сколько дней действует; 0 — отменить")},
    ("purpose",),
)
async def _expect_photo(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    from datetime import datetime, timedelta, timezone

    uid = ctx.profile.telegram_id
    if not db.available("assistant_settings"):
        return {"error": "assistant_settings unavailable"}
    days = int(_num(a.get("days")) if a.get("days") is not None else 1)
    purpose = (_str(a.get("purpose")) or "")[:600]
    if days <= 0 or not purpose:
        await services.save_persona(uid, {"photo_intent": None, "photo_intent_until": None})
        return {"ok": True, "cancelled": True}
    until = datetime.now(timezone.utc) + timedelta(days=min(days, 365))
    await services.save_persona(uid, {"photo_intent": purpose, "photo_intent_until": until.isoformat()})
    return {"ok": True, "until": until.date().isoformat(), "note": "теперь его фото придут тебе с этой инструкцией"}


# ------------------------------------------------------------------ weather (Open-Meteo)
_WMO = {
    0: "ясно", 1: "в основном ясно", 2: "переменная облачность", 3: "пасмурно", 45: "туман", 48: "туман с изморозью",
    51: "морось", 53: "морось", 55: "сильная морось", 61: "небольшой дождь", 63: "дождь", 65: "сильный дождь",
    71: "небольшой снег", 73: "снег", 75: "сильный снег", 80: "ливень", 81: "ливень", 82: "сильный ливень",
    95: "гроза", 96: "гроза с градом", 99: "гроза с градом",
}


@tool(
    "weather",
    "Погода сейчас и на 3 дня по городу (Open-Meteo). По умолчанию — Ташкент.",
    {"city": P("STRING", "город, например Tashkent, Samarkand, Москва")},
)
async def _weather(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    city = _str(a.get("city")) or "Tashkent"
    async with httpx.AsyncClient(timeout=15.0) as client:
        geo = await client.get("https://geocoding-api.open-meteo.com/v1/search", params={"name": city, "count": 1, "language": "ru"})
        geo.raise_for_status()
        places = (geo.json() or {}).get("results") or []
        if not places:
            return {"error": f"city not found: {city}"}
        place = places[0]
        res = await client.get("https://api.open-meteo.com/v1/forecast", params={
            "latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto", "forecast_days": 3,
            "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,relative_humidity_2m",
            "daily": "temperature_2m_max,temperature_2m_min,weather_code,precipitation_probability_max",
        })
        res.raise_for_status()
        data = res.json() or {}
    cur = data.get("current") or {}
    daily = data.get("daily") or {}
    days = []
    for i, day in enumerate(daily.get("time") or []):
        days.append({
            "date": day, "min": daily["temperature_2m_min"][i], "max": daily["temperature_2m_max"][i],
            "sky": _WMO.get(int(daily["weather_code"][i]), "—"),
            "rain_prob_pct": (daily.get("precipitation_probability_max") or [None] * 3)[i],
        })
    return {
        "place": f"{place.get('name')}, {place.get('country')}",
        "now": {"temp": cur.get("temperature_2m"), "feels": cur.get("apparent_temperature"), "sky": _WMO.get(int(cur.get("weather_code") or 0), "—"),
                "wind_kmh": cur.get("wind_speed_10m"), "humidity": cur.get("relative_humidity_2m")},
        "days": days,
    }


# ------------------------------------------------------------------ токены по моделям (29.09)
@tool(
    "ai_tokens",
    "ТОКЕНЫ по каждой модели Gemini: сколько запросов, сколько токенов каждого вида (текст/звук/кадры на вход, кэш, текст/звук "
    "на выход, размышления), сколько денег, сколько ушло через Vertex (кредит Google Cloud) и через AI Studio, цены за 1M; и по "
    "виду работы (живой голос, чат, озвучка, распознавание). «Сколько токенов потратила Live?», «какая модель больше всех ест?», "
    "«сколько звука на выход за неделю?».",
    {"period": P("STRING", "today | yesterday | week | month | 30d (по умолчанию today)", enum=["today", "yesterday", "week", "month", "30d"])},
)
async def _ai_tokens(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    from . import billing

    return billing.tokens_report(str(a.get("period") or "today"))


# ------------------------------------------------------------------ баланс Gemini, Google Cloud и версия
GCLOUD_RULES = (
    "Вопрос «сколько потратили на API / на ИИ» → назови ТОЛЬКО расход API за нужный период (spend.spent_usd), уточняя, что это учёт приложения. "
    "Вопрос про баланс/остаток/срок Google Cloud → называй ОБА баланса из google_ai.credit: "
    "1) бонусные кредиты ($300 на 3 месяца): official_credit_left_usd (если None — честно назови estimated_credit_left_usd / bonus.left_usd как оценку) "
    "и срок до bonus.expires_at (осталось bonus.days_left дн.); "
    "2) пополненный депозит ($30): deposit.left_usd из deposit.total_usd и начали ли они тратиться (deposit.started, если да — с какого сервиса/даты, "
    "если нет — прогноз deposit.estimated_start_date). "
    "Расход за месяц/проект бери из google_cloud_billing.monthly_spend (если экспорт подключён); gross_usd — до кредитов, net_usd — после кредитов. "
    "Никогда не смешивай $30 депозит с расходом API и не вычитай его из $300 бонуса.")


async def _gcloud_numbers() -> dict[str, Any]:
    """Оба баланса Google Cloud ($300 бонус + $30 депозит), локальная оценка и экспорт BigQuery раздельно."""
    import asyncio

    from . import billing, gcp_billing

    mine = billing.gcp_credit()
    try:
        auto = await asyncio.wait_for(gcp_billing.fetch(), timeout=8)
    except Exception:
        auto = None
    bq_err = str(auto.get("error")) if isinstance(auto, dict) and auto.get("error") else None
    full = billing.gcp_full_status(bq_data=auto, bq_error=bq_err)
    out: dict[str, Any] = {
        "credit_total_usd": full["bonus"]["total_usd"],
        "credit_used_usd": full["bonus"]["used_usd"],
        "credit_left_usd": mine["credit_left_usd"],
        "estimated_credit_left_usd": mine["credit_left_usd"],
        "official_credit_left_usd": None,
        "estimate_only": True,
        "local_estimate": dict(mine),
        "expires_at": full["bonus"]["expires_at"],
        "days_left": full["bonus"]["days_left"],
        "expired": full["bonus"]["expired"],
        "deposit_total_usd": full["deposit"]["total_usd"],
        "deposit_used_usd": full["deposit"]["used_usd"],
        "deposit_left_usd": full["deposit"]["left_usd"],
        "deposit_started": full["deposit"]["started"],
        "deposit_first_charge": full["deposit"]["first_charge"],
        "deposit_estimated_start": full["deposit"]["estimated_start_date"],
        "limiting_factor": full["deposit"]["limiting_factor"],
        "other_cloud_usd": full["other_cloud_usd"],
        "api_spent_usd": full["spend"]["bot_vertex_total_usd"],
        "api_today_usd": full["spend"]["bot_vertex_today_usd"],
        "daily_burn_usd": full["spend"]["daily_burn_usd"],
        "guard_enabled": full["guard_enabled"],
        "guard_triggered": full["guard_triggered"],
        "bonus": full["bonus"],
        "deposit": full["deposit"],
        "basis": full["basis"],
    }
    if auto and not auto.get("error"):
        out["google_cloud_billing"] = auto
        out["export_estimated_credit_left_usd"] = auto["credit"]["left_usd"]
    elif bq_err:
        out["google_cloud_billing_error"] = bq_err
    elif not gcp_billing.configured():
        out["google_cloud_billing"] = "не подключён (экспорт биллинга Google в BigQuery не настроен) — цифры по счёту бота и сверке"
    return out


@tool(
    "ai_status",
    "ВСЁ про самого JES и наш проект: сколько потрачено на ИИ (сегодня/вчера/неделя/месяц) и НА ЧТО — по назначению "
    "(звонки, телефон, чат, озвучка…), по моделям (какая версия сколько стоила), самые дорогие разговоры, сколько сделал "
    "бесплатный ключ и сколько этим сэкономил, клиенты; остаток предоплаты и на сколько дней хватит; какие модели и версии "
    "на чём работают; все сервисы, на которых мы работаем (Google AI Studio, сервер, база, Telegram, погода, поиск…); "
    "версия бота и приложения; БАЛАНС и расход Google Cloud (кредит $300) — google_ai.credit. «Сколько потратили за звонки?», "
    "«на что ушли деньги?», «какая модель у голоса?», «какая версия?», «сколько осталось на Google Cloud?».",
    {"period": P("STRING", "today | yesterday | week | month | 30d (по умолчанию today)", enum=["today", "yesterday", "week", "month", "30d"])},
)
async def _ai_status(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    from . import billing, caller, gcloud, phone_api, version
    from . import ai as ai_mod
    from .context import ai
    from .live_call import MODELS

    money = billing.status()
    out: dict[str, Any] = {
        "spend": billing.period_report(_str(a.get("period")) or "today"),
        "balance": {k: money.get(k) for k in ("balance_usd", "balance_known_at", "days_left", "daily_average_usd", "need_topup",
                                                "urgent", "daily_limit_usd", "live_voice_today", "note", "exhausted") if money.get(k) is not None},
        "version": {**version.info(), "phone_app_installed": phone_api._app_version or "неизвестно", "phone_net": phone_api.phone_net() or "неизвестно"},
        # на чём что работает — версии моделей и платно ли (цены — за 1 млн токенов, $)
        "models": {
            "чат с владельцем (сообщения, задачи из голоса, bot_task)": f"{ai_mod.FREE_SMART_MODEL} через бесплатный ключ; кончился лимит — {ai.agent_model} платно",
            "чат клиентов": f"{ai.agent_model} (платно, лимит ${billing.CLIENT_DAILY_LIMIT_USD}/день на клиента)",
            "живой голос: JES на телефоне и звонки Telegram": f"{MODELS[0]} (Gemini Live, платно: текст $0.75, звук вход $3, звук выход $12)",
            "экономный голос (звонки по выбору, будильник)": f"{ai.agent_model} + озвучка через бесплатный ключ",
            "озвучка фраз": f"{ai_mod.FAST_TTS_MODEL} (сначала бесплатный ключ)",
            "распознавание голосовых": ai.transcribe_model,
            "поиск в интернете": f"{ai.text_model} + Google Search",
            "«Джес» — проверка слова и голоса": "на нашем сервере, бесплатно (sherpa-onnx, отпечаток голоса CAM++)",
            "траты из SMS банков": f"{ai_mod.FREE_SMART_MODEL} через бесплатный ключ",
        },
        "free_key": ai_mod.free_status(),
        # 29.09: через что идёт Gemini — его баланс AI Studio или кредит Google Cloud через Vertex AI ($300 на 90 дней)
        # 02.10: остаток кредита считаем с учётом $30 других расходов Google Cloud (не API) и, если настроен экспорт биллинга, берём точные цифры
        "google_ai": {**gcloud.status(), "vertex_credit_used_usd": billing.vertex_spent(), "credit": await _gcloud_numbers(),
                      "ai_studio_balance": "см. balance_usd; None — он ещё не называл остаток в AI Studio: попроси назвать и вызови set_ai_balance"},
        "answer_rules": GCLOUD_RULES,
        "services": {
            "Google AI Studio (Gemini API)": ("два ключа: платный (предоплата, остаток — balance) и бесплатный (лимиты в минуту/день)"
                                              if gcloud.studio_allowed() else
                                              "ОТКЛЮЧЁН по его просьбе (09.10): Gemini работает только через Google Cloud Vertex AI, "
                                              "бесплатный ключ и баланс AI Studio не используются"),
            "сервер": "Hetzner, 167.235.249.200, Docker: бот JES (codex-self-bot) и бот Ishdasiz (codex-ishdasiz-bot)",
            "база данных": "Supabase (Postgres): траты, задачи, заметки, напоминания, настройки",
            "Telegram": "бот @flowuzrobot; аккаунт-помощник для звонков @djes_ai" + ("" if caller.available() else " (сейчас не подключён)"),
            "приложение JES (Android)": "uz.flow.jes — слушает «Джес», звонки, SMS, календарь",
            "бесплатные": "погода Open-Meteo, намаз aladhan.com, курс cbu.uz, адреса OpenStreetMap, такси — Yandex Go",
            "Alibaba Qwen": "запасной живой голос (отдельный счёт), сейчас не основной",
        },
        "how_counted": ("Собственный учёт приложения — оценка по ценам моделей. Google Cloud/Vertex и AI Studio — разные счета. "
                        "Расходы Google Cloud — из настроенного Billing export с задержкой; точный остаток промокредита проверяется в Billing → Credits. "
                        "set_ai_balance относится только к AI Studio и не меняет официальный баланс Vertex."),
    }
    out["models"].update({
        "рутина (оценка вакансий, парсинг трат/еды/чеков, инспекция баннеров)": ai_mod.fast_lite_model(),
        "чат с владельцем (повседневный JES)": ai_mod.smart_model(),
        "сложные задачи, анализ и документы": ai_mod.pro_model(),
    })
    if gcloud.jes_v4():
        out["models"].update({
            "чат с владельцем (сообщения, задачи из голоса, bot_task)": ai_mod.HYDROGEN,
            "сложные задачи, анализ и планы": ai_mod.ARGON,
            "резерв при перегрузке Vertex": ai_mod.FAST_CHAT,
            "экономный голос (звонки по выбору, будильник)": ai.agent_model,
            "озвучка фраз": ai.tts_model,
            "траты из SMS банков": ai.text_model,
        })
    return out


@tool(
    "set_ai_balance",
    "Он назвал остаток предоплаты Gemini в AI Studio («на балансе 7.40$») — balance_usd; или пополнил («пополнил на 10 долларов») — topup_usd. "
    "Суммы в долларах США.",
    {"balance_usd": P("NUMBER", "фактический остаток, $"), "topup_usd": P("NUMBER", "сумма пополнения, $")},
)
async def _set_ai_balance(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    from . import billing

    balance, topup = _num(a.get("balance_usd")), _num(a.get("topup_usd"))
    if balance is None and topup is None:
        return {"error": "назови сумму: остаток или пополнение в долларах"}
    return billing.set_balance(usd=balance, topup=topup if balance is None else None)


@tool(
    "gcloud_billing",
    "GOOGLE CLOUD: ОБА баланса — бонусные кредиты ($300 на 3 месяца + дата окончания и сколько дней осталось) и пополненный депозит ($30 + "
    "начали ли они тратиться и когда начнут по прогнозу), точные цифры из биллинга Google (BigQuery), если подключён, и статус защиты $30. "
    "«Какой баланс на Google Cloud?», «сколько осталось кредита?», «когда сгорят 300 долларов?», «начались ли тратиться 30 долларов?».",
)
async def _gcloud_billing(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    numbers = await _gcloud_numbers()
    return {"credit": numbers, "api_spent_today_usd": billing_api_today(), "answer_rules": GCLOUD_RULES}


def billing_api_today() -> float:
    from . import billing

    return billing.vertex_spent()["today"]


@tool(
    "set_gcloud_info",
    "Обновить данные Google Cloud со слов владельца: остаток бонусных кредитов $300 (credit_left_usd), остаток пополнения $30 (deposit_left_usd), "
    "дата окончания 3-месячного бонуса (expires_at, YYYY-MM-DD), включить/выключить защиту $30 (guard_enabled) или прочие расходы (other_usd).",
    {
        "credit_left_usd": P("NUMBER", "фактический остаток бонусных кредитов ($300), $"),
        "deposit_left_usd": P("NUMBER", "фактический остаток пополненного депозита ($30), $"),
        "expires_at": P("STRING", "дата окончания 3-месячного бонуса (YYYY-MM-DD)"),
        "guard_enabled": P("BOOLEAN", "включить/выключить защиту $30 (пауза Vertex AI при трате $30)"),
        "other_usd": P("NUMBER", "прочие расходы Google Cloud не на API, $"),
    },
)
async def _set_gcloud_info(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    from datetime import date

    from . import billing, gcloud

    left = _num(a.get("credit_left_usd"))
    dep_left = _num(a.get("deposit_left_usd"))
    other = _num(a.get("other_usd"))
    exp_raw = _str(a.get("expires_at"))
    guard = a.get("guard_enabled")

    changed = False
    if exp_raw:
        try:
            gcloud.set_trial_dates(expires_at=date.fromisoformat(exp_raw[:10]))
            changed = True
        except ValueError:
            return {"error": "неверная дата expires_at, нужен формат YYYY-MM-DD"}
    if isinstance(guard, bool):
        gcloud.set_deposit_guard(guard)
        changed = True
    if left is not None or dep_left is not None or other is not None:
        billing.set_gcp(other_usd=other, credit_left_usd=left, deposit_left_usd=dep_left)
        changed = True
    if not changed:
        return {"error": "укажи хотя бы один параметр: credit_left_usd, deposit_left_usd, expires_at, guard_enabled или other_usd"}
    return {"ok": True, "credit": billing.gcp_credit()}


# ------------------------------------------------------------------ Jarvis executive tools
@tool(
    "tg_unread_triage",
    "TELEGRAM-СЕКРЕТАРЬ (ТОЛЬКО ЧТЕНИЕ, только владелец): разобрать непрочитанные личные чаты и упоминания в группах "
    "(каналы и боты исключены), разложить по срочности (urgent/normal/low) и подготовить короткие черновики ответов. "
    "«Кто мне писал?», «что срочного в телеграме?», «разбери мои чаты». Ничего не отправляет и не помечает прочитанным.",
    {"limit": P("INTEGER", "сколько чатов проверить (по умолчанию 10, макс. 15)")},
)
async def _tg_unread_triage(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    from . import access, tg_secretary

    if not access.is_owner(ctx.uid):
        return {"error": "доступно только владельцу"}
    limit = max(3, min(int(_num(a.get("limit")) or 10), 15))
    return await tg_secretary.triage_inbox(ctx.profile, limit_chats=limit)


@tool(
    "tg_chat_brief",
    "TELEGRAM-СЕКРЕТАРЬ (ТОЛЬКО ЧТЕНИЕ, только владелец): поднять переписку с конкретным человеком или по теме, "
    "вытащить договорённости, суммы, даты, неотвеченные вопросы и сделать черновик ответа. "
    "«О чём мы договаривались с Асилбеком?», «подними чат с дизайнером», «что писал клиент про оплату?». "
    "Ничего не отправляет сам — только выжимка и черновик.",
    {
        "query": P("STRING", "имя человека, @username или ключевое слово темы"),
        "limit": P("INTEGER", "сколько последних сообщений прочитать (по умолчанию 25, макс. 40)"),
        "make_draft": P("BOOLEAN", "подготовить черновик ответа (по умолчанию true)"),
    },
    ("query",),
)
async def _tg_chat_brief(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    from . import access, tg_secretary

    if not access.is_owner(ctx.uid):
        return {"error": "доступно только владельцу"}
    query = _str(a.get("query"))
    if not query:
        return {"error": "укажи имя человека или тему поиска"}
    limit = max(5, min(int(_num(a.get("limit")) or 25), 40))
    make_draft = a.get("make_draft") is not False
    return await tg_secretary.chat_brief(ctx.profile, query, limit=limit, make_draft=make_draft)


@tool(
    "chief_brief",
    "ШЕФ-БРИФ (начальник штаба, Pro-синтез): собрать воедино деньги, кассовый разрыв, долги, задачи, календарь, "
    "открытые хвосты и важные чаты в одну чёткую картину дня — 3 главных фокуса, главный риск и 1 быстрый шаг. "
    "«Сделай шеф-бриф», «сводка дня», «что сейчас главное?», «разбери мой день».",
    {"include_tg": P("BOOLEAN", "подтягивать ли личные чаты Telegram (для владельца по умолчанию true)")},
)
async def _chief_brief(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    from . import access, chief_brief

    include_tg = access.is_owner(ctx.uid) and (a.get("include_tg") is not False)
    _rich, plain = await chief_brief.build_chief_brief(ctx.profile, include_tg=include_tg)
    return {
        "ok": True,
        "brief": plain,
        "note": "Оформи ответ структурированно (## заголовки, ==главные суммы==, • пункты) без лишней воды.",
    }


@tool(
    "manage_open_loops",
    "ОТКРЫТЫЕ ХВОСТЫ И ДОГОВОРЁННОСТИ: мягкие ожидания и обещания без жёсткого напоминания "
    "(«жду ответа от X», «обещал скинуть смету до четверга»). action: list — показать все открытые хвосты, "
    "add — добавить хвост, close — закрыть решённый хвост по id или фрагменту текста.",
    {
        "action": P("STRING", "list | add | close", enum=["list", "add", "close"]),
        "text": P("STRING", "для add: суть договорённости или ожидания"),
        "who": P("STRING", "для add: с кем связано (имя человека/компании)"),
        "due": P("STRING", "для add: ориентировочный срок («до четверга», «2026-12-22»)"),
        "query_or_id": P("STRING", "для close: id хвоста или слово/имя для закрытия"),
    },
    ("action",),
)
async def _manage_open_loops(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    from . import jarvis_memory

    action = (_str(a.get("action")) or "list").lower()
    if action == "list":
        loops = jarvis_memory.load_loops(ctx.uid, only_open=True)
        return {"open_loops": loops, "count": len(loops)}
    if action == "add":
        txt = _str(a.get("text"))
        if not txt:
            return {"error": "text required"}
        entry = jarvis_memory.add_loop(ctx.uid, txt, who=_str(a.get("who")) or "", due=_str(a.get("due")) or "")
        if not entry:
            return {"error": "too short"}
        return {"ok": True, "added": entry}
    if action == "close":
        q = _str(a.get("query_or_id")) or _str(a.get("text")) or ""
        if not q:
            return {"error": "query_or_id required"}
        closed = jarvis_memory.close_loop(ctx.uid, q)
        return {"ok": True, "closed": closed}
    return {"error": f"unknown action: {action}"}


@tool(
    "recall_memory",
    "ВЕЧНАЯ ПАМЯТЬ И ПОИСК ПО АРХИВУ (гибридный поиск sqlite-vec + BM25): найти что угодно из прошлых разговоров, "
    "заметок, загруженных документов (договоры, выписки, Word/Excel/PowerPoint), прочитанных ссылок и ночных итогов (Dream). "
    "«О чём мы говорили про ту квартиру?», «найди договор аренды», «что я скидывал про налоги?», «вспомни мой разговор про ...».",
    {
        "query": P("STRING", "поисковый запрос своими словами или ключевыми словами"),
        "kind": P("STRING", "необязательный фильтр: exchange | fact | note | doc | url | dream", enum=["exchange", "fact", "note", "doc", "url", "dream"]),
        "limit": P("INTEGER", "сколько результатов вернуть (по умолчанию 6, макс. 12)"),
    },
    ("query",),
)
async def _recall_memory(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    from . import jarvis_brain

    query = _str(a.get("query"))
    if not query:
        return {"error": "query required"}
    kind = _str(a.get("kind"))
    lim = max(1, min(int(_num(a.get("limit")) or 6), 12))
    hits = await jarvis_brain.search(ctx.uid, query, kinds=[kind] if kind else None, limit=lim)
    return {"hits": hits, "count": len(hits), "brain_stats": jarvis_brain.stats(ctx.uid)}


@tool(
    "manage_heartbeat",
    "ЛИЧНЫЕ ФОНОВЫЕ ПРОВЕРКИ (Heartbeat): пользователь словами ставит JES тихие фоновые правила-мониторинги "
    "(«каждый будний день в 18:00 проверяй срочные чаты и долги — если всё чисто, не пиши», «каждые 4 часа проверяй открытые хвосты»). "
    "action: list — список правил, add — добавить правило, remove — удалить, toggle — вкл/выкл, run_now — проверить правило прямо сейчас.",
    {
        "action": P("STRING", "list | add | remove | toggle | run_now", enum=["list", "add", "remove", "toggle", "run_now"]),
        "title": P("STRING", "для add: короткое название проверки"),
        "condition": P("STRING", "для add: что именно проверять и при каком условии присылать сигнал"),
        "schedule": P("STRING", "для add: 'daily 18:00', 'weekdays 18:00', 'weekends 11:00', 'weekly mon 09:00' или 'every 4h'"),
        "sources": ARR({"type": "STRING", "enum": ["finance", "debts", "tasks", "loops", "tg_inbox"]}, "какие источники проверять"),
        "query_or_id": P("STRING", "для remove/toggle/run_now: id правила или часть названия"),
        "enabled": P("BOOLEAN", "для toggle: true или false"),
    },
    ("action",),
)
async def _manage_heartbeat(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    from . import jarvis_heartbeat as hb

    action = (_str(a.get("action")) or "list").lower()
    if action == "list":
        rules = hb.load_rules(ctx.uid)
        return {"rules": rules, "count": len(rules)}
    if action == "add":
        cond = _str(a.get("condition")) or _str(a.get("title"))
        if not cond:
            return {"error": "укажи условие проверки (condition)"}
        title = _str(a.get("title")) or cond[:60]
        sched = _str(a.get("schedule")) or "daily 18:00"
        srcs = [str(s) for s in (a.get("sources") or []) if str(s) in hb.VALID_SOURCES]
        rule = hb.add_rule(ctx.uid, title, cond, schedule=sched, sources=srcs or None)
        return {"ok": True, "added": rule}
    if action == "remove":
        q = _str(a.get("query_or_id")) or _str(a.get("title")) or ""
        return {"ok": True, "removed": hb.remove_rule(ctx.uid, q)}
    if action == "toggle":
        q = _str(a.get("query_or_id")) or _str(a.get("title")) or ""
        en = a.get("enabled") is not False
        upd = hb.toggle_rule(ctx.uid, q, en)
        return {"ok": upd is not None, "rule": upd}
    if action == "run_now":
        q = (_str(a.get("query_or_id")) or _str(a.get("title")) or "").lower()
        rules = hb.load_rules(ctx.uid)
        target = next((r for r in rules if not q or q == str(r.get("id") or "").lower() or q in str(r.get("title") or "").lower()), None)
        if not target:
            return {"error": "правило не найдено"}
        return await hb.evaluate_rule(ctx.profile, target)
    return {"error": f"unknown action: {action}"}


@tool(
    "manage_skills",
    "МОДУЛЬНЫЕ СКИЛЛЫ (Skills-as-Markdown): подключаемые экспертные сценарии JES "
    "(встроенные: проверка договоров, переговоры и торг, рост @ishdasiz, совет директоров + личные скиллы пользователя). "
    "action: list — список всех скиллов, get — прочитать скилл, save — создать/обновить личный скилл, delete — удалить личный скилл.",
    {
        "action": P("STRING", "list | get | save | delete", enum=["list", "get", "save", "delete"]),
        "slug": P("STRING", "короткий латинский ключ скилла (например supplier_check)"),
        "title": P("STRING", "название скилла"),
        "triggers": ARR({"type": "STRING"}, "слова-триггеры, при которых скилл включается автоматически"),
        "instructions": P("STRING", "чёткие пошаговые инструкции для JES при срабатывании скилла"),
    },
    ("action",),
)
async def _manage_skills(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    from . import jarvis_skills as sk

    action = (_str(a.get("action")) or "list").lower()
    if action == "list":
        items = [{"slug": s.slug, "title": s.title, "triggers": list(s.triggers), "custom": s.custom} for s in sk.list_skills(ctx.uid)]
        return {"skills": items, "count": len(items)}
    if action == "get":
        q = _str(a.get("slug")) or _str(a.get("title")) or ""
        found = sk.get_skill(ctx.uid, q)
        if not found:
            return {"error": "скилл не найден"}
        return {"slug": found.slug, "title": found.title, "triggers": list(found.triggers), "instructions": found.body, "custom": found.custom}
    if action == "save":
        title = _str(a.get("title")) or _str(a.get("slug")) or "Личный скилл"
        slug = _str(a.get("slug")) or title
        trigs = [str(x) for x in (a.get("triggers") or []) if _str(x)]
        instr = _str(a.get("instructions")) or ""
        return sk.save_custom_skill(ctx.uid, slug, title, trigs, instr)
    if action == "delete":
        slug = _str(a.get("slug")) or _str(a.get("title")) or ""
        return {"ok": sk.delete_custom_skill(ctx.uid, slug)}
    return {"error": f"unknown action: {action}"}
