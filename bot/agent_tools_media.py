"""Инструменты JES: чтение ссылок (fetch_url), генерация и редактирование картинок (Nano Banana 2.1),
радар кассовых разрывов (cashflow_radar) и подготовка сообщений (draft_message)."""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from aiogram.types import BufferedInputFile

from . import doc_reader, finance as fin, image_gen, screen as screen_mod, services
from .agent_tools import P, ToolContext, _num, _str, fuzzy_contains, tool
from .context import bot_instance

logger = logging.getLogger(__name__)

_VALID_ASPECTS = {"1:1", "3:2", "2:3", "4:3", "3:4", "16:9", "9:16", "4:5"}


@tool(
    "fetch_url",
    "Открыть и прочитать содержимое любой веб-страницы, статьи, товара или новости по ссылке (URL) — "
    "чтобы пересказать, перевести, сравнить цены или вытащить факты.",
    {"url": P("STRING", "полный URL страницы (https://...)")},
    ("url",),
)
async def _fetch_url(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    url = _str(a.get("url"))
    if not url:
        return {"error": "url required"}
    res = await doc_reader.fetch_url_text(url)
    if res.get("text") and not res.get("error"):
        from . import jarvis_brain

        jarvis_brain.schedule_index(
            ctx.uid, "url", str(res["text"])[:2500],
            title=str(res.get("title") or url)[:180],
            meta={"url": str(res.get("url") or url)[:300]},
        )
    return res


@tool(
    "generate_image",
    "Сгенерировать любую картинку с нуля в высоком качестве (2K, Nano Banana 2.1) и сразу отправить в чат: "
    "обложка, логотип, рекламный пост, иллюстрация, презентация, мем, эскиз. "
    "Промпт переводи на детальный английский (стиль, свет, композиция, точный текст в кавычках, если нужен текст).",
    {
        "prompt": P("STRING", "подробное описание картинки на английском (стиль, сцена, свет, детали)"),
        "aspect_ratio": P("STRING", "пропорции: 3:2 (по умолчанию), 1:1, 16:9, 9:16, 4:5"),
        "caption": P("STRING", "короткая подпись к картинке на языке пользователя (необязательно)"),
    },
    ("prompt",),
)
async def _generate_image(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    prompt = _str(a.get("prompt"))
    if not prompt:
        return {"error": "prompt required"}
    aspect = (_str(a.get("aspect_ratio")) or "3:2").strip()
    if aspect not in _VALID_ASPECTS:
        aspect = "3:2"
    caption = (_str(a.get("caption")) or "")[:900]
    try:
        raw, model = await image_gen.generate(prompt, aspect=aspect)
        jpg = image_gen.normalize_for_telegram(raw)
        bot = bot_instance()
        msg = await bot.send_photo(ctx.uid, BufferedInputFile(jpg, filename="jes_art.jpg"), caption=caption or None)
        screen_mod.track_sent(ctx.uid, msg.message_id)
        return {"ok": True, "model": model, "aspect": aspect, "message_id": msg.message_id}
    except Exception as exc:
        logger.warning("generate_image failed: %s", exc)
        return {"error": f"не удалось нарисовать: {str(exc)[:150]}"}


@tool(
    "edit_image",
    "Отредактировать или улучшить фото, которое пользователь прислал в ЭТОМ сообщении: убрать фон, "
    "превратить в рекламный баннер, улучшить свет/качество, перевести текст на картинке, изменить стиль. "
    "Сразу отправляет готовую картинку в чат.",
    {
        "instruction": P("STRING", "точная инструкция на английском, что изменить на присланном фото"),
        "aspect_ratio": P("STRING", "новые пропорции (3:2, 1:1, 16:9, 9:16) или пусто — сохранить близкие"),
        "caption": P("STRING", "короткая подпись к результату на языке пользователя"),
    },
    ("instruction",),
)
async def _edit_image(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    if not ctx.photos:
        return {"error": "в этом сообщении нет фото — попроси пользователя прислать фото с подписью, что сделать"}
    instruction = _str(a.get("instruction"))
    if not instruction:
        return {"error": "instruction required"}
    aspect = (_str(a.get("aspect_ratio")) or "").strip()
    if aspect and aspect not in _VALID_ASPECTS:
        aspect = ""
    caption = (_str(a.get("caption")) or "")[:900]
    img_bytes, mime = ctx.photos[0]
    try:
        jpg, model = await image_gen.edit_image(img_bytes, instruction, mime_type=mime, aspect=aspect)
        bot = bot_instance()
        msg = await bot.send_photo(ctx.uid, BufferedInputFile(jpg, filename="jes_edited.jpg"), caption=caption or None)
        screen_mod.track_sent(ctx.uid, msg.message_id)
        return {"ok": True, "model": model, "message_id": msg.message_id}
    except Exception as exc:
        logger.warning("edit_image failed: %s", exc)
        return {"error": f"не удалось отредактировать фото: {str(exc)[:150]}"}


@tool(
    "cashflow_radar",
    "Проверить кассовый разрыв и ближайшие финансовые обязательства на N дней вперёд (по умолчанию 14): "
    "свободные деньги (карта + наличные), ближайшие сроки долгов и регулярные платежи, средний дневной расход, "
    "хватит ли денег и сколько безопасно тратить в день.",
    {"days": P("INTEGER", "горизонт прогноза в днях (от 3 до 45, по умолчанию 14)")},
)
async def _cashflow_radar(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    horizon = max(3, min(45, int(_num(a.get("days")) or 14)))
    today = ctx.profile.today
    until = today + timedelta(days=horizon)

    snap = await services.finance_snapshot(ctx.profile)
    recurring = await services.recurring(ctx.uid)
    deadlines = await services.debt_due_rows(ctx.uid)

    obligations: list[dict[str, Any]] = []
    incoming: list[dict[str, Any]] = []

    for row in deadlines:
        try:
            due = date.fromisoformat(str(row.get("due_date"))[:10])
        except ValueError:
            continue
        amt = float(row.get("amount") or 0)
        if amt <= 0 or due > until:
            continue
        item = {"date": due.isoformat(), "days_left": (due - today).days, "title": str(row.get("person") or "Долг"), "amount": round(amt, 2), "kind": "debt"}
        if str(row.get("side") or "") == "debt":
            obligations.append(item)
        else:
            incoming.append(item)

    # Регулярные платежи на горизонте
    for it in recurring:
        if not it.get("active", True):
            continue
        amt = float(it.get("amount") or 0)
        if amt <= 0:
            continue
        day_num = int(it.get("day_of_month") or 1)
        for month_offset in (0, 1):
            y = today.year + (today.month - 1 + month_offset) // 12
            m = (today.month - 1 + month_offset) % 12 + 1
            due_d = date(y, m, fin.recurring_due_day(day_num, y, m))
            if today <= due_d <= until:
                obligations.append({
                    "date": due_d.isoformat(),
                    "days_left": (due_d - today).days,
                    "title": str(it.get("title") or "Платёж"),
                    "amount": round(amt, 2),
                    "kind": "recurring",
                })

    obligations.sort(key=lambda x: x["date"])
    incoming.sort(key=lambda x: x["date"])

    # Средний дневной расход за последние 30 дней
    recent_exp = [
        float(r.get("amount") or 0)
        for r in fin.entries_between(snap.entries, today - timedelta(days=30), today)
        if r.get("entry_type") != "income" and not fin.is_transfer(r)
    ]
    avg_daily = sum(recent_exp) / 30.0 if recent_exp else 0.0

    liquid = float(snap.wallet)
    total_due = sum(x["amount"] for x in obligations)
    total_in = sum(x["amount"] for x in incoming)
    free_after_due = liquid - total_due
    projected_spend = avg_daily * horizon
    cash_gap = max(0.0, total_due + projected_spend - liquid)
    safe_daily = max(0.0, free_after_due / horizon)

    return {
        "horizon_days": horizon,
        "currency": ctx.profile.currency,
        "liquid_wallet": round(liquid, 2),
        "card": round(float(snap.balances.get("card") or 0), 2),
        "cash": round(float(snap.balances.get("cash") or 0), 2),
        "obligations_total": round(total_due, 2),
        "obligations": obligations[:12],
        "expected_debt_returns_total": round(total_in, 2),
        "expected_debt_returns": incoming[:8],
        "avg_daily_expense_30d": round(avg_daily, 2),
        "free_after_obligations": round(free_after_due, 2),
        "safe_daily_spend": round(safe_daily, 2),
        "projected_cash_gap": round(cash_gap, 2),
        "gap_risk": free_after_due < 0 or cash_gap > 0,
    }


@tool(
    "draft_message",
    "Подготовить контекст для черновика сообщения клиенту, партнёру, работодателю или должнику "
    "(автоматически подтягивает суммы долгов, сроки и заметки про этого человека, если есть в базе).",
    {
        "recipient": P("STRING", "кому пишем (имя, компания или роль)"),
        "topic": P("STRING", "тема сообщения"),
    },
    ("recipient", "topic"),
)
async def _draft_message(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    recipient = _str(a.get("recipient")) or ""
    topic = _str(a.get("topic")) or ""
    found_debts = []
    try:
        for row in await services.debt_due_rows(ctx.uid):
            person = str(row.get("person") or "")
            if person and (fuzzy_contains(recipient, person) or fuzzy_contains(person, recipient)):
                found_debts.append({
                    "person": person,
                    "side": row.get("side"),
                    "amount": row.get("amount"),
                    "due_date": row.get("due_date"),
                })
    except Exception:
        pass
    found_notes = []
    try:
        for n in await services.notes(ctx.uid):
            txt = str(n.get("text") or "")
            if recipient and fuzzy_contains(txt, recipient):
                found_notes.append(txt[:200])
    except Exception:
        pass
    return {
        "recipient": recipient,
        "topic": topic,
        "matching_debts": found_debts[:5],
        "matching_notes": found_notes[:5],
        "instruction": "Напиши готовый короткий естественный текст сообщения, который пользователь сможет сразу скопировать и отправить.",
    }


__all__ = ["_fetch_url", "_generate_image", "_edit_image", "_cashflow_radar", "_draft_message"]
