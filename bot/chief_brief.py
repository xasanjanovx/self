"""«Шеф-бриф» (Executive Chief Brief) — умный междоменный разбор дня от Pro-модели (gemini-3.1-pro-preview).

Вместо сухого списка строк собирает единую картину: деньги + кассовый разрыв + долги + задачи + цели +
открытые хвосты + календарь + погода + намаз + непрочитанные важные чаты Telegram — и выдаёт
одну компактную Rich-статью (без фото): 3 главных фокуса, 1 главный риск и 1 быстрое действие.
"""
from __future__ import annotations

import asyncio
import html
import logging
from datetime import timedelta
from typing import Any

from . import emoji as pe
from . import finance as fin
from . import jarvis_memory, proactive, services
from . import tasks as tasks_mod
from .ai import extract_json, pro_model
from .context import ai
from .profile import Profile

logger = logging.getLogger(__name__)


def _h(value: Any) -> str:
    return html.escape(str(value or ""), quote=False)


async def gather_brief_facts(profile: Profile, *, include_tg: bool = True) -> dict[str, Any]:
    """Собрать все реальные факты дня одним параллельным пакетом (устойчиво к сбоям отдельных источников)."""
    uid, today = profile.telegram_id, profile.today
    snap_r, limits_r, rec_r, tasks_r, goals_r, dl_r = await asyncio.gather(
        services.finance_snapshot(profile),
        services.budgets(uid),
        services.recurring(uid),
        services.tasks(uid),
        services.goals(uid),
        services.debt_due_rows(uid),
        return_exceptions=True,
    )

    def _ok(val: Any, default: Any) -> Any:
        return default if isinstance(val, Exception) or val is None else val

    snap = _ok(snap_r, None)
    limits = _ok(limits_r, {})
    recurring = _ok(rec_r, [])
    tasks = _ok(tasks_r, [])
    goals = _ok(goals_r, [])
    deadlines = _ok(dl_r, [])

    wallet = float(snap.wallet) if snap is not None else 0.0
    card = float(snap.balances.get("card") or 0) if snap is not None else 0.0
    cash = float(snap.balances.get("cash") or 0) if snap is not None else 0.0
    today_exp = float(snap.today_expense) if snap is not None else 0.0

    # Кассовый разрыв на 7 дней
    gap_text = ""
    try:
        gap_alert = proactive.cashflow_gap_alert(wallet, deadlines, recurring, today, lang=profile.lang, hour=12)
        if gap_alert and gap_alert.text:
            gap_text = gap_alert.text
    except Exception:
        pass

    # Долги со сроком в ближайшие 5 дней или просроченные
    urgent_debts: list[str] = []
    for d in deadlines:
        try:
            due = today.fromisoformat(str(d.get("due_date"))[:10])
        except ValueError:
            continue
        left = (due - today).days
        if -30 <= left <= 5:
            amt = fin.fmt_money(float(d.get("amount") or 0)) if d.get("amount") else ""
            when = f"просрочен {-left} дн." if left < 0 else ("сегодня" if left == 0 else f"через {left} дн. ({due:%d.%m})")
            urgent_debts.append(f"{d.get('person')} {amt} — {when}".strip())

    # Задачи
    g = tasks_mod.group(tasks, today)
    overdue_tasks = [str(r.get("text") or "")[:70] for r in g.overdue[:4]]
    today_tasks = [str(r.get("text") or "")[:70] for r in g.today[:5]]

    # Бюджеты >= 80%
    budget_warns = fin.budget_warnings(fin.budget_statuses(snap.month, limits), lang=profile.lang)[:3] if (snap and limits) else []

    # Календарь
    cal_lines: list[str] = []
    try:
        from . import calendar_sync as cal

        if cal.synced_at(uid) is not None:
            cal_lines = cal.day_lines(uid, today, profile.tz, profile.lang)[:4]
    except Exception:
        pass

    # Открытые хвосты из Jarvis Memory
    open_loops = [
        f"{lp['text']}" + (f" ({lp['who']})" if lp.get("who") else "") + (f" [до {lp['due']}]" if lp.get("due") else "")
        for lp in jarvis_memory.load_loops(uid, only_open=True)[:5]
    ]

    # Непрочитанные важные личные чаты (только чтение, быстро)
    tg_waiting: list[str] = []
    if include_tg:
        try:
            from . import access, tg_user

            if access.is_owner(uid) and tg_user.configured():
                att = await asyncio.wait_for(tg_user.attention(limit_chats=5, tz=profile.tz), timeout=6.0)
                for ch in att[:5]:
                    tg_waiting.append(f"{ch.get('chat')} ({ch.get('reason') or 'ждёт ответа'})")
        except Exception:
            pass

    return {
        "date": today.isoformat(),
        "hour": profile.now.hour,
        "currency": profile.currency,
        "wallet": wallet,
        "card": card,
        "cash": cash,
        "today_expense": today_exp,
        "cashflow_gap": gap_text,
        "urgent_debts": urgent_debts,
        "budget_warnings": budget_warns,
        "overdue_tasks": overdue_tasks,
        "today_tasks": today_tasks,
        "goals_count": len(goals),
        "calendar": cal_lines,
        "open_loops": open_loops,
        "tg_waiting": tg_waiting,
    }


