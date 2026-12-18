"""Расход Gemini и остаток предоплаты (Prepay в Google AI Studio).

У Google нет API, чтобы прочитать баланс, поэтому считаем сами: каждый ответ Gemini приходит
с usageMetadata (сколько токенов какого вида) → цена по прайсу → минус из остатка, который
владелец назвал сам («пополнил на $10», «баланс $7.40»). Когда он называет фактический остаток,
сверяем с нашим подсчётом и поправляем множитель (цены/скидки/налоги, которых мы не видим).

Кончились деньги — Gemini отвечает 402: сразу пишем в чат, а JES говорит об этом в разговоре.
Состояние — JSON в DATA_DIR (переживает перезапуск и передеплой).

Подробно: за день — сумма по видам (kinds: live/agent/stt/tts…), внутри — по типам токенов (detail: звук на вход/выход,
текст, кадры, кэш, «размышления»), и цена каждого разговора (sessions: телефон экономно/Live, звонки) — через Meter.
"""
from __future__ import annotations

import asyncio
import contextvars
import html
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# USD за 1M токенов (платный уровень, ai.google.dev/gemini-api/docs/pricing, сентябрь 2026)
PRICES: dict[str, dict[str, float]] = {
    "gemini-4-argon": {"text_in": 4.0, "text_out": 20.0, "cache_share": 0.05},
    "gemini-4-hydrogen": {"text_in": 1.50, "text_out": 7.50, "cache_share": 0.05},
    "gemini-4-neon": {"text_in": 3.00, "text_out": 15.00, "cache_share": 0.05},
    "gemini-3.8-live": {"text_in": 0.75, "audio_in": 3.0, "image_in": 1.0, "text_out": 4.5, "audio_out": 12.0},
    "gemini-3.1-flash-live": {"text_in": 0.75, "audio_in": 3.0, "image_in": 1.0, "text_out": 4.5, "audio_out": 12.0},
    "gemini-2.5-flash-native-audio": {"text_in": 0.5, "audio_in": 3.0, "image_in": 3.0, "text_out": 2.0, "audio_out": 12.0},
    "gemini-3.5-flash-lite": {"text_in": 0.3, "audio_in": 0.3, "image_in": 0.3, "text_out": 2.5},
    "gemini-3.5-flash": {"text_in": 1.5, "audio_in": 1.5, "image_in": 1.5, "text_out": 9.0},
    # до 31.12.2026 (потом вдвое дороже): 0.75 / 3.75 — ai.google.dev/gemini-api/docs/pricing, 28.09
    "gemini-3.8-flash": {"text_in": 0.75, "audio_in": 0.75, "image_in": 0.75, "text_out": 3.75},
    "gemini-3.7-flash": {"text_in": 0.75, "audio_in": 0.75, "image_in": 0.75, "text_out": 3.75},
    "gemini-3-flash": {"text_in": 0.50, "audio_in": 1.00, "image_in": 0.50, "text_out": 3.00},
    "gemini-3.1-pro": {"text_in": 2.00, "audio_in": 2.00, "image_in": 2.00, "text_out": 12.00},
    "gemini-3-pro": {"text_in": 2.00, "audio_in": 2.00, "image_in": 2.00, "text_out": 12.00},
    "gemini-3.1-flash-lite": {"text_in": 0.25, "audio_in": 0.5, "image_in": 0.25, "text_out": 1.5},
    "gemini-3.8-flash-lite-tts": {"text_in": 0.5, "audio_out": 6.0},
    "gemini-3.1-flash-tts": {"text_in": 0.5, "audio_out": 20.0},   # BigQuery Vertex 12.2026: $0.0563 / 2817 = $20/1M audio_out
    "gemini-2.5-flash-preview-tts": {"text_in": 0.5, "audio_out": 10.0},
    "gemini-2.5-pro-preview-tts": {"text_in": 1.0, "audio_out": 20.0},
    "gemini-2.5-flash-lite": {"text_in": 0.1, "audio_in": 0.3, "image_in": 0.1, "text_out": 0.4},
    # картинки (07.10): выход — токены картинки (~1100–1300 на кадр), вход — текст промпта. Цена выхода — оценка: ≈$0.07 за кадр
    "gemini-nano-banana-2.1": {"text_in": 1.5, "image_in": 1.5, "text_out": 7.5, "image_out": 30.0},
    "gemini-3.1-flash-image": {"text_in": 0.5, "image_in": 0.5, "text_out": 60.0},
    "gemini-2.5-flash-image": {"text_in": 0.3, "image_in": 0.3, "text_out": 30.0},
    "gemini-3-pro-image": {"text_in": 2.0, "image_in": 2.0, "text_out": 120.0},   # Nano Banana Pro: ≈$0.134 за кадр 1K/2K (мысли учтены грубо)
    "gemini-2.5-flash": {"text_in": 0.3, "audio_in": 1.0, "image_in": 0.3, "text_out": 2.5},
    # Alibaba Model Studio, Сингапур (alibabacloud.com/help/en/model-studio/model-pricing) — отдельный счёт, не AI Studio
    "qwen3.8-omni-flash-realtime": {"text_in": 0.23, "audio_in": 0.93, "image_in": 0.23, "text_out": 0.70, "audio_out": 1.87},
}
OTHER_PROVIDERS = ("qwen",)  # их расход — отдельной строкой: он не уменьшает предоплату Gemini и не входит в её лимит
_DEFAULT = {"text_in": 1.0, "audio_in": 3.0, "image_in": 1.0, "text_out": 5.0, "audio_out": 12.0}

CACHED_SHARE = 0.1    # вход из кэша (неявный кэш Gemini 2.5+/3.x) — 10% обычной цены
KEEP_SESSIONS = 60
LOW_DAYS = 3.0        # «хватит меньше чем на 3 дня» — предупреждаем
URGENT_DAYS = 1.0     # меньше суток — срочно
LOW_USD = 2.0
URGENT_USD = 0.5
KEEP_DAYS = 45
# он выбрал: не больше $0.5 в день (по Ташкенту). Дошли — пишем в чат, Джарвис до конца дня в экономном режиме
DAILY_LIMIT_USD = float(os.getenv("GEMINI_DAILY_LIMIT_USD") or 0.5)
# 27.09: клиенты бота (не владелец) — свой дневной лимит на ИИ-помощника (чат, голосовые, звонок «позвони мне»);
# дошли — до полуночи только кнопки и простые записи. Подъём на фаджр — всегда. Их расход не съедает лимит владельца.
CLIENT_DAILY_LIMIT_USD = float(os.getenv("CLIENT_DAILY_LIMIT_USD") or 0.10)
TOPUP_URL = "https://aistudio.google.com/"

_state: dict[str, Any] | None = None
_dirty = False
_save_task: asyncio.Task | None = None
_last_check = 0.0


# ------------------------------------------------------------------ хранение
def _file() -> Path:
    from .tg_user import data_dir

    return data_dir() / "billing.json"


