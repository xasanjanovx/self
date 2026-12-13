"""Частный диалог и отметки владельца. Работает без Gemini."""
from __future__ import annotations

from datetime import timedelta
from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .. import companion as c, screen, services
from ..profile import Profile
from .common import answer_now, get_profile

router = Router(name="companion")
Button = tuple[str, str]
HOME = ("К выбору", "home")
FAITH = ("О надежде", "faith")
EVENING = ("Мой вечер", "evening")
PAUSE = ("Сделать паузу", "pause")
MONEY = ("Разобрать расходы", "saving")
FOCUS = ("Хочу переключиться", "focus")
FAJR = ("Фаджр в Асаке", "fajr")


def keyboard(rows: list[list[Button]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data="comp:" + k) for t, k in row] for row in rows
    ])


def evening_buttons(day) -> InlineKeyboardMarkup:
    choices = [
        [("Заканчиваю день", "evening"), ("Есть 5 минут", "focus")],
        [("Ещё один матч?", "game"), ("Готовлюсь к утру", "evening")],
        [("Устал", "tired"), ("Хочу переключиться", "focus")],
        [("Записать траты", "record"), ("План на утро", "evening")],
    ]
    return keyboard([choices[day.toordinal() % len(choices)], [("На сегодня всё", "close")]])