def _fallback_brief_rich(facts: dict[str, Any], lang: str = "ru") -> tuple[str, str]:
    """Детерминированный Rich-бриф, если ИИ временно недоступен."""
    uz = lang == "uz"
    cur = facts["currency"]
    head = "🧠 Kun tahlili" if uz else "🧠 Шеф-бриф"
    wallet_str = f"{fin.fmt_money(facts['wallet'])} {cur}"
    focus_items: list[str] = []
    if facts["urgent_debts"]:
        focus_items.append(f"Долги: {facts['urgent_debts'][0]}")
    if facts["overdue_tasks"]:
        focus_items.append(f"Закрыть просроченное: {facts['overdue_tasks'][0]}")
    if facts["today_tasks"]:
        focus_items.append(f"На сегодня: {facts['today_tasks'][0]}")
    if facts["tg_waiting"]:
        focus_items.append(f"Ответить в Telegram: {', '.join(facts['tg_waiting'][:2])}")
    if facts["open_loops"]:
        focus_items.append(f"Хвост: {facts['open_loops'][0]}")
    if not focus_items:
        focus_items.append("Срочных завалов нет — можно сфокусироваться на главном проекте." if not uz else "Shoshilinch ish yo'q — asosiy loyihaga fokus qiling.")

    risk = facts["cashflow_gap"] or (facts["budget_warnings"][0] if facts["budget_warnings"] else (
        "Критических рисков на сегодня нет." if not uz else "Bugun jiddiy xavf yo'q."
    ))
    li = "".join(f"<li>{_h(it)}</li>" for it in focus_items[:3])
    rich = (
        f"<h1>{head}</h1>\n"
        f"<h2><mark>💼 <b>{_h(wallet_str)}</b></mark></h2>\n"
        f"<h3>🎯 {'Asosiy fokuslar' if uz else 'Главные фокусы'}</h3>\n<ul>{li}</ul>\n"
        f"<h3>⚠️ {'Asosiy xavf' if uz else 'Главный риск'}</h3>\n<blockquote>{_h(risk)}</blockquote>"
    )
    plain = f"🧠 <b>{head}</b>\n💼 {wallet_str}\n" + "\n".join(f"• {x}" for x in focus_items[:3]) + f"\n⚠️ {risk}"
    return pe.premiumize(rich) or rich, plain