def _load() -> dict[str, Any]:
    global _state
    if _state is None:
        try:
            _state = json.loads(_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _state = {}
        _state.setdefault("days", {})
        _state.setdefault("alerts", {})
        _state.setdefault("factor", 1.0)
        _state.setdefault("spent_since", 0.0)
    return _state


def _save_now() -> None:
    global _dirty
    if _state is None:
        return
    days = _state.get("days") or {}
    for key in sorted(days)[:-KEEP_DAYS]:
        days.pop(key, None)
    try:
        tmp = _file().with_suffix(".tmp")
        tmp.write_text(json.dumps(_state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_file())
        _dirty = False
    except OSError:
        logger.warning("billing: не сохранил состояние", exc_info=True)


def _schedule_save() -> None:
    """Пишем на диск не чаще раза в 20 с — записей много (каждая реплика Gemini)."""
    global _dirty, _save_task
    _dirty = True
    if _save_task is not None and not _save_task.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _save_now()
        return

    async def later() -> None:
        await asyncio.sleep(20)
        if _dirty:
            _save_now()

    _save_task = loop.create_task(later())


def flush() -> None:
    if _dirty:
        _save_now()


# ------------------------------------------------------------------ цена
def prices_for(model: str) -> dict[str, float]:
    name = str(model or "").removeprefix("models/")
    for key in sorted(PRICES, key=len, reverse=True):
        if name.startswith(key):
            return PRICES[key]
    return _DEFAULT


def _split(details: Any, total: int) -> dict[str, int]:
    """Токены по видам (TEXT/AUDIO/IMAGE/VIDEO); то, что не расписано, считаем текстом."""
    out = {"text": 0, "audio": 0, "image": 0}
    counted = 0
    for d in details or []:
        if not isinstance(d, dict):
            continue
        n = int(d.get("tokenCount") or 0)
        mod = str(d.get("modality") or "").upper()
        kind = "audio" if mod == "AUDIO" else "image" if mod in {"IMAGE", "VIDEO"} else "text"
        out[kind] += n
        counted += n
    if total > counted:
        out["text"] += total - counted
    return out


PARTS = ("text_in", "audio_in", "image_in", "cached", "text_out", "thoughts", "audio_out")


def breakdown(model: str, usage: dict[str, Any]) -> tuple[dict[str, float], dict[str, int]]:
    """Один ответ по usageMetadata (REST generateContent или Live API) → (USD по видам, токены по видам).
    Виды: text_in / audio_in / image_in (кадры) / cached (вход из кэша, 10% цены) / text_out / thoughts / audio_out."""
    usd = dict.fromkeys(PARTS, 0.0)
    tokens = dict.fromkeys(PARTS, 0)
    if not isinstance(usage, dict):
        return usd, tokens
    p = prices_for(model)
    prompt = int(usage.get("promptTokenCount") or 0)
    output = int(usage.get("candidatesTokenCount") or usage.get("responseTokenCount") or 0)
    thoughts = int(usage.get("thoughtsTokenCount") or 0)
    tool_prompt = int(usage.get("toolUsePromptTokenCount") or 0)
    cached_total = min(int(usage.get("cachedContentTokenCount") or 0), prompt)
    ins = _split(usage.get("promptTokensDetails"), prompt)
    cached = _split(usage.get("cacheTokensDetails"), cached_total) if cached_total else {"text": 0, "audio": 0, "image": 0}
    ins["text"] += tool_prompt
    price_in = {"text": p.get("text_in", 1.0), "audio": p.get("audio_in", p.get("text_in", 1.0)),
                "image": p.get("image_in", p.get("text_in", 1.0))}
    for kind, price in price_in.items():
        from_cache = min(cached[kind], ins[kind])
        tokens[f"{kind}_in"] = ins[kind] - from_cache
        usd[f"{kind}_in"] = (ins[kind] - from_cache) * price
        tokens["cached"] += from_cache
        usd["cached"] += from_cache * price * p.get("cache_share", CACHED_SHARE)
    outs = _split(usage.get("candidatesTokensDetails") or usage.get("responseTokensDetails"), output)
    # у TTS нет текстового выхода: весь ответ — звук, даже если модель не расписала виды
    text_out = p.get("text_out", p.get("audio_out", 5.0))
    tokens["text_out"], tokens["thoughts"], tokens["audio_out"] = outs["text"] + outs["image"], thoughts, outs["audio"]
    usd["text_out"] = outs["text"] * text_out + outs["image"] * p.get("image_out", text_out)
    if output and "image_out" in p and not outs["image"] and not usage.get("candidatesTokensDetails"):
        usd["text_out"] = output * p["image_out"]
    usd["thoughts"] = thoughts * text_out
    usd["audio_out"] = outs["audio"] * p.get("audio_out", text_out)
    return {k: v / 1_000_000 for k, v in usd.items()}, tokens


def cost(model: str, usage: dict[str, Any]) -> float:
    """Стоимость одного ответа в USD по usageMetadata (REST generateContent или Live API)."""
    return sum(breakdown(model, usage)[0].values())


# ------------------------------------------------------------------ цена одного разговора
@dataclass
class Meter:
    """Сколько стоил один разговор: всё, что записано в его задачах (и задачах, созданных из них), — сюда."""

    kind: str                       # phone | call | wake | incoming
    mode: str = ""                  # phone: economy | live
    started: float = field(default_factory=time.monotonic)
    usd: float = 0.0
    parts: dict[str, float] = field(default_factory=dict)
    token: Any = None

    def add(self, kind: str, usd: float) -> None:
        self.usd += usd
        self.parts[kind] = self.parts.get(kind, 0.0) + usd


_meter: contextvars.ContextVar[Meter | None] = contextvars.ContextVar("billing_meter", default=None)
# чей это расход: middleware бота ставит на каждое обновление, разговоры и агент — на свой ход (27.09, расход по клиентам)
_user: contextvars.ContextVar[int | None] = contextvars.ContextVar("billing_user", default=None)


def set_user(uid: int | None) -> contextvars.Token:
    return _user.set(int(uid) if uid else None)


def reset_user(token: contextvars.Token) -> None:
    try:
        _user.reset(token)
    except ValueError:
        pass


def _is_owner(uid: int | None) -> bool:
    try:
        from . import access

        return uid is not None and access.is_owner(uid)
    except Exception:
        return False


def _users_day(day_key: str | None = None) -> dict[str, float]:
    return dict(((_load().get("days") or {}).get(day_key or _today()) or {}).get("users") or {})


def user_spent_today(uid: int) -> float:
    return float(_users_day().get(str(uid)) or 0.0) * float(_load().get("factor") or 1.0)


def clients_spent_today() -> float:
    return sum(float(v) for k, v in _users_day().items() if not _is_owner(int(k))) * float(_load().get("factor") or 1.0)


def user_over_limit(uid: int | None) -> bool:
    """Клиент исчерпал дневной лимит ИИ (владелец — никогда: у него свой общий лимит и экономный режим)."""
    if uid is None or _is_owner(uid) or CLIENT_DAILY_LIMIT_USD <= 0:
        return False
    return user_spent_today(uid) >= CLIENT_DAILY_LIMIT_USD


def clients_report(days: int = 30) -> list[dict[str, Any]]:
    """Расход по клиентам (без владельца): сегодня и за последние `days` дней, дорогие — первыми."""
    st = _load()
    factor = float(st.get("factor") or 1.0)
    today = _today()
    since = (datetime.now(timezone(timedelta(hours=5))).date() - timedelta(days=days - 1)).isoformat()
    agg: dict[str, dict[str, float]] = {}
    for key, day in (st.get("days") or {}).items():
        if key < since:
            continue
        for uid, usd in (day.get("users") or {}).items():
            row = agg.setdefault(uid, {"today": 0.0, "period": 0.0, "days": 0})
            row["period"] += float(usd) * factor
            row["days"] += 1
            if key == today:
                row["today"] += float(usd) * factor
    rows = [{"uid": int(uid), **{k: round(v, 4) for k, v in row.items()}} for uid, row in agg.items() if not _is_owner(int(uid))]
    return sorted(rows, key=lambda r: -r["period"])


def start_session(kind: str, mode: str = "") -> Meter:
    """Начать счёт разговора в текущей задаче (asyncio копирует контекст в задачи, созданные после этого)."""
    meter = Meter(kind=kind, mode=mode)
    meter.token = _meter.set(meter)
    return meter


def end_session(meter: Meter, **info: Any) -> None:
    """Разговор окончен — в журнал: когда, какой, сколько секунд и сколько стоил (и из чего сложилась цена)."""
    if meter.token is not None:
        try:
            _meter.reset(meter.token)  # дальше расход вызывающей задачи — уже не этого разговора
        except ValueError:
            pass
        meter.token = None
    st = _load()
    sessions = st.setdefault("sessions", [])
    sessions.append({"at": datetime.now(timezone(timedelta(hours=5))).isoformat(timespec="seconds"), "kind": meter.kind,
                     "mode": meter.mode, "sec": round(time.monotonic() - meter.started),
                     "usd": round(meter.usd * float(st.get("factor") or 1.0), 5),
                     "by": {k: round(v, 5) for k, v in meter.parts.items() if v > 0}, **info})
    del sessions[:-KEEP_SESSIONS]
    _schedule_save()
    logger.info("billing: разговор %s/%s — %d с, $%.4f %s", meter.kind, meter.mode, round(time.monotonic() - meter.started),
                meter.usd, {k: round(v, 4) for k, v in meter.parts.items()})


# ------------------------------------------------------------------ учёт
def _today() -> str:
    return datetime.now(timezone(timedelta(hours=5))).date().isoformat()


def record(model: str, usage: dict[str, Any] | None, *, kind: str = "text", provider: str = "studio") -> float:
    """Записать расход одного ответа Gemini. kind: text | live | tts | stt | vision. provider: studio (его баланс в AI Studio)
    | vertex (29.09: кредит Google Cloud — баланс AI Studio не уменьшает, считаем отдельно)."""
    if not usage:
        return 0.0
    parts, tokens = breakdown(model, usage)
    usd = sum(parts.values())
    if usd <= 0:
        return 0.0
    if (meter := _meter.get()) is not None:
        meter.add(kind, usd)
    st = _load()
    day = st["days"].setdefault(_today(), {"usd": 0.0, "calls": 0, "kinds": {}})
    other_provider = next((p for p in OTHER_PROVIDERS if str(model).startswith(p)), None)
    if other_provider:
        other = day.setdefault("other", {})
        other[other_provider] = round(float(other.get(other_provider) or 0) + usd, 6)
        _schedule_save()
        return usd
    day["usd"] = round(day["usd"] + usd, 6)
    day["calls"] = int(day.get("calls") or 0) + 1
    if provider == "vertex":
        day["vertex_usd"] = round(float(day.get("vertex_usd") or 0) + usd, 6)
    if (who := _user.get()) is not None:
        users = day.setdefault("users", {})
        users[str(who)] = round(float(users.get(str(who)) or 0) + usd, 6)
    day["kinds"][kind] = round(float(day["kinds"].get(kind) or 0) + usd, 6)
    models = day.setdefault("models", {})  # 28.09: «на что потрачено» — и по моделям (какая версия сколько стоила)
    models[model] = round(float(models.get(model) or 0) + usd, 6)
    # 29.09 его просьба «знать полностью о токенах: какая модель сколько тратила»: по каждой модели — запросы, токены по
    # видам (текст/звук/кадры на вход, кэш, текст/звук на выход, размышления) и через что шла (Vertex или AI Studio)
    bm = day.setdefault("by_model", {}).setdefault(model, {"calls": 0, "usd": 0.0, "vertex_usd": 0.0, "tokens": {}})
    bm["calls"] = int(bm.get("calls") or 0) + 1
    bm["usd"] = round(float(bm.get("usd") or 0) + usd, 6)
    if provider == "vertex":
        bm["vertex_usd"] = round(float(bm.get("vertex_usd") or 0) + usd, 6)
    bm_tokens = bm.setdefault("tokens", {})
    for part in PARTS:
        if tokens[part] > 0:
            bm_tokens[part] = int(bm_tokens.get(part) or 0) + tokens[part]
    detail = day.setdefault("detail", {}).setdefault(kind, {})
    counts = day.setdefault("tokens", {}).setdefault(kind, {})
    for part in PARTS:
        if parts[part] > 0:
            detail[part] = round(float(detail.get(part) or 0) + parts[part], 6)
        if tokens[part] > 0:
            counts[part] = int(counts.get(part) or 0) + tokens[part]
    if st.get("anchor") and provider != "vertex":
        st["spent_since"] = round(float(st.get("spent_since") or 0) + usd, 6)
    st.pop("exhausted_at", None)  # ответ пришёл — значит, деньги есть
    _schedule_save()
    _maybe_alert()
    _maybe_limit_alert(st, day)
    return usd


def record_free(model: str, usage: dict[str, Any] | None) -> None:
    """Ответ бесплатного ключа Gemini: денег не стоит — считаем, сколько запросов и сколько это сэкономило."""
    if not usage:
        return
    parts, _ = breakdown(model, usage)
    st = _load()
    day = st["days"].setdefault(_today(), {"usd": 0.0, "calls": 0, "kinds": {}})
    free = day.setdefault("free", {"calls": 0, "saved_usd": 0.0})
    free["calls"] = int(free.get("calls") or 0) + 1
    free["saved_usd"] = round(float(free.get("saved_usd") or 0) + sum(parts.values()), 6)
    by_model = free.setdefault("models", {})
    by_model[model] = int(by_model.get(model) or 0) + 1
    _schedule_save()


def count_search() -> None:
    """Поиск Google (grounding) — у Google отдельный счёт поисков сверх бесплатного месячного лимита; считаем, сколько их."""
    st = _load()
    day = st["days"].setdefault(_today(), {"usd": 0.0, "calls": 0, "kinds": {}})
    day["searches"] = int(day.get("searches") or 0) + 1
    _schedule_save()


def free_today() -> dict[str, Any]:
    return dict(((_load().get("days") or {}).get(_today()) or {}).get("free") or {})


# что как называется по-человечески — для отчёта «на что потрачено»
KIND_NAMES = {"live": "живой голос (Gemini Live: телефон и звонки)", "agent": "чат-агент (сообщения боту, задачи из голоса)",
              "text": "короткие текстовые задачи", "stt": "распознавание голосовых", "tts": "озвучка фраз",
              "voice": "голосовые ответы", "vision": "фото и камера", "image": "картинки к вакансиям (Nano Banana)"}
SESSION_NAMES = {"phone": "JES на телефоне", "call": "звонки Telegram («позвони мне»)", "wake": "будильник (звонок на фаджр)",
                 "incoming": "он сам звонил JES в Telegram"}


def period_report(period: str = "today") -> dict[str, Any]:
    """Расход за период: today | yesterday | week (7 дней) | month (с 1-го числа) | 30d. Всё уже в долларах с поправкой."""
    st = _load()
    factor = float(st.get("factor") or 1.0)
    start, end = _period_days(period)
    keys = [k for k in (st.get("days") or {}) if start.isoformat() <= k <= end.isoformat()]
    total = calls = searches = free_calls = 0.0
    saved = clients = 0.0
    kinds: dict[str, float] = {}
    models: dict[str, float] = {}
    free_models: dict[str, int] = {}
    per_day: dict[str, float] = {}
    for key in sorted(keys):
        day = st["days"][key]
        usd = float(day.get("usd") or 0) * factor
        total += usd
        per_day[key] = round(usd, 3)
        calls += int(day.get("calls") or 0)
        searches += int(day.get("searches") or 0)
        for k, v in (day.get("kinds") or {}).items():
            kinds[k] = kinds.get(k, 0.0) + float(v) * factor
        for k, v in (day.get("models") or {}).items():
            models[k] = models.get(k, 0.0) + float(v) * factor
        free = day.get("free") or {}
        free_calls += int(free.get("calls") or 0)
        saved += float(free.get("saved_usd") or 0)
        for k, v in (free.get("models") or {}).items():
            free_models[k] = free_models.get(k, 0) + int(v)
        clients += sum(float(v) for u, v in (day.get("users") or {}).items() if not _is_owner(int(u))) * factor
    out: dict[str, Any] = {
        "period": f"{start:%d.%m}–{end:%d.%m}" if start != end else f"{start:%d.%m.%Y}",
        "spent_usd": round(total, 3), "paid_requests": int(calls),
        "by_purpose_usd": {KIND_NAMES.get(k, k): round(v, 3) for k, v in sorted(kinds.items(), key=lambda kv: -kv[1]) if v >= 0.0005},
        "by_model_usd": {k: round(v, 3) for k, v in sorted(models.items(), key=lambda kv: -kv[1]) if v >= 0.0005},
        "free_key": {"requests": int(free_calls), "would_cost_usd": round(saved, 3), "by_model": free_models},
        "google_searches": int(searches),
        "clients_usd": round(clients, 3), "owner_usd": round(total - clients, 3),
    }
    if len(per_day) > 1:
        out["per_day_usd"] = per_day
    if not models and total > 0:
        out["note"] = "по моделям считается с 28.09 — раньше только по видам"
    # разговоры (журнал хранит последние 60): сколько каких и во что обошлись
    sess = [s for s in st.get("sessions") or [] if start.isoformat() <= str(s.get("at") or "")[:10] <= end.isoformat()]
    if sess:
        agg: dict[str, dict[str, float]] = {}
        for s in sess:
            row = agg.setdefault(SESSION_NAMES.get(str(s.get("kind")), str(s.get("kind"))), {"count": 0, "usd": 0.0, "minutes": 0.0})
            row["count"] += 1
            row["usd"] += float(s.get("usd") or 0)
            row["minutes"] += float(s.get("sec") or 0) / 60
        out["conversations"] = {k: {"count": int(v["count"]), "usd": round(v["usd"], 3), "minutes": round(v["minutes"], 1)}
                                for k, v in sorted(agg.items(), key=lambda kv: -kv[1]["usd"])}
        top = sorted(sess, key=lambda s: -float(s.get("usd") or 0))[:3]
        out["costliest"] = [{"at": str(s.get("at"))[5:16].replace("T", " "), "what": SESSION_NAMES.get(str(s.get("kind")), s.get("kind")),
                             "sec": s.get("sec"), "usd": s.get("usd"), "said": (s.get("said") or "")[:80]} for s in top if s.get("usd")]
    return out


PART_NAMES = {"text_in": "текст на вход", "audio_in": "звук на вход", "image_in": "кадры на вход", "cached": "вход из кэша (10% цены)",
              "text_out": "текст на выход", "thoughts": "размышления", "audio_out": "звук на выход"}


def _period_days(period: str) -> tuple[Any, Any]:
    today = datetime.now(timezone(timedelta(hours=5))).date()
    return {
        "yesterday": (today - timedelta(days=1), today - timedelta(days=1)),
        "week": (today - timedelta(days=6), today),
        "month": (today.replace(day=1), today),
        "30d": (today - timedelta(days=29), today),
    }.get(period, (today, today))


def tokens_report(period: str = "today") -> dict[str, Any]:
    """Токены по моделям за период (29.09): сколько запросов, токенов каждого вида и денег; сколько через Vertex (кредит)
    и сколько через AI Studio; цены за 1M. По виду работы (живой голос, чат, озвучка…) — токены и деньги."""
    st = _load()
    factor = float(st.get("factor") or 1.0)
    start, end = _period_days(period)
    models: dict[str, dict[str, Any]] = {}
    kinds: dict[str, dict[str, Any]] = {}
    old_usd: dict[str, float] = {}
    for key in sorted(k for k in (st.get("days") or {}) if start.isoformat() <= k <= end.isoformat()):
        day = st["days"][key]
        by_model = day.get("by_model") or {}
        for name, row in by_model.items():
            m = models.setdefault(name, {"calls": 0, "usd": 0.0, "vertex_usd": 0.0, "tokens": dict.fromkeys(PARTS, 0)})
            m["calls"] += int(row.get("calls") or 0)
            m["usd"] += float(row.get("usd") or 0) * factor
            m["vertex_usd"] += float(row.get("vertex_usd") or 0) * factor
            for part, n in (row.get("tokens") or {}).items():
                m["tokens"][part] = m["tokens"].get(part, 0) + int(n)
        for name, usd in (day.get("models") or {}).items():  # дни до 29.09: по моделям — только деньги
            if name not in by_model:
                old_usd[name] = old_usd.get(name, 0.0) + float(usd) * factor
        for kind, parts in (day.get("tokens") or {}).items():
            k = kinds.setdefault(kind, {"usd": 0.0, "tokens": dict.fromkeys(PARTS, 0)})
            for part, n in parts.items():
                k["tokens"][part] = k["tokens"].get(part, 0) + int(n)
        for kind, usd in (day.get("kinds") or {}).items():
            kinds.setdefault(kind, {"usd": 0.0, "tokens": dict.fromkeys(PARTS, 0)})["usd"] += float(usd) * factor

    def tok(t: dict[str, int]) -> dict[str, int]:
        t = {p: int(v) for p, v in t.items() if v}
        t["всего_на_вход"] = sum(t.get(p, 0) for p in ("text_in", "audio_in", "image_in", "cached"))
        t["всего_на_выход"] = sum(t.get(p, 0) for p in ("text_out", "thoughts", "audio_out"))
        return t

    out_models = []
    for name, m in sorted(models.items(), key=lambda kv: -kv[1]["usd"]):
        out_models.append({"model": name, "requests": m["calls"], "usd": round(m["usd"], 4),
                           "via_vertex_usd": round(m["vertex_usd"], 4), "via_ai_studio_usd": round(m["usd"] - m["vertex_usd"], 4),
                           "tokens": tok(m["tokens"]), "price_per_1m_usd": prices_for(name)})
    out = {"period": f"{start:%d.%m}–{end:%d.%m}" if start != end else f"{start:%d.%m.%Y}",
           "models": out_models,
           "by_purpose": {KIND_NAMES.get(k, k): {"usd": round(v["usd"], 4), "tokens": tok(v["tokens"])}
                          for k, v in sorted(kinds.items(), key=lambda kv: -kv[1]["usd"]) if v["usd"] >= 0.00005},
           "total_usd": round(sum(m["usd"] for m in models.values()) + sum(old_usd.values()), 4),
           "token_kinds": PART_NAMES}
    if old_usd:
        out["before_29_09_usd_only"] = {k: round(v, 3) for k, v in sorted(old_usd.items(), key=lambda kv: -kv[1]) if v >= 0.0005}
        out["note"] = "токены по каждой модели считаются с 29.09; раньше — только деньги по моделям и токены по видам работы"
    return out


def spent_today() -> float:
    return float(((_load().get("days") or {}).get(_today()) or {}).get("usd") or 0.0) * float(_load().get("factor") or 1.0)


def limit_usd() -> float:
    """Дневной лимит: $0.5 на балансе AI Studio; на кредите Vertex — выше (bot/gcloud.py, в настройках бота)."""
    from . import gcloud

    return gcloud.daily_limit() or DAILY_LIMIT_USD


def vertex_spent() -> dict[str, float]:
    """Сколько ушло с кредита Vertex: сегодня и всего (из $300)."""
    days = _load().get("days") or {}
    return {"today": round(float((days.get(_today()) or {}).get("vertex_usd") or 0), 3),
            "total": round(sum(float(v.get("vertex_usd") or 0) for v in days.values()), 2)}


# Прочие расходы Google Cloud (если явно указаны через GCP_OTHER_USD или set_gcp).
# По умолчанию 0 — $30 пользователя учитываются отдельно как пополненный депозит (deposit), а не вычитаются из $300 бонуса.
GCP_OTHER_USD_DEFAULT = float(os.getenv("GCP_OTHER_USD") or 0.0)
_PAID_EPS = 0.005


def gcp_info() -> dict[str, Any]:
    """Сохранённые пользователем данные Google Cloud: бонус ($300), депозит ($30), сверка остатков и дата."""
    return dict(_load().get("gcp") or {})


def set_gcp(
    other_usd: float | None = None,
    credit_left_usd: float | None = None,
    credit_total_usd: float | None = None,
    deposit_left_usd: float | None = None,
    deposit_total_usd: float | None = None,
) -> dict[str, Any]:
    from . import gcloud

    st = _load()
    gcp = st.setdefault("gcp", {})
    if other_usd is not None:
        gcp["other_usd"] = round(max(0.0, float(other_usd)), 2)
    if credit_total_usd is not None:
        gcp["credit_total_usd"] = round(max(0.0, float(credit_total_usd)), 2)
    if deposit_total_usd is not None:
        gcp["deposit_total_usd"] = round(max(0.0, float(deposit_total_usd)), 2)
    if credit_left_usd is not None:
        val = round(max(0.0, float(credit_left_usd)), 2)
        gcp["credit_left_usd"] = val
        gcp["credit_left_at"] = _today()
        gcp["credit_left_api_day_usd"] = float((st.get("days", {}).get(_today()) or {}).get("vertex_usd") or 0)
        gcp["snapshot_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        gcp["snapshot_vertex_total"] = round(vertex_spent()["total"], 4)
        cur_total = float(gcp.get("credit_total_usd") or gcloud.TRIAL_USD)
        if val > cur_total:
            gcp["credit_total_usd"] = val
    if deposit_left_usd is not None:
        val = round(max(0.0, float(deposit_left_usd)), 2)
        gcp["deposit_left_usd"] = val
        gcp["deposit_left_at"] = _today()
        gcp["snapshot_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        gcp["snapshot_vertex_total"] = round(vertex_spent()["total"], 4)
        cur_dep_total = float(gcp.get("deposit_total_usd") or gcloud.DEPOSIT_USD)
        if val > cur_dep_total:
            gcp["deposit_total_usd"] = val
        # Если перекалибровали депозит обратно в полный — перевзводим алерты по депозиту
        if val >= float(gcp.get("deposit_total_usd") or gcloud.DEPOSIT_USD) - _PAID_EPS:
            alerts = gcloud.billing_alert_state()
            cleaned = {k: v for k, v in alerts.items() if not k.startswith("paid_")}
            if cleaned != alerts:
                gcloud.save_billing_alert_state(cleaned)
    _save_now()
    return gcp_credit()


def _vertex_period_totals(ref_today: date) -> dict[str, float]:
    days = _load().get("days") or {}
    today_iso = ref_today.isoformat()
    week_since = (ref_today - timedelta(days=6)).isoformat()
    month_since = (ref_today - timedelta(days=29)).isoformat()
    today_v = float((days.get(today_iso) or {}).get("vertex_usd") or 0.0)
    week_v = sum(float(v.get("vertex_usd") or 0.0) for k, v in days.items() if k >= week_since)
    month_v = sum(float(v.get("vertex_usd") or 0.0) for k, v in days.items() if k >= month_since)
    total_v = sum(float(v.get("vertex_usd") or 0.0) for v in days.values())
    active_30d = sum(1 for k, v in days.items() if k >= month_since and float(v.get("vertex_usd") or 0.0) > 0)
    return {
        "today": round(today_v, 4),
        "week": round(week_v, 4),
        "month": round(month_v, 4),
        "total": round(total_v, 4),
        "active_days_30d": active_30d,
    }


def gcp_full_status(
    *,
    bq_data: dict[str, Any] | None = None,
    bq_configured: bool | None = None,
    bq_error: str | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Полная сводка Google Cloud: оба баланса ($300 бонус + $30 депозит), срок действия,
    момент и прогноз начала траты $30, темп расхода и состояние тумблера «Защита $30»."""
    from . import gcloud, gcp_billing

    ref_today = today or gcloud._today()
    gcp = gcp_info()
    v = _vertex_period_totals(ref_today)
    days = _load().get("days") or {}

    bonus_total = float(gcp.get("credit_total_usd") or gcloud.TRIAL_USD)
    deposit_total = float(gcp.get("deposit_total_usd") or gcloud.DEPOSIT_USD)
    other = float(gcp.get("other_usd") if gcp.get("other_usd") is not None else GCP_OTHER_USD_DEFAULT)

    expires_at = gcloud.trial_until()
    start_date = gcloud.trial_start()
    days_left = (expires_at - ref_today).days
    expired = days_left < 0

    is_bq_configured = gcp_billing.configured() if bq_configured is None else bool(bq_configured)
    valid_bq = bq_data if isinstance(bq_data, dict) and not bq_data.get("error") else None
    err_bq = bq_error or (str(bq_data.get("error")) if isinstance(bq_data, dict) and bq_data.get("error") else None)

    has_snapshot = gcp.get("credit_left_usd") is not None or gcp.get("deposit_left_usd") is not None
    # Решаем, как совместить BigQuery и ручную сверку пользователя
    snap_at = str(gcp.get("snapshot_at") or gcp.get("credit_left_at") or "")
    snap_day = str(gcp.get("credit_left_at") or gcp.get("deposit_left_at") or "")[:10]
    bq_export_at = str((valid_bq or {}).get("last_export_at") or (valid_bq or {}).get("as_of") or "")
    dep_bq = (valid_bq or {}).get("deposit") or {}
    if valid_bq:
        if dep_bq.get("used_usd") is not None:
            bq_charged = max(0.0, float(dep_bq.get("used_usd") or 0.0)) if dep_bq.get("started", True) else 0.0
        else:
            raw_net = valid_bq.get("net_cost_usd") if valid_bq.get("net_cost_usd") is not None else (valid_bq.get("charged_usd") or 0.0)
            bq_charged = max(0.0, float(raw_net))
            if bq_charged < _PAID_EPS:
                bq_charged = 0.0
    else:
        bq_charged = 0.0

    bq_promo_used = max(0.0, float(((valid_bq or {}).get("credit") or {}).get("used_usd") or 0.0)) if valid_bq else 0.0
    snap_bonus_val = float(gcp["credit_left_usd"]) if gcp.get("credit_left_usd") is not None else None
    snap_implied_used = max(0.0, bonus_total - snap_bonus_val) if snap_bonus_val is not None else 0.0
    # Если BigQuery-экспорт включили не с первого дня бонуса, его история неполная (bq_promo_used < траты до сверки).
    # В этом случае опираемся на откалиброванный остаток из Console и вычитаем ВСЕ новые дни после даты сверки (BigQuery + Live),
    # при этом реальные списания с $30 (bq_charged) учитываем сразу и безоговорочно.
    bq_is_partial = bool(valid_bq and snap_bonus_val is not None and bq_promo_used + 0.01 < snap_implied_used)
    prefer_snapshot = bool(
        has_snapshot
        and not bq_is_partial
        and (
            valid_bq is None
            or (snap_at and bq_export_at and snap_at > bq_export_at and bq_charged < _PAID_EPS)
        )
    )

    paid_reason: str | None = None
    first_charge: dict[str, Any] | None = None
    services: list[dict[str, Any]] = []
    export_since: str | None = None

    if valid_bq and bq_is_partial:
        source = "bigquery_hybrid"
        export_since = valid_bq.get("export_since")
        services = list(valid_bq.get("services") or [])
        snap_bonus = float(snap_bonus_val)
        snap_deposit = float(gcp.get("deposit_left_usd") if gcp.get("deposit_left_usd") is not None else deposit_total)
        snap_paid_used = max(0.0, deposit_total - snap_deposit)

        bq_by_day: dict[str, dict[str, Any]] = dict(valid_bq.get("by_day") or {})
        bq_promo_after = 0.0
        unexported_live_after = 0.0
        if snap_day:
            for d_key, row in bq_by_day.items():
                if d_key > snap_day:
                    bq_promo_after += max(0.0, float(row.get("promo_usd") or 0.0))
            for d_key, row in days.items():
                if d_key > snap_day:
                    bot_v = max(0.0, float(row.get("vertex_usd") or 0.0))
                    bq_day_cost = max(0.0, float((bq_by_day.get(d_key) or {}).get("cost_usd") or 0.0))
                    unexported_live_after += max(0.0, bot_v - bq_day_cost)

        if gcp.get("snapshot_vertex_total") is not None and snap_day:
            sum_up_to_snap = sum(float(row.get("vertex_usd") or 0.0) for k, row in days.items() if k <= snap_day)
            snap_day_extra = max(0.0, sum_up_to_snap - float(gcp["snapshot_vertex_total"]))
        else:
            snap_day_extra = 0.0

        live_unexported = snap_day_extra + unexported_live_after
        bonus_after_bq = max(0.0, snap_bonus - bq_promo_after)
        base_paid_used = max(snap_paid_used, bq_charged)

        if expired or bonus_after_bq <= _PAID_EPS or base_paid_used >= _PAID_EPS:
            delta_bonus, delta_paid = 0.0, live_unexported
        else:
            delta_bonus = min(bonus_after_bq, live_unexported)
            delta_paid = max(0.0, live_unexported - delta_bonus)

        bonus_left = max(0.0, bonus_after_bq - delta_bonus)
        bonus_used = max(0.0, bonus_total - bonus_left)
        deposit_used = base_paid_used + delta_paid
        deposit_left = max(0.0, deposit_total - deposit_used)

        if bq_charged >= _PAID_EPS:
            paid_reason = "bigquery_net_charge"
            first_charge = dep_bq.get("first_charge")
        elif snap_paid_used >= _PAID_EPS:
            paid_reason = "manual_snapshot"
        elif delta_paid >= _PAID_EPS:
            paid_reason = "bonus_expired" if expired else "bonus_exhausted"

        bq_today_total = float((valid_bq.get("today") or {}).get("api_usd") or 0.0) + float((valid_bq.get("today") or {}).get("other_usd") or 0.0)
        bq_week_total = float((valid_bq.get("week") or {}).get("api_usd") or 0.0) + float((valid_bq.get("week") or {}).get("other_usd") or 0.0)
        bq_30d_total = float((valid_bq.get("last_30d") or valid_bq.get("month") or {}).get("api_usd") or 0.0) + float((valid_bq.get("last_30d") or valid_bq.get("month") or {}).get("other_usd") or 0.0)
        today_usd = max(bq_today_total, v["today"])
        week_usd = max(bq_week_total, v["week"])
        month_usd = max(bq_30d_total, v["month"])
        basis = f"BigQuery + сверка от {snap_day or '—'} + живой счёт бота"
    elif valid_bq and not prefer_snapshot:
        source = "bigquery_hybrid"
        export_since = valid_bq.get("export_since")
        services = list(valid_bq.get("services") or [])
        bq_paid_used = bq_charged
        # Если в боте были свежие траты Vertex сегодня, которые ещё не дошли до BigQuery
        bq_today_api = float((valid_bq.get("today") or {}).get("api_usd") or 0.0)
        live_delta = max(0.0, v["today"] - bq_today_api)

        base_bonus_left = max(0.0, bonus_total - bq_promo_used)
        if expired or base_bonus_left <= _PAID_EPS or bq_paid_used >= _PAID_EPS:
            delta_bonus, delta_paid = 0.0, live_delta
        else:
            delta_bonus = min(base_bonus_left, live_delta)
            delta_paid = max(0.0, live_delta - delta_bonus)

        bonus_used = min(bonus_total, bq_promo_used + delta_bonus)
        bonus_left = max(0.0, bonus_total - bonus_used)
        deposit_used = bq_paid_used + delta_paid
        deposit_left = max(0.0, deposit_total - deposit_used)

        if bq_paid_used >= _PAID_EPS:
            paid_reason = "bigquery_net_charge"
            first_charge = dep_bq.get("first_charge")
        elif delta_paid >= _PAID_EPS:
            paid_reason = "bonus_expired" if expired else "bonus_exhausted"

        bq_today_total = float((valid_bq.get("today") or {}).get("api_usd") or 0.0) + float((valid_bq.get("today") or {}).get("other_usd") or 0.0)
        bq_week_total = float((valid_bq.get("week") or {}).get("api_usd") or 0.0) + float((valid_bq.get("week") or {}).get("other_usd") or 0.0)
        bq_30d_total = float((valid_bq.get("last_30d") or valid_bq.get("month") or {}).get("api_usd") or 0.0) + float((valid_bq.get("last_30d") or valid_bq.get("month") or {}).get("other_usd") or 0.0)
        today_usd = max(bq_today_total, v["today"])
        week_usd = max(bq_week_total, v["week"])
        month_usd = max(bq_30d_total, v["month"])
        basis = f"BigQuery (экспорт с {export_since or '—'}) + живой счёт бота"
    elif has_snapshot:
        source = "snapshot_live"
        snap_bonus = float(gcp.get("credit_left_usd") if gcp.get("credit_left_usd") is not None else max(0.0, bonus_total - v["total"]))
        snap_deposit = float(gcp.get("deposit_left_usd") if gcp.get("deposit_left_usd") is not None else deposit_total)
        if gcp.get("snapshot_vertex_total") is not None:
            api_after = max(0.0, v["total"] - float(gcp["snapshot_vertex_total"]))
        else:
            since_day = str(gcp.get("credit_left_at") or gcp.get("deposit_left_at") or "")
            api_after = sum(float(row.get("vertex_usd") or 0.0) for k, row in days.items() if k > since_day)

        base_paid_used = max(0.0, deposit_total - snap_deposit)
        if expired or snap_bonus <= _PAID_EPS or base_paid_used > _PAID_EPS:
            delta_bonus, delta_paid = 0.0, api_after
        else:
            delta_bonus = min(snap_bonus, api_after)
            delta_paid = max(0.0, api_after - delta_bonus)

        bonus_left = max(0.0, snap_bonus - delta_bonus)
        bonus_used = max(0.0, bonus_total - bonus_left)
        deposit_used = base_paid_used + delta_paid
        deposit_left = max(0.0, deposit_total - deposit_used)

        if base_paid_used > _PAID_EPS:
            paid_reason = "manual_snapshot"
        elif delta_paid > _PAID_EPS:
            paid_reason = "bonus_expired" if expired else "bonus_exhausted"

        today_usd, week_usd, month_usd = v["today"], v["week"], v["month"]
        basis = f"сверка от {gcp.get('credit_left_at') or gcp.get('deposit_left_at') or '—'} минус новые запросы Vertex"
    else:
        source = "live_only"
        total_used_live = max(0.0, v["total"] + other)
        if expired:
            bonus_used = 0.0
            bonus_left = bonus_total
            deposit_used = total_used_live
            deposit_left = max(0.0, deposit_total - deposit_used)
        else:
            bonus_used = min(bonus_total, total_used_live)
            bonus_left = max(0.0, bonus_total - bonus_used)
            deposit_used = max(0.0, total_used_live - bonus_total)
            deposit_left = max(0.0, deposit_total - deposit_used)

        if deposit_used >= _PAID_EPS:
            paid_reason = "bonus_expired" if expired else "bonus_exhausted"

        today_usd, week_usd, month_usd = v["today"], v["week"], v["month"]
        basis = "живой подсчёт токенов Vertex в боте (для 100% точности по всему GCP сделай сверку или подключи BigQuery)"

    deposit_started = deposit_used >= _PAID_EPS
    bonus_pct = round(min(100.0, max(0.0, (bonus_used / bonus_total * 100.0) if bonus_total > 0 else 100.0)), 1)
    deposit_pct = round(min(100.0, max(0.0, (deposit_used / deposit_total * 100.0) if deposit_total > 0 else 0.0)), 1)

    # Темп расхода и прогноз старта траты $30
    if week_usd > 0:
        daily_burn = week_usd / 7.0
    elif month_usd > 0:
        daily_burn = month_usd / max(1, min(30, int(v["active_days_30d"] or 30)))
    else:
        daily_burn = today_usd

    projected_zero: date | None = None
    if not expired and bonus_left > _PAID_EPS and daily_burn > 0.0001:
        projected_zero = ref_today + timedelta(days=min(3650, int(round(bonus_left / daily_burn))))

    estimated_paid_start: date | None = None
    limiting_factor: str | None = None
    if deposit_started:
        limiting_factor = "already_started"
        estimated_paid_start = ref_today
    elif expired:
        limiting_factor = "expiry_date"
        estimated_paid_start = expires_at
    elif bonus_left <= _PAID_EPS:
        limiting_factor = "credit_exhaustion"
        estimated_paid_start = ref_today
    else:
        candidates: list[tuple[date, str]] = [(expires_at + timedelta(days=1), "expiry_date")]
        if projected_zero is not None:
            candidates.append((projected_zero, "credit_exhaustion"))
        candidates.sort(key=lambda item: item[0])
        estimated_paid_start, limiting_factor = candidates[0]

    guard_enabled = gcloud.deposit_guard_enabled()
    snapshot = {
        "source": source,
        "basis": basis,
        "bq_configured": is_bq_configured,
        "bq_error": err_bq,
        "export_since": export_since,
        "last_export_at": bq_export_at or None,
        "bonus": {
            "total_usd": round(bonus_total, 2),
            "used_usd": round(bonus_used, 2),
            "left_usd": round(bonus_left, 2),
            "used_pct": bonus_pct,
            "start_date": start_date.isoformat() if start_date else None,
            "expires_at": expires_at.isoformat(),
            "days_left": days_left,
            "expired": expired,
            "projected_zero_date": projected_zero.isoformat() if projected_zero else None,
        },
        "deposit": {
            "total_usd": round(deposit_total, 2),
            "used_usd": round(deposit_used, 2),
            "left_usd": round(deposit_left, 2),
            "used_pct": deposit_pct,
            "started": deposit_started,
            "reason": paid_reason,
            "first_charge": first_charge,
            "estimated_start_date": estimated_paid_start.isoformat() if estimated_paid_start else None,
            "limiting_factor": limiting_factor,
        },
        "spend": {
            "today_usd": round(today_usd, 3),
            "week_usd": round(week_usd, 2),
            "month_usd": round(month_usd, 2),
            "daily_burn_usd": round(daily_burn, 3),
            "bot_vertex_today_usd": round(v["today"], 3),
            "bot_vertex_total_usd": round(v["total"], 2),
        },
        "other_cloud_usd": round(other, 2),
        "services": services,
        "guard_enabled": guard_enabled,
        "alerts_enabled": gcloud.billing_alerts_enabled(),
    }
    reason = gcloud.guard_reason(snapshot, valid_bq)
    snapshot.update(guard_triggered=bool(reason), guard_reason=reason)
    return snapshot


def gcp_credit() -> dict[str, Any]:
    """Компактная сводка Google Cloud (совместима с прежними вызовами + включает оба баланса: $300 бонус и $30 депозит)."""
    from . import gcp_billing
    full = gcp_full_status(bq_data=gcp_billing.cached())
    return {
        "credit_total_usd": full["bonus"]["total_usd"],
        "credit_used_usd": full["bonus"]["used_usd"],
        "credit_left_usd": full["bonus"]["left_usd"],
        "expires_at": full["bonus"]["expires_at"],
        "days_left": full["bonus"]["days_left"],
        "expired": full["bonus"]["expired"],
        "deposit_total_usd": full["deposit"]["total_usd"],
        "deposit_used_usd": full["deposit"]["used_usd"],
        "deposit_left_usd": full["deposit"]["left_usd"],
        "deposit_started": full["deposit"]["started"],
        "deposit_estimated_start": full["deposit"]["estimated_start_date"],
        "other_cloud_usd": full["other_cloud_usd"],
        "api_spent_usd": full["spend"]["bot_vertex_total_usd"],
        "api_today_usd": full["spend"]["bot_vertex_today_usd"],
        "guard_enabled": full["guard_enabled"],
        "guard_triggered": full["guard_triggered"],
        "basis": full["basis"],
    }


def evaluate_gcp_alerts(
    full_status: dict[str, Any],
    sent_state: dict[str, str],
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, str]], dict[str, str]]:
    """Вычисляет новые (не отправленные ранее) Telegram-алерты по балансам и сроку Google Cloud."""
    if not full_status.get("alerts_enabled", True):
        return [], dict(sent_state)

    now_iso = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    updated = dict(sent_state)
    alerts: list[dict[str, str]] = []
    bonus = full_status["bonus"]
    dep = full_status["deposit"]

    def _emit(key: str, severity: str, text_ru: str, text_uz: str) -> None:
        if key in updated:
            return
        updated[key] = now_iso
        alerts.append({"key": key, "severity": severity, "text_ru": text_ru, "text_uz": text_uz})

    # 1. КРИТИЧНО: началось использование $30 депозита
    if dep["started"]:
        fc = dep.get("first_charge") or {}
        detail_ru = ""
        detail_uz = ""
        if fc.get("service"):
            svc = html.escape(str(fc["service"]))
            sku = f" ({html.escape(str(fc['sku']))})" if fc.get("sku") else ""
            when = f" · {str(fc.get('at') or fc.get('day') or '')[:16].replace('T', ' ')}"
            detail_ru = f"\nИсточник: <b>{svc}</b>{sku}{when}"
            detail_uz = f"\nManba: <b>{svc}</b>{sku}{when}"
        guard_ru = (
            "\n🛡️ <b>Защита $30 активна:</b> AI-запросы Vertex поставлены на паузу."
            if full_status["guard_triggered"]
            else "\n💡 Можно включить <b>Защиту $30</b> в /cloud, чтобы поставить AI на паузу."
        )
        guard_uz = (
            "\n🛡️ <b>$30 himoyasi faol:</b> Vertex AI so'rovlari pauzada."
            if full_status["guard_triggered"]
            else "\n💡 AI ni pauzaga qo'yish uchun /cloud ichida <b>$30 himoyasini</b> yoqing."
        )
        _emit(
            "paid_started",
            "critical",
            (
                "🚨 <b>Google Cloud: началось списание с $30!</b>\n\n"
                f"Потрачено с депозита: <b>${dep['used_usd']:.2f}</b> / ${dep['total_usd']:.2f}\n"
                f"Остаток депозита: <b>${dep['left_usd']:.2f}</b>\n"
                f"Остаток бонусов: <b>${bonus['left_usd']:.2f}</b>"
                f"{detail_ru}{guard_ru}"
            ),
            (
                "🚨 <b>Google Cloud: $30 depozitdan yechilish boshlandi!</b>\n\n"
                f"Depozitdan sarflandi: <b>${dep['used_usd']:.2f}</b> / ${dep['total_usd']:.2f}\n"
                f"Depozit qoldig'i: <b>${dep['left_usd']:.2f}</b>\n"
                f"Bonus qoldig'i: <b>${bonus['left_usd']:.2f}</b>"
                f"{detail_uz}{guard_uz}"
            ),
        )
        for pct in (95, 80, 50, 25):
            if dep["used_pct"] >= pct:
                for lower in (25, 50, 80, 95):
                    if lower < pct:
                        updated.setdefault(f"paid_pct_{lower}", now_iso)
                _emit(
                    f"paid_pct_{pct}",
                    "critical" if pct >= 80 else "warning",
                    (
                        f"⚠️ <b>Google Cloud: потрачено {pct}% от депозита (${dep['total_usd']:.0f})</b>\n"
                        f"Осталось: <b>${dep['left_usd']:.2f}</b>. Открой /cloud."
                    ),
                    (
                        f"⚠️ <b>Google Cloud: ${dep['total_usd']:.0f} depozitdan {pct}% sarflandi</b>\n"
                        f"Qoldi: <b>${dep['left_usd']:.2f}</b>. /cloud ni oching."
                    ),
                )
                break

    # 2. Пороги расхода $300 бонуса
    for pct in (100, 95, 90, 75, 50):
        if bonus["used_pct"] >= pct:
            for lower in (50, 75, 90, 95, 100):
                if lower < pct:
                    updated.setdefault(f"bonus_pct_{lower}", now_iso)
            _emit(
                f"bonus_pct_{pct}",
                "critical" if pct >= 95 else "warning",
                (
                    f"☁️ <b>Google Cloud: израсходовано {pct}% бонусных кредитов (${bonus['total_usd']:.0f})</b>\n"
                    f"Остаток бонуса: <b>${bonus['left_usd']:.2f}</b> · Депозит: <b>${dep['left_usd']:.2f}</b>\n"
                    "Подробности в /cloud."
                ),
                (
                    f"☁️ <b>Google Cloud: bonus kreditlarning (${bonus['total_usd']:.0f}) {pct}% sarflandi</b>\n"
                    f"Bonus qoldig'i: <b>${bonus['left_usd']:.2f}</b> · Depozit: <b>${dep['left_usd']:.2f}</b>\n"
                    "Tafsilotlar /cloud da."
                ),
            )
            break

    # 3. Обратный отсчёт 3-месячного срока действия бонуса
    exp_iso = str(bonus["expires_at"])
    exp_fmt = date.fromisoformat(exp_iso).strftime("%d.%m.%Y")
    dleft = int(bonus["days_left"])
    if dleft < 0:
        _emit(
            f"expiry_expired_{exp_iso}",
            "critical",
            (
                f"⏰ <b>Google Cloud: срок 3-месячного бонуса истёк ({exp_fmt})!</b>\n"
                f"Новые запросы начнут списываться с депозита <b>${dep['left_usd']:.2f}</b>. Проверь /cloud."
            ),
            (
                f"⏰ <b>Google Cloud: 3 oylik bonus muddati tugadi ({exp_fmt})!</b>\n"
                f"Yangi so'rovlar <b>${dep['left_usd']:.2f}</b> depozitdan yechiladi. /cloud ni tekshiring."
            ),
        )
    else:
        for threshold in (0, 1, 3, 7, 14, 30):
            if dleft <= threshold:
                for looser in (0, 1, 3, 7, 14, 30):
                    if looser > threshold:
                        updated.setdefault(f"expiry_{looser}d_{exp_iso}", now_iso)
                if dleft == 0:
                    ru_t = (
                        f"⏰ <b>Google Cloud: бонус ${bonus['total_usd']:.0f} сгорает СЕГОДНЯ ({exp_fmt})!</b>\n"
                        f"Остаток бонуса: <b>${bonus['left_usd']:.2f}</b> · С завтрашнего дня начнутся списания с <b>${dep['left_usd']:.2f}</b>."
                    )
                    uz_t = (
                        f"⏰ <b>Google Cloud: ${bonus['total_usd']:.0f} bonus BUGUN tugaydi ({exp_fmt})!</b>\n"
                        f"Bonus qoldig'i: <b>${bonus['left_usd']:.2f}</b> · Ertadan <b>${dep['left_usd']:.2f}</b> dan yechiladi."
                    )
                else:
                    ru_t = (
                        f"📅 <b>Google Cloud: до конца 3-месячного бонуса осталось {dleft} дн.</b> (до {exp_fmt})\n"
                        f"Бонус: <b>${bonus['left_usd']:.2f}</b> / ${bonus['total_usd']:.0f} · Депозит: <b>${dep['left_usd']:.2f}</b>"
                    )
                    uz_t = (
                        f"📅 <b>Google Cloud: 3 oylik bonus tugashiga {dleft} kun qoldi</b> ({exp_fmt} gacha)\n"
                        f"Bonus: <b>${bonus['left_usd']:.2f}</b> / ${bonus['total_usd']:.0f} · Depozit: <b>${dep['left_usd']:.2f}</b>"
                    )
                _emit(f"expiry_{threshold}d_{exp_iso}", "critical" if threshold <= 3 else "warning", ru_t, uz_t)
                break

    return alerts, updated


def over_limit() -> bool:
    """Сегодняшний расход ВЛАДЕЛЬЦА дошёл до дневного лимита — экономный режим до полуночи. Клиенты сюда не входят
    (у них свой лимит, user_over_limit) — иначе их чаты съедали бы его живой голос."""
    limit = limit_usd()
    return limit > 0 and spent_today() - clients_spent_today() >= limit


def live_allowed(mode: str = "phone") -> bool:
    """Жёсткий лимит (он выбрал): после дневного лимита живой голос (Gemini Live) до полуночи выключен —
    телефон отвечает в экономном режиме, звонки «позвони мне» — бесплатным голосом. Подъём на фаджр — всегда.
    28.09: «включи лайв режим» — живой голос и после лимита, до полуночи (force_live)."""
    return mode == "wake" or not over_limit() or live_forced()


def force_live(on: bool = True) -> None:
    """Он сам сказал «включи лайв (быстрый) режим» — живой голос до полуночи, даже после лимита; «выключи» — как обычно."""
    st = _load()
    st["live_forced"] = _today() if on else None
    _schedule_save()
    logger.info("billing: живой голос %s до полуночи (его просьба)", "включён" if on else "по лимиту")


def live_forced() -> bool:
    return _load().get("live_forced") == _today()


def _maybe_limit_alert(st: dict[str, Any], day: dict[str, Any]) -> None:
    if limit_usd() <= 0 or day.get("limit_alert") or spent_today() - clients_spent_today() < limit_usd():
        return
    day["limit_alert"] = True
    _schedule_save()
    _notify(f"🟡 <b>Лимит Gemini на сегодня — ${limit_usd():g} — достигнут.</b>\nДо полуночи живой голос (Gemini Live) выключен: "
            "JES на телефоне выполняет команды и отвечает в экономном режиме, камера, экран и звонки «позвони мне» — завтра. "
            "Будильник на фаджр работает как обычно.")


def rate_limited() -> None:
    st = _load()
    st.setdefault("rate_limited", {})
    st["rate_limited"][_today()] = int(st["rate_limited"].get(_today()) or 0) + 1
    _schedule_save()


def is_billing_error(status: int | None, text: str = "") -> bool:
    low = str(text or "").lower()
    return (status == 402 or "payment required" in low or ("prepay" in low and ("balance" in low or "depleted" in low))
            or "insufficient credit" in low or "credits are depleted" in low)


def exhausted(detail: str = "") -> None:
    """Gemini ответил 402: предоплата кончилась — все ключи стоят. Пишем владельцу сразу."""
    st = _load()
    now = datetime.now(timezone.utc)
    st["exhausted_at"] = now.isoformat()
    last = st["alerts"].get("empty")
    _schedule_save()
    if last and now - datetime.fromisoformat(last) < timedelta(hours=3):
        return
    st["alerts"]["empty"] = now.isoformat()
    logger.error("billing: баланс Gemini закончился (402) %s", detail[:200])
    _notify("🔴 <b>Баланс Gemini закончился.</b>\nБот и JES не могут думать и говорить, пока не пополните предоплату "
            "в AI Studio → Billing.\n\nПополнили — напишите мне: «пополнил на 10$».")


# ------------------------------------------------------------------ остаток и прогноз
def _daily_burn(st: dict[str, Any]) -> float:
    """Средний расход в день за последние 7 дней (сегодняшний — пропорционально прошедшей части суток)."""
    days = st.get("days") or {}
    today = _today()
    keys = [k for k in sorted(days) if k < today][-6:]
    total = sum(float(days[k].get("usd") or 0) for k in keys)
    n = len(keys)
    now = datetime.now(timezone(timedelta(hours=5)))
    part = (now.hour * 60 + now.minute) / 1440
    today_usd = float((days.get(today) or {}).get("usd") or 0)
    if part > 0.25:  # к полудню сегодняшний день уже о чём-то говорит
        total += today_usd / part
        n += 1
    elif not n and today_usd:
        total, n = today_usd / max(part, 0.1), 1
    return (total / n) * float(st.get("factor") or 1.0) if n else 0.0


def status() -> dict[str, Any]:
    """Остаток, прогноз и расход — для инструмента ai_status и предупреждений."""
    st = _load()
    factor = float(st.get("factor") or 1.0)
    days = st.get("days") or {}
    today = _today()
    month = today[:7]
    out: dict[str, Any] = {
        "spent_today_usd": round(float((days.get(today) or {}).get("usd") or 0) * factor, 3),
        "spent_month_usd": round(sum(float(v.get("usd") or 0) for k, v in days.items() if k.startswith(month)) * factor, 2),
        "daily_average_usd": round(_daily_burn(st), 3),
        "calls_today": int((days.get(today) or {}).get("calls") or 0),
        "by_kind_today_usd": {k: round(v * factor, 3) for k, v in ((days.get(today) or {}).get("kinds") or {}).items()},
        # Qwen (Alibaba) — отдельный счёт, для сравнения с Gemini
        "qwen_today_usd": round(float(((days.get(today) or {}).get("other") or {}).get("qwen") or 0), 4),
        "qwen_month_usd": round(sum(float((v.get("other") or {}).get("qwen") or 0) for k, v in days.items() if k.startswith(month)), 3),
        "calibration_factor": round(factor, 2),
        "daily_limit_usd": limit_usd(),
        "vertex_credit_used_usd": vertex_spent(),
        "live_voice_today": "выключен до полуночи (дневной лимит)" if over_limit() else "включён",
    }
    # из чего сложился расход сегодня: вид (live/agent/stt/tts…) → тип токенов (звук, текст, кадры, кэш, размышления)
    detail = (days.get(today) or {}).get("detail") or {}
    if detail:
        out["detail_today_usd"] = {k: {p: round(v * factor, 4) for p, v in d.items() if v * factor >= 0.0001} for k, d in detail.items()}
    sessions = [s for s in st.get("sessions") or [] if str(s.get("at") or "").startswith(today)]
    if sessions:
        by_mode: dict[str, dict[str, float]] = {}
        for s in sessions:
            key = f"{s.get('kind')}/{s.get('mode')}" if s.get("mode") else str(s.get("kind"))
            agg = by_mode.setdefault(key, {"count": 0, "usd": 0.0, "sec": 0})
            agg["count"] += 1
            agg["usd"] += float(s.get("usd") or 0)
            agg["sec"] += int(s.get("sec") or 0)
        out["conversations_today"] = {k: {"count": int(v["count"]), "usd": round(v["usd"], 3), "avg_usd": round(v["usd"] / v["count"], 4),
                                          "minutes": round(v["sec"] / 60, 1)} for k, v in by_mode.items()}
        out["last_conversations"] = [{k: s.get(k) for k in ("at", "kind", "mode", "sec", "usd", "said")} for s in sessions[-5:]]
    anchor = st.get("anchor")
    if anchor:
        remaining = float(anchor["usd"]) - float(st.get("spent_since") or 0) * factor
        out["balance_usd"] = round(remaining, 2)
        out["balance_known_at"] = anchor.get("at")
        burn = out["daily_average_usd"]
        if burn > 0:
            out["days_left"] = round(max(remaining, 0) / burn, 1)
        out["need_topup"] = remaining <= LOW_USD or (burn > 0 and remaining / burn <= LOW_DAYS)
        out["urgent"] = remaining <= URGENT_USD or (burn > 0 and remaining / burn <= URGENT_DAYS)
    else:
        out["balance_usd"] = None
        out["note"] = "остаток неизвестен — попроси сказать, сколько сейчас на балансе в AI Studio (Billing), и вызови set_ai_balance"
    if st.get("exhausted_at"):
        out["exhausted"] = True
        out["urgent"] = True
    rl = (st.get("rate_limited") or {}).get(today)
    if rl:
        out["rate_limited_today"] = rl
    return out


def set_balance(usd: float | None = None, topup: float | None = None) -> dict[str, Any]:
    """Он назвал фактический остаток (usd) или сумму пополнения (topup)."""
    st = _load()
    now = datetime.now(timezone.utc).isoformat()
    anchor = st.get("anchor")
    spent = float(st.get("spent_since") or 0)
    if usd is not None:
        usd = max(0.0, float(usd))
        if anchor and spent > 0.2 and topup is None:
            # сверка: сколько реально ушло с прошлой отметки против нашего подсчёта
            real = float(anchor["usd"]) - usd
            if real > 0:
                ratio = max(0.3, min(3.0, real / spent))
                st["factor"] = round(float(st.get("factor") or 1.0) * 0.5 + ratio * 0.5, 3)
        st["anchor"] = {"usd": usd, "at": now}
    elif topup is not None:
        current = (float(anchor["usd"]) - spent * float(st.get("factor") or 1.0)) if anchor else 0.0
        st["anchor"] = {"usd": round(max(current, 0.0) + max(0.0, float(topup)), 2), "at": now}
    else:
        return {"error": "нужна сумма: остаток (balance_usd) или пополнение (topup_usd)"}
    st["spent_since"] = 0.0
    st["alerts"] = {k: v for k, v in (st.get("alerts") or {}).items() if k == "empty"}
    st.pop("exhausted_at", None)
    _save_now()
    return {"ok": True, **status()}


# ------------------------------------------------------------------ предупреждения
def _maybe_alert() -> None:
    global _last_check
    if time.monotonic() - _last_check < 300:
        return
    _last_check = time.monotonic()
    s = status()
    if s.get("balance_usd") is None or not s.get("need_topup"):
        return
    st = _load()
    level = "urgent" if s.get("urgent") else "low"
    now = datetime.now(timezone.utc)
    last = st["alerts"].get(level)
    repeat = timedelta(hours=12 if level == "urgent" else 72)
    if last and now - datetime.fromisoformat(last) < repeat:
        return
    st["alerts"][level] = now.isoformat()
    _schedule_save()
    _notify(alert_text(s))


def alert_text(s: dict[str, Any]) -> str:
    left = f"≈ ${s['balance_usd']:.2f}"
    days = s.get("days_left")
    when = f", хватит примерно на {days:g} дн." if days is not None else ""
    head = "🔴 <b>Срочно пополните Gemini</b>" if s.get("urgent") else "⚠️ <b>Скоро пополнять Gemini</b>"
    return (f"{head}\nОсталось {left}{when} (тратим ~${s.get('daily_average_usd', 0):.2f} в день).\n"
            "AI Studio → Billing → пополнить. Потом напишите мне: «пополнил на 10$».")


def voice_note() -> str:
    """Строка в системный промпт разговора: мало денег или началось списание с $30 — пусть JES скажет об этом сам (раз в 6 часов)."""
    from . import gcloud, gcp_billing

    # Сначала проверяем Google Cloud ($300 бонус + $30 депозит), если работаем через Vertex
    if gcloud.active():
        full = gcp_full_status(bq_data=gcp_billing.cached())
        dep, bonus = full["deposit"], full["bonus"]
        urgent_gcp = dep["started"] or bonus["expired"] or bonus["days_left"] <= 3 or bonus["left_usd"] <= 15.0
        if urgent_gcp:
            st = _load()
            now = datetime.now(timezone.utc)
            last = st["alerts"].get("voice_gcp")
            if not last or now - datetime.fromisoformat(last) >= timedelta(hours=6):
                st["alerts"]["voice_gcp"] = now.isoformat()
                _schedule_save()
                if dep["started"]:
                    return (
                        f"\nВАЖНО: на Google Cloud началось списание с его депозита $30 "
                        f"(потрачено ${dep['used_usd']:.2f}, осталось ${dep['left_usd']:.2f}, бонус ${bonus['left_usd']:.2f}). "
                        "Один раз за разговор коротко предупреди об этом и предложи проверить /cloud."
                    )
                return (
                    f"\nВАЖНО: 3-месячный бонус Google Cloud ($300) скоро заканчивается "
                    f"(осталось ${bonus['left_usd']:.2f}, срок до {bonus['expires_at']}, осталось {max(0, bonus['days_left'])} дн.), "
                    f"после него начнут тратиться его $30. Один раз за разговор коротко предупреди об этом."
                )

    s = status()
    if not (s.get("need_topup") or s.get("exhausted")):
        return ""
    st = _load()
    now = datetime.now(timezone.utc)
    last = st["alerts"].get("voice")
    if last and now - datetime.fromisoformat(last) < timedelta(hours=6):
        return ""
    st["alerts"]["voice"] = now.isoformat()
    _schedule_save()
    days = s.get("days_left")
    return ("\nВАЖНО: на балансе Gemini (AI Studio) осталось ≈ $" + f"{s.get('balance_usd') or 0:.2f}"
            + (f", хватит примерно на {days:g} дн." if days is not None else ".")
            + " Один раз за разговор, после ответа на его просьбу, коротко скажи, что пора пополнить баланс в AI Studio.")


def _notify(text: str) -> None:
    async def send() -> None:
        try:
            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

            from .context import bot_instance, settings

            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💳 Открыть AI Studio", url=TOPUP_URL)]])
            for uid in sorted(settings.allowed_telegram_ids)[:1]:
                await bot_instance().send_message(uid, text, reply_markup=kb)
        except Exception:
            logger.warning("billing: не отправил предупреждение", exc_info=True)

    try:
        asyncio.get_running_loop().create_task(send())
    except RuntimeError:
        pass


__all__ = ["record", "cost", "breakdown", "status", "set_balance", "exhausted", "is_billing_error", "rate_limited", "voice_note", "flush",
           "PRICES", "Meter", "start_session", "end_session", "live_allowed", "force_live", "live_forced", "set_user", "reset_user", "user_spent_today",
           "user_over_limit", "clients_report", "clients_spent_today", "CLIENT_DAILY_LIMIT_USD", "record_free", "free_today",
           "gcp_info", "set_gcp", "gcp_credit", "gcp_full_status", "evaluate_gcp_alerts"]
