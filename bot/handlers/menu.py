"""Главный экран (дашборд), /start, /menu, /help, язык."""
from __future__ import annotations

import asyncio
from datetime import date
import logging

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from .. import access
from .. import categories as cats
from .. import emoji as pe
from .. import finance as fin
from .. import nutrition as nutri
from .. import screen as screen_mod
from .. import services
from .. import tasks as tasks_mod
from .. import ui
from ..context import db
from ..keyboards import back_to_menu_keyboard, language_keyboard, main_menu_keyboard
from ..profile import Profile, h
from .common import answer_now, get_profile, safe_delete, safe_edit, set_profile_lang

router = Router(name="menu")
logger = logging.getLogger(__name__)

async def _gather_dashboard(profile: Profile) -> dict:
    """Собрать все данные главного экрана одним параллельным пакетом."""
    nutrition_profile, logs, snap, recurring, limits, goals, tasks = await asyncio.gather(
        services.nutrition_profile(profile.telegram_id),
        services.today_calorie_logs(profile),
        services.finance_snapshot(profile),
        services.recurring(profile.telegram_id),
        services.budgets(profile.telegram_id),
        services.goals(profile.telegram_id),
        services.tasks(profile.telegram_id),
    )
    return {
        "nutrition_profile": nutrition_profile,
        "logs": logs,
        "snap": snap,
        "recurring": recurring,
        "limits": limits,
        "goals": goals,
        "tasks": tasks,
    }


def _display_name(profile: Profile) -> str:
    """Владельца (или однобуквенное имя вроде «x») приветствуем как «шеф», остальных — по имени."""
    uz = profile.lang == "uz"
    en = profile.lang == "en"
    raw = (profile.first_name or "").strip()
    if access.is_owner(profile.telegram_id) or len(raw) <= 1:
        return "shef" if uz else ("chief" if en else "шеф")
    return h(raw)