async def page(profile: Profile, key: str, data: dict) -> tuple[str, list[list[Button]]]:
    today = profile.today
    if key == "evening":
        done = data.get("days", {}).get(today.isoformat(), [])
        checks = [(("✓ " if k in done else "○ ") + title, f"mark:{today}:{k}:{int(k not in done)}")
                  for k, title in c.HABITS.items()]
        return (f"<b>Сегодня · {today:%d.%m}</b>\n{c.next_step(data, today)}\n\n"
                "Отметьте только то, что получилось. Повторное нажатие снимет отметку.",
                [[b] for b in checks[:3]] + [checks[3:5], checks[5:], [FAJR, ("За неделю", "progress")], [HOME]])
    if key == "progress":
        return escape(c.progress(data, today)), [[EVENING], [HOME]]
    if key == "pause":
        return ("Спасибо, что сказали. Подробности объяснять не нужно. Что вам сейчас ближе?",
                [[("Сильно тянет", "urge"), ("Уже сорвался", "reset")],
                 [("Грустно", "sad"), ("Скучно", "focus")], [FAITH, HOME]])
    if key == "urge":
        return ("Давайте на две минуты отойдём от экрана. Закройте вкладку, положите телефон подальше и перейдите в другую комнату. "
                "Сейчас достаточно прервать действие. Как вы себя чувствуете после паузы?",
                [[("Стало легче", "better"), ("Пока тяжело", "sad")], [FAITH, HOME]])
    if key == "reset":
        return ("Похоже, сейчас вам тяжело от того, что всё повторилось. Не нужно себя наказывать. "
                "Какой момент в следующий раз можно изменить чуть раньше?",
                [[("Скука", "focus"), ("Поздний час", "tired")], [("Остался один", "sad"), FAITH], [HOME]])
    if key == "sad":
        return ("Когда грустно, иногда важнее побыть с кем-то, чем получить совет. "
                "Кому из близких можно написать «У меня тяжёлый вечер. Можешь немного поговорить?» "
                "Если такие вечера повторяются, можно поговорить с психологом, который уважает вашу веру.",
                [[("Хочу тихо отдохнуть", "tired")], [FAITH, HOME]])
    if key in {"better", "tired"}:
        return ("На сегодня достаточно одного шага. Подготовьте будильник и оставьте телефон заряжаться подальше от кровати. "
                "Дела подождут до утра.", [[FAJR], [EVENING, HOME]])
    if key == "game":
        return ("Хочется сыграть или просто трудно остановиться? Если матч идёт, можно доиграть и выйти из очереди. "
                "Если он закончился, встаньте из-за стола до того, как решите, начинать ли ещё один.",
                [[("На сегодня хватит", "evening"), ("Сменить занятие", "focus")], [HOME]])
    if key == "focus":
        return ("Есть пять минут, сэр. Куда хочется их вложить?",
                [[("IT и проекты", "it"), ("Права", "drive")],
                 [("Размяться", "move"), ("Отдохнуть", "tired")], [HOME]])
    if key in {"it", "drive", "move"}:
        options = {
            "it": ["Возьмите одну задачу с работы. Придумайте три случая, на которых ваше решение может ошибиться. Проверьте один.",
                   "Выберите одну ошибку в проекте. Напишите самый маленький тест, который её воспроизводит.",
                   "Сформулируйте одну задачу для ИИ. Уберите рабочие данные и заранее решите, как проверите ответ."],
            "drive": ["Откройте один билет ПДД и объясните свой ответ вслух, прежде чем его проверить.",
                      "Выберите два похожих дорожных знака и найдите одно отличие в их значении."],
            "move": ["Встаньте из-за стола. Если вам комфортно, немного пройдитесь.", "Подготовьте одежду для следующей тренировки и выберите удобное время."],
        }[key]
        return (options[today.toordinal() % len(options)],
                [[("Сделал", f"mark:{today}:{key}:1")], [("Другой вариант", "focus"), HOME]])
    if key == "saving":
        try:
            rows = await services.finance_entries(profile.telegram_id)
            report = c.week_insight(rows, today, profile.currency, detail=True)
        except Exception:
            report = "Не удалось получить операции. Попробуйте позже, я не буду подставлять ноль."
        return "<b>Деньги за неделю</b>\n" + escape(report), [[("Как записать", "record")], [HOME]]
    if key == "record":
        return ("Напишите одним сообщением, подставив свои суммы.\n\n<code>дорога 12000, обед 35000</code>\n\n"
                "Если поездки или обеда не было, укажите только фактическую трату.", [[MONEY], [HOME]])
    if key == "faith":
        return ("Я не могу судить о вашей вере. В переводе смысла аята 39:53 сказано «Не отчаивайтесь в милости Аллаха». "
                "Если нужен ответ по вашей ситуации в ханафитском мазхабе, обсудите её с имамом, которому доверяете.\n\n"
                '<a href="https://quran.com/ru/39:53">Коран, 39:53</a>', [[FAJR], [PAUSE, HOME]])
    if key == "fajr":
        lines = ["<b>Асака · Андижанская область</b>"]
        prompt = []
        for day in (today, today + timedelta(days=1)):
            pair = await c.asaka(day)
            info = f"фаджр {pair[0]}, восход {pair[1]}" if pair else "не удалось проверить время"
            lines.append(f'<a href="{c.calendar_url(day)}">{day:%d.%m}</a> · {info}')
            if pair and day == today:
                lines.append(f"Зухр {pair[2]} · Аср {pair[3]} · Магриб {pair[4]} · Иша {pair[5]}")
            if pair and day > today and profile.tz_name == "Asia/Tashkent" and not data.get("morning"):
                token = f"{day}:{pair[0]}"
                prompt = [[(f"Напомнить в Telegram завтра в {pair[0]}", "once:" + token)]]
        if data.get("morning"):
            token = data["morning"]
            lines.append(f"\nЗапланировано одно сообщение на {escape(token[:10])} в {escape(token[11:])}.")
            prompt = [[("Отменить сообщение", "cancel:" + token)]]
        lines.append("\nЭто расписание Namozvaqti.uz. Время джамаата уточните в своей мечети. "
                     "Проверьте будильник на телефоне заранее. Эта карточка не включает звонки.")
        return "\n".join(lines), prompt + [[("О времени молитвы", "window")], [EVENING, HOME]]
    if key == "window":
        return ('В ханафитской традиции время утреннего намаза начинается с истинного рассвета и длится до восхода солнца. '
                'Сверяйте оба времени на конкретный день.\n\n'
                '<a href="https://muslim.uz/uz/e/post/30477-28-09-2018-y-ustozlarga-ehtirom-1-oktyabr-ustoz-va-murabbiylar-kuni?page=2&amp;per-page=1">Управление мусульман Узбекистана</a>',
                [[FAJR, HOME]])
    if key == "settings":
        return ("<b>Мои настройки</b>\n" + escape(data.get("preferences", "")) +
                "\n\nПри новой отметке удаляются записи старше 90 дней. Ответы на вопросы о настроении здесь не записываются.",
                [[("Убрать вечерние кнопки" if data.get("buttons", True) else "Вернуть вечерние кнопки", "toggle")],
                 [("Стереть отметки", "clear")], [HOME]])
    if key == "clear":
        return ("Стереть только личные отметки за все дни? Расходы и задачи сохранятся.", [[("Стереть", "erase"), ("Отмена", "settings")]])
    return ("<b>Что вам сейчас нужно, сэр?</b>\nМожно выбрать что-то одно.",
            [[PAUSE, FOCUS], [EVENING, FAJR], [MONEY], [("Мои настройки", "settings"), ("Закрыть", "close")]])


