"""Gemini: асинхронный клиент + все AI-задачи бота.

Принципы:
- `httpx.AsyncClient` — ни один вызов не блокирует event loop;
- JSON-режим ответа (`responseMimeType`) — модель не «болтает» вокруг JSON;
- `thinkingBudget=0` для простых задач разбора — ответ за ~1 с вместо 5–10;
- короткий retry (3 попытки, ≤ ~6 с суммарно) — ошибка видна быстро.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from . import billing
from . import gcloud, gcp_billing
from . import categories as cats
from .config import Settings

logger = logging.getLogger(__name__)

_RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504}
_MAX_ATTEMPTS = 3

# 27.09 (его выбор «бесплатный ключ Google»): простые вопросы и команды бота с телефона — сначала через ключ проекта
# БЕЗ оплаты (бесплатный уровень Gemini: $0, ~1000 запросов в день; Google может использовать эти тексты для обучения —
# он согласился). Лимит кончился или модель там недоступна — тот же запрос сразу через платный ключ.
import contextvars as _cv  # noqa: E402
import os as _os  # noqa: E402
import time as _time  # noqa: E402

FREE_API_KEY = (_os.getenv("GEMINI_FREE_API_KEY") or "").strip()
_saved_free_key: str | None = None   # ключ, который он прислал боту (secrets_guard сохраняет в DATA_DIR)


def free_key() -> str:
    """Бесплатный ключ: из .env или присланный боту (проверенный и сохранённый). Это ключ AI Studio — пока он закрыт
    (gcloud.studio_allowed(), 09.10: «только Vertex»), ключа «нет»: бесплатный уровень, озвучка и умная модель через него не идут."""
    global _saved_free_key
    if not gcloud.studio_allowed():
        return ""
    if FREE_API_KEY:
        return FREE_API_KEY
    if _saved_free_key is None:
        from .secrets_guard import saved_free_key

        _saved_free_key = saved_free_key()
    return _saved_free_key


def free_status() -> dict[str, Any]:
    """Бесплатный ключ Google — для отчёта «на чём работаем»: есть ли, не на паузе ли по лимиту."""
    now = _time.monotonic()  # паузы считаются по monotonic

    def left(until: float) -> str | None:
        return f"ещё {round((until - now) / 60)} мин" if until > now else None

    return {"configured": bool(free_key()), "smart_model": FREE_SMART_MODEL,
            "paused": left(_free_paused_until), "tts_paused": left(_free_tts_paused_until),
            "smart_blocked": left(_free_smart_blocked_until)}


def free_tts_ready() -> bool:
    """Бесплатная озвучка Google сейчас доступна (ключ есть и дневная квота не кончилась)."""
    return bool(free_key()) and _time.monotonic() > _free_tts_paused_until


def reload_free_key() -> None:
    """Прислали новый ключ — перечитать и снять паузу бесплатного уровня."""
    global _saved_free_key, _free_paused_until
    _saved_free_key = None
    _free_paused_until = 0.0
FREE_PAUSE_S = 3600.0          # бесплатный ответил «лимит» — час идём через платный
# Быстрая и умная Flash-модель + флагманская Pro-модель + ультра-дешёвая Lite для фоновой рутины
LITE_MODEL = (_os.getenv("GEMINI_LITE_MODEL") or "gemini-3.1-flash-lite").strip()
FREE_SMART_MODEL = (_os.getenv("GEMINI_FREE_MODEL") or "gemini-3-flash-preview").strip()
PRO_MODEL = (_os.getenv("GEMINI_PRO_MODEL") or "gemini-3.1-pro-preview").strip()
PRO_BONUS_MIN_USD = 5.0  # ниже $5 остатка бонуса — автоматически возвращаемся на Flash, чтобы не тронуть $30 депозит
# None — бесплатный ключ не использовать; "" — той же моделью; "имя" — этой (умной) моделью через бесплатный ключ
_free_mode: _cv.ContextVar[str | None] = _cv.ContextVar("gemini_free", default=None)
# какой моделью уже начат этот ход агента: «подписи размышлений» модели в истории хода другой модели не подходят —
# поэтому весь ход (все шаги с инструментами) идёт одной моделью, даже если бесплатный лимит кончился посреди хода
_turn_model: _cv.ContextVar[str | None] = _cv.ContextVar("gemini_turn_model", default=None)
# 07.10 автоподбор вакансий: «AI Studio вообще не надо, только Vertex» — запросы внутри vertex_only() идут только в Vertex AI
# (кредит Google Cloud), без отката на баланс AI Studio, и не зависят от переключателя «Gemini через…»
_vertex_only: _cv.ContextVar[bool] = _cv.ContextVar("vertex_only", default=False)


class vertex_only:  # noqa: N801 — менеджер контекста: `with vertex_only(): await ai.assess_vacancy(...)`
    def __enter__(self) -> "vertex_only":
        self._token = _vertex_only.set(True)
        return self

    def __exit__(self, *exc: object) -> None:
        _vertex_only.reset(self._token)


_free_paused_until = 0.0
_free_tts_paused_until = 0.0      # бесплатный ключ не дал озвучку — час озвучиваем платным
_free_smart_blocked_until = 0.0   # умная модель на бесплатном уровне недоступна / её лимит кончился — до этого времени не пробуем
# 28.09: 3.8/3.7 Flash не принимают thinkingLevel «minimal» (400) — им «low»; новые такие модели запоминаются по ответу
_NO_MINIMAL: set[str] = {"gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.1-pro-preview", "gemini-3-pro-preview"}


def _free_pause(body: str) -> float:
    """Сколько не трогать бесплатный ключ после «429»: дневной лимит — час; лимит в минуту — сколько просит Google
    (retryDelay, обычно секунды; 28.09: пауза на час из-за минутного лимита уводила всё в платный)."""
    text = str(body or "")
    if "PerDay" in text or "per day" in text.lower():
        return FREE_PAUSE_S
    m = re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', text) or re.search(r"retry in (\d+(?:\.\d+)?)\s*s", text, re.IGNORECASE)
    return min(float(m.group(1)) + 1.0, 120.0) if m else 60.0


def _adapt(model: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Настройки запроса под модель: «minimal» размышлений → «low» там, где minimal не поддерживается."""
    gc = payload.get("generationConfig") or {}
    tc = gc.get("thinkingConfig") or {}
    if model.startswith("gemini-4-"):
        gc = {k: v for k, v in gc.items() if k not in {"temperature", "topP", "topK"}}
        if "thinkingBudget" in tc:
            gc["thinkingConfig"] = thinking_config(model, int(tc["thinkingBudget"]))
        elif str(tc.get("thinkingLevel", "")).lower() == "minimal":
            gc["thinkingConfig"] = {**tc, "thinkingLevel": "low"}
        return {**payload, "generationConfig": gc}
    if model in _NO_MINIMAL and str(tc.get("thinkingLevel") or "").lower() == "minimal":
        return {**payload, "generationConfig": {**gc, "thinkingConfig": {**tc, "thinkingLevel": "low"}}}
    return payload


def bonus_pro_allowed() -> bool:
    """Можно ли подключать Pro-модель на сложные задачи: только пока работает Vertex AI,
    бонусные $300 не истекли и в запасе > $5, а депозит $30 не затронут."""
    if not gcloud.active():
        return False
    try:
        st = billing.gcp_full_status(bq_data=gcp_billing.cached())
        bonus = st.get("bonus") or {}
        dep = st.get("deposit") or {}
        if st.get("guard_triggered") or dep.get("started") or bonus.get("expired"):
            return False
        return float(bonus.get("left_usd") or 0.0) > PRO_BONUS_MIN_USD
    except Exception:
        return False


ARGON = "gemini-4-argon"
HYDROGEN = "gemini-4-hydrogen"
FAST_CHAT = "gemini-3-flash-preview"  # 18.12 бенчмарк Vertex: 8/8 (100%), 1.39s, 0% 429 (3.8-flash зависал на 40s)
_model_pauses: dict[str, float] = {}
_model_strikes: dict[str, int] = {}
_PAUSE_STEPS_S = (180.0, 600.0, 1800.0)  # экспоненциальный кулдаун при повторных 429: 3м → 10м → 30м


def fast_lite_model() -> str:
    """Уровень 1 (ультра-дёшево и быстро, $0.25/$1.50, 0.78s, 8/8 в бенчмарке):
    оценка вакансий, разбор чеков/еды/финансов, инспекция баннеров, сжатие памяти."""
    return LITE_MODEL


def pro_model() -> str:
    if gcloud.jes_v4():
        return ARGON
    return PRO_MODEL if bonus_pro_allowed() else smart_model()


def smart_model() -> str:
    return HYDROGEN if gcloud.jes_v4() else FREE_SMART_MODEL


def analysis_model() -> str:
    return pro_model() if gcloud.jes_v4() else smart_model()


def use_owner_model(tier: str) -> _cv.Token:
    return use_pro() if tier == "pro" else use_smart()


def use_pro() -> _cv.Token:
    return _smart_turn.set(pro_model())


def use_smart() -> _cv.Token:
    return _smart_turn.set(smart_model())


def reset_smart(token: _cv.Token) -> None:
    try:
        _smart_turn.reset(token)
    except ValueError:
        pass


def use_free(model: str | None = None) -> _cv.Token:
    """Дальше в этой задаче запросы Gemini — сначала бесплатным ключом (если он задан); model — какой моделью отвечать
    через него (умнее), иначе той же. Новый ход — модель хода ещё не выбрана."""
    _turn_model.set(None)
    return _free_mode.set(model or "")


def reset_free(token: _cv.Token) -> None:
    try:
        _free_mode.reset(token)
    except ValueError:
        pass
_BASE_DELAY = 0.8
_MAX_DELAY = 4.0


def _backoff(attempt: int) -> float:
    delay = min(_BASE_DELAY * (2 ** (attempt - 1)), _MAX_DELAY)
    return delay + random.uniform(0, delay * 0.25)