def _render_dashboard_classic(profile: Profile, d: dict, *, notice: str | None = None) -> str:
    """Классический HTML-дашборд (резерв и совместимость с тестами)."""
    nutrition_profile = d["nutrition_profile"]
    logs = d["logs"]
    snap = d["snap"]
    recurring = d["recurring"]
    limits = d["limits"]
    goals = d["goals"]
    tasks = d["tasks"]

    lang, cur = profile.lang, profile.currency
    uz = lang == "uz"
    today = profile.today
    name = _display_name(profile)
    b = snap.balances
    month = snap.month

    header = f"{pe.HELLO} <b>{'Assalomu alaykum' if uz else 'Привет'}, {name}</b>\n{pe.CALENDAR} <i>{ui.human_date(today, lang)}</i>"

    # --- финансы: компактный современный вид, не растягивающий экран
    fin_lines = [
        f"💼 <b>{fin.fmt_money(snap.wallet)} {cur}</b>",
        f"💳 {fin.fmt_money(b['card'])}  ·  💵 {fin.fmt_money(b['cash'])}",
    ]
    today_parts = []
    if snap.today_expense:
        today_parts.append(f"{pe.EXPENSE} {fin.fmt_money(snap.today_expense)}")
    if snap.today_income:
        today_parts.append(f"{pe.INCOME} {fin.fmt_money(snap.today_income)}")
    fin_lines.append(f"{'Bugun' if uz else 'Сегодня'}: " + (" · ".join(today_parts) if today_parts else ("hali yo'q" if uz else "тихо")))
    if month:
        change = month.expense_change_pct()
        change_text = f" ({'▲' if change > 0 else '▼'}{abs(change):.0f}%)" if change is not None else ""
        top_part = f" · {cats.label(month.by_category[0][0], lang)} {fin.fmt_money(month.by_category[0][1])}" if month.by_category else ""
        fin_lines.append(f"{'Oy' if uz else 'Месяц'}: {pe.EXPENSE} {fin.fmt_money(month.expense)}{change_text}{top_part}")
    if recurring:
        remaining, pending = fin.recurring_remaining(recurring, today)
        if remaining > 0:
            fin_lines.append(f"🔁 {'To`lovlar' if uz else 'Платежи'}: {fin.fmt_money(remaining)} · {'Erkin' if uz else 'Свободно'}: <b>{fin.fmt_money(snap.wallet - remaining)}</b>")
    if limits and month:
        for st in fin.budget_statuses(month, limits)[:4]:
            flag = "🚫" if st.ratio >= 1 else "⚠️" if st.ratio >= 0.8 else "🎯"
            fin_lines.append(f"{flag} {cats.label(st.category, lang)}: {fin.fmt_money(st.spent)} / {fin.fmt_money(st.limit)} · {ui.pct(st.ratio)}")
    debt_parts = []
    if b["lent"]:
        debt_parts.append(f"🤝 {'Menga' if uz else 'Мне'}: {fin.fmt_money(b['lent'])}")
    if b["debt"]:
        debt_parts.append(f"📌 {'Qarzim' if uz else 'Долг'}: {fin.fmt_money(b['debt'])}")
    if debt_parts:
        fin_lines.append("  ·  ".join(debt_parts))
    finance_card = ui.card(f"{pe.WALLET} <b>{'Moliya' if uz else 'Финансы'}</b>", fin_lines, expandable=len(fin_lines) > 6)

    # --- питание
    totals = nutri.totals(logs)
    eaten = float(totals["calories"])
    target = float((nutrition_profile or {}).get("daily_calories") or 0.0)
    if target > 0:
        ratio = eaten / target
        left = max(0.0, target - eaten)
        nut_lines = [
            f"{fin.bar(ratio, 10)} <b>{ui.pct(ratio)}</b> · <b>{int(eaten)}</b> / {int(target)} {'kkal' if uz else 'ккал'}",
            f"{'Qoldi' if uz else 'Осталось'}: <b>{int(left)}</b> · {int(totals['meals'])} {'qabul' if uz else 'приёмов'}",
        ]
        if logs:
            nut_lines.append(ui.muted(" · ".join(h(str(r.get("meal_desc") or "")[:22]) for r in logs[:4])))
    else:
        nut_lines = [ui.muted("Profil sozlanmagan — «Oziqlanish» bo'limini oching" if uz else "Профиль не настроен — открой раздел «Питание»")]
    nutrition_card = ui.card(f"{pe.NUTRITION} <b>{'Oziqlanish' if uz else 'Питание'}</b>", nut_lines)

    # --- цели и дела (только если есть)
    assistant_card = _assistant_card(goals, tasks, today, lang)

    body = ui.join(header, finance_card, nutrition_card, assistant_card)
    if notice:
        body += f"\n\n{notice}"
    return body


def _notice_to_rich(notice: str) -> str:
    clean = str(notice or "").strip()
    if not clean:
        return ""
    body = clean.replace("\n", "<br>")
    if "<blockquote" in body:
        return body
    return f"<blockquote>{body}</blockquote>"


