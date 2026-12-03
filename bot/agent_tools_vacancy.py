"""Инструменты агента JES для управления каналом вакансий @ishdasiz прямо из чата (только владелец)."""
from __future__ import annotations

import logging
from typing import Any

from . import access
from . import vacancy_feed as feed
from .agent_tools import P, ToolContext, _bool, _num, _str, tool
from .context import bot_instance, settings

logger = logging.getLogger(__name__)


def _require_owner(ctx: ToolContext) -> dict[str, Any] | None:
    if not access.is_owner(ctx.uid):
        return {"error": "раздел управления каналом доступен только владельцу"}
    return None


@tool(
    "vacancy_status",
    "Статус автоподбора вакансий и канала @ishdasiz: включён ли, сколько опубликовано сегодня из лимита, "
    "сколько в очереди, включён ли Rich-формат, статус защиты платного поста, сколько каналов-источников.",
)
async def _vacancy_status(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    if err := _require_owner(ctx):
        return err
    st = feed.status()
    start, end = feed.window()
    return {
        "channel": settings.vacancy_channel or "(не задан)",
        "enabled": bool(st["enabled"]),
        "rich_channel": bool(feed.cfg("rich_channel")),
        "brand_banner": bool(feed.cfg("brand_banner")),
        "published_today": int(st["today"]),
        "daily_cap": int(st["cap"]),
        "carded_waiting": int(st["carded"]),
        "queued_new": len(feed.candidates("new")),
        "scheduled": len(feed.candidates("scheduled")),
        "approved_sources": int(st["approved"]),
        "pending_sources": int(st["pending"]),
        "window": f"{start:02d}:00–{end:02d}:00",
        "card_gap_min": int(feed.cfg("card_gap_min")),
        "paid_hold_left": feed.human_wait(feed.hold_left()) if feed.hold_left() > 0 else "свободна",
    }


@tool(
    "vacancy_toggle",
    "Изменить настройки автоподбора вакансий @ishdasiz: включить/выключить автоподбор, включить/выключить Rich-посты в канал, "
    "поменять дневной лимит постов или интервал между карточками (в минутах).",
    {
        "enabled": P("BOOLEAN", "включить (true) или выключить (false) автоподбор"),
        "rich_channel": P("BOOLEAN", "включить (true) или выключить (false) Rich-формат постов в канале"),
        "brand_banner": P("BOOLEAN", "включить (true) фирменный стиль баннеров ISHDASIZ (Пример 1/3) или false — разные шаблоны"),
        "cap": P("INTEGER", "лимит вакансий в день (например 5, 7, 10, 15)"),
        "card_gap_min": P("INTEGER", "интервал между карточками в минутах (например 60, 90, 120)"),
    },
)
async def _vacancy_toggle(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    if err := _require_owner(ctx):
        return err
    changed: dict[str, Any] = {}
    if a.get("enabled") is not None:
        val = bool(_bool(a.get("enabled")))
        feed.set_enabled(val)
        changed["enabled"] = val
    if a.get("rich_channel") is not None:
        val = bool(_bool(a.get("rich_channel")))
        feed.set_cfg("rich_channel", val)
        changed["rich_channel"] = val
    if a.get("brand_banner") is not None:
        val = bool(_bool(a.get("brand_banner")))
        feed.set_cfg("brand_banner", val)
        changed["brand_banner"] = val
    if a.get("cap") is not None:
        cap = max(1, min(30, int(_num(a.get("cap")) or feed.DEFAULT_CAP)))
        feed.set_cap(cap)
        changed["cap"] = cap
    if a.get("card_gap_min") is not None:
        gap = max(15, min(480, int(_num(a.get("card_gap_min")) or 120)))
        feed.set_cfg("card_gap_min", gap)
        changed["card_gap_min"] = gap
    if not changed:
        return {"error": "не передано ни одного параметра для изменения"}
    return {"ok": True, "changed": changed}


@tool(
    "vacancy_list_queue",
    "Показать вакансии в очереди автоподбора (открытые карточки, новые кандидаты, отложенные): id, должность, зарплата, канал-источник.",
    {"limit": P("INTEGER", "сколько показать (по умолчанию 10)")},
)
async def _vacancy_list_queue(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    if err := _require_owner(ctx):
        return err
    lim = max(1, min(20, int(_num(a.get("limit")) or 10)))
    items = []
    for status in ("carded", "scheduled", "new"):
        for cand in feed.candidates(status):
            d = cand.get("data") or {}
            items.append({
                "id": cand.get("id"),
                "status": status,
                "headline": d.get("headline") or "",
                "company": d.get("company") or "",
                "salary": d.get("salary") or "",
                "source": f"@{cand.get('source')}" if cand.get("source") else "",
                "has_image": bool(cand.get("has_image") or cand.get("file_id")),
            })
            if len(items) >= lim:
                break
        if len(items) >= lim:
            break
    return {"count": len(items), "items": items}


@tool(
    "vacancy_check_now",
    "Прямо сейчас проверить каналы-источники на свежие вакансии и прислать следующую карточку, если нашлась.",
)
async def _vacancy_check_now(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    if err := _require_owner(ctx):
        return err
    from .handlers import vacancy_feed as vf_h

    try:
        bot = bot_instance()
        await vf_h.run_round(bot, force_card=True)
    except Exception as exc:
        logger.warning("vacancy_check_now failed: %s", exc, exc_info=True)
        return {"error": f"не удалось проверить каналы: {str(exc)[:140]}"}
    st = feed.status()
    return {
        "ok": True,
        "queued_new": len(feed.candidates("new")),
        "carded_waiting": int(st["carded"]),
        "published_today": int(st["today"]),
    }


def _pick_candidate(cid: str | None) -> dict[str, Any] | None:
    if cid:
        cand = feed.get_candidate(cid)
        if cand:
            return cand
    for status in ("carded", "new", "scheduled"):
        cands = feed.candidates(status)
        if cands:
            return cands[0]
    return None


@tool(
    "vacancy_regenerate_banner",
    "Перерисовать баннер вакансии из очереди в фирменном стиле ISHDASIZ (можно указать пожелание к фото, например «покажи девушку-оператора» или «убери шлем»).",
    {
        "vacancy_id": P("STRING", "id вакансии из vacancy_list_queue; если пусто — берёт текущую открытую карточку"),
        "note": P("STRING", "пожелание к фото/сцене от владельца (необязательно)"),
    },
)
async def _vacancy_regen(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    if err := _require_owner(ctx):
        return err
    from .handlers import vacancy_feed as vf_h

    cand = _pick_candidate(_str(a.get("vacancy_id")))
    if not cand:
        return {"error": "в очереди нет активных вакансий"}
    note = _str(a.get("note"))
    cand["regen"] = int(cand.get("regen") or 0) + 1
    cand["file_id"] = None
    bot = bot_instance()
    try:
        img, warn = await vf_h._make_image(cand, again=True, extra_note=note)
        if img is None:
            return {"error": "не удалось сгенерировать новый баннер (Vertex не ответил)"}
        cand["image_warning"] = warn
        await vf_h._delete_card(bot, cand)
        await vf_h.send_card(bot, ctx.uid, cand, regenerate=False)
        return {"ok": True, "id": cand["id"], "headline": (cand.get("data") or {}).get("headline"), "warning": warn or ""}
    except Exception as exc:
        logger.warning("vacancy_regenerate_banner failed: %s", exc, exc_info=True)
        return {"error": f"ошибка перерисовки: {str(exc)[:140]}"}


@tool(
    "vacancy_publish_now",
    "Опубликовать конкретную (или текущую открытую) вакансию из очереди прямо в канал @ishdasiz.",
    {"vacancy_id": P("STRING", "id вакансии из vacancy_list_queue; если пусто — берёт текущую открытую карточку")},
)
async def _vacancy_publish_now(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    if err := _require_owner(ctx):
        return err
    if not settings.vacancy_channel:
        return {"error": "канал VACANCY_CHANNEL не настроен"}
    from .handlers import vacancy_feed as vf_h

    cand = _pick_candidate(_str(a.get("vacancy_id")))
    if not cand or cand.get("status") == "published":
        return {"error": "нет неопубликованной вакансии в очереди"}
    bot = bot_instance()
    try:
        _, post_id = await vf_h.publish_candidate(bot, cand)
        await vf_h._delete_card(bot, cand)
    except Exception as exc:
        return {"error": f"публикация не вышла: {str(exc)[:140]}"}
    return {
        "ok": True,
        "id": cand["id"],
        "headline": (cand.get("data") or {}).get("headline"),
        "post_id": post_id,
        "link": vf_h._post_link(post_id),
        "rich": bool(feed.cfg("rich_channel")),
    }


@tool(
    "vacancy_schedule",
    "Поставить вакансию из очереди в умное авто-расписание публикаций @ishdasiz на ближайший свободный пиковый слот (09:30 / 12:30 / 16:00 / 19:00).",
    {"vacancy_id": P("STRING", "id вакансии из vacancy_list_queue; если пусто — берёт текущую открытую карточку")},
)
async def _vacancy_schedule(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    if err := _require_owner(ctx):
        return err
    if not settings.vacancy_channel:
        return {"error": "канал VACANCY_CHANNEL не настроен"}
    from .handlers import vacancy_feed as vf_h

    cand = _pick_candidate(_str(a.get("vacancy_id")))
    if not cand or cand.get("status") in {"published", "scheduled"}:
        return {"error": "нет подходящей вакансии для постановки в очередь"}
    slot = feed.schedule_candidate(cand)
    try:
        await vf_h._delete_card(bot_instance(), cand)
    except Exception:
        pass
    return {
        "ok": True,
        "id": cand["id"],
        "headline": (cand.get("data") or {}).get("headline"),
        "scheduled_for": feed.format_slot_label(slot),
    }


__all__ = [
    "_vacancy_status", "_vacancy_toggle", "_vacancy_list_queue", "_vacancy_check_now",
    "_vacancy_regen", "_vacancy_publish_now", "_vacancy_schedule",
]
