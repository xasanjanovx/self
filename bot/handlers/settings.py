"""Настройки бота (Уведомления · Напоминания · Язык) и отдельный экран «JES»
(кнопка главного меню): звонок, будильник, голос и характер, звонок о важном, утро голосом.

Схема одна для всех разделов: сверху карточка «что сейчас», снизу кнопки. «Назад» из
разделов настроек ведёт в настройки, из будильника и характера — на экран «JES».
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, timedelta
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, Message

from .. import access, billing, cache, gcloud
from .. import i18n
from .. import emoji as pe
from .. import services
from .. import ui
from ..context import db
from ..keyboards import _btn, notify_keyboard, reminders_keyboard, settings_keyboard
from ..profile import Profile, h
from ..states import BotStates
from .common import answer_now, get_profile, safe_delete, safe_edit

router = Router(name="settings")
logger = logging.getLogger(__name__)

WAKE_MORNING = "wake"  # user_settings.brief_morning_time = «после подъёма»


async def report_prefs(uid: int) -> dict:
    return await cache.remember(uid, ("report_prefs",), 600, lambda: db.get_report_preferences(uid))


async def _show(target: Message | CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
    """Показать экран: из кнопки — правкой сообщения, из текста — на живом экране."""
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, kb)
        return
    from .. import screen as screen_mod

    await screen_mod.show_screen(target.bot, target.chat.id, text, kb)


# ------------------------------------------------------------------ краткие состояния разделов
async def alarm_summary(profile: Profile) -> str:
    """«к фаджру · завтра ~04:42 (такбир 05:07)» / «каждый день в 06:30» / «выключен»."""
    from .. import wake as wake_mod
    from .. import wake_runner

    uz = profile.lang == "uz"
    if not db.available("wake_settings"):
        return "—"
    s = wake_mod.WakeSettings.from_row(await services.wake_settings(profile.telegram_id))
    if not s.enabled:
        return "o'chirilgan" if uz else "выключен"
    _, plan = await wake_runner.plan_for(profile, profile.today + timedelta(days=1))
    if s.mode == "fixed":
        head = (f"har kuni {s.fixed_time}" if uz else f"каждый день в {s.fixed_time}") if s.fixed_time else "—"
    else:
        head = "bomdodga" if uz else "к фаджру"
        if plan.active and plan.wake_at:
            head += f" · {'ertaga' if uz else 'завтра'} ~{plan.wake_at:%H:%M}" + (f" (takbir {plan.takbir})" if uz and plan.takbir else f" (такбир {plan.takbir})" if plan.takbir else "")
    if set(s.days_of_week) == {1, 2, 3, 4, 5}:
        head += " · " + ("ish kunlari" if uz else "по будням")
    if s.skip_until and s.skip_until >= profile.today:
        head += " · " + (f"{s.skip_until:%d.%m} gacha uyg'otmayman" if uz else f"не бужу до {s.skip_until:%d.%m}")
    return head


def _morning_label(us: dict[str, Any], uz: bool) -> str:
    if not us.get("brief_morning", True):
        return "o'chiq" if uz else "выкл"
    raw = str(us.get("brief_morning_time") or "08:00")
    return ("turgandan keyin" if uz else "после подъёма") if raw == WAKE_MORNING else raw[:5]


def _evening_label(us: dict[str, Any], uz: bool) -> str:
    if not us.get("brief_evening", True):
        return "o'chiq" if uz else "выкл"
    return str(us.get("brief_evening_time") or "21:00")[:5]


async def _user_settings(uid: int) -> dict[str, Any]:
    if not await db.ensure_available("user_settings"):
        return {}
    return await services.user_settings(uid)


# ------------------------------------------------------------------ главный экран
async def render_settings(target: Message | CallbackQuery, profile: Profile) -> None:
    uz = profile.lang == "uz"
    uid = profile.telegram_id
    us, prefs, rems = await asyncio.gather(_user_settings(uid), report_prefs(uid), services.reminders(uid))
    report = ("yo'q" if uz else "без отчёта") if not prefs.get("enabled", True) else (
        ("oylik hisobot" if uz else "отчёт раз в месяц") if prefs.get("frequency") == "monthly" else ("haftalik hisobot" if uz else "отчёт раз в неделю"))
    lines = [
        f"🔔 <b>{'Bildirishnomalar' if uz else 'Уведомления'}</b> — {'ertalab' if uz else 'утро'} {_morning_label(us, uz)} · "
        f"{'kechqurun' if uz else 'вечер'} {_evening_label(us, uz)} · {report}",
        f"🗒 <b>{'Eslatmalar' if uz else 'Напоминания'}</b> — {len(rems) if rems else ('yo`q' if uz else 'нет')}",
        f"🌐 <b>{'Til' if uz else 'Язык'}</b> — {i18n.LANG_NAMES[profile.lang]}",
    ]
    text = ui.join(ui.title(pe.SETTINGS, "Sozlamalar" if uz else "Настройки"), ui.card(f"<b>{'Hozir' if uz else 'Сейчас'}</b>", lines))
    from .. import access

    await _show(target, text, settings_keyboard(profile.lang, owner=access.is_owner(uid)))


@router.callback_query(F.data == "menu:settings")
async def cb_settings(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_now(callback)
    await state.clear()
    await render_settings(callback, await get_profile(callback.from_user))


# ------------------------------------------------------------------ уведомления
async def render_notify(target: Message | CallbackQuery, profile: Profile, *, notice: str | None = None) -> None:
    uz = profile.lang == "uz"
    us, prefs = await asyncio.gather(_user_settings(profile.telegram_id), report_prefs(profile.telegram_id))
    lines = [
        f"🌅 {'Ertalabki xulosa' if uz else 'Утренняя сводка'}: <b>{_morning_label(us, uz)}</b>",
        f"🌙 {'Kechki xulosa' if uz else 'Вечерняя сводка'}: <b>{_evening_label(us, uz)}</b>",
        f"💡 {'JES maslahatlari' if uz else 'Подсказки JES'}: <b>{'✅' if us.get('proactive', True) else '⛔'}</b>",
        f"🎙 {'Ovozli javoblar' if uz else 'Голосовые ответы'}: <b>{'✅' if us.get('voice_reply', True) else '⛔'}</b>",
    ]
    text = ui.join(ui.title("🔔", "Bildirishnomalar" if uz else "Уведомления"), ui.card(f"<b>{'Hozir' if uz else 'Сейчас'}</b>", lines))
    if not us:
        text += "\n\n⚠️ " + profile.tr("Нужна миграция 004_v2_features.sql", "004_v2_features.sql migratsiyasi kerak")
    if notice:
        text += f"\n\n{notice}"
    kb = notify_keyboard(
        profile.lang, morning=bool(us.get("brief_morning", True)), morning_wake=str(us.get("brief_morning_time") or "") == WAKE_MORNING,
        evening=bool(us.get("brief_evening", True)), proactive=bool(us.get("proactive", True)), voice=bool(us.get("voice_reply", True)),
        report_enabled=bool(prefs.get("enabled", True)), report_frequency=str(prefs.get("frequency") or "weekly"),
    )
    await _show(target, text, kb)


@router.callback_query(F.data == "settings:notify")
async def cb_notify(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_now(callback)
    await state.clear()
    await render_notify(callback, await get_profile(callback.from_user))


@router.callback_query(F.data.startswith("settings:toggle:"))
async def cb_toggle(callback: CallbackQuery) -> None:
    """Подсказки JES и голосовые ответы."""
    profile = await get_profile(callback.from_user)
    field = callback.data.split(":")[-1]
    if field not in {"proactive", "voice_reply"} or not await db.ensure_available("user_settings"):
        await answer_now(callback)
        return
    us = await services.user_settings(profile.telegram_id)
    new_value = not bool(us.get(field, True))
    await services.save_user_settings(profile.telegram_id, {field: new_value})
    await answer_now(callback, "✅" if new_value else "⛔")
    await render_notify(callback, profile)


@router.callback_query(F.data.startswith("settings:brief:"))
async def cb_brief_toggle(callback: CallbackQuery) -> None:
    profile = await get_profile(callback.from_user)
    which = callback.data.split(":")[-1]
    if not await db.ensure_available("user_settings"):
        await answer_now(callback, profile.tr("Нужна миграция 004", "004 migratsiyasi kerak"), alert=True)
        return
    us = await services.user_settings(profile.telegram_id)
    field = "brief_morning" if which == "morning" else "brief_evening"
    new_value = not bool(us.get(field, True))
    await services.save_user_settings(profile.telegram_id, {field: new_value})
    await answer_now(callback, "✅" if new_value else "⛔")
    await render_notify(callback, profile)


@router.callback_query(F.data.startswith("notify:"))
async def cb_notify_change(callback: CallbackQuery, state: FSMContext) -> None:
    """«После подъёма» для утренней сводки и ввод времени сводок."""
    profile = await get_profile(callback.from_user)
    _, action, which = callback.data.split(":")
    if not await db.ensure_available("user_settings"):
        await answer_now(callback, profile.tr("Нужна миграция 004", "004 migratsiyasi kerak"), alert=True)
        return
    if action == "morning" and which == "wake":
        us = await services.user_settings(profile.telegram_id)
        now_wake = str(us.get("brief_morning_time") or "") == WAKE_MORNING
        await services.save_user_settings(profile.telegram_id, {"brief_morning_time": "08:00" if now_wake else WAKE_MORNING, "brief_morning": True})
        await answer_now(callback, "✅")
        await render_notify(callback, profile)
        return
    if action == "time" and which in {"morning", "evening"}:
        await answer_now(callback)
        await state.set_state(BotStates.waiting_brief_time)
        await state.update_data(brief_which=which)
        label = profile.tr("утренней", "ertalabki") if which == "morning" else profile.tr("вечерней", "kechki")
        await safe_edit(callback, profile.tr(f"⌨️ Время {label} сводки? Например <code>7:30</code>", f"⌨️ {label.capitalize()} xulosa vaqti? Masalan <code>7:30</code>"),
                        InlineKeyboardMarkup(inline_keyboard=[[_btn(profile.tr("Отмена", "Bekor"), "settings:notify")]]))
        return
    await answer_now(callback)


@router.message(BotStates.waiting_brief_time, F.text)
async def msg_brief_time(message: Message, state: FSMContext) -> None:
    from ..agent_tools import _time_arg

    profile = await get_profile(message.from_user)
    data = await state.get_data()
    which = str(data.get("brief_which") or "morning")
    hhmm = _time_arg((message.text or "").strip())
    try:
        await message.delete()
    except Exception:
        pass
    if not hhmm:
        await render_notify(message, profile, notice=profile.tr("Не понял время — например, 7:30", "Vaqtni tushunmadim — masalan 7:30"))
        return
    await state.clear()
    field = "brief_morning_time" if which == "morning" else "brief_evening_time"
    enable = "brief_morning" if which == "morning" else "brief_evening"
    await services.save_user_settings(profile.telegram_id, {field: hhmm, enable: True})
    await render_notify(message, profile, notice=f"✅ {hhmm}")


@router.callback_query(F.data.startswith("report:set:"))
async def cb_report_set(callback: CallbackQuery) -> None:
    profile = await get_profile(callback.from_user)
    mode = callback.data.split(":")[-1]
    prefs = await report_prefs(profile.telegram_id)
    if mode == "off":
        enabled, frequency = False, str(prefs.get("frequency") or "weekly")
    else:
        enabled, frequency = True, ("monthly" if mode == "monthly" else "weekly")
    await answer_now(callback, "✅")
    await db.save_report_preferences(profile.telegram_id, enabled=enabled, frequency=frequency, last_sent_key=prefs.get("last_sent_key"))
    cache.invalidate(profile.telegram_id, "report_prefs")
    await render_notify(callback, profile)


# ------------------------------------------------------------------ напоминания
async def render_reminders(callback: CallbackQuery, profile: Profile) -> None:
    from .. import reminders as rem

    uz = profile.lang == "uz"
    rems = await services.reminders(profile.telegram_id)
    body = ui.card(f"<b>{'Faol' if uz else 'Активные'}</b>", [f"• {h(rem.title(r))}" for r in rems]) if rems else ui.muted("Yo'q." if uz else "Пока нет.")
    await safe_edit(callback, ui.join(ui.title("🗒", "Eslatmalar" if uz else "Напоминания"), body),
                    reminders_keyboard(profile.lang, [(str(r.get("id")), rem.title(r)) for r in rems]))


@router.callback_query(F.data == "settings:reminders")
async def cb_reminders(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_now(callback)
    await state.clear()
    await render_reminders(callback, await get_profile(callback.from_user))


@router.callback_query(F.data.startswith("settings:rem_del:"))
async def cb_reminder_delete(callback: CallbackQuery) -> None:
    profile = await get_profile(callback.from_user)
    rem_id = callback.data.split(":")[-1]
    await answer_now(callback, profile.tr("Удалено", "O'chirildi"))
    await db.delete_reminder(profile.telegram_id, rem_id)
    services.invalidate_reminders(profile.telegram_id)
    await render_reminders(callback, profile)


# ------------------------------------------------------------------ будильник
async def render_wake(target: Message | CallbackQuery, profile: Profile, *, notice: str | None = None) -> None:
    """Будильник: во сколько разбудит завтра, такбир, намаз, статистика + все переключатели."""
    from .. import caller
    from .. import prayer
    from .. import wake as wake_mod
    from .. import wake_runner
    from ..keyboards import wake_settings_keyboard

    uz = profile.lang == "uz"
    if not await db.ensure_available("wake_settings"):
        await _show(target, "⚠️ " + profile.tr("Нужна миграция 008_wake.sql", "008_wake.sql migratsiyasi kerak"), settings_keyboard(profile.lang))
        return
    s = wake_mod.WakeSettings.from_row(await services.wake_settings(profile.telegram_id))
    tomorrow = profile.today + timedelta(days=1)
    _, plan = await wake_runner.plan_for(profile, tomorrow)
    rows = await prayer.timings(tomorrow, latitude=s.latitude, longitude=s.longitude, method=s.calc_method)

    if plan.active and plan.wake_at:
        head = f"{'Ertaga uyg`otaman' if uz else 'Завтра разбужу'}: <b>~{plan.wake_at:%H:%M}</b>"
    else:
        reason = {"off": ("o'chirilgan", "выключен"), "day_off": ("dam olish kuni", "выходной"), "skip": ("to'xtatilgan", "пауза"),
                  "no_times": ("namoz vaqti yo'q", "нет времени намаза")}.get(plan.reason, ("", ""))
        head = ("Ertaga uyg'otmayman" if uz else "Завтра не бужу") + (f" — {reason[0] if uz else reason[1]}" if reason[0] else "")
    from .. import places

    lines = [head]
    if plan.window:
        lines.append(("🕌 Faqat bomdod vaqtiga" if uz else "🕌 Только на фаджр") + f": <b>{plan.window[0]}–{plan.window[1]}</b>"
                     + (f" ({'quyosh' if uz else 'восход'} {plan.sunrise})" if plan.sunrise else ""))
    if "clamped" in plan.flags:
        lines.append("⚠️ " + ("Vaqt oynadan tashqarida edi — chegarasiga surildi" if uz else "Время было вне окна — сдвинуто к его краю"))
    lines.append(f"📍 {'Joy' if uz else 'Место'}: <b>{places.label(profile.telegram_id, profile.lang)}</b> · {profile.tz_name}")
    if s.mode == "fajr":
        lines.append(f"{'Takbirdan' if uz else 'За'} {s.offset_min} {'daqiqa oldin' if uz else 'мин до такбира'} · "
                     f"{'takbir' if uz else 'такбир'} <b>{plan.takbir or '—'}</b> ({'azon' if uz else 'азан'} {plan.fajr or '—'} +{s.takbir_offset_min})")
    else:
        lines.append(f"{'Aniq vaqt' if uz else 'Точное время'}: <b>{s.fixed_time or '—'}</b>")
    lines.append(f"{'Qo`ng`iroqlar' if uz else 'Звонки'}: {'✅' if caller.available() else '⚠️'}")
    from .. import app_alarm

    app_on = app_alarm.app_enabled(profile.telegram_id)
    lines.append(("📞 JES Telegram orqali qo'ng'iroq qilib uyg'otadi — har doim" if uz else "📞 Будит звонок JES в Telegram — всегда")
                 + (("\n📱 + ilovadagi budilnik (bir vaqtda)" if uz else "\n📱 + будильник в приложении (в то же время)") if app_on else ""))

    history = await services.wake_history(profile.telegram_id, days=14)
    stats = wake_mod.stats_line(history, profile.lang) if history else None
    text = ui.join(
        ui.title("⏰", "Budilnik" if uz else "Будильник"),
        ui.card(f"<b>{'Hozir' if uz else 'Сейчас'}</b>", lines),
        ui.card(f"<b>{'Namoz (ertaga)' if uz else 'Намаз завтра'}</b>", [prayer.summary(rows, profile.lang, takbir=plan.takbir)]) if rows else None,
        ui.card(f"<b>{'Statistika' if uz else 'Статистика'}</b>", [stats]) if stats else None,
    )
    if notice:
        text += f"\n\n{notice}"
    await _show(target, text, wake_settings_keyboard(
        profile.lang, enabled=s.enabled, call_enabled=s.call_enabled, talk=s.talk, voice_lang=s.voice_lang,
        mode=s.mode, days=list(s.days_of_week), place=places.label(profile.telegram_id, profile.lang), app=app_on))


# ------------------------------------------------------------------ место (для будильника): геолокация или город
async def ask_place(target: Message | CallbackQuery, profile: Profile) -> None:
    """Экран «Место»: города кнопками + отдельное сообщение с кнопкой «📍 Отправить геолокацию» (inline так не умеет)."""
    from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

    from ..keyboards import place_keyboard

    uz = profile.lang == "uz"
    text = ("📍 <b>Qayerda yashaysiz?</b>\nBomdod vaqti va soat mintaqasi shunga qarab hisoblanadi.\n"
            "Aniqroq — pastdagi «📍 Joylashuvni yuborish» tugmasi; yoki shaharni tanlang:" if uz else
            "📍 <b>Где вы живёте?</b>\nПо этому считаются время фаджра и ваш часовой пояс.\n"
            "Точнее всего — кнопка «📍 Отправить геолокацию» внизу; или выберите город:")
    await _show(target, text, place_keyboard(profile.lang))
    bot = target.bot if isinstance(target, Message) else target.message.bot
    kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📍 " + ("Joylashuvni yuborish" if uz else "Отправить геолокацию"),
                                                       request_location=True)]], resize_keyboard=True, one_time_keyboard=True)
    try:
        sent = await bot.send_message(profile.telegram_id, "👇", reply_markup=kb)
        cache.put(profile.telegram_id, ("place_prompt",), sent.message_id, 600)
    except Exception:
        logger.warning("place: кнопка геолокации не отправилась", exc_info=True)


async def _place_saved(bot, profile: Profile, lat: float, lon: float, *, ru: str, uz: str, tz: str | None) -> str:  # noqa: ANN001
    from aiogram.types import ReplyKeyboardRemove

    from .. import places

    saved = await places.set_place(profile.telegram_id, lat, lon, ru=ru, uz=uz, tz=tz)
    prompt = cache.get(profile.telegram_id, ("place_prompt",))
    try:  # убрать кнопку геолокации из-под поля ввода
        gone = await bot.send_message(profile.telegram_id, "✅", reply_markup=ReplyKeyboardRemove())
        await bot.delete_message(profile.telegram_id, gone.message_id)
        if prompt:
            await bot.delete_message(profile.telegram_id, int(prompt))
    except Exception:
        pass
    name = saved["uz"] if profile.lang == "uz" else saved["ru"]
    return profile.tr(f"📍 Место: {name} · часовой пояс {saved['tz']}", f"📍 Joy: {name} · soat mintaqasi {saved['tz']}")


@router.callback_query(F.data.startswith("wakeplace:"))
async def cb_wake_place(callback: CallbackQuery) -> None:
    from .. import places

    profile = await get_profile(callback.from_user)
    c = places.city(callback.data.split(":", 1)[1])
    if c is None:
        await answer_now(callback)
        return
    await answer_now(callback, "✅")
    notice = await _place_saved(callback.message.bot, profile, c[3], c[4], ru=c[1], uz=c[2], tz=places.CITY_TZ)
    await render_wake(callback, await get_profile(callback.from_user), notice=notice)


@router.message(F.location)
async def msg_location(message: Message) -> None:
    """Геолокация — место для будильника (другого применения у бота нет)."""
    from .. import places

    profile = await get_profile(message.from_user)
    lat, lon = float(message.location.latitude), float(message.location.longitude)
    near = places.nearest_city(lat, lon)
    ru, uz = (near[1], near[2]) if near else (f"{lat:.3f}, {lon:.3f}", f"{lat:.3f}, {lon:.3f}")
    try:
        await message.delete()
    except Exception:
        pass
    notice = await _place_saved(message.bot, profile, lat, lon, ru=ru, uz=uz, tz=None)
    await render_wake(message, await get_profile(message.from_user), notice=notice)


@router.callback_query(F.data == "settings:wake")
async def cb_wake_settings(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_now(callback)
    await state.clear()
    await render_wake(callback, await get_profile(callback.from_user))


@router.callback_query(F.data.startswith("wakeset:"))
async def cb_wake_change(callback: CallbackQuery, state: FSMContext) -> None:
    """Кнопки будильника + «Позвонить» (он живёт здесь, чтобы звать из любого раздела)."""
    from .. import call_assistant
    from .. import caller
    from .. import wake as wake_mod

    profile = await get_profile(callback.from_user)
    parts = callback.data.split(":")
    action, value = parts[1], (parts[2] if len(parts) > 2 else "")
    if action == "testwake":  # звонок ровно как утром, без записи в журнал подъёмов
        if not caller.available():
            await answer_now(callback, profile.tr("Звонки не настроены", "Qo'ng'iroq sozlanmagan"), alert=True)
            return
        if call_assistant.wake_test_in_background(profile) is None:
            await answer_now(callback, profile.tr("Уже звоню", "Allaqachon qo'ng'iroq qilyapman"))
            return
        await answer_now(callback, profile.tr("Звоню как будильник ⏰", "Budilnik kabi qo'ng'iroq qilyapman ⏰"))
        from .menu import render_dashboard

        await render_dashboard(callback, state, profile, notice=profile.tr("🧪 Звоню как будильник — возьми трубку", "🧪 Budilnik kabi qo'ng'iroq — trubkani oling"))
        return
    if action == "calltest":
        if not caller.available():
            await answer_now(callback, profile.tr("Звонки не настроены", "Qo'ng'iroq sozlanmagan"), alert=True)
            return
        if call_assistant.call_in_background(profile) is None:
            await answer_now(callback, profile.tr("Уже звоню", "Allaqachon qo'ng'iroq qilyapman"))
            return
        await answer_now(callback, profile.tr("Звоню 📞", "Qo'ng'iroq qilyapman 📞"))
        # экран Джарвиса не оставляем — возвращаем главное меню с пометкой; итог звонка придёт туда же
        from .menu import render_dashboard

        await render_dashboard(callback, state, profile, notice=profile.tr("📞 Звоню… возьми трубку", "📞 Qo'ng'iroq qilyapman… trubkani oling"))
        return
    if action == "toggle" and value == "app":  # 04.10: будильник в приложении — по желанию, поверх звонка Telegram (не вместо)
        from .. import app_alarm

        if not app_alarm.ENABLED:
            await answer_now(callback, profile.tr("Отключён на сервере (APP_ALARM=0)", "Serverda o'chirilgan"), alert=True)
            return
        on = not app_alarm.app_enabled(profile.telegram_id)
        app_alarm.set_app(profile.telegram_id, on)
        await answer_now(callback, profile.tr("📱 Будильник в приложении: включён" if on else "📱 Будильник в приложении: выключен",
                                              "📱 Ilovadagi budilnik: yoqildi" if on else "📱 Ilovadagi budilnik: o'chirildi"))
        await render_wake(callback, profile)
        return
    if not await db.ensure_available("wake_settings"):
        await answer_now(callback, profile.tr("Нужна миграция 008_wake.sql", "008_wake.sql migratsiyasi kerak"), alert=True)
        return
    s = wake_mod.WakeSettings.from_row(await services.wake_settings(profile.telegram_id))
    fields: dict[str, Any] = {}
    notice = None
    from .. import places
    from .. import wake_runner

    if action == "place":
        await answer_now(callback)
        await ask_place(callback, profile)
        return
    if ((action == "toggle" and value == "enabled" and not s.enabled) or action == "mode") and not places.has_place(profile.telegram_id):
        # сначала — где он живёт: иначе фаджр посчитается по Андижану и не по его часовому поясу
        await answer_now(callback, profile.tr("Сначала место", "Avval joy"))
        await ask_place(callback, profile)
        return
    if action == "toggle" and value in {"enabled", "call_enabled", "talk"}:
        fields[value] = not getattr(s, value)
    elif action == "mode" and value == "fajr":
        fields.update({"mode": "fajr", "enabled": True})
    elif action == "offset":
        offset = max(0, min(180, s.offset_min + int(value)))
        if (err := await wake_runner.window_error(profile, s, offset=offset)):
            await answer_now(callback, err, alert=True)
            return
        fields["offset_min"] = offset
    elif action == "takbir":
        takbir = max(0, min(120, s.takbir_offset_min + int(value)))
        if (err := await wake_runner.window_error(profile, s, takbir_offset=takbir)):
            await answer_now(callback, err, alert=True)
            return
        fields["takbir_offset_min"] = takbir
    elif action == "days":
        fields["days_of_week"] = [1, 2, 3, 4, 5] if value == "work" else [1, 2, 3, 4, 5, 6, 7]
    if fields:
        await services.save_wake_settings(profile.telegram_id, fields)
    await answer_now(callback, notice or "✅")
    await render_wake(callback, profile)


@router.message(BotStates.waiting_alarm_time, F.text)
async def msg_alarm_time(message: Message, state: FSMContext) -> None:
    from ..agent_tools import _time_arg

    profile = await get_profile(message.from_user)
    hhmm = _time_arg((message.text or "").strip())
    try:
        await message.delete()
    except Exception:
        pass
    if not hhmm:
        await render_wake(message, profile, notice=profile.tr("Не понял время — например, 6:30", "Vaqtni tushunmadim — masalan 6:30"))
        return
    from .. import wake as wake_mod
    from .. import wake_runner

    s = wake_mod.WakeSettings.from_row(await services.wake_settings(profile.telegram_id))
    if (err := await wake_runner.window_error(profile, s, fixed=hhmm)):
        await render_wake(message, profile, notice="⚠️ " + err)  # ждём другое время
        return
    await state.clear()
    if await db.ensure_available("wake_settings"):
        await services.save_wake_settings(profile.telegram_id, {"mode": "fixed", "fixed_time": hhmm, "enabled": True})
    await render_wake(message, profile, notice=profile.tr(f"⏰ Буду будить в {hhmm}", f"⏰ {hhmm} da uyg'otaman"))


# ------------------------------------------------------------------ джарвис: голос, язык, характер
def engine_lines(profile: Profile, p) -> list[str]:  # noqa: ANN001
    """29.09 «не понимаю, какая модель отвечает, бесплатно или нет, почему то быстро, то медленно» — прямо в настройках."""
    from .. import billing, live_call
    from ..context import ai

    live = live_call.MODELS[0].replace("gemini-", "Gemini ").replace("-live", " Live")
    cheap = f"{ai.agent_model.replace('gemini-', 'Gemini ')} + {profile.tr('голос', 'ovoz')} {p.voice}"
    phone_live = p.voice_mode == "live" and billing.live_allowed("phone")
    call_live = getattr(p, "call_mode", "live") != "economy" and billing.live_allowed("assistant")
    fast, slow = profile.tr("~1 с", "~1 s"), profile.tr("2–3 с", "2–3 s")
    spent, limit = billing.spent_today(), billing.limit_usd()
    lines = [
        f"📱 {profile.tr('Телефон', 'Telefon')}: <b>" + (f"⚡ {live}</b> · {fast}" if phone_live else f"🌿 {cheap}</b> · {slow}")
        + ("" if phone_live or p.voice_mode != "live" else profile.tr(" (лимит дня — «включи лайв режим»)", " (kunlik limit)")),
        f"📞 {profile.tr('Звонки', 'Qo`ng`iroqlar')}: <b>" + (f"⚡ {live}</b> · {fast}" if call_live else f"🌿 {cheap}</b> · {slow}"),
        f"💵 {profile.tr('Сегодня', 'Bugun')}: <b>${spent:.2f}</b> {profile.tr('из', '/')} ${limit:g} · "
        + profile.tr("всё платно, бесплатный Gemini в голосе не используется (тормозил)", "hammasi pullik, tekin Gemini ovozda ishlatilmaydi"),
        "⏱ " + profile.tr("Медленнее бывает: экономный режим, поиск/погода (+1–2 с), слабая сеть",
                          "Sekinroq: tejamkor rejim, qidiruv/ob-havo (+1–2 s), zaif internet"),
    ]
    return lines


def _k(n: int) -> str:
    return f"{n / 1_000_000:.2f}M" if n >= 1_000_000 else f"{n / 1000:.1f}K" if n >= 1000 else str(n)


_PART_SHORT = {"audio_in": "звук", "text_in": "текст", "image_in": "кадры", "cached": "кэш", "audio_out": "звук", "text_out": "текст",
               "thoughts": "размышления"}


def tokens_text(profile: Profile, period: str) -> str:
    """29.09 «знать полностью о токенах»: по каждой модели — запросы, токены по видам, деньги, Vertex/AI Studio."""
    r = billing.tokens_report(period)
    lines = [f"📊 <b>{profile.tr('Токены по моделям', 'Modellar bo`yicha tokenlar')}</b> · {r['period']}",
             f"💵 {profile.tr('Всего', 'Jami')}: <b>${r['total_usd']:.3f}</b>", ""]
    for m in r["models"]:
        t = m["tokens"]
        ins = " · ".join(f"{_PART_SHORT[p]} {_k(t[p])}" for p in ("audio_in", "text_in", "image_in", "cached") if t.get(p))
        outs = " · ".join(f"{_PART_SHORT[p]} {_k(t[p])}" for p in ("audio_out", "text_out", "thoughts") if t.get(p))
        via = f" (☁️ Vertex ${m['via_vertex_usd']:.3f})" if m["via_vertex_usd"] >= 0.0005 else ""
        lines.append(f"<b>{h(m['model'])}</b> — {m['requests']} {profile.tr('запр.', 'so`rov')} · ${m['usd']:.3f}{via}")
        if ins:
            lines.append(f"   ⬇️ {profile.tr('вход', 'kirish')} {_k(t['всего_на_вход'])}: {ins}")
        if outs:
            lines.append(f"   ⬆️ {profile.tr('выход', 'chiqish')} {_k(t['всего_на_выход'])}: {outs}")
    if not r["models"]:
        lines.append(profile.tr("За этот период по моделям токенов ещё нет (считаются с 29.09).", "Bu davr uchun ma'lumot yo'q."))
    purposes = [f"{h(k)} ${v['usd']:.3f}" for k, v in r["by_purpose"].items()]
    if purposes:
        lines += ["", "🧩 " + profile.tr("По работе", "Ish bo`yicha") + ": " + " · ".join(purposes)]
    if r.get("before_29_09_usd_only"):
        old = " · ".join(f"{h(k)} ${v:.3f}" for k, v in r["before_29_09_usd_only"].items())
        lines += ["", "🕰 " + profile.tr("Раньше — только деньги (токены по моделям считаются с 29.09, 20:20)", "Oldin — faqat pul") + f": {old}"]
    return "\n".join(lines)[:3900]


def gcloud_lines(profile: Profile) -> list[str]:
    """Оба баланса Google Cloud ($300 бонус на 3 мес + $30 депозит), срок и статус защиты $30."""
    from .. import gcp_billing

    s = gcloud.status()
    full = billing.gcp_full_status(bq_data=gcp_billing.cached())
    bonus, dep = full["bonus"], full["deposit"]
    until = date.fromisoformat(s["trial_until"])
    dep_state = (
        profile.tr("🚨 списывается!", "🚨 yechilmoqda!")
        if dep["started"]
        else profile.tr("✅ не тратится", "✅ ishlatilmayapti")
    )
    lines = [
        f"{'☁️' if s['chosen'] == 'vertex' else '🟦'} {profile.tr('Сейчас', 'Hozir')}: <b>"
        + ("Vertex AI — " + profile.tr("кредит Google Cloud", "Google Cloud krediti") if s["chosen"] == "vertex"
           else "AI Studio — " + profile.tr("ваш баланс", "sizning balansingiz")) + "</b>",
        f"🎁 {profile.tr('Бонус', 'Bonus')}: <b>${bonus['left_usd']:.2f}</b> / ${bonus['total_usd']:g} · {profile.tr('до', 'gacha')} {until:%d.%m.%Y}"
        + f" ({max(0, s['days_left'])} {profile.tr('дн.', 'kun')})",
        f"💵 {profile.tr('Депозит', 'Depozit')}: <b>${dep['left_usd']:.2f}</b> / ${dep['total_usd']:g} · {dep_state}",
    ]
    if gcloud.jes_v4():
        lines.append(profile.tr("Сложные задачи — Argon · остальные — Hydrogen · /checks",
                                "Murakkab vazifalar — Argon · qolganlari — Hydrogen · /checks"))
    if s["chosen"] == "vertex":
        lines.append(f"📈 {profile.tr('Лимит в день', 'Kunlik limit')}: ${s['limit']:g} · {profile.tr('сегодня', 'bugun')} ${billing.spent_today():.2f}")
    if full["guard_enabled"]:
        lines.append("🛡️ " + profile.tr("Защита $30 включена", "$30 himoyasi yoqilgan"))
    if not s["ai_studio_allowed"]:
        lines.append("🚫 " + profile.tr("AI Studio отключён — всё только через Vertex", "AI Studio o‘chirilgan — hammasi faqat Vertex orqali"))
    if s.get("error"):
        lines.append(f"⚠️ {h(s['error'])} — " + (profile.tr('пока идёт через AI Studio', 'hozircha AI Studio orqali') if s["ai_studio_allowed"]
                                                else profile.tr('запросы не проходят, AI Studio отключён', 'so‘rovlar o‘tmayapti, AI Studio o‘chirilgan')))
    return lines


async def render_jarvis(target: Message | CallbackQuery, profile: Profile, *, notice: str | None = None) -> None:
    from .. import caller
    from .. import persona as persona_mod
    from ..keyboards import jarvis_settings_keyboard

    uz = profile.lang == "uz"
    p = await services.persona(profile.telegram_id)
    voice_ru, voice_uz = persona_mod.VOICES.get(p.voice, ("", ""))
    fast = p.voice_mode == "live"
    lines = [
        f"🔊 {'Ovoz' if uz else 'Голос'}: <b>{voice_uz if uz else voice_ru}</b>",
        f"🗣 {'Til' if uz else 'Язык'}: <b>{i18n.LANG_NAMES[p.lang]}</b>",
        f"{'⚡' if fast else '💸'} {'Rejim' if uz else 'Режим'}: <b>"
        + (profile.tr("быстрый — живой голос; после дневного лимита экономно (скажите «включи лайв режим» — снова быстро)",
                      "tezkor — jonli ovoz; kunlik limitdan keyin tejamkor")
           if fast else profile.tr("экономный — дешевле, отвечает на 1–2 с дольше", "tejamkor — arzonroq, 1–2 soniya sekinroq")) + "</b>",
        f"📞 {'Qo`ng`iroqlar' if uz else 'Звонки'}: {'✅' if caller.available() else '⚠️'}"
        + profile.tr(" · будильник — бесплатным голосом", " · budilnik — tekin ovoz"),
    ]
    text = ui.join(ui.title("🎭", "Ovoz va xarakter" if uz else "Голос и характер"), ui.card(f"<b>{'Hozir' if uz else 'Сейчас'}</b>", lines),
                   ui.card(f"<b>{profile.tr('Кто отвечает прямо сейчас', 'Hozir kim javob beradi')}</b>", engine_lines(profile, p)))
    gai = None
    if access.is_owner(profile.telegram_id) and gcloud.vertex_key():
        gai = gcloud.chosen()
        text += "\n\n" + ui.card(f"<b>🧠 Google AI</b> · {profile.tr('видно только вам', 'faqat sizga')}", gcloud_lines(profile))
    if notice:
        text += f"\n\n{notice}"
    kb = jarvis_settings_keyboard(profile.lang, voice=p.voice, call_lang=p.lang, voice_mode=p.voice_mode, gai=gai,
                                  gai_limit=gcloud.daily_limit(), owner=access.is_owner(profile.telegram_id))
    await _show(target, text, kb)


@router.callback_query(F.data == "settings:jarvis")
async def cb_jarvis(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_now(callback)
    await state.clear()
    await render_jarvis(callback, await get_profile(callback.from_user))


@router.callback_query(F.data.startswith("jarvis:"))
async def cb_jarvis_change(callback: CallbackQuery, state: FSMContext) -> None:
    from .. import persona as persona_mod

    profile = await get_profile(callback.from_user)
    _, action, *rest = callback.data.split(":")
    value = rest[0] if rest else ""
    if action == "alarm" and value == "time":  # «точное время» будильника — спрашиваем HH:MM
        await answer_now(callback)
        await state.set_state(BotStates.waiting_alarm_time)
        await safe_edit(callback, profile.tr("⏰ Во сколько будить? Например <code>6:30</code>", "⏰ Soat nechada uyg'otay? Masalan <code>6:30</code>"),
                        InlineKeyboardMarkup(inline_keyboard=[[_btn(profile.tr("Отмена", "Bekor"), "settings:wake")]]))
        return
    if action in {"mode", "vmode", "cmode"} and value in {"economy", "live"}:  # режим — в файле, не в таблице
        # 28.09: один переключатель — сразу телефон и звонки (старые кнопки vmode/cmode — из прошлых сообщений)
        fields = {"voice_mode": value, "call_mode": value} if action == "mode" else {"voice_mode" if action == "vmode" else "call_mode": value}
        services.save_persona_extra(profile.telegram_id, fields)
        await answer_now(callback, "✅")
        await render_jarvis(callback, profile)
        return
    if action == "tokens" and access.is_owner(profile.telegram_id):  # 29.09: токены по моделям
        from ..keyboards import tokens_keyboard

        period = value if value in {"today", "week", "month"} else "today"
        await answer_now(callback)
        await safe_edit(callback, tokens_text(profile, period), tokens_keyboard(profile.lang, period))
        return
    if action == "gtest" and access.is_owner(profile.telegram_id):  # 29.09: пускают ли ключ в Vertex — одним запросом
        from ..context import ai

        await answer_now(callback, profile.tr("Проверяю…", "Tekshiryapman…"))
        good, why = await gcloud.probe(ai._client)
        await render_jarvis(callback, profile, notice=("✅ " if good else "⚠️ ") + h(why))
        return
    if action in {"gai", "glimit"} and access.is_owner(profile.telegram_id):  # 29.09: AI Studio ↔ Vertex, лимит на кредите
        if action == "gai" and value in {"studio", "vertex"}:
            gcloud.set_provider(value)
        elif action == "glimit":
            try:
                gcloud.set_limit(float(value))
            except ValueError:
                pass
        await answer_now(callback, "✅")
        await render_jarvis(callback, profile)
        return
    if action in {"vmodel", "qvoice"}:  # модель живого голоса и голос Qwen — в файле, не в таблице
        from .. import qwen_live

        if action == "vmodel" and value in {"gemini", "qwen"}:
            services.save_persona_extra(profile.telegram_id, {"voice_model": value})
        elif action == "qvoice" and value in qwen_live.VOICES:
            services.save_persona_extra(profile.telegram_id, {"qwen_voice": value})
        await answer_now(callback, "✅")
        await render_jarvis(callback, profile)
        if action == "qvoice" or (value == "qwen" and qwen_live.available()):
            await _send_voice_sample(callback, profile)
        return
    if not await db.ensure_available("assistant_settings"):
        await answer_now(callback, profile.tr("Нужна миграция 009", "009 migratsiyasi kerak"), alert=True)
        return
    if action == "sample":
        await answer_now(callback, profile.tr("Записываю образец…", "Namuna tayyorlanmoqda…"))
        await _send_voice_sample(callback, profile)
        return
    if action == "toggle" and value in {"alert_calls", "morning_voice"}:  # переключатели на экране «Джарвис»
        p = await services.persona(profile.telegram_id)
        await services.save_persona(profile.telegram_id, {value: not getattr(p, value)})
        await answer_now(callback, "✅")
        await render_jarvis_hub(callback, profile)
        return
    if action == "photo" and value == "off":
        await services.save_persona(profile.telegram_id, {"photo_intent": None, "photo_intent_until": None})
        await answer_now(callback, "✅")
        await render_jarvis_hub(callback, profile)
        return
    fields: dict[str, Any] = {}
    if action == "voice" and value in persona_mod.VOICES:
        fields["voice"] = value
    elif action == "lang" and value in i18n.LANGS:
        fields["lang"] = value
    elif action == "address" and value in {"sen", "siz"}:
        fields["address"] = value
    elif action == "tone" and value in persona_mod.TONES:
        fields["tone"] = value
    elif action == "verbosity" and value in persona_mod.VERBOSITY:
        fields["verbosity"] = value
    elif action == "honorific" and value in persona_mod.HONORIFICS:
        fields["honorific"] = value
    if fields:
        await services.save_persona(profile.telegram_id, fields)
    await answer_now(callback, "✅")
    await render_jarvis(callback, profile)
    if "voice" in fields:
        await _send_voice_sample(callback, profile)


async def _send_voice_sample(callback: CallbackQuery, profile: Profile) -> None:
    """Короткое голосовое выбранным голосом — выбрать на слух. Само исчезает через минуту."""
    from .. import screen as screen_mod
    from .. import voice as voice_mod
    from ..context import ai

    p = await services.persona(profile.telegram_id)
    name = p.name_for(profile.first_name)
    phrase = (f"Assalomu alaykum, {name}. Men Jesman, yordam berishga tayyorman." if p.lang == "uz"
              else f"Hello, {name}. I'm Jes, ready to help." if p.lang == "en"
              else f"Ассалому алайкум, {name}. Я JES, готова помочь.")
    try:
        from .. import qwen_live

        if p.voice_model == "qwen" and qwen_live.available():
            pcm, _ = await qwen_live.say(phrase, voice=p.qwen_voice)
        else:
            pcm = await ai.synthesize(phrase, voice=p.voice)
        ogg = await voice_mod.pcm_to_ogg(pcm) if pcm else None
        if not ogg:
            return
        msg = await callback.bot.send_voice(profile.telegram_id, BufferedInputFile(ogg, "jarvis.ogg"))
        screen_mod.track_ephemeral(profile.telegram_id, msg.message_id, ttl=60)
    except Exception:
        logger.warning("voice sample failed", exc_info=True)


# ------------------------------------------------------------------ кнопка «Джарвис» в главном меню
async def _call_stats(profile: Profile, uz: bool) -> str | None:
    """«последний сегодня 01:50 · за неделю 4» — по журналу agent_log (kind=call)."""
    if not db.available("agent_log"):
        return None
    try:
        rows = [r for r in await db.list_agent_log(profile.telegram_id, days=7, limit=200) if r.get("kind") == "call"]
    except Exception:
        return None
    if not rows:
        return "hali yo'q" if uz else "пока не было"
    from datetime import datetime

    last = datetime.fromisoformat(str(rows[0]["created_at"]).replace("Z", "+00:00")).astimezone(profile.tz)
    return (f"oxirgisi {last:%d.%m %H:%M} · haftada {len(rows)}" if uz else f"последний {last:%d.%m %H:%M} · за неделю {len(rows)}")


async def _important_now(profile: Profile) -> list[str]:
    """Что сейчас важно (то, из-за чего JES позвонил бы сам)."""
    import re

    from .. import proactive
    from ..workers import important_alerts

    try:
        alerts = await asyncio.wait_for(proactive.collect(profile), timeout=6)
    except Exception:
        return []
    return [re.sub(r"<[^>]+>", "", a.text)[:120] for a in important_alerts(alerts)[:3]]


async def render_jarvis_hub(target: Message | CallbackQuery, profile: Profile, *, notice: str | None = None) -> None:
    """Экран «JES»: что он сейчас делает для тебя и что помнит + все его настройки."""
    from .. import agent_tools_extra as extra
    from .. import caller
    from .. import persona as persona_mod
    from .. import wake as wake_mod
    from ..keyboards import jarvis_hub_keyboard

    uz = profile.lang == "uz"
    uid = profile.telegram_id
    p, intent, mem = await asyncio.gather(services.persona(uid), services.photo_intent(uid), services.user_memory(uid))
    voice_ru, voice_uz = persona_mod.VOICES.get(p.voice, ("", ""))
    on, off = ("yoniq", "o'chiq") if uz else ("вкл", "выкл")

    now_lines = [f"⏰ {'Budilnik' if uz else 'Будильник'}: <b>{await alarm_summary(profile)}</b>"]
    if db.available("wake_log"):
        history = await services.wake_history(uid, days=14)
        if history and (stats := wake_mod.stats_line(history, profile.lang)):
            now_lines.append(f"🔥 {stats}")
    if (calls := await _call_stats(profile, uz)):
        now_lines.append(f"📞 {'Qo`ng`iroqlar' if uz else 'Звонки'}: {calls}" + ("" if caller.available() else " · ⚠️"))
    if intent:
        now_lines.append(f"📷 {'Rasm kutyapman' if uz else 'Жду фото'}: {h(intent[:90])}")

    important = await _important_now(profile)
    facts = extra.parse_facts((mem or {}).get("facts") or "")
    char_lines = [
        f"🔊 {voice_uz if uz else voice_ru} · {i18n.LANG_NAMES[p.lang]} · "
        + (("⚡ tezkor" if uz else "⚡ быстрый") if p.voice_mode == "live" else ("💸 tejamkor" if uz else "💸 экономный")),
        f"📞 {'Muhim bo`lsa qo`ng`iroq' if uz else 'Звонок о важном'}: <b>{on if p.alert_calls else off}</b> · "
        f"🎙 {'Ertalab ovozli' if uz else 'Утро голосом'}: <b>{on if p.morning_voice else off}</b>",
    ]
    text = ui.join(
        ui.title("🤖", "JES" if uz else "JES"),
        ui.card(f"<b>{'Hozir' if uz else 'Сейчас'}</b>", now_lines),
        ui.card(f"<b>{'Muhim' if uz else 'Важно сейчас'}</b>", [f"• {h(x)}" for x in important]) if important else None,
        ui.card(f"<b>{'Sen haqingda eslayman' if uz else 'Помню о тебе'}</b> · {len(facts)}", [f"• {h(f[:80])}" for f in facts[-3:]]) if facts else None,
        ui.card(f"<b>{'Xarakter' if uz else 'Характер'}</b>", char_lines),
    )
    if notice:
        text += f"\n\n{notice}"
    await _show(target, text, jarvis_hub_keyboard(profile.lang, alert_calls=p.alert_calls, morning_voice=p.morning_voice, photo_intent=bool(intent)))


@router.callback_query(F.data == "menu:jarvis")
async def cb_jarvis_hub(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_now(callback)
    await state.clear()
    await render_jarvis_hub(callback, await get_profile(callback.from_user))


@router.callback_query(F.data == "brief:text:morning")
async def cb_brief_text(callback: CallbackQuery) -> None:
    """«📄 Текстом» под голосовой утренней сводкой."""
    from .. import briefs
    from .. import screen as screen_mod

    profile = await get_profile(callback.from_user)
    await answer_now(callback)
    try:
        text = await briefs.morning_brief(profile)
    except Exception:
        logger.exception("morning brief text failed")
        return
    text = text or profile.tr("🌅 Сегодня всё спокойно: сроков, платежей и лимитов под угрозой нет.",
                              "🌅 Bugun hammasi tinch: muddat, to'lov va xavf ostidagi limit yo'q.")
    await screen_mod.send_note(callback.bot, profile.telegram_id, text, ttl=10 * 3600)


# ------------------------------------------------------------------ ключ Alibaba (Qwen) — «/qwen КЛЮЧ [WORKSPACE_ID]»
@router.message(Command("qwen"))
async def cmd_qwen_key(message: Message, command: CommandObject, state: FSMContext) -> None:
    """Ключ Model Studio для живого голоса Qwen. Сообщение с ключом сразу удаляем из чата."""
    from .. import qwen_live
    from ..context import settings as app_settings

    await safe_delete(message)
    if message.from_user is None or message.from_user.id not in app_settings.allowed_telegram_ids:
        return
    parts = (command.args or "").split()
    if not parts:
        await message.answer(
            "🔑 <b>Qwen (Alibaba Model Studio)</b>\n"
            + ("Ключ сохранён." if qwen_live.available() else "Ключа пока нет.")
            + "\nПришлите: <code>/qwen КЛЮЧ</code> (ключ из Model Studio → API Key, регион Singapore). Если ключ из "
              "workspace — <code>/qwen КЛЮЧ WORKSPACE_ID</code>.")
        return
    qwen_live.save_key(parts[0], parts[1] if len(parts) > 1 else "")
    note = await message.answer("🔑 Ключ Alibaba сохранён (сообщение с ним удалено). Проверяю связь с Qwen…")
    problem = await qwen_live.check()
    text = ("✅ <b>Qwen отвечает.</b> Выберите его: JES → «Голос и характер» → 🧠 Qwen. Сравнить расход — спросите "
            "JES «сколько потратили сегодня?»." if not problem else
            f"⚠️ Qwen не ответил: <code>{problem}</code>\nПроверьте, что ключ из региона Singapore и на счёте Alibaba есть "
            "бесплатная квота или деньги. Если ключ из workspace — пришлите <code>/qwen КЛЮЧ WORKSPACE_ID</code>.")
    try:
        await note.edit_text(text)
    except Exception:
        await message.answer(text)