def _render_dashboard_rich(profile: Profile, d: dict, *, notice: str | None = None) -> str:
    """Главный экран FLOW в стиле Telegram Rich Article (Bot API 10.2) — БЕЗ фото:
      • крупный заголовок <h1> с приветствием
      • акцентные крупные цифры <h2><mark>...</mark></h2> для баланса и калорий
      • аккуратные блоки <h3> + <blockquote> с премиум-эмодзи
      • компактная подсказка в <footer>
    """
    nutrition_profile = d["nutrition_profile"]
    logs = d["logs"]
    snap = d["snap"]
    recurring = d["recurring"]
    limits = d["limits"]
    goals = d["goals"]
    tasks = d["tasks"]

    lang, cur = profile.lang, profile.currency
    uz = lang == "uz"
    en = lang == "en"
    today = profile.today
    name = _display_name(profile)
    b = snap.balances
    month = snap.month

    greet = "Assalomu alaykum" if uz else ("Hello" if en else "Привет")
    blocks: list[str] = [
        f"<h1>{pe.HELLO} {greet}, {name}</h1>",
        f"<p>{pe.CALENDAR} <i>{ui.human_date(today, lang)}</i></p>",
    ]

    # --- Финансы: крупный баланс в <h2><mark> + детали в <blockquote>
    fin_title = "Moliya" if uz else ("Finance" if en else "Финансы")
    blocks.append(f"<h3>{pe.WALLET} {fin_title}</h3>")
    blocks.append(f"<h2><mark><b>{fin.fmt_money(snap.wallet)} {h(cur)}</b></mark></h2>")

    fin_lines = [f"{pe.CARD} <b>{fin.fmt_money(b['card'])}</b>  ·  {pe.CASH} <b>{fin.fmt_money(b['cash'])}</b>"]
    today_parts = []
    if snap.today_expense:
        today_parts.append(f"{pe.EXPENSE} <b>{fin.fmt_money(snap.today_expense)}</b>")
    if snap.today_income:
        today_parts.append(f"{pe.INCOME} <b>{fin.fmt_money(snap.today_income)}</b>")
    today_lbl = "Bugun" if uz else ("Today" if en else "Сегодня")
    quiet_lbl = "hali yo'q" if uz else ("quiet" if en else "тихо")
    fin_lines.append(f"{today_lbl}: " + (" · ".join(today_parts) if today_parts else f"<i>{quiet_lbl}</i>"))

    if month:
        change = month.expense_change_pct()
        change_text = f" ({'▲' if change > 0 else '▼'}{abs(change):.0f}%)" if change is not None else ""
        top_part = f" · {cats.label(month.by_category[0][0], lang)} {fin.fmt_money(month.by_category[0][1])}" if month.by_category else ""
        month_lbl = "Oy" if uz else ("Month" if en else "Месяц")
        fin_lines.append(f"{month_lbl}: {pe.EXPENSE} <b>{fin.fmt_money(month.expense)}</b>{change_text}{top_part}")

    if recurring:
        remaining, _pending = fin.recurring_remaining(recurring, today)
        if remaining > 0:
            pay_lbl = "To'lovlar" if uz else ("Bills" if en else "Платежи")
            free_lbl = "Erkin" if uz else ("Free" if en else "Свободно")
            fin_lines.append(f"🔁 {pay_lbl}: {fin.fmt_money(remaining)} · {free_lbl}: <b>{fin.fmt_money(snap.wallet - remaining)}</b>")

    if limits and month:
        for st in fin.budget_statuses(month, limits)[:4]:
            flag = "🚫" if st.ratio >= 1 else "⚠️" if st.ratio >= 0.8 else "🎯"
            fin_lines.append(f"{flag} {cats.label(st.category, lang)}: {fin.fmt_money(st.spent)} / {fin.fmt_money(st.limit)} · <b>{ui.pct(st.ratio)}</b>")

    debt_parts = []
    if b["lent"]:
        debt_parts.append(f"🤝 {'Menga' if uz else ('Owed to me' if en else 'Мне')}: <b>{fin.fmt_money(b['lent'])}</b>")
    if b["debt"]:
        debt_parts.append(f"📌 {'Qarzim' if uz else ('My debt' if en else 'Долг')}: <b>{fin.fmt_money(b['debt'])}</b>")
    if debt_parts:
        fin_lines.append("  ·  ".join(debt_parts))

    fin_tag = "<blockquote expandable>" if len(fin_lines) > 5 else "<blockquote>"
    blocks.append(fin_tag + "<br>".join(fin_lines) + "</blockquote>")

    # --- Питание: крупная строка калорий + прогресс в <blockquote>
    nut_title = "Oziqlanish" if uz else ("Nutrition" if en else "Питание")
    blocks.append(f"<h3>{pe.NUTRITION} {nut_title}</h3>")
    totals = nutri.totals(logs)
    eaten = float(totals["calories"])
    target = float((nutrition_profile or {}).get("daily_calories") or 0.0)
    if target > 0:
        ratio = eaten / target
        left = max(0.0, target - eaten)
        kcal_lbl = "kkal" if uz else ("kcal" if en else "ккал")
        left_lbl = "Qoldi" if uz else ("Left" if en else "Осталось")
        meals_lbl = "qabul" if uz else ("meals" if en else "приёмов")
        blocks.append(f"<h2><b>{int(eaten)}</b> / {int(target)} {kcal_lbl} · <b>{ui.pct(ratio)}</b></h2>")
        nut_lines = [
            f"{fin.bar(ratio, 10)}  ·  {left_lbl}: <b>{int(left)}</b> · {int(totals['meals'])} {meals_lbl}",
        ]
        if logs:
            nut_lines.append("<i>" + " · ".join(h(str(r.get("meal_desc") or "")[:24]) for r in logs[:4]) + "</i>")
        blocks.append("<blockquote>" + "<br>".join(nut_lines) + "</blockquote>")
    else:
        empty_nut = (
            "Profil sozlanmagan — «Oziqlanish» bo'limini oching" if uz else
            ("Profile not configured — open Nutrition" if en else "Профиль не настроен — открой раздел «Питание»")
        )
        blocks.append(f"<blockquote><i>{empty_nut}</i></blockquote>")

    # --- Цели и дела (только если есть)
    assist_lines: list[str] = []
    for g in goals[:3]:
        kind = str(g.get("kind") or "save")
        g_target = float(g.get("target_amount") or 0)
        saved = float(g.get("saved_amount") or 0)
        icon = {"save": "🎯", "spend_cap": "💸", "weight": "⚖️", "habit": "🔁", "custom": "🏁"}.get(kind, "🎯")
        if kind == "save":
            ratio = min(1.0, saved / g_target) if g_target > 0 else 0.0
            assist_lines.append(f"{icon} <b>{h(g.get('title'))}</b>: {fin.bar(ratio, 8)} <b>{ui.pct(ratio)}</b> ({fin.fmt_money(saved)} / {fin.fmt_money(g_target)})")
        elif kind == "custom":
            ratio = min(1.0, saved / 100)
            assist_lines.append(f"{icon} <b>{h(g.get('title'))}</b>: {fin.bar(ratio, 8)} <b>{ui.pct(ratio)}</b>")
        elif kind == "weight":
            assist_lines.append(f"{icon} <b>{h(g.get('title'))}</b> → {g_target:g} {'kg' if uz else ('kg' if en else 'кг')}")
        elif kind == "habit":
            assist_lines.append(f"{icon} <b>{h(g.get('title'))}</b> · {int(g_target)}×/{'hafta' if uz else ('wk' if en else 'нед')}")
        else:
            assist_lines.append(f"{icon} <b>{h(g.get('title'))}</b> · ≤ {fin.fmt_money(g_target)}/{'oy' if uz else ('mo' if en else 'мес')}")

    picked, hidden = tasks_mod.dashboard_pick(tasks, today)
    if picked:
        for t_ in picked:
            td = tasks_mod.task_date(t_)
            flag = "⚠️" if td and td < today else "📝" if td == today else "•"
            when = tasks_mod.when_label(t_, today, lang)
            text_part = f"<b>{h(t_.get('text'))}</b>" if td and td <= today else h(t_.get("text"))
            assist_lines.append(f"{flag} {text_part}" + (f" · <i>{h(when)}</i>" if when else ""))
        if hidden:
            more_lbl = "Vazifalar" if uz else ("Tasks" if en else "Задачи")
            assist_lines.append(f"<i>… +{hidden} → {more_lbl}</i>")

    if assist_lines:
        assist_title = "Maqsad va ishlar" if uz else ("Goals & tasks" if en else "Цели и дела")
        blocks.append(f"<h3>🎯 {assist_title}</h3>")
        a_tag = "<blockquote expandable>" if len(assist_lines) > 6 else "<blockquote>"
        blocks.append(a_tag + "<br>".join(assist_lines) + "</blockquote>")

    if notice:
        blocks.append("<hr/>")
        blocks.append(_notice_to_rich(notice))

    raw = "\n".join(blocks)
    return pe.premiumize(raw) or raw


