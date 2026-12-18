"""Личный Heartbeat-монитор (вдохновлено HKUDS/nanobot и OpenClaw HEARTBEAT.md).

Пользователь словами ставит JES собственные фоновые правила-проверки:
«Каждый будний день в 18:00 проверяй срочные чаты и долги на ближайшие 3 дня — если всё чисто, не пиши».

Ключевой принцип — HEARTBEAT_OK (тишина по умолчанию):
- Во время окна проверки собираются только нужные источники (finance/debts/tasks/loops/tg_inbox);
- Дешёвая модель fast_lite_model (~$0.0001) оценивает, выполнилось ли условие;
- Если события нет → бот МОЛЧИТ (0 спама);
- Если событие есть → отправляет одну компактную Rich-карточку с кнопками действий.
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import access, chief_brief
from . import emoji as pe
from .ai import extract_json, fast_lite_model
from .context import ai
from .profile import Profile

logger = logging.getLogger(__name__)

MAX_RULES = 12
VALID_SOURCES = ("finance", "debts", "tasks", "loops", "tg_inbox")
_DAY_MAP = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _data_dir() -> Path | None:
    folder = (os.getenv("DATA_DIR") or "").strip()
    if not folder:
        return None
    p = Path(folder)
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return p


def _rules_path(uid: int) -> Path | None:
    base = _data_dir()
    return base / f"heartbeat_{int(uid)}.json" if base is not None else None


def _sync_markdown(uid: int, rules: list[dict[str, Any]]) -> None:
    """Синхронизируем человекочитаемый HEARTBEAT_{uid}.md рядом с JSON."""
    base = _data_dir()
    if base is None:
        return
    lines = ["# HEARTBEAT — фоновые проверки JES\n"]
    for r in rules:
        mark = "x" if r.get("enabled", True) else " "
        srcs = ", ".join(r.get("sources") or [])
        lines.append(f"- [{mark}] **{r.get('title')}** (`{r.get('id')}`, `{r.get('schedule')}`, источники: {srcs})")
        lines.append(f"  Условие: {r.get('condition')}")
    try:
        (base / f"HEARTBEAT_{int(uid)}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


def load_rules(uid: int) -> list[dict[str, Any]]:
    path = _rules_path(uid)
    if path is None or not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
    except (OSError, ValueError):
        return []


def save_rules(uid: int, rules: list[dict[str, Any]]) -> None:
    path = _rules_path(uid)
    if path is None:
        return
    trimmed = rules[:MAX_RULES]
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(trimmed, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        _sync_markdown(uid, trimmed)
    except OSError:
        logger.debug("heartbeat save_rules failed", exc_info=True)


def normalize_schedule(schedule: str) -> str:
    raw = " ".join(str(schedule or "").strip().lower().split())
    if not raw:
        return "daily 18:00"
    if re.fullmatch(r"every\s+\d{1,2}h", raw):
        hrs = max(1, min(int(re.findall(r"\d+", raw)[0]), 24))
        return f"every {hrs}h"
    m = re.fullmatch(r"(daily|weekdays|weekends)\s+(\d{1,2}):(\d{2})", raw)
    if m:
        hh, mm = int(m.group(2)), int(m.group(3))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return f"{m.group(1)} {hh:02d}:{mm:02d}"
    m2 = re.fullmatch(r"weekly\s+(mon|tue|wed|thu|fri|sat|sun)\s+(\d{1,2}):(\d{2})", raw)
    if m2:
        hh, mm = int(m2.group(2)), int(m2.group(3))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return f"weekly {m2.group(1)} {hh:02d}:{mm:02d}"
    m3 = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
    if m3:
        hh, mm = int(m3.group(1)), int(m3.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return f"daily {hh:02d}:{mm:02d}"
    return "daily 18:00"


def add_rule(
    uid: int,
    title: str,
    condition: str,
    *,
    schedule: str = "daily 18:00",
    sources: list[str] | None = None,
) -> dict[str, Any]:
    rules = load_rules(uid)
    clean_sources = [s for s in (sources or ["finance", "debts", "tasks", "loops"]) if s in VALID_SOURCES]
    if not clean_sources:
        clean_sources = ["finance", "debts", "tasks", "loops"]
    rule = {
        "id": f"hb_{uuid.uuid4().hex[:6]}",
        "title": " ".join(str(title or "").split())[:90] or "Проверка JES",
        "condition": " ".join(str(condition or "").split())[:300],
        "schedule": normalize_schedule(schedule),
        "sources": clean_sources,
        "enabled": True,
        "last_run_at": "",
        "last_alert_at": "",
    }
    rules.append(rule)
    save_rules(uid, rules)
    return rule


def remove_rule(uid: int, query_or_id: str) -> int:
    q = str(query_or_id or "").strip().lower()
    if not q:
        return 0
    rules = load_rules(uid)
    kept = [r for r in rules if not (q == str(r.get("id") or "").lower() or q in str(r.get("title") or "").lower())]
    removed = len(rules) - len(kept)
    if removed:
        save_rules(uid, kept)
    return removed


def toggle_rule(uid: int, query_or_id: str, enabled: bool) -> dict[str, Any] | None:
    q = str(query_or_id or "").strip().lower()
    rules = load_rules(uid)
    target = None
    for r in rules:
        if q == str(r.get("id") or "").lower() or (q and q in str(r.get("title") or "").lower()):
            r["enabled"] = bool(enabled)
            target = r
            break
    if target is not None:
        save_rules(uid, rules)
    return target


def is_rule_due(rule: dict[str, Any], local_now: datetime) -> bool:
    """Проверить, пора ли запускать правило в текущий момент (с защитой от повторных срабатываний и ночной тишиной)."""
    if not rule.get("enabled", True):
        return False
    sched = normalize_schedule(str(rule.get("schedule") or "daily 18:00"))
    last_raw = str(rule.get("last_run_at") or "")
    last_dt: datetime | None = None
    if last_raw:
        try:
            last_dt = datetime.fromisoformat(last_raw)
            if last_dt.tzinfo is None and local_now.tzinfo is not None:
                last_dt = last_dt.replace(tzinfo=local_now.tzinfo)
        except ValueError:
            last_dt = None

    if sched.startswith("every "):
        # Ночная тишина 23:00–07:59 для периодических правил
        if local_now.hour >= 23 or local_now.hour < 8:
            return False
        hrs = int(re.findall(r"\d+", sched)[0])
        if last_dt is None:
            return True
        return (local_now - last_dt) >= timedelta(hours=hrs)

    today_iso = local_now.date().isoformat()
    if last_dt is not None and last_dt.date().isoformat() == today_iso:
        return False

    parts = sched.split()
    kind = parts[0]
    if kind == "weekdays" and local_now.weekday() >= 5:
        return False
    if kind == "weekends" and local_now.weekday() < 5:
        return False
    if kind == "weekly":
        target_wd = _DAY_MAP.get(parts[1], 0)
        if local_now.weekday() != target_wd:
            return False
        hhmm = parts[2]
    else:
        hhmm = parts[1]

    hh, mm = (int(x) for x in hhmm.split(":"))
    now_m = local_now.hour * 60 + local_now.minute
    target_m = hh * 60 + mm
    return 0 <= (now_m - target_m) <= 45


def render_alert_rich(rule: dict[str, Any], headline: str, body: str, action: str = "") -> str:
    """Rich-уведомление от Heartbeat (без фото, 100% премиум-эмодзи)."""
    h_esc = html.escape(headline or rule.get("title") or "Сигнал JES", quote=False)
    b_esc = html.escape(body or "", quote=False).replace("\n", "<br>")
    blocks = [
        f"<h1>🔔 {h_esc}</h1>",
        f"<blockquote>{b_esc}</blockquote>",
    ]
    if action:
        blocks.append(f"<h3>⚡ Что сделать</h3>\n<p>{html.escape(action, quote=False)}</p>")
    blocks.append(f"<p><i>Авто-проверка: {html.escape(str(rule.get('title') or ''), quote=False)}</i></p>")
    raw = "\n".join(blocks)
    return pe.premiumize(raw) or raw


async def evaluate_rule(profile: Profile, rule: dict[str, Any]) -> dict[str, Any]:
    """Собрать только нужные факты и оценить правило через fast_lite_model (~$0.0001). Если нет повода → triggered=False."""
    sources = set(rule.get("sources") or [])
    want_tg = "tg_inbox" in sources and access.is_owner(profile.telegram_id)
    facts = await chief_brief.gather_brief_facts(profile, include_tg=want_tg)

    lines: list[str] = [f"Дата и время: {profile.now.strftime('%Y-%m-%d %H:%M')}"]
    if "finance" in sources:
        lines.append(f"Кошелёк: {facts['wallet']:,.0f} {facts['currency']} (трата сегодня: {facts['today_expense']:,.0f})")
        if facts["cashflow_gap"]:
            lines.append(f"Кассовый разрыв: {facts['cashflow_gap']}")
        if facts["budget_warnings"]:
            lines.append("Бюджеты: " + "; ".join(facts["budget_warnings"]))
    if "debts" in sources and facts["urgent_debts"]:
        lines.append("Срочные/просроченные долги: " + "; ".join(facts["urgent_debts"]))
    if "tasks" in sources:
        if facts["overdue_tasks"]:
            lines.append("Просроченные задачи: " + "; ".join(facts["overdue_tasks"]))
        if facts["today_tasks"]:
            lines.append("Задачи сегодня: " + "; ".join(facts["today_tasks"]))
    if "loops" in sources and facts["open_loops"]:
        lines.append("Открытые хвосты: " + "; ".join(facts["open_loops"]))
    if want_tg and facts["tg_waiting"]:
        lines.append("Ждут ответа в Telegram: " + "; ".join(facts["tg_waiting"]))

    # Если вообще ни одного тревожного факта в выбранных источниках — можно даже не звать LLM!
    has_signal = any([
        "finance" in sources and (facts["cashflow_gap"] or facts["budget_warnings"]),
        "debts" in sources and bool(facts["urgent_debts"]),
        "tasks" in sources and bool(facts["overdue_tasks"] or facts["today_tasks"]),
        "loops" in sources and bool(facts["open_loops"]),
        want_tg and bool(facts["tg_waiting"]),
    ])
    if not has_signal:
        return {"ok": True, "triggered": False, "reason": "no_signals"}

    lang_name = "узбекском (латиница)" if profile.lang == "uz" else "русском"
    prompt = (
        "Ты — тихий фоновый монитор Heartbeat ассистента JES. Проверь правило пользователя по реальным фактам ниже.\n"
        "ГЛАВНОЕ ПРАВИЛО: если реальной срочности или нарушения условия НЕТ — верни trigger=false (молчим, не спамим!).\n"
        f"Если trigger=true — напиши короткий, чёткий сигнал на {lang_name} языке, строго по фактам.\n"
        'Верни строго JSON: {"trigger":true|false,"headline":"до 60 знаков","body":"2–4 коротких пункта с цифрами","action":"1 конкретный шаг"}\n\n'
        f"ПРАВИЛО ({rule.get('title')}): {rule.get('condition')}\n\n"
        "ФАКТЫ СЕЙЧАС:\n" + "\n".join(lines)
    )
    try:
        raw = await ai.generate(
            [{"text": prompt}],
            model=fast_lite_model(),
            temperature=0.0,
            json_mode=True,
            thinking_budget=0,
            max_tokens=512,
        )
        parsed = extract_json(raw)
        if not isinstance(parsed, dict) or not parsed.get("trigger"):
            return {"ok": True, "triggered": False}
        headline = str(parsed.get("headline") or rule.get("title") or "Сигнал JES").strip()[:80]
        body = str(parsed.get("body") or "").strip()[:800]
        action = str(parsed.get("action") or "").strip()[:180]
        if not body:
            return {"ok": True, "triggered": False}
        return {
            "ok": True,
            "triggered": True,
            "headline": headline,
            "body": body,
            "action": action,
            "rich_html": render_alert_rich(rule, headline, body, action),
        }
    except Exception as exc:
        logger.debug("heartbeat evaluate_rule failed: %s", exc)
        return {"ok": False, "triggered": False, "error": str(exc)[:100]}


async def tick_user(bot, profile: Profile) -> int:  # noqa: ANN001
    """Проверить все активные правила пользователя; отправить уведомления только по сработавшим."""
    from . import screen as screen_mod
    from .handlers.jarvis import _brief_kb

    uid = profile.telegram_id
    rules = load_rules(uid)
    if not rules:
        return 0
    local_now = profile.now
    changed = False
    sent = 0
    for rule in rules:
        if not is_rule_due(rule, local_now):
            continue
        rule["last_run_at"] = local_now.isoformat(timespec="seconds")
        changed = True
        res = await evaluate_rule(profile, rule)
        if res.get("triggered") and res.get("rich_html"):
            rule["last_alert_at"] = local_now.isoformat(timespec="seconds")
            plain = f"🔔 <b>{html.escape(res['headline'])}</b>\n{html.escape(res['body'])}"
            kb = _brief_kb(profile.lang, is_owner=access.is_owner(uid))
            await screen_mod.send_rich_note(bot, uid, res["rich_html"], kb, fallback_text=plain, ttl=12 * 3600)
            sent += 1
    if changed:
        save_rules(uid, rules)
    return sent


__all__ = [
    "VALID_SOURCES", "load_rules", "save_rules", "normalize_schedule",
    "add_rule", "remove_rule", "toggle_rule", "is_rule_due",
    "render_alert_rich", "evaluate_rule", "tick_user",
]
