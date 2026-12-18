"""Команды и кнопки Джарвиса (только владелец):
- /brief и кнопка `jarvis:brief` → умный «Шеф-бриф» (Pro-модель, Rich-статья);
- /inbox и кнопка `jarvis:inbox` → Telegram-секретарь (разбор важных непрочитанных чатов + копируемые черновики);
- `jarvis:ask:<preset>` → контекстные быстрые action-кнопки под ответами JES.
"""
from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from .. import access, chief_brief, tg_secretary
from ..keyboards import pbtn
from .common import answer_now, get_profile, safe_delete, safe_edit_rich, show_progress, show_rich_panel

router = Router(name="jarvis")
logger = logging.getLogger(__name__)

_PRESET_PROMPTS: dict[str, tuple[str, str]] = {
    "radar": ("Проверь кассовый разрыв и ближайшие платежи", "Kassa uzilishi va yaqin to'lovlarni tekshir"),
    "debts": ("Покажи мои долги и что закрыть первым", "Qarzlarimni va birinchi nimani yopishni ko'rsat"),
    "loops": ("Какие у меня сейчас открытые хвосты и договорённости?", "Hozir qanday ochiq va'dalar va kelishuvlar bor?"),
    "plan": ("Составь чёткий план на сегодня по моим делам и расписанию", "Bugungi ishlarim bo'yicha aniq reja tuz"),
}


def _brief_kb(lang: str, *, is_owner: bool = True) -> InlineKeyboardMarkup:
    uz = lang == "uz"
    rows = []
    if is_owner:
        rows.append([
            pbtn("📬 " + ("Muhim chatlar" if uz else "Важные чаты"), "jarvis:inbox", style="primary"),
            pbtn("📊 " + ("Pul radari" if uz else "Радар денег"), "jarvis:ask:radar"),
        ])
    rows.append([
        pbtn("🔄 " + ("Yangilash" if uz else "Обновить"), "jarvis:brief"),
        pbtn("🏠 " + ("Menyuga" if uz else "В меню"), "menu:open", style="primary"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _inbox_kb(data: dict, lang: str) -> InlineKeyboardMarkup:
    uz = lang == "uz"
    rows = []
    items = data.get("items") or []
    for it in items:
        draft = str(it.get("draft") or "").strip()
        if draft and it.get("priority") in {"urgent", "normal"} and len(rows) < 3:
            chat_short = str(it.get("chat") or "Чат")[:18]
            rows.append([pbtn(f"📋 Ответ → {chat_short}", copy_text=draft[:256], style="success" if it["priority"] == "urgent" else None)])
    rows.append([
        pbtn("🧠 " + ("Shef-brif" if uz else "Шеф-бриф"), "jarvis:brief", style="primary"),
        pbtn("🔄 " + ("Yangilash" if uz else "Обновить"), "jarvis:inbox"),
    ])
    rows.append([pbtn("🏠 " + ("Menyuga" if uz else "В меню"), "menu:open")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("brief"))
async def cmd_brief(message: Message, state: FSMContext) -> None:
    if message.from_user is None or not access.is_allowed(message.from_user.id):
        return
    await state.clear()
    await safe_delete(message)
    profile = await get_profile(message.from_user)
    await show_progress(message, profile.tr("🧠 Собираю Шеф-бриф…", "🧠 Shef-brif tayyorlanmoqda…"))
    rich_html, plain = await chief_brief.build_chief_brief(profile, include_tg=access.is_owner(profile.telegram_id))
    await show_rich_panel(message, state, rich_html, _brief_kb(profile.lang, is_owner=access.is_owner(profile.telegram_id)), fallback_text=plain)


@router.callback_query(F.data == "jarvis:brief")
async def cb_brief(callback: CallbackQuery, state: FSMContext) -> None:
    if not access.is_allowed(callback.from_user.id):
        await answer_now(callback, "Недоступно", alert=True)
        return
    profile = await get_profile(callback.from_user)
    await answer_now(callback, profile.tr("🧠 Собираю Шеф-бриф…", "🧠 Tayyorlanmoqda…"))
    await state.clear()
    rich_html, plain = await chief_brief.build_chief_brief(profile, include_tg=access.is_owner(profile.telegram_id))
    await safe_edit_rich(callback, rich_html, _brief_kb(profile.lang, is_owner=access.is_owner(profile.telegram_id)), fallback_text=plain)


@router.message(Command("inbox"))
async def cmd_inbox(message: Message, state: FSMContext) -> None:
    if message.from_user is None or not access.is_owner(message.from_user.id):
        return
    await state.clear()
    await safe_delete(message)
    profile = await get_profile(message.from_user)
    await show_progress(message, profile.tr("📬 Проверяю важные личные чаты…", "📬 Muhim shaxsiy chatlar tekshirilmoqda…"))
    data = await tg_secretary.triage_inbox(profile)
    rich_html = tg_secretary.render_inbox_rich(data, profile.lang)
    await show_rich_panel(message, state, rich_html, _inbox_kb(data, profile.lang), fallback_text=rich_html)


@router.callback_query(F.data == "jarvis:inbox")
async def cb_inbox(callback: CallbackQuery, state: FSMContext) -> None:
    if not access.is_owner(callback.from_user.id):
        await answer_now(callback, "Только для владельца", alert=True)
        return
    profile = await get_profile(callback.from_user)
    await answer_now(callback, profile.tr("📬 Проверяю чаты…", "📬 Tekshirilmoqda…"))
    await state.clear()
    data = await tg_secretary.triage_inbox(profile)
    rich_html = tg_secretary.render_inbox_rich(data, profile.lang)
    await safe_edit_rich(callback, rich_html, _inbox_kb(data, profile.lang), fallback_text=rich_html)


@router.callback_query(F.data.startswith("jarvis:ask:"))
async def cb_preset_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or not access.is_allowed(callback.from_user.id):
        await answer_now(callback)
        return
    key = callback.data.split(":", 2)[2]
    pair = _PRESET_PROMPTS.get(key)
    if not pair:
        await answer_now(callback)
        return
    profile = await get_profile(callback.from_user)
    prompt = pair[1] if profile.lang == "uz" else pair[0]
    await answer_now(callback, "⏳ Делаю…")
    from .agent import handle_command

    await handle_command(callback.message, state, profile, prompt, own_message=False)


__all__ = ["router"]