async def build_dashboard(profile: Profile) -> str:
    """Один экран: финансы + питание. Все выборки — параллельно."""
    return _render_dashboard_classic(profile, await _gather_dashboard(profile))


async def build_dashboard_rich(profile: Profile, *, notice: str | None = None) -> str:
    """Главный экран FLOW в стиле Rich Article (без фото, крупные акценты)."""
    return _render_dashboard_rich(profile, await _gather_dashboard(profile), notice=notice)


async def build_dashboard_pair(profile: Profile, *, notice: str | None = None) -> tuple[str, str]:
    """→ (rich_html, classic_html) за один запрос в БД."""
    data = await _gather_dashboard(profile)
    return (
        _render_dashboard_rich(profile, data, notice=notice),
        _render_dashboard_classic(profile, data, notice=notice),
    )


def _assistant_card(goals: list[dict], tasks: list[dict], today: date, lang: str) -> str | None:
    """Карточка «Цели и дела»: прогресс накоплений + задачи на сегодня/просроченные."""
    uz = lang == "uz"
    lines: list[str] = []
    for g in goals[:3]:
        kind = str(g.get("kind") or "save")
        target = float(g.get("target_amount") or 0)
        saved = float(g.get("saved_amount") or 0)
        icon = {"save": "🎯", "spend_cap": "💸", "weight": "⚖️", "habit": "🔁", "custom": "🏁"}.get(kind, "🎯")
        if kind == "save":
            ratio = min(1.0, saved / target) if target > 0 else 0.0
            lines.append(f"{icon} {h(g.get('title'))}: {fin.bar(ratio, 8)} {ui.pct(ratio)}")
            lines.append(f"   {fin.fmt_money(saved)} / {fin.fmt_money(target)}")
        elif kind == "custom":
            ratio = min(1.0, saved / 100)
            lines.append(f"{icon} {h(g.get('title'))}: {fin.bar(ratio, 8)} {ui.pct(ratio)}")
        elif kind == "weight":
            lines.append(f"{icon} {h(g.get('title'))} → {target:g} {'kg' if uz else 'кг'}")
        elif kind == "habit":
            lines.append(f"{icon} {h(g.get('title'))} · {int(target)}×/{'hafta' if uz else 'нед'}")
        else:
            lines.append(f"{icon} {h(g.get('title'))} · ≤ {fin.fmt_money(target)}/{'oy' if uz else 'мес'}")
    picked, hidden = tasks_mod.dashboard_pick(tasks, today)
    if picked:
        if lines:
            lines.append("")
        for t_ in picked:
            d = tasks_mod.task_date(t_)
            flag = "⚠️" if d and d < today else "📝" if d == today else "•"
            when = tasks_mod.when_label(t_, today, lang)
            lines.append(f"{flag} {h(t_.get('text'))}" + (f" · {ui.muted(when)}" if when else ""))
        if hidden:
            lines.append(ui.muted(f"… +{hidden} → {'Vazifalar' if uz else 'Задачи'}"))
    if not lines:
        return None
    return ui.card(f"🎯 <b>{'Maqsad va ishlar' if uz else 'Цели и дела'}</b>", lines)