FAST_TTS_MODEL = "gemini-3.8-flash-lite-tts"   # ответы Джарвиса на телефоне (экономный режим), потоком

# 30.09 его выбор: планы, советы, идеи, разбор дня — «умной» моделью (Gemini 3.8 Flash, есть и на Vertex, и в AI Studio);
# быстрые дела и голос остаются на быстрой. Чат владельца тоже: когда бесплатный ключ не используется, ход идёт этой моделью.
_smart_turn: _cv.ContextVar[str | None] = _cv.ContextVar("smart_turn", default=None)
TTS_CACHE_MAX_CHARS = 90      # короткие фразы повторяются («Да, сэр, слышу вас», «Секунду») — их храним на диске
TTS_CACHE_FILES = 3000
_TTS_CACHE_CHUNK = 9600       # из кэша — кусками по 0.2 с, как из потока


def tts_model_now(model: str = FAST_TTS_MODEL) -> str:
    """Какая модель озвучки звучит сейчас: в Vertex — своя (gcloud.VERTEX_MODELS). Записанные фразы хранятся по ней —
    голоса разных моделей не смешиваются."""
    return gcloud.vertex_model(model) if gcloud.use_vertex(model) else model


def voice_tag(voice: str) -> str:
    """Ключ записей голоса: как раньше для 3.8 Flash-Lite TTS (старые записи остаются), с моделью — для другой."""
    now = tts_model_now()
    return voice if now == FAST_TTS_MODEL else f"{voice}@{now}"


def _tts_cache_path(model: str, voice: str, text: str, language: str | None = None) -> Path | None:
    """Файл озвучки короткой фразы (29.09 его просьба «записать голоса, чтобы не тратить каждый раз токены»).
    Только на сервере (DATA_DIR задан) — тесты и локальный запуск диск не трогают."""
    folder = _os.getenv("DATA_DIR")
    text = " ".join(str(text or "").split())
    if not folder or not text or len(text) > TTS_CACHE_MAX_CHARS:
        return None
    import hashlib

    key = f"{model}|{voice}|{text}" + (f"|{language}" if language else "")   # без языка ключ прежний — записанные фразы остаются
    return Path(folder) / "tts_cache" / (hashlib.sha1(key.encode()).hexdigest()[:20] + ".pcm")


def _tts_cache_save(path: Path | None, pcm: bytes) -> None:
    if path is None or len(pcm) < 4800:  # меньше 0.1 с — обрывок, не храним
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pcm)
        files = list(path.parent.glob("*.pcm"))
        if len(files) > TTS_CACHE_FILES:  # старые (давно не звучавшие) — удаляем
            for old in sorted(files, key=lambda f: f.stat().st_mtime)[: len(files) - TTS_CACHE_FILES + 300]:
                old.unlink(missing_ok=True)
    except Exception:
        logger.warning("TTS cache: не сохранил", exc_info=True)


def _usage_kind(model: str, payload: dict[str, Any]) -> str:
    """Для отчёта о расходе: на что ушли деньги."""
    if "tts" in model:
        return "tts"
    if payload.get("tools"):
        return "agent"  # и голосовой ход экономного режима (звук + инструменты) — это агент, а не расшифровка
    mimes = {str((p.get("inline_data") or p.get("inlineData") or {}).get("mime_type") or (p.get("inline_data") or p.get("inlineData") or {}).get("mimeType") or "")
             for c in payload.get("contents") or [] for p in (c.get("parts") or []) if isinstance(p, dict)}
    if any(m.startswith("audio") for m in mimes):
        return "stt"
    if any(m.startswith("image") for m in mimes):
        return "vision"
    return "agent" if payload.get("tools") else "text"


# ----------------------------------------------------------------- dataclasses
@dataclass
class CalorieEstimate:
    meal_desc: str
    calories: int | None
    protein: float | None
    fat: float | None
    carbs: float | None
    confidence: float | None
    advice: str | None = None


@dataclass
class AgentStep:
    """Ответ модели за один ход агента."""

    parts: list[dict[str, Any]]  # сырые части ответа (для истории)
    text: str  # текст ответа (если модель не зовёт инструменты)
    calls: list[tuple[str, dict[str, Any]]]  # вызовы инструментов (name, args)
    finish: str = ""


@dataclass
class VacancySection:
    title: str
    items: list[str] = field(default_factory=list)


@dataclass
class VacancyData:
    headline: str
    intro: str | None
    company: str | None
    region_tag: str
    address: str | None
    salary: str | None
    schedule: str | None
    requirements: list[str] = field(default_factory=list)
    benefits: list[str] = field(default_factory=list)
    duties: list[str] = field(default_factory=list)
    extra_sections: list[VacancySection] = field(default_factory=list)
    phone: str | None = None
    telegram: str | None = None
    image_prompt: str | None = None
    # 07.10 короткие тексты для плаката (автоподбор): крупный шрифт не терпит длинных фраз, а обрезка с «…» рисуется буквально
    short_title: str | None = None
    short_salary: str | None = None
    short_schedule: str | None = None
    short_place: str | None = None
    short_perks: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- json utils
def _repair_json(raw: str) -> str:
    """Мягкая починка частых огрехов JSON от LLM: висячие запятые, кривые \\u-экранирования, управляющие символы."""
    s = raw.strip()
    # Заменяем сырые переносы/табы внутри кавычек и управляющие символы
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", s)
    # Некорректные \uXXXX (не 4 hex-цифры) → экранированный слеш
    s = re.sub(r"\\u(?![0-9a-fA-F]{4})", r"\\\\u", s)
    # Висячие запятые перед } или ]
    s = re.sub(r",(\s*[}\]])", r"\1", s)
    return s


def _loads_relaxed(chunk: str) -> Any:
    try:
        return json.loads(chunk)
    except json.JSONDecodeError:
        return json.loads(_repair_json(chunk))


def extract_json(text: str) -> Any:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    if cleaned.startswith("{") or cleaned.startswith("["):
        try:
            return _loads_relaxed(cleaned)
        except json.JSONDecodeError:
            pass
    for opener, closer in (("{", "}"), ("[", "]")):
        first = cleaned.find(opener)
        last = cleaned.rfind(closer)
        if first != -1 and last > first:
            return _loads_relaxed(cleaned[first : last + 1])
    raise ValueError("JSON not found in model response")


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None


def _clean_text(value: Any, *, max_len: int = 300) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip(" -–—")
    if not text or text == "-" or text.lower() in {"null", "none", "yo'q", "нет"}:
        return None
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _clean_list(value: Any, *, max_items: int = 30, max_len: int = 240) -> list[str]:
    if value is None:
        return []
    chunks = re.split(r"[\n;]+", value) if isinstance(value, str) else (value if isinstance(value, list) else [value])
    result: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        text = re.sub(r"^[\-*•·▪️✅❗️⚠️📌👉➡️]+\s*", "", str(chunk or "").strip())
        text = _clean_text(text, max_len=max_len)
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
        if len(result) >= max_items:
            break
    return result


def thinking_config(model: str, budget: int | None) -> dict[str, Any] | None:
    """Настройка «размышлений» под поколение модели: 2.5 — thinkingBudget (токены),
    3.x — thinkingLevel (minimal/low/medium/high; по умолчанию у 3.x — high, т.е. медленно)."""
    if budget is None:
        return None
    if model.startswith("gemini-4-"):
        return {"thinkingLevel": "low" if budget <= 512 else "medium" if budget <= 2048 else "high"}
    if "gemini-3" in model:
        level = "minimal" if budget <= 0 else "low" if budget <= 512 else "medium" if budget <= 2048 else "high"
        return {"thinkingLevel": level}
    if "2.5" in model:
        return {"thinkingBudget": int(budget)}
    return None


def _output_cap(model: str, max_tokens: int, tc: dict[str, Any] | None) -> int:
    """Запас maxOutputTokens для моделей с размышлением: thinking-токены списываются из того же лимита,
    поэтому без запаса gemini-3.8-flash обрезает JSON или ответ на полуслове (MAX_TOKENS)."""
    if not tc:
        return max_tokens
    lvl = str(tc.get("thinkingLevel") or "").lower()
    if lvl == "low":
        return min(16384, max(max_tokens, 2048) + 2048)
    if lvl == "medium":
        return min(16384, max(max_tokens, 3072) + 4096)
    if lvl == "high":
        return min(16384, max(max_tokens, 4096) + 6144)
    tb = int(tc.get("thinkingBudget") or 0)
    if tb > 0:
        return min(16384, max_tokens + tb)
    return max_tokens


_VERTEX_FALLBACKS: dict[str, tuple[str, ...]] = {
    ARGON: (HYDROGEN, FAST_CHAT),
    HYDROGEN: (FAST_CHAT, "gemini-3.1-flash-lite", "gemini-2.5-flash"),
    "gemini-3.1-pro-preview": ("gemini-3-flash-preview", "gemini-2.5-flash"),
    "gemini-2.5-pro": ("gemini-3-flash-preview", "gemini-2.5-flash"),
    "gemini-3-flash-preview": ("gemini-3.1-flash-lite", "gemini-2.5-flash"),
    "gemini-3.8-flash": ("gemini-3-flash-preview", "gemini-2.5-flash"),
    "gemini-2.5-flash": ("gemini-3-flash-preview", "gemini-3.1-flash-lite"),
    "gemini-3.1-flash-lite": ("gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-3-flash-preview"),
    "gemini-3.5-flash-lite": ("gemini-3.1-flash-lite", "gemini-2.5-flash"),
}


def _tool_turn_in_progress(payload: dict[str, Any]) -> bool:
    """Only a new user turn can change provider model. Preserve signed calls and results."""
    for item in reversed(payload.get("contents") or []):
        for part in item.get("parts") or []:
            if isinstance(part, dict) and any(k in part for k in (
                "functionCall", "functionResponse", "function_call", "function_response",
                "thoughtSignature", "thought_signature",
            )):
                return True
        if item.get("role") == "user":
            break
    return False