async def build_chief_brief(profile: Profile, *, include_tg: bool = True) -> tuple[str, str]:
    """Сгенерировать умный «Шеф-бриф» через Pro-модель (gemini-3.1-pro-preview) → (rich_html, plain_fallback)."""
    facts = await gather_brief_facts(profile, include_tg=include_tg)
    uz = profile.lang == "uz"
    cur = facts["currency"]
    hour = int(facts["hour"])
    greeting = ("🌅 Xayrli tong, shef" if uz else "🌅 Шеф-бриф на день") if hour < 12 else (
        ("🧠 Kun tahlili, shef" if uz else "🧠 Шеф-бриф · разбор дня") if hour < 19 else
        ("🌙 Kechki yakun, shef" if uz else "🌙 Вечерний шеф-бриф")
    )

    lines = [
        f"Дата: {facts['date']}, время: {hour:02d}:00",
        f"Баланс: {fin.fmt_money(facts['wallet'])} {cur} (карта {fin.fmt_money(facts['card'])}, нал {fin.fmt_money(facts['cash'])}; расход сегодня {fin.fmt_money(facts['today_expense'])})",
    ]
    if facts["cashflow_gap"]:
        lines.append(f"КАССОВЫЙ РАЗРЫВ: {facts['cashflow_gap']}")
    if facts["urgent_debts"]:
        lines.append("Ближайшие/просроченные долги: " + "; ".join(facts["urgent_debts"]))
    if facts["budget_warnings"]:
        lines.append("Лимиты бюджета: " + "; ".join(facts["budget_warnings"]))
    if facts["overdue_tasks"]:
        lines.append("Просроченные задачи: " + "; ".join(facts["overdue_tasks"]))
    if facts["today_tasks"]:
        lines.append("Задачи на сегодня: " + "; ".join(facts["today_tasks"]))
    if facts["calendar"]:
        lines.append("Календарь: " + "; ".join(facts["calendar"]))
    if facts["open_loops"]:
        lines.append("Открытые хвосты/обещания: " + "; ".join(facts["open_loops"]))
    if facts["tg_waiting"]:
        lines.append("Ждут ответа в Telegram: " + "; ".join(facts["tg_waiting"]))

    lang_name = "узбекском (латиница)" if uz else "русском"
    prompt = (
        "Ты — JES, личный начальник штаба (Джарвис) владельца. Свяжи воедино деньги, долги, задачи, хвосты и чаты в один сверхчёткий бриф. "
        f"Пиши на {lang_name} языке, коротко, по делу, без воды и морализаторства. Строго по фактам ниже — НИЧЕГО не выдумывай.\n"
        'Верни строго JSON: {"focuses":["1..3 конкретных главных приоритета дня"],"risk":"1 главный риск (или «Рисков нет»)",'
        '"quick_win":"1 конкретный быстрый шаг на 5 минут прямо сейчас","note":"1 короткая подбадривающая/деловая фраза (до 100 знаков)"}'
        "\n\nФАКТЫ НА СЕЙЧАС:\n" + "\n".join(lines)
    )
    try:
        raw = await ai.generate(
            [{"text": prompt}],
            model=pro_model(),
            temperature=0.25,
            json_mode=True,
            thinking_budget=512,
            max_tokens=900,
        )
        parsed = extract_json(raw)
        if not isinstance(parsed, dict) or not parsed.get("focuses"):
            return _fallback_brief_rich(facts, profile.lang)
        focuses = [str(x).strip() for x in (parsed.get("focuses") or []) if str(x or "").strip()][:3]
        risk = str(parsed.get("risk") or "").strip()
        quick = str(parsed.get("quick_win") or "").strip()
        note = str(parsed.get("note") or "").strip()
    except Exception as exc:
        logger.warning("chief_brief Pro synthesis failed (%s) — fallback", exc)
        return _fallback_brief_rich(facts, profile.lang)

    wallet_str = f"{fin.fmt_money(facts['wallet'])} {cur}"
    li = "".join(f"<li>{_h(it)}</li>" for it in focuses)
    blocks = [
        f"<h1>{greeting}</h1>",
        f"<h2><mark>💼 <b>{_h(wallet_str)}</b></mark></h2>",
        f"<h3>🎯 {'3 asosiy fokus' if uz else 'Главные фокусы дня'}</h3>\n<ul>{li}</ul>",
    ]
    if risk:
        blocks.append(f"<h3>⚠️ {'Asosiy xavf' if uz else 'Главный риск'}</h3>\n<blockquote>{_h(risk)}</blockquote>")
    if quick:
        blocks.append(f"<h3>⚡ {'Tezkor qadam' if uz else 'Быстрый шаг сейчас'}</h3>\n<blockquote>{_h(quick)}</blockquote>")
    if note:
        blocks.append(f"<p><i>{_h(note)}</i></p>")

    rich_html = pe.premiumize("\n".join(blocks)) or "\n".join(blocks)
    plain = (
        f"<b>{greeting}</b>\n💼 {wallet_str}\n\n"
        + "\n".join(f"• {x}" for x in focuses)
        + (f"\n\n⚠️ {risk}" if risk else "")
        + (f"\n⚡ {quick}" if quick else "")
    )
    return rich_html, plain


__all__ = ["gather_brief_facts", "build_chief_brief"]