async def render_dashboard(
    target: Message | CallbackQuery, state: FSMContext, profile: Profile, *, notice: str | None = None, undo: bool = False
) -> None:
    """Главный экран после записи из чата: Rich-дашборд (без фото) + короткая заметка «✅ Записано…»."""
    await state.clear()
    try:
        rich_html, classic_text = await build_dashboard_pair(profile, notice=notice)
    except Exception:
        logger.exception("build_dashboard failed")
        err = profile.tr("Не удалось загрузить данные. Попробуй ещё раз.", "Ma'lumot yuklanmadi. Qayta urining.")
        rich_html = f"<p>{h(err)}</p>"
        classic_text = err
    kb = main_menu_keyboard(profile.lang, undo=undo, owner=access.is_owner(profile.telegram_id))
    if isinstance(target, CallbackQuery):
        if target.message is None:
            return
        chat_id = target.message.chat.id
        await screen_mod.drop_chart(target.bot, chat_id)
        await screen_mod.show_rich_screen(
            target.bot, chat_id, rich_html, kb, fallback_text=classic_text, message_id=target.message.message_id
        )
    else:
        await screen_mod.show_rich_screen(target.bot, target.chat.id, rich_html, kb, fallback_text=classic_text)


async def send_main_menu(message: Message, profile: Profile, *, force_new: bool = False) -> None:
    try:
        rich_html, classic_text = await build_dashboard_pair(profile)
    except Exception:
        logger.exception("build_dashboard failed")
        err = profile.tr("Бот запущен. Нажми /menu для главного меню.", "Bot ishga tushdi. Asosiy menyu: /menu")
        rich_html = f"<p>{h(err)}</p>"
        classic_text = err
    kb = main_menu_keyboard(profile.lang, owner=access.is_owner(profile.telegram_id))
    await screen_mod.show_rich_screen(
        message.bot, message.chat.id, rich_html, kb, fallback_text=classic_text, force_new=force_new
    )