def request(message: Message) -> dict | bool:
    if not message.from_user or message.chat.type != "private" or message.chat.id != message.from_user.id:
        return False
    key = c.intent(message.text or "")
    if not key:
        return False
    data = c.load(message.chat.id)
    return {"comp_key": key, "comp_data": data} if data else False


@router.message(request)
async def show(message: Message, comp_key: str, comp_data: dict) -> None:
    profile = await get_profile(message.from_user)
    body, rows = await page(profile, comp_key, comp_data)
    await screen.send_note(message.bot, profile.telegram_id, body, keyboard(rows), ttl=1800, parse_mode="HTML",
                           disable_web_page_preview=True, disable_notification=True)


@router.callback_query(F.data.startswith("comp:"))
async def click(callback: CallbackQuery, state: FSMContext) -> None:
    msg = callback.message
    uid = callback.from_user.id
    if not isinstance(msg, Message) or msg.chat.type != "private" or msg.chat.id != uid or not c.load(uid):
        await answer_now(callback)
        return
    key = callback.data[5:]
    if key == "record":
        await state.clear()
    if key == "close":
        await answer_now(callback)
        await msg.delete()
        return
    profile = await get_profile(callback.from_user)
    data = c.load(uid)
    if key.startswith(("once:", "cancel:")):
        tomorrow = profile.today + timedelta(days=1)
        action, token = key.split(":", 1)
        pair = await c.asaka(tomorrow) if action == "once" else None
        data = c.load(uid)
        if action == "cancel" and token == data.get("morning"):
            data.pop("morning")
            c.save(uid, data)
        elif action == "once" and pair and token == f"{tomorrow}:{pair[0]}" and profile.tz_name == "Asia/Tashkent":
            if data.get("morning") and data["morning"] != token:
                await answer_now(callback, "Уже есть запланированное сообщение", alert=True)
                return
            data["morning"] = token
            c.save(uid, data)
        else:
            await answer_now(callback, "Расписание обновилось. Откройте /fajr", alert=True)
            return
        key = "fajr"
    elif key.startswith("mark:"):
        parts = key.split(":")
        if len(parts) != 4 or parts[1] != str(profile.today) or parts[2] not in c.HABITS or parts[3] not in {"0", "1"}:
            await answer_now(callback, "Откройте сегодняшний список через /jes")
            return
        c.mark(data, profile.today, parts[2], parts[3] == "1")
        c.save(uid, data)
        key = "evening"
    elif key in {"toggle", "erase"}:
        if key == "toggle":
            data["buttons"] = not data.get("buttons", True)
        else:
            data["days"] = {}
        c.save(uid, data)
        key = "settings"
    await answer_now(callback)
    body, rows = await page(profile, key, data)
    try:
        await msg.edit_text(body, reply_markup=keyboard(rows), parse_mode="HTML", disable_web_page_preview=True)
    except Exception as exc:
        if "message is not modified" not in str(exc).lower():
            raise