def _adapt_for_fallback(model: str, payload: dict[str, Any]) -> dict[str, Any]:
    """При переключении на запасную модель (например 3.8 -> 2.5) подстраиваем thinkingConfig, чтобы не поймать 400."""
    gc = dict(payload.get("generationConfig") or {})
    tc = gc.get("thinkingConfig")
    if isinstance(tc, dict):
        if "2.5" in model and "thinkingLevel" in tc:
            lvl = str(tc.get("thinkingLevel") or "").lower()
            gc["thinkingConfig"] = {"thinkingBudget": 0 if lvl == "minimal" else 512 if lvl == "low" else 1024}
        elif "gemini-3" not in model and "gemini-4" not in model and "2.5" not in model:
            gc.pop("thinkingConfig", None)
    return _adapt(model, {**payload, "generationConfig": gc})


class AIService:
    def __init__(self, settings: Settings) -> None:
        self.api_key = settings.gemini_api_key
        self.text_model = settings.gemini_model
        self.vision_model = settings.gemini_vision_model
        self.transcribe_model = settings.gemini_transcribe_model
        self.agent_model = settings.agent_model
        if gcloud.jes_v4():
            self.text_model = self.agent_model = self.vision_model = self.transcribe_model = HYDROGEN
        self.tts_model: str | None = None  # выбирается в ensure_models, если доступна
        self._request_status = _cv.ContextVar("vertex_http_status", default=None)
        self.base_url = "https://generativelanguage.googleapis.com/v1beta/models"
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(90.0, connect=15.0),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            # ключ AI Studio клиенту не даём, пока AI Studio закрыт: каждый запрос в Vertex несёт свой ключ (gcloud.headers())
            headers={"x-goog-api-key": self.api_key} if gcloud.studio_allowed() and self.api_key else {},
        )

    async def close(self) -> None:
        try:
            await self._client.aclose()
        except Exception:
            pass

    # ------------------------------------------------------------- models
    async def list_available_models(self) -> set[str]:
        if not gcloud.studio_allowed():
            return set()
        response = await self._client.get(self.base_url, params={"pageSize": 200})
        response.raise_for_status()
        names: set[str] = set()
        for item in response.json().get("models", []) or []:
            if "generateContent" not in (item.get("supportedGenerationMethods") or []):
                continue
            name = str(item.get("name") or "").split("/")[-1]
            if name:
                names.add(name)
        return names

    async def ensure_models(self) -> None:
        """Если модель из env недоступна для ключа — подменяем на рабочую."""
        if not gcloud.studio_allowed():
            # список моделей — запрос в AI Studio, а он закрыт: модели из .env как есть (в Vertex они проверены), озвучка — модель Vertex
            self.tts_model = gcloud.vertex_model(FAST_TTS_MODEL)
            logger.info("Gemini: только Vertex AI (AI Studio закрыт) — models text=%s vision=%s transcribe=%s agent=%s tts=%s",
                        self.text_model, self.vision_model, self.transcribe_model, self.agent_model, self.tts_model)
            return
        try:
            available = await self.list_available_models()
        except Exception as exc:
            logger.warning("Could not list Gemini models, keeping configured ones: %s", exc)
            return
        if not available:
            return
        preferred = ["gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-3.1-flash-lite", "gemini-2.5-flash-lite", "gemini-flash-latest", "gemini-2.0-flash"]
        newer = sorted(n for n in available if n.startswith("gemini-3") and "flash" in n and "tts" not in n and "image" not in n)
        if newer:
            logger.info("Newer Gemini flash models available for this key: %s", ", ".join(newer))

        def pick(current: str) -> str:
            if current in available:
                return current
            for candidate in preferred:
                if candidate in available:
                    logger.warning("Model '%s' unavailable, using '%s' instead", current, candidate)
                    return candidate
            logger.error("No preferred Gemini model available; keeping '%s'", current)
            return current

        self.text_model = pick(self.text_model)
        self.vision_model = pick(self.vision_model)
        self.transcribe_model = pick(self.transcribe_model)
        self.agent_model = pick(self.agent_model)
        self.tts_model = next((m for m in ("gemini-2.5-flash-preview-tts", "gemini-2.5-pro-preview-tts") if m in available), None)
        logger.info("Gemini TTS model: %s", self.tts_model or "unavailable")
        logger.info("Gemini models: text=%s vision=%s transcribe=%s agent=%s", self.text_model, self.vision_model, self.transcribe_model, self.agent_model)

    # ------------------------------------------------------------- core call
    async def _post(self, model: str, payload: dict[str, Any]) -> dict[str, Any]:
        """POST generateContent с коротким retry на временные ошибки. Возвращает сырой JSON."""
        global _free_paused_until, _free_smart_blocked_until
        url = f"{self.base_url}/{model}:generateContent"
        mode = _free_mode.get()
        if mode is not None:
            turn = _turn_model.get()
            key = free_key()
            if key and _time.monotonic() > _free_paused_until:
                if turn:
                    tries = [turn]
                else:
                    tries = [mode] if mode and mode != model and _time.monotonic() > _free_smart_blocked_until else []
                    tries.append(model)
                i = 0
                while i < len(tries):
                    use = tries[i]
                    i += 1
                    try:
                        response = await self._client.post(f"{self.base_url}/{use}:generateContent", json=_adapt(use, payload),
                                                           headers={"x-goog-api-key": key})
                    except (httpx.TimeoutException, httpx.NetworkError) as exc:
                        logger.info("free key: %s — через платный", type(exc).__name__)
                        break
                    if response.status_code == 200:
                        data = response.json()
                        billing.record_free(use, data.get("usageMetadata"))
                        _turn_model.set(use)
                        return data
                    logger.info("free key %s: %s %s", use, response.status_code, response.text[:160])
                    if response.status_code == 400 and "thinking level minimal" in response.text.lower() and use not in _NO_MINIMAL:
                        _NO_MINIMAL.add(use)  # новая «привередливая» модель — запомнили, сразу ещё раз с «low»
                        tries.insert(i, use)
                        continue
                    if use != model and not turn and response.status_code in {429, 400, 403, 404}:
                        # умной на бесплатном уровне нет или её лимит кончился — бесплатно той же, что и раньше
                        _free_smart_blocked_until = _time.monotonic() + (_free_pause(response.text) if response.status_code == 429 else 6 * FREE_PAUSE_S)
                        continue
                    if response.status_code in {429, 403, 400, 404}:
                        _free_paused_until = _time.monotonic() + (_free_pause(response.text) if response.status_code == 429 else FREE_PAUSE_S)
                    break
            # платный — той же моделью, какой начат ход (иначе Google отклонит чужие «подписи размышлений»)
            model = turn or model
            url = f"{self.base_url}/{model}:generateContent"
            _turn_model.set(model)
        payload = _adapt(model, payload)
        if _vertex_only.get() or not gcloud.studio_allowed():
            if not gcloud.vertex_key():
                raise RuntimeError("нет VERTEX_API_KEY — этот запрос только через Vertex AI")
            data = await self._vertex_route(model, payload)
            if data is None:
                raise RuntimeError(f"Vertex AI не ответил ({gcloud.status().get('error') or 'нет ответа'}) — этот запрос в AI Studio не отправляем")
            return data
        if gcloud.use_vertex(model) and (data := await self._post_vertex(model, payload)) is not None:
            return data
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                response = await self._client.post(url, json=payload)
                if response.status_code in _RETRY_STATUSES:
                    if response.status_code == 429:
                        billing.rate_limited()
                    raise httpx.HTTPStatusError(
                        f"Gemini transient {response.status_code}: {response.text[:200]}",
                        request=response.request,
                        response=response,
                    )
                response.raise_for_status()
                data = response.json()
                billing.record(model, data.get("usageMetadata"), kind=_usage_kind(model, payload))
                return data
            except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.NetworkError) as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status is not None and status not in _RETRY_STATUSES:
                    body = getattr(getattr(exc, "response", None), "text", "")
                    logger.error("Gemini request rejected (%s): %s %s", status, exc, str(body)[:300])
                    if billing.is_billing_error(status, str(body)):
                        billing.exhausted(str(body))
                    raise
                if attempt >= _MAX_ATTEMPTS:
                    logger.error("Gemini call failed after %d attempts (%s): %s", attempt, model, exc)
                    raise
                delay = _backoff(attempt)
                logger.warning("Gemini transient error %d/%d (%s): %s — retry in %.1fs", attempt, _MAX_ATTEMPTS, model, exc, delay)
                await asyncio.sleep(delay)
        raise RuntimeError("unreachable")

    @property
    def _last_vertex_status(self) -> int | None:
        return self._request_status.get()

    @_last_vertex_status.setter
    def _last_vertex_status(self, value: int | None) -> None:
        self._request_status.set(value)

    async def _vertex_route(self, model: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        if _tool_turn_in_progress(payload):
            return await self._post_vertex(model, payload, attempts=_MAX_ATTEMPTS)
        for candidate in (model, *_VERTEX_FALLBACKS.get(model, ())):
            if _time.monotonic() < _model_pauses.get(candidate, 0):
                continue
            body = payload if model == candidate else _adapt_for_fallback(candidate, payload)
            if candidate != model:
                logger.info("Vertex fallback %s -> %s", model, candidate)
            if candidate in (ARGON, HYDROGEN):
                try:
                    async with asyncio.timeout(25 if candidate == ARGON else 12):
                        data = await self._post_vertex(candidate, body, attempts=1)
                except TimeoutError:
                    self._last_vertex_status = None
                    data = None
                if data is None and self._last_vertex_status in {None, 429, 503, 504}:
                    strike = _model_strikes.get(candidate, 0)
                    _model_strikes[candidate] = strike + 1
                    pause_s = _PAUSE_STEPS_S[min(strike, len(_PAUSE_STEPS_S) - 1)]
                    _model_pauses[candidate] = _time.monotonic() + pause_s
                elif data is not None:
                    _model_strikes.pop(candidate, None)
            else:
                data = await self._post_vertex(candidate, body, attempts=_MAX_ATTEMPTS if model == candidate else 2)
            if data is not None:
                if _smart_turn.get() == model and model != candidate and payload.get("tools"):
                    _smart_turn.set(candidate)
                return data
            if self._last_vertex_status in {401, 403}:
                break
        return None

    async def _post_vertex(self, model: str, payload: dict[str, Any], *, attempts: int = 1, kind: str | None = None) -> dict[str, Any] | None:
        """29.09: сначала Vertex AI (кредит Google Cloud, bot/gcloud.py). Не вышло — None, и запрос идёт в AI Studio
        (если он не закрыт — тогда вызывающий бросает ошибку). attempts > 1 — повторы на временных сбоях."""
        if (reason := gcloud.guard_block_reason()):
            raise gcloud.CloudBudgetGuardError(reason)
        self._last_vertex_status = None
        for attempt in range(1, attempts + 1):
            try:
                response = await self._client.post(gcloud.url(model, "generateContent"), json=payload, headers=gcloud.headers())
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                status, body = None, type(exc).__name__
            else:
                if response.status_code == 200:
                    self._last_vertex_status = 200
                    data = response.json()
                    gcloud.ok()
                    billing.record(model, data.get("usageMetadata"), kind=kind or _usage_kind(model, payload), provider="vertex")
                    return data
                status, body = response.status_code, response.text
            self._last_vertex_status = status
            if (status is None or status in _RETRY_STATUSES) and attempt < attempts:
                delay = _backoff(attempt)
                logger.warning("Vertex transient error %d/%d (%s): %s — retry in %.1fs", attempt, attempts, model, status or body, delay)
                await asyncio.sleep(delay)
                continue
            gcloud.failed(model, status, body)
            return None
        return None

    @staticmethod
    def _first_candidate(data: dict[str, Any]) -> dict[str, Any]:
        candidates = data.get("candidates") or []
        if not candidates:
            reason = (data.get("promptFeedback") or {}).get("blockReason")
            raise ValueError(f"Gemini returned no candidates (block={reason})")
        return candidates[0]

    async def generate(
        self,
        parts: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        json_mode: bool = True,
        thinking_budget: int | None = 0,
        max_tokens: int = 2048,
    ) -> str:
        model = model or self.text_model
        tc = thinking_config(model, thinking_budget)
        gen_config: dict[str, Any] = {"temperature": temperature, "maxOutputTokens": _output_cap(model, max_tokens, tc)}
        if json_mode:
            gen_config["responseMimeType"] = "application/json"
        if tc is not None:
            gen_config["thinkingConfig"] = tc
        payload = {"contents": [{"role": "user", "parts": parts}], "generationConfig": gen_config}
        candidate = self._first_candidate(await self._post(model, payload))
        content_parts = (candidate.get("content") or {}).get("parts") or []
        text = "\n".join(p.get("text", "") for p in content_parts if isinstance(p, dict) and p.get("text") and not p.get("thought")).strip()
        if not text:
            raise ValueError(f"Gemini returned empty text (finish={candidate.get('finishReason')})")
        if candidate.get("finishReason") == "MAX_TOKENS":
            logger.warning("Gemini hit MAX_TOKENS for model %s", model)
        return text

    async def embed(self, text: str, *, dim: int = 256) -> list[float] | None:
        """Семантический эмбеддинг (256d Matryoshka) через Vertex/Gemini для jarvis_brain.
        Уважает защиту $30 и при недоступности эндпоинта ставит паузу, чтобы не тормозить бот."""
        clean = " ".join(str(text or "").split())[:2000]
        if not clean:
            return None
        now = _time.monotonic()
        if now < getattr(self, "_embed_paused_until", 0.0):
            return None
        if gcloud.guard_block_reason():
            return None
        key = gcloud.vertex_key()
        try:
            if key:
                for model in ("gemini-embedding-001", "text-embedding-004"):
                    url = f"{gcloud.VERTEX_BASE}/{model}:predict"
                    payload = {"instances": [{"content": clean}], "parameters": {"outputDimensionality": dim}}
                    resp = await self._client.post(url, json=payload, headers={"x-goog-api-key": key}, timeout=6.0)
                    if resp.status_code == 200:
                        preds = (resp.json() or {}).get("predictions") or []
                        vals = ((preds[0].get("embeddings") or {}).get("values") or []) if preds else []
                        if len(vals) == dim:
                            return [float(x) for x in vals]
                    if resp.status_code in {401, 403, 404}:
                        continue
                    break
            if gcloud.studio_allowed() and self.api_key:
                url = f"{self.base_url}/text-embedding-004:embedContent"
                payload = {"content": {"parts": [{"text": clean}]}, "outputDimensionality": dim}
                resp = await self._client.post(url, json=payload, timeout=6.0)
                if resp.status_code == 200:
                    vals = ((resp.json() or {}).get("embedding") or {}).get("values") or []
                    if len(vals) == dim:
                        return [float(x) for x in vals]
        except Exception:
            logger.debug("ai.embed failed", exc_info=True)
        # Если эндпоинт недоступен для ключа — не дёргаем 6 часов (локальный sqlite-vec + FTS5 работает за <3 мс)
        self._embed_paused_until = now + 6 * 3600.0
        return None

    async def agent_step(
        self,
        contents: list[dict[str, Any]],
        *,
        system: str,
        tools: list[dict[str, Any]],
        model: str | None = None,
        temperature: float = 0.2,
        thinking_budget: int | None = 0,
        max_tokens: int = 2048,
    ) -> AgentStep:
        """Один ход агента с function calling: модель либо зовёт инструменты, либо отвечает текстом.

        `contents` — полная история (user/model/functionResponse) в формате Gemini; части ответа
        модели возвращаются как есть (включая thoughtSignature), чтобы их можно было положить в историю."""
        model = model or _smart_turn.get() or self.agent_model
        tc = thinking_config(model, thinking_budget)
        gen_config: dict[str, Any] = {"temperature": temperature, "maxOutputTokens": _output_cap(model, max_tokens, tc)}
        if tc is not None:
            gen_config["thinkingConfig"] = tc
        payload: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": contents,
            "generationConfig": gen_config,
        }
        if tools:
            payload["tools"] = [{"functionDeclarations": tools}]
            payload["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}
        candidate = self._first_candidate(await self._post(model, payload))
        parts = [p for p in ((candidate.get("content") or {}).get("parts") or []) if isinstance(p, dict)]
        calls: list[tuple[str, dict[str, Any]]] = []
        texts: list[str] = []
        for part in parts:
            call = part.get("functionCall")
            if isinstance(call, dict) and call.get("name"):
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                calls.append((str(call["name"]), args))
            elif part.get("text") and not part.get("thought"):
                texts.append(str(part["text"]))
        finish = str(candidate.get("finishReason") or "")
        if finish == "MAX_TOKENS":
            logger.warning("Gemini agent hit MAX_TOKENS for model %s", model)
        return AgentStep(parts=parts, text="\n".join(texts).strip(), calls=calls, finish=finish)

    async def search(self, query: str, *, lang: str = "ru", context: str = "") -> str:
        """Поиск в интернете через Google Search grounding: модель сама ищет и отвечает по найденному.
        context — последние реплики разговора: короткое «а сколько ему лет?» ищется уже с предметом."""
        language = "узбекском (латиница)" if lang == "uz" else "русском"
        ask = query if not context else f"{context}\n\nЗапрос (если в нём нет предмета — предмет из разговора выше): {query}"
        payload = {
            "systemInstruction": {"parts": [{"text": f"Найди в интернете и ответь по существу на {language} языке, 2–8 строк, без markdown. "
                                                      "Свежие факты, цифры, даты. Если найти не удалось — так и скажи."}]},
            "contents": [{"role": "user", "parts": [{"text": ask}]}],
            "tools": [{"google_search": {}}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 1024},
        }
        from . import billing

        billing.count_search()
        candidate = self._first_candidate(await self._post(self.text_model, payload))
        texts = [str(p.get("text")) for p in (candidate.get("content") or {}).get("parts") or [] if isinstance(p, dict) and p.get("text") and not p.get("thought")]
        return "\n".join(texts).strip()

    async def research(self, system: str, query: str, *, max_tokens: int = 3500) -> tuple[str, list[tuple[str, str]]]:
        """Подробная справка с поиском Google (карточка фильма, книги, известного человека…): умная модель, её же системная
        инструкция. Возвращает (текст, [(название сайта, ссылка)…]) — источники из метаданных поиска, до 4 штук."""
        from . import billing

        model = analysis_model()
        payload: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": query}]}],
            "tools": [{"google_search": {}}],
            "generationConfig": {"temperature": 0.3, "maxOutputTokens": max_tokens},
        }
        if (tc := thinking_config(model, 512)) is not None:
            payload["generationConfig"]["thinkingConfig"] = tc
        billing.count_search()
        try:
            data = await self._post(model, payload)
        except Exception as exc:
            logger.warning("research: %s не ответила (%s) — основная модель", model, str(exc)[:120])
            payload["generationConfig"].pop("thinkingConfig", None)
            data = await self._post(self.text_model, payload)
        candidate = self._first_candidate(data)
        texts = [str(p.get("text")) for p in (candidate.get("content") or {}).get("parts") or []
                 if isinstance(p, dict) and p.get("text") and not p.get("thought")]
        sources: list[tuple[str, str]] = []
        for chunk in ((candidate.get("groundingMetadata") or {}).get("groundingChunks") or []):
            web = chunk.get("web") if isinstance(chunk, dict) else None
            if isinstance(web, dict) and web.get("uri") and all(web["uri"] != u for _t, u in sources):
                sources.append((str(web.get("title") or "источник")[:40], str(web["uri"])))
        return "\n".join(texts).strip(), sources[:4]

    async def synthesize_parts(self, parts: list[tuple], *, voice: str = "Kore", gap_s: float = 0.07,
                               special: dict[str, Any] | None = None) -> bytes | None:
        """Фраза из кусков на разных языках одним голосом: [("Звонит", "ru-RU"), ("Sirojbek aka", "uz-UZ")]. Каждый кусок озвучивается
        со своим languageCode (имя читается по-узбекски, а не русской транскрипцией), куски склеиваются с короткой паузой.
        Кусок — (текст, язык) или (текст, язык, вид); для вида из special озвучка своя. Любой кусок не вышел — None (озвучат всю фразу обычно)."""
        async def one(text: str, language: str | None, kind: str = "") -> bytes:
            if kind and special and kind in special:
                # особый кусок (имя по-узбекски — bot/uz_voice.py): свой способ озвучки; не вышел — обычная озвучка куска
                pcm = await special[kind](text)
                if pcm:
                    return pcm
            return b"".join([chunk async for chunk in self.speak_stream(text, voice=voice, language=language)])

        try:
            pcms = await asyncio.gather(*(one(*part) for part in parts if part[0].strip()))
        except Exception as exc:
            logger.warning("TTS parts failed: %s", str(exc)[:200])
            return None
        if not pcms or any(not p for p in pcms):
            return None
        silence = b"\x00\x00" * int(24000 * gap_s)
        return silence.join(pcms)

    async def synthesize(self, text: str, *, voice: str = "Kore") -> bytes | None:
        """Текст → речь (PCM s16le, 24 kHz, mono). None, если TTS-модель недоступна."""
        if not text.strip():
            return None
        # сначала основная модель (не preview): 26.09 у preview-TTS кончилась дневная квота (429) — «Звонит мама»
        # и приветствие будильника не записывались; она же дешевле. Preview — запасная.
        try:
            pcm = b"".join([chunk async for chunk in self.speak_stream(text, voice=voice)])
            if pcm:
                return pcm
        except Exception as exc:
            logger.warning("TTS (%s) failed: %s", FAST_TTS_MODEL, str(exc)[:200])
        if not self.tts_model:
            return None
        payload = {
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}},
        }
        # TTS изредка возвращает ответ без аудио (или ловит лимит) — в звонке это фатально,
        # поэтому пробуем ещё раз, а причину пишем в лог.
        last: dict[str, Any] = {}
        for attempt in range(3):
            try:
                candidate = self._first_candidate(await self._post(self.tts_model, payload))
            except Exception as exc:
                logger.warning("TTS attempt %s failed: %s", attempt + 1, str(exc)[:200])
                await asyncio.sleep(0.8 * (attempt + 1))
                continue
            for part in (candidate.get("content") or {}).get("parts") or []:
                blob = part.get("inlineData") if isinstance(part, dict) else None
                if blob and blob.get("data"):
                    return base64.b64decode(blob["data"])
            last = candidate
            logger.warning("TTS returned no audio (attempt %s, finish=%s) for %r", attempt + 1, candidate.get("finishReason"), text[:60])
            await asyncio.sleep(0.8 * (attempt + 1))
        logger.error("TTS gave up after 3 attempts (finish=%s)", last.get("finishReason"))
        return None

    async def speak_stream(self, text: str, *, voice: str = "Kore", model: str = FAST_TTS_MODEL, free: bool = False,
                           language: str | None = None):
        """Текст → речь потоком (PCM s16le, 24 kHz, mono): первые куски звука — через ~0.6 с, пока модель договаривает.
        gemini-3.8-flash-lite-tts — не preview (без дневной квоты preview-TTS) и дешевле голоса Live в 4–10 раз.
        29.09: короткая фраза, которую уже озвучивали («Да, сэр, слышу вас», «Секунду»), — с диска: мгновенно и $0."""
        global _free_tts_paused_until
        cached = _tts_cache_path(tts_model_now(model), voice, text, language)
        if cached is not None and cached.exists():
            pcm = cached.read_bytes()
            try:
                cached.touch()
            except OSError:
                pass
            for i in range(0, len(pcm), _TTS_CACHE_CHUNK):
                yield pcm[i: i + _TTS_CACHE_CHUNK]
            return
        url = f"{self.base_url}/{model}:streamGenerateContent?alt=sse"
        speech: dict[str, Any] = {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}
        if language:
            speech["languageCode"] = language   # 09.10: язык озвучки — фраза «Звонит» по-русски, а имя по-узбекски тем же голосом
        payload = {
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": speech},
        }
        # 28.09: бесплатный уровень — только по просьбе (free=True). 29.09: в голосе он давал 429 уже к утру (квота ~5 фраз
        # в день, экономия за месяц $0.005), а каждая неудачная попытка — лишний запрос перед платным
        routes: list[tuple[str, str, dict[str, str]]] = []
        studio = gcloud.studio_allowed()
        if gcloud.use_vertex(model):  # 29.09: кредит Google Cloud (Vertex AI) — первым
            if (reason := gcloud.guard_block_reason()):
                raise gcloud.CloudBudgetGuardError(reason)
            routes.append(("vertex", gcloud.url(model, "streamGenerateContent?alt=sse"), gcloud.headers()))
            if not studio:    # 09.10: AI Studio закрыт — запасной маршрут только повторный заход в Vertex
                routes.append(("vertex", gcloud.url(model, "streamGenerateContent?alt=sse"), gcloud.headers()))
        key = free_key() if free else None    # пока AI Studio закрыт, free_key() пуст
        if key and _time.monotonic() > _free_tts_paused_until:
            routes.append(("free", url, {"x-goog-api-key": key}))
        if studio:
            routes.append(("paid", url, {}))
        if not routes:
            raise RuntimeError("нет VERTEX_API_KEY — озвучка только через Vertex AI (AI Studio закрыт)")
        last_error = ""
        for n, (route, route_url, headers) in enumerate(routes):
            if route == "vertex" and (reason := gcloud.guard_block_reason()):
                raise gcloud.CloudBudgetGuardError(reason)
            usage: dict[str, Any] | None = None
            whole = bytearray() if cached is not None else None
            complete = False
            async with self._client.stream("POST", route_url, json=payload, headers=headers) as response:
                if response.status_code != 200:
                    body = (await response.aread()).decode("utf-8", "replace")
                    if route == "vertex":
                        gcloud.failed(model, response.status_code, body)
                        last_error = f"{response.status_code}: {body[:200]}"
                        if not studio and response.status_code in _RETRY_STATUSES and n + 1 < len(routes):
                            await asyncio.sleep(_backoff(1))
                        continue
                    if route == "free":
                        logger.info("free key TTS: %s %s — озвучиваю платным", response.status_code, body[:120])
                        if response.status_code in {429, 400, 403, 404}:
                            _free_tts_paused_until = _time.monotonic() + (_free_pause(body) if response.status_code == 429 else FREE_PAUSE_S)
                        continue
                    if response.status_code == 429:
                        billing.rate_limited()
                    if billing.is_billing_error(response.status_code, body):
                        billing.exhausted(body)
                    raise RuntimeError(f"TTS {model} {response.status_code}: {body[:200]}")
                try:
                    async for line in response.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        data = json.loads(line[6:])
                        usage = data.get("usageMetadata") or usage
                        for cand in data.get("candidates") or []:
                            for part in (cand.get("content") or {}).get("parts") or []:
                                blob = part.get("inlineData") if isinstance(part, dict) else None
                                if blob and blob.get("data"):
                                    pcm = base64.b64decode(blob["data"])
                                    if whole is not None:
                                        whole.extend(pcm)
                                    yield pcm
                    complete = True
                finally:
                    if route == "free":
                        billing.record_free(model, usage)
                    else:
                        billing.record(gcloud.vertex_model(model) if route == "vertex" else model, usage, kind="voice",
                                       provider="vertex" if route == "vertex" else "studio")
            if complete and whole:
                _tts_cache_save(cached, bytes(whole))
            return
        raise RuntimeError(f"TTS {gcloud.vertex_model(model)} через Vertex: {last_error or 'нет ответа'}")

    async def generate_json(self, prompt: str, **kwargs: Any) -> Any:
        text = await self.generate([{"text": prompt}], json_mode=True, **kwargs)
        return extract_json(text)

    # ------------------------------------------------------------- nutrition
    @staticmethod
    def _estimate_from_payload(data: dict[str, Any], fallback_desc: str = "Блюдо") -> CalorieEstimate:
        calories = _num(data.get("calories"))
        return CalorieEstimate(
            meal_desc=str(data.get("meal_desc") or fallback_desc).strip() or fallback_desc,
            calories=int(round(calories)) if calories is not None else None,
            protein=_num(data.get("protein")),
            fat=_num(data.get("fat")),
            carbs=_num(data.get("carbs")),
            confidence=_num(data.get("confidence")),
        )

    async def estimate_calories_by_photo(
        self, image_bytes: bytes, mime_type: str = "image/jpeg", *, hint: str | None = None
    ) -> CalorieEstimate:
        prompt = (
            "Определи блюдо на фото и оцени порцию: калории, белки, жиры, углеводы (граммы). "
            "Название блюда — коротко, по-русски. confidence 0..1. "
            'Ответ только JSON: {"meal_desc":"...","calories":0,"protein":0,"fat":0,"carbs":0,"confidence":0.0}'
        )
        if hint:
            prompt += f"\nПодсказка пользователя: {hint}"
        text = await self.generate(
            [{"text": prompt}, {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(image_bytes).decode()}}],
            model=self.vision_model,
            temperature=0.1,
        )
        data = extract_json(text)
        if isinstance(data, list) and data:
            data = data[0]
        return self._estimate_from_payload(data if isinstance(data, dict) else {}, fallback_desc="Блюдо")

    async def classify_photo(self, image_bytes: bytes, mime_type: str = "image/jpeg") -> str:
        """Быстро: еда на фото или что-то другое (чек, лист с челленджем, скриншот, документ).
        Раньше любое фото без подписи считалось едой — теперь «другое» уходит JES."""
        prompt = (
            "Что на фото? Ответь JSON {\"kind\":\"food\"} если главное на фото — еда, напиток, блюдо или продукты, "
            "которые человек ест/собирается съесть; иначе {\"kind\":\"other\"} (чек, квитанция, документ, лист бумаги, "
            "таблица, чек-лист, скриншот, экран, человек, вещь, место)."
        )
        text = await self.generate(
            [{"text": prompt}, {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(image_bytes).decode()}}],
            model=self.vision_model, temperature=0.0, max_tokens=40,
        )
        data = extract_json(text)
        kind = str((data or {}).get("kind") or "").lower() if isinstance(data, dict) else ""
        return "other" if kind == "other" else "food"

    async def parse_nutrition_items(self, raw_text: str) -> list[CalorieEstimate]:
        prompt = (
            "Разбери сообщение о еде на отдельные блюда/приёмы пищи и оцени КБЖУ каждого (типичная порция, "
            "если размер не указан). Если размер не назван, но есть слова «наелся», «до отвала», «сытый», «большая», "
            "«много», «to'ydim», «katta» — считай большую порцию (в 1.5–2 раза больше типичной); «немного», «чуть», "
            "«ozgina» — маленькую. meal_desc — короткое название по-русски. "
            "confidence (0..1) — уверенность, что блюдо распознано верно и порция понятна: ≥0.9 если блюдо названо ясно "
            "и объём указан или типичен; ≤0.7 если блюдо неясное, состав/размер неизвестны или это не еда. "
            "Верни только JSON-массив объектов: "
            '[{"meal_desc":"...","calories":0,"protein":0,"fat":0,"carbs":0,"confidence":0.0}]\n\n'
            f"Текст: {raw_text}"
        )
        items: list[CalorieEstimate] = []
        try:
            parsed = await self.generate_json(prompt, model=fast_lite_model(), temperature=0.1)
        except Exception:
            logger.exception("parse_nutrition_items failed")
            parsed = []
        if isinstance(parsed, dict):
            parsed = [parsed]
        for item in parsed[:8] if isinstance(parsed, list) else []:
            if not isinstance(item, dict):
                continue
            est = self._estimate_from_payload(item, fallback_desc=str(item.get("meal_desc") or "Блюдо"))
            if est.calories is None and est.protein is None and est.fat is None and est.carbs is None:
                continue
            items.append(est)
        return items

    # ------------------------------------------------------------- voice
    async def transcribe_voice(self, file_path: str | Path) -> str:
        return await self.transcribe_audio(Path(file_path).read_bytes(), "audio/ogg")

    async def transcribe_audio(self, data: bytes, mime_type: str, *, prompt: str | None = None) -> str:
        prompt = prompt or (
            "Расшифруй аудио дословно. Язык — русский или узбекский (латиница). "
            "Верни только текст без комментариев."
        )
        text = await self.generate(
            [{"text": prompt}, {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(data).decode()}}],
            model=self.transcribe_model,
            temperature=0.0,
            json_mode=False,
            max_tokens=1024,
        )
        return text.strip()

    # ------------------------------------------------------------- routing
    async def parse_finance_ops(self, raw_text: str, *, today: str | None = None) -> list[dict[str, Any]]:
        """Возвращает список операций:
        income/expense: {"kind","amount","category"(ключ),"note","account"(card|cash)}
        transfer:       {"kind":"transfer","amount","from","to","note","due_date"?}"""
        today_line = f"Сегодня: {today}. " if today else ""
        prompt = (
            "Ты — финансовый ассистент. Разбери сообщение на список операций и верни ТОЛЬКО JSON-массив.\n\n"
            + today_line + "Если у долга (lent/debt) назван срок возврата («вернёт до 5 октября», «через неделю», «до пятницы») — "
            "добавь полю операции due_date (YYYY-MM-DD); иначе поле не добавляй.\n"
            "Счета: \"card\" (карта), \"cash\" (наличные). Виртуальные: \"lent\" (мне должны), \"debt\" (я должен), "
            "\"init\" (долг уже существовал раньше — деньги СЕЙЧАС не двигаются).\n"
            "kind: \"expense\" | \"income\" | \"transfer\".\n"
            "Поля expense/income: amount (число), category (ключ из списка ниже), note (коротко, 1–4 слова, о чём операция), account (card|cash; по умолчанию card).\n"
            "Поля transfer: amount, from, to (card|cash|lent|debt), note.\n"
            "У КАЖДОЙ операции поле confidence (0..1): насколько ты уверен в сумме, типе и категории. "
            "≥0.9 — только если сумма однозначна и категория очевидна; если сумма двусмысленна, категория угадана или фраза неполная — ≤0.7.\n"
            "ДЛЯ ДОЛГОВ (lent/debt) note = ТОЛЬКО имя человека или название банка/организации, кому дал / у кого взял / кто вернул "
            "(например \"Абдулазиз\", \"брат\", \"Хамкорбанк\"). Без слов «долг», «дал», «взял». Если имя не названо — note = null.\n\n"
            f"Категории расходов (category): {cats.prompt_catalog('expense')}.\n"
            f"Категории доходов (category): {cats.prompt_catalog('income')}.\n\n"
            "ПРАВИЛА ДОЛГОВ:\n"
            "- дал в долг / оплатил за друга → transfer from=card|cash to=lent\n"
            "- мне вернули долг → transfer from=lent to=card|cash\n"
            "- взял в долг / занял у кого-то → transfer from=debt to=card|cash\n"
            "- вернул свой долг / погасил кредит → transfer from=card|cash to=debt\n"
            "- снял с карты → transfer card→cash; положил на карту → cash→card\n"
            "- КОНСТАТАЦИЯ существующего долга без действия сейчас («мне должен X 200000», «X должен мне», «я должен банку 3 млн», "
            "«у меня долг перед братом», «уже/давно должен») → transfer from=init to=lent (мне должны) или from=init to=debt (я должен). "
            "Если есть глагол действия (дал, взял, вернул, занял, оплатил) — это обычный перевод с card/cash.\n\n"
            "Суммы: «25к»=25000, «1.5 млн»=1500000, «300 000»=300000. Слова «сум/uzs/сўм» — валюта, не число.\n"
            "В сообщении может быть несколько операций — верни все по порядку. Если ничего нет — [].\n\n"
            "Примеры:\n"
            "«такси 25000, обед 40к» → "
            '[{"kind":"expense","amount":25000,"category":"transport","note":"такси","account":"card","confidence":0.97},'
            '{"kind":"expense","amount":40000,"category":"food","note":"обед","account":"card","confidence":0.95}]\n'
            "«зарплата 5 млн на карту» → "
            '[{"kind":"income","amount":5000000,"category":"salary","note":"зарплата","account":"card","confidence":0.97}]\n'
            "«дал Алишеру в долг 200000 наличными» → "
            '[{"kind":"transfer","amount":200000,"from":"cash","to":"lent","note":"Алишер","confidence":0.95}]\n'
            "«взял в долг у брата 500000» → "
            '[{"kind":"transfer","amount":500000,"from":"debt","to":"card","note":"брат"}]\n'
            "«Абдулазиз вернул 100000 на карту» → "
            '[{"kind":"transfer","amount":100000,"from":"lent","to":"card","note":"Абдулазиз"}]\n'
            "«взял кредит в Хамкорбанке 3 млн» → "
            '[{"kind":"transfer","amount":3000000,"from":"debt","to":"card","note":"Хамкорбанк"}]\n'
            "«дал в долг 200000» → "
            '[{"kind":"transfer","amount":200000,"from":"card","to":"lent","note":null}]\n'
            "«мне должен Абдулазиз 200000» → "
            '[{"kind":"transfer","amount":200000,"from":"init","to":"lent","note":"Абдулазиз"}]\n'
            "«я должен Хамкорбанку 3 млн» → "
            '[{"kind":"transfer","amount":3000000,"from":"init","to":"debt","note":"Хамкорбанк"}]\n'
            "«снял с карты 300000» → "
            '[{"kind":"transfer","amount":300000,"from":"card","to":"cash","note":"снял наличные"}]\n\n'
            f"Сообщение: {raw_text}"
        )
        try:
            parsed = await self.generate_json(prompt, model=fast_lite_model(), temperature=0.0, max_tokens=1024)
        except Exception:
            logger.exception("parse_finance_ops failed")
            return []
        if isinstance(parsed, dict):
            parsed = [parsed]
        if not isinstance(parsed, list):
            return []

        buckets = {"card", "cash", "lent", "debt", "init"}
        result: list[dict[str, Any]] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            amount = _num(item.get("amount"))
            if amount is None or amount <= 0:
                continue
            kind = str(item.get("kind") or "expense").strip().lower()
            note = _clean_text(item.get("note"), max_len=80)
            confidence = max(0.0, min(1.0, _num(item.get("confidence")) or 0.0))
            if kind == "transfer":
                src = str(item.get("from") or "").strip().lower()
                dst = str(item.get("to") or "").strip().lower()
                if src not in buckets or dst not in buckets or src == dst:
                    continue
                op: dict[str, Any] = {"kind": "transfer", "amount": amount, "from_bucket": src, "to_bucket": dst, "note": note, "confidence": confidence}
                due = _clean_text(item.get("due_date"), max_len=10)
                if due and re.fullmatch(r"\d{4}-\d{2}-\d{2}", due) and ("lent" in (src, dst) or "debt" in (src, dst)):
                    op["due_date"] = due
                result.append(op)
                continue
            entry_type = "income" if kind == "income" else "expense"
            account = str(item.get("account") or "card").strip().lower()
            if account not in {"card", "cash"}:
                account = "card"
            result.append(
                {
                    "kind": entry_type,
                    "amount": amount,
                    "category": cats.normalize(item.get("category"), entry_type, note=f"{note or ''} {raw_text}"),
                    "note": note,
                    "bucket": account,
                    "confidence": confidence,
                }
            )
        return result

    async def parse_receipt(self, image_bytes: bytes, mime_type: str = "image/jpeg", *, hint: str | None = None) -> dict[str, Any] | None:
        """Фото чека/квитанции/скриншота оплаты → {"amount","category","note","account","kind"}."""
        prompt = (
            "На фото — чек, квитанция или скриншот оплаты. Извлеки ИТОГОВУЮ сумму к оплате (число, без валюты), "
            "название магазина/получателя (коротко, 1–3 слова) и подбери категорию.\n"
            f"Категории расходов (category): {cats.prompt_catalog('expense')}.\n"
            "account: \"card\" если оплата картой/переводом/через приложение, \"cash\" если наличными; по умолчанию card.\n"
            "Если это не чек и суммы нет — верни {\"amount\": null}.\n"
            'Ответ только JSON: {"amount":0,"category":"other","note":"...","account":"card","is_receipt":true}'
        )
        if hint:
            prompt += f"\nПодсказка пользователя: {hint}"
        text = await self.generate(
            [{"text": prompt}, {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(image_bytes).decode()}}],
            model=fast_lite_model(),
            temperature=0.0,
            max_tokens=512,
        )
        data = extract_json(text)
        if not isinstance(data, dict):
            return None
        amount = _num(data.get("amount"))
        if amount is None or amount <= 0:
            return None
        note = _clean_text(data.get("note"), max_len=60)
        account = str(data.get("account") or "card").strip().lower()
        return {
            "kind": "expense",
            "amount": amount,
            "category": cats.normalize(data.get("category"), "expense", note=f"{note or ''} {hint or ''}"),
            "note": note,
            "bucket": account if account in {"card", "cash"} else "card",
        }

    async def plan_command(self, text: str, context: str) -> dict[str, Any]:
        """«JES»: свободная фраза → структурированная команда."""
        prompt = (
            "Ты — исполнительный ассистент в личном Telegram-боте (финансы, питание, напоминания). "
            "Разбери сообщение пользователя и верни ОДНУ команду в JSON. Не выдумывай данных, которых нет в сообщении.\n\n"
            "Действия (action) и параметры (params):\n"
            "- delete_entry: удалить операцию. params: {kind: expense|income|transfer|lent|debt|any, category: ключ|null, amount: число|null, "
            "note: текст|null, date: today|yesterday|YYYY-MM-DD|null, unnamed: true если «без имени»}\n"
            "- edit_entry: исправить операцию. params: {find: {kind, category, amount, note, date} (что искать), set: {amount, category, note}} "
            "(«не 10000 а 15000» → find.amount=10000, set.amount=15000)\n"
            "- clear_unnamed_debt: убрать сумму «без имени» из долгов. params: {side: lent (мне должны / дал в долг) | debt (я должен)}\n"
            "- set_base: задать текущий остаток счёта. params: {bucket: card|cash|lent|debt, amount}\n"
            "- set_budget: лимит на месяц по категории. params: {category: ключ, amount}\n"
            "- remove_budget: params: {category: ключ|all}\n"
            "- clear_recurring: убрать регулярные платежи. params: {title: текст|all}\n"
            "- pause_recurring / resume_recurring: params: {title: текст|all}\n"
            "- add_reminder: регулярно/однократно присылать текст или ссылку. params: {text, links: [..], time: HH:MM|null, "
            "days: daily|weekdays|weekend|[1..7]|once, date: YYYY-MM-DD|null}\n"
            "- delete_reminder: params: {text: фрагмент|all}\n"
            "- list_reminders: {}\n"
            "- food_advice: что/сколько съесть, совет по питанию. params: {question}\n"
            "- log_food: пользователь СООБЩАЕТ, что съел (записать). params: {text}\n"
            "- question: вопрос о своих данных (сколько потратил, баланс…). params: {question}\n"
            "- none: не команда (обычная операция, вакансия, болтовня)\n\n"
            f"Категории расходов: {cats.prompt_catalog('expense')}. Доходов: {cats.prompt_catalog('income')}.\n"
            "Суммы: «10 тыс»=10000, «700 тыс»=700000, «1.5 млн»=1500000.\n"
            'Ответ только JSON: {"action":"...","params":{...},"confidence":0.0,"reply":"короткая фраза-ответ пользователю на его языке"}\n\n'
            f"КОНТЕКСТ:\n{context}\n\nСООБЩЕНИЕ: {text}"
        )
        data = await self.generate_json(prompt, temperature=0.0, max_tokens=700)
        if not isinstance(data, dict):
            return {"action": "none", "params": {}, "confidence": 0.0, "reply": ""}
        params = data.get("params") if isinstance(data.get("params"), dict) else {}
        return {
            "action": str(data.get("action") or "none").strip().lower(),
            "params": params,
            "confidence": max(0.0, min(1.0, _num(data.get("confidence")) or 0.0)),
            "reply": _clean_text(data.get("reply"), max_len=300) or "",
        }

    async def food_advice(self, question: str, context: str, language: str = "ru") -> str:
        lang_name = "узбекском (латиница)" if language == "uz" else "русском"
        prompt = (
            "Ты — личный нутрициолог. По данным ниже дай конкретный, короткий совет: 2–4 варианта, что съесть, "
            "с примерными граммами и ккал, чтобы уложиться в остаток дня по калориям и белку. Учитывай время суток "
            "(ночью — лёгкое, белковое, быстрое в приготовлении). Простые продукты, доступные в Узбекистане. "
            f"Отвечай на {lang_name} языке, без markdown, максимум 8 строк.\n\n"
            f"ДАННЫЕ:\n{context}\n\nВОПРОС: {question}"
        )
        return (await self.generate([{"text": prompt}], temperature=0.5, json_mode=False, max_tokens=600)).strip()

    async def answer_question(self, question: str, context: str, language: str = "ru") -> str:
        lang_name = "узбекском (латиница)" if language == "uz" else "русском"
        prompt = (
            "Ты — личный ассистент пользователя. Ответь на его вопрос по данным ниже коротко и по делу "
            f"(2–5 строк, на {lang_name} языке, без markdown-разметки, суммы с разделителями тысяч).\n"
            "Если данных для точного ответа нет — скажи об этом честно.\n\n"
            f"ДАННЫЕ:\n{context}\n\nВОПРОС: {question}"
        )
        text = await self.generate([{"text": prompt}], temperature=0.3, json_mode=False, max_tokens=700)
        return text.strip()

    async def generate_text(self, prompt: str, *, temperature: float = 0.4, max_tokens: int = 600) -> str:
        return (await self.generate([{"text": prompt}], temperature=temperature, json_mode=False, max_tokens=max_tokens)).strip()

    # ------------------------------------------------------------- vacancy
    async def assess_vacancy(self, raw_text: str) -> dict[str, Any]:
        """07.10: надёжна ли вакансия из чужого канала (автоподбор, bot/vacancy_feed.py). Дёшево: без размышлений.
        Ответ — только факты из текста; решение «брать/нет» принимает код (vacancy_feed.judge)."""
        prompt = (
            "Ты проверяешь объявления для Telegram-канала вакансий Узбекистана. Прочитай текст (русский/узбекский) и ответь "
            "ТОЛЬКО JSON, опираясь строго на текст, ничего не додумывай.\n"
            '{"is_vacancy":true,"employer_type":"company|individual|agency|unknown","abroad":false,"pay_upfront":false,'
            '"scam_signals":[],"salary":"amount|negotiable|none","has_conditions":false,"salary_unrealistic":false,'
            '"contact_kind":"employer|admin_or_ad|none","reason":""}\n'
            "- is_vacancy: это предложение работы от работодателя (не резюме, не курсы, не реклама услуг, не поиск работы).\n"
            "- abroad: работа за пределами Узбекистана (Корея, Россия, Польша, ОАЭ, Турция, Казахстан и т.д.), вахта, виза, «через посредника».\n"
            "- pay_upfront: кандидат должен что-то заплатить или вложить: залог, взнос, оплата оформления/обучения/формы, покупка товара, "
            "платный курс.\n"
            "- scam_signals: список признаков обмана: mlm, пирамида, крипта/форекс/ставки, аренда банковской карты/дропперство, "
            "«быстрые деньги без усилий», фейковые гарантии. Пусто, если нет.\n"
            "- salary: amount — названа сумма, диапазон или процент; negotiable — «по договорённости/по собеседованию/kelishiladi/suhbat asosida»; "
            "none — оплата не упомянута вовсе.\n"
            "- has_conditions: указаны график ИЛИ обязанности ИЛИ требования (хотя бы что-то конкретное о работе).\n"
            "- salary_unrealistic: обещана нереальная для Узбекистана оплата без опыта (например $500+ в день, 20 млн сум в неделю новичку).\n"
            "- contact_kind: employer — есть телефон или @ник работодателя/HR; admin_or_ad — контакт только админа канала/рекламы; none — контактов нет.\n"
            "- reason: 3–8 слов по-русски: главное, что решило оценку.\n\n"
            f"ТЕКСТ:\n{raw_text[:3500]}"
        )
        last_exc: Exception | None = None
        for attempt, temp in enumerate((0.1, 0.0), 1):
            try:
                text = await self.generate(
                    [{"text": prompt}],
                    model=fast_lite_model(),
                    temperature=temp,
                    json_mode=True,
                    thinking_budget=0,
                    max_tokens=600,
                )
                data = extract_json(text)
                if isinstance(data, dict):
                    return data
                raise ValueError("Vacancy assessment is not a JSON object")
            except (ValueError, json.JSONDecodeError) as exc:
                last_exc = exc
                logger.warning("assess_vacancy JSON attempt %d failed: %s", attempt, exc)
        raise last_exc or ValueError("Vacancy assessment is not a JSON object")

    async def rewrite_vacancy(self, raw_text: str, *, default_region_tag: str = "#TOSHKENT") -> VacancyData:
        prompt = (
            "Ты — редактор Telegram-канала вакансий по Узбекистану. Из сырого текста вакансии сделай "
            "структурированный пост.\n\n"
            "ЯЗЫК: все текстовые поля — на узбекском языке ЛАТИНИЦЕЙ (o', g', sh, ch). Русский текст и узбекскую "
            "кириллицу переводи на узбекскую латиницу естественно, как пишут носители. Названия компаний, брендов, "
            "адреса, телефоны, @ники, суммы — не переводи и не меняй.\n\n"
            "СТИЛЬ: исправь опечатки и грамматику, сделай формулировки чёткими и понятными, но живыми — как в хороших "
            "вакансиях, без канцелярита и излишней литературности. НЕ выдумывай факты и цифры. НЕ теряй факты: каждая "
            "содержательная деталь исходника должна попасть в пост. Убери рекламу чужих каналов, призывы подписаться, "
            "дисклеймеры и мусорные хештеги.\n\n"
            "СЕКЦИИ — каждый факт клади в САМУЮ ПОДХОДЯЩУЮ секцию:\n"
            "- headline: короткая приглашающая строка с должностью (например «Call-center operatori kerak», "
            "«Sotuvchi-maslahatchi lavozimiga taklif qilamiz»). Не общие слоганы.\n"
            "- intro: 1–2 живых предложения о компании/вакансии, если в исходнике есть о чём; иначе null.\n"
            "- company: название работодателя или null.\n"
            "- region_tag: хештег региона вида #TOSHKENT, #SAMARQAND, #ANDIJON, #FARGONA, #NAMANGAN, #BUXORO, "
            f"#XORAZM, #QASHQADARYO, #SURXONDARYO, #JIZZAX, #SIRDARYO, #NAVOIY, #QORAQALPOGISTON. По умолчанию {default_region_tag}.\n"
            "- address: адрес/ориентир/район или null.\n"
            "- salary: всё про оплату (сумма, диапазон, %, бонусы, KPI, частота выплат) одной строкой или null.\n"
            "- schedule: график, смены, часы, дни, формат (ofis/masofaviy) или null.\n"
            "- requirements: требования к кандидату (возраст, пол, опыт, языки, навыки, образование, документы).\n"
            "- duties: что нужно делать на работе.\n"
            "- benefits: что даёт работодатель (обеды, транспорт, обучение, рост, оформление, форма, жильё).\n"
            "- extra_sections: если факт НЕ подходит ни к одной секции выше — создай отдельную секцию с осмысленным "
            "заголовком на узбекском (например «Sinov muddati», «Ish joyi haqida», «Kimlarga mos keladi», "
            "«Bonuslar», «Hujjatlar»). ЗАПРЕЩЕНО сваливать факты в безымянный раздел «Qo'shimcha ma'lumotlar».\n"
            "- phone: ВСЕ телефоны через « | » (например «+998901112233 | +998935556677») или null.\n"
            "- telegram: @username или ссылка t.me для связи или null.\n"
            "- image_prompt: точное описание реальной фотосцены НА АНГЛИЙСКОМ (10–22 слова, без точки): конкретная профессия, "
            "отрасль компании, реальные предметы/инструменты/продукция в кадре, одежда и пол/возраст (если указаны в требованиях), "
            "например «friendly Uzbek male auto-parts salesman in navy workwear inspecting a car part beside alloy rims in a modern auto-tuning shop». "
            "Без текста, телефонов, зарплат и логотипов.\n"
            "- КОРОТКИЕ ТЕКСТЫ ДЛЯ КРУПНОГО ПЛАКАТА (на узбекской латинице, без многоточий и без обрезанных слов, только факты из вакансии): "
            "short_title — 2–4 слова: должность + «kerak» (например «Barista kerak», «Sotuvchi-konsultant kerak», «Seh nazoratchisi kerak»); "
            "short_salary — сумма коротко («4 000 000 so'mdan», «3–11 mln so'm», «400–800$»), без пояснений в скобках; "
            "short_schedule — график коротко («09:00–18:00, 6/1», «15:00–22:00»); "
            "short_place — город/район/ориентир до 4 слов; "
            "short_perks — до 4 преимуществ по 2–3 слова каждое («Tushlik bepul», «Yotoq joy», «Rasmiy ish»), пустой список, если их нет.\n\n"
            "Ответ — ТОЛЬКО JSON такого вида:\n"
            '{"headline":"...","intro":null,"company":null,"region_tag":"#TOSHKENT","address":null,"salary":null,'
            '"schedule":null,"requirements":[],"duties":[],"benefits":[],"extra_sections":[{"title":"...","items":["..."]}],'
            '"phone":null,"telegram":null,"image_prompt":"...","short_title":"...","short_salary":null,"short_schedule":null,'
            '"short_place":null,"short_perks":[]}\n\n'
            f"ТЕКСТ ВАКАНСИИ:\n{raw_text}"
        )
        last_exc: Exception | None = None
        data: Any = None
        for attempt, (temp, budget) in enumerate(((0.25, 512), (0.05, 0)), 1):
            try:
                text = await self.generate(
                    [{"text": prompt}],
                    model=smart_model(),
                    temperature=temp,
                    json_mode=True,
                    thinking_budget=budget,
                    max_tokens=4096,
                )
                parsed = extract_json(text)
                # Gemini иногда оборачивает единственную карточку в массив.
                # Из нескольких вакансий молча выбирать первую нельзя.
                if isinstance(parsed, list) and len(parsed) == 1:
                    parsed = parsed[0]
                if isinstance(parsed, dict) and _clean_text(parsed.get("headline")):
                    data = parsed
                    break
                raise ValueError("Expected one vacancy with a headline")
            except (ValueError, json.JSONDecodeError) as exc:
                last_exc = exc
                logger.warning("rewrite_vacancy JSON attempt %d failed: %s", attempt, exc)
        if not isinstance(data, dict):
            raise last_exc or ValueError("Vacancy response is not a JSON object")

        sections: list[VacancySection] = []
        for raw in data.get("extra_sections") or []:
            if not isinstance(raw, dict):
                continue
            title = _clean_text(raw.get("title"), max_len=80)
            items = _clean_list(raw.get("items"))
            if title and items:
                sections.append(VacancySection(title=title, items=items))

        return VacancyData(
            headline=_clean_text(data.get("headline"), max_len=160) or "",
            intro=_clean_text(data.get("intro"), max_len=500),
            company=_clean_text(data.get("company"), max_len=120),
            region_tag=str(data.get("region_tag") or default_region_tag),
            address=_clean_text(data.get("address"), max_len=240),
            salary=_clean_text(data.get("salary"), max_len=300),
            schedule=_clean_text(data.get("schedule"), max_len=300),
            requirements=_clean_list(data.get("requirements")),
            duties=_clean_list(data.get("duties")),
            benefits=_clean_list(data.get("benefits")),
            extra_sections=sections,
            phone=_clean_text(data.get("phone"), max_len=200),
            telegram=_clean_text(data.get("telegram"), max_len=120),
            image_prompt=_clean_text(data.get("image_prompt"), max_len=900),
            short_title=_clean_text(data.get("short_title"), max_len=48),
            short_salary=_clean_text(data.get("short_salary"), max_len=36),
            short_schedule=_clean_text(data.get("short_schedule"), max_len=36),
            short_place=_clean_text(data.get("short_place"), max_len=44),
            short_perks=_clean_list(data.get("short_perks"), max_items=4, max_len=28),
        )

    async def plan_vacancy_scene(self, data: VacancyData, *, extra_note: str | None = None) -> str:
        """ИИ-арт-директор: читает ВСЮ вакансию (компания, сфера, обязанности, требования) и пишет 100% точный
        визуальный бриф фотосцены на английском для Nano Banana 2.1 (чтобы фото ВСЕГДА соответствовало профессии)."""
        facts = [f"Headline: {data.headline}"]
        if data.company:
            facts.append(f"Company: {data.company}")
        if data.intro:
            facts.append(f"About: {data.intro}")
        if data.duties:
            facts.append("Duties: " + "; ".join(data.duties[:5]))
        if data.requirements:
            facts.append("Requirements: " + "; ".join(data.requirements[:5]))
        if data.address:
            facts.append(f"Location: {data.address}")
        if extra_note:
            facts.append(f"Owner explicit visual request: {extra_note}")
        prompt = (
            "You are a flagship commercial photography Art Director for an Uzbekistan Telegram jobs channel.\n"
            "Write ONE vivid, hyper-specific photorealistic scene description in English (2–3 sentences, max 55 words) "
            "for the right-side photo window of a job vacancy banner.\n"
            "STRICT RULES:\n"
            "- Match the EXACT industry, company niche, real products/equipment/workspace, and role from the vacancy facts.\n"
            "- Respect any gender/age requirement if stated (otherwise depict a confident, friendly Uzbek / Central Asian professional in natural attire for that role).\n"
            "- Show concrete authentic environment details (e.g. alloy wheels & batteries for auto-tuning shop; espresso machine & coffee bar for barista; "
            "sewing workshop for tailor; modern glass Tashkent IT office with laptop for B2B manager; pharmacy shelves for pharmacist).\n"
            "- NO text, NO logos, NO overlays, NO watermarks — describe ONLY the real photograph subject, action, attire, background, and natural cinematic lighting.\n\n"
            + "\n".join(facts)
        )
        try:
            with vertex_only():
                out = await self.generate(
                    [{"text": prompt}],
                    model=smart_model(),
                    temperature=0.35,
                    json_mode=False,
                    thinking_budget=0,
                    max_tokens=220,
                )
            cleaned = re.sub(r"\s+", " ", (out or "").strip()).strip('"\'')
            if len(cleaned) >= 15:
                return cleaned[:420]
        except Exception as exc:
            logger.warning("plan_vacancy_scene failed: %s", exc)
        return (data.image_prompt or f"authentic Uzbek specialist working as {data.headline}").strip()