MENU_WORDS = {"menu", "меню", "menyu", "start", "главная", "bosh sahifa"}


@router.message(CommandStart())
@router.message(Command("menu"))
@router.message(F.text.func(lambda t: (t or "").strip().lower() in MENU_WORDS))
async def cmd_start(message: Message, state: FSMContext) -> None:
    profile = await get_profile(message.from_user)
    await state.clear()
    await safe_delete(message)
    await send_main_menu(message, profile, force_new=True)


HELP_RU = (
    f"{pe.INFO} <b>Как пользоваться</b>\n\n"
    "Просто пиши боту обычным языком — он сам поймёт раздел:\n\n"
    "🍽️ <b>Питание</b>\n"
    "• Фото еды → бот посчитает КБЖУ\n"
    "• Текст: «омлет из 3 яиц и кофе»\n"
    "• Голосом перечисли блюда\n\n"
    "💰 <b>Финансы</b>\n"
    "• «такси 25000», «обед 40к», «зарплата 5 млн»\n"
    "• «дал в долг 200000 наличными», «снял с карты 300000»\n"
    "• Можно несколько операций через запятую\n"
    "• Вопросы: «сколько я потратил на еду в этом месяце?»\n\n"
    "📝 <b>Задачи</b> — «позвонить маме завтра в 18:00», «купить лампочку»; ✅ по кнопке; «запомни…» — заметки\n"
    "🎯 <b>Цели</b> — «накопить 10 млн на ноутбук к январю», «отложил 500к на ноутбук»\n"
    "📣 <b>Вакансии</b> — пришли текст/пересланный пост, бот оформит пост для канала и даст промпт для картинки\n"
    "📊 <b>Аналитика</b> — графики и авто-отчёт\n\n"
    "Команды: /menu · /help"
)
HELP_UZ = (
    f"{pe.INFO} <b>Qanday foydalanish</b>\n\n"
    "Botga oddiy tilda yozing — u bo'limni o'zi tushunadi:\n\n"
    "🍽️ <b>Oziqlanish</b>\n"
    "• Ovqat rasmi → bot BJUni hisoblaydi\n"
    "• Matn: «3 tuxumdan omlet va kofe»\n"
    "• Ovozli ravishda taomlarni sanang\n\n"
    "💰 <b>Moliya</b>\n"
    "• «taksi 25000», «tushlik 40k», «oylik 5 mln»\n"
    "• «qarzga berdim 200000 naqd», «kartadan 300000 yechdim»\n"
    "• Bir nechta operatsiyani vergul bilan\n"
    "• Savollar: «bu oy ovqatga qancha sarfladim?»\n\n"
    "📝 <b>Vazifalar</b> — «ertaga 18:00 onamga qo'ng'iroq», «lampochka olish»; ✅ tugma bilan\n"
    "🎯 <b>Maqsadlar</b> — «yanvargacha noutbukka 10 mln», «noutbukka 500k qo'shdim»\n"
    "📣 <b>Vakansiya</b> — matn yoki forward yuboring, bot kanal uchun post va rasm uchun prompt tayyorlaydi\n"
    "📊 <b>Tahlil</b> — grafiklar va avto-hisobot\n\n"
    "Buyruqlar: /menu · /help"
)


@router.message(Command("help"))
async def cmd_help(message: Message, state: FSMContext) -> None:
    profile = await get_profile(message.from_user)
    await state.clear()
    await safe_delete(message)
    from .. import companion

    text = HELP_UZ if profile.lang == "uz" else HELP_RU
    if companion.load(profile.telegram_id):
        text = "/jes · Мой день    /pause · Поддержка\n/fajr · Фаджр    /saving · Расходы\n\n" + text
    await screen_mod.show_screen(
        message.bot, message.chat.id, text, back_to_menu_keyboard(profile.lang), force_new=True
    )


@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await answer_now(callback)


async def _drop_state_cards(bot, chat_id: int, state: FSMContext) -> None:
    try:
        data = await state.get_data()
        for mid in data.get("vacancy_card_ids") or []:
            await screen_mod._safe_delete(bot, chat_id, int(mid))
    except Exception:
        pass


@router.message(Command("clear"))
@router.message(Command("clean"))
async def cmd_clear(message: Message, state: FSMContext) -> None:
    profile = await get_profile(message.from_user)
    await _drop_state_cards(message.bot, message.chat.id, state)
    await state.clear()
    await safe_delete(message)
    await screen_mod.clear_all(message.bot, message.chat.id)
    await send_main_menu(message, profile, force_new=True)


@router.callback_query(F.data == "menu:clean")
async def cb_menu_clean(callback: CallbackQuery, state: FSMContext) -> None:
    profile = await get_profile(callback.from_user)
    await answer_now(callback, profile.tr("✨ Чат очищен", "✨ Chat tozalandi"))
    if callback.message is None:
        await state.clear()
        return
    await _drop_state_cards(callback.bot, callback.message.chat.id, state)
    await state.clear()
    await screen_mod.clear_all(callback.bot, callback.message.chat.id)
    await send_main_menu(callback.message, profile, force_new=True)


@router.callback_query(F.data == "menu:open")
async def cb_menu_open(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_now(callback)
    profile = await get_profile(callback.from_user)
    await render_dashboard(callback, state, profile)


@router.callback_query(F.data == "menu:language")
async def cb_menu_language(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_now(callback)
    profile = await get_profile(callback.from_user)
    await state.clear()
    await safe_edit(callback, profile.tr("🌐 Выбери язык:", "🌐 Tilni tanlang:"), language_keyboard(profile.lang))


@router.callback_query(F.data.startswith("lang:set:"))
async def cb_set_language(callback: CallbackQuery, state: FSMContext) -> None:
    from .. import i18n

    lang = i18n.norm(callback.data.split(":")[-1])
    await answer_now(callback, i18n.LANG_NAMES[lang] + " ✅")
    await db.update_user_language(callback.from_user.id, lang)
    set_profile_lang(callback.from_user.id, lang)
    profile = await get_profile(callback.from_user)
    profile.lang = lang
    await render_dashboard(callback, state, profile)
