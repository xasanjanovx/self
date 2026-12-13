"""Личные отметки с автономными подсказками и отдельным диалогом через Vertex."""
from __future__ import annotations

import secrets
from datetime import date, datetime, timedelta
from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .. import cache, companion as c, screen, services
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


TALK = ("Просто поговорить", "talk")
LISTEN = ("Без советов", "listen")
TASK = ("Выбрать одно дело", "task:0")
CLOSE = ("На сегодня всё", "close")
CHAT_ROWS = [
    [("Есть чем поделиться", "good"), ("Было тяжело", "sad")],
    [("Скучно", "focus"), ("Пока работаю", "office")],
    [("Поговорить с ИИ", "dialog")],
    [LISTEN, CLOSE],
]


def opener(data: dict) -> str:
    lines = [
        "Как вы сегодня, сэр? Можно просто поболтать.",
        "Что сегодня запомнилось больше всего? Даже если это мелочь.",
        "Если бы мы сейчас сели за чаем, с чего бы вы начали рассказ о дне?",
        "Как прошёл день? Был момент, когда получилось выдохнуть?",
    ]
    return lines[data.get("chat_index", 0) % len(lines)]


async def task_page(profile: Profile, index: int) -> tuple[str, list[list[Button]]]:
    try:
        tasks = c.available_tasks(await services.tasks(profile.telegram_id), profile.today)
    except Exception:
        return "Не получилось открыть задачи. Попробуем пока что-то на пять минут?", [[FOCUS, HOME]]
    if not tasks:
        return "Сейчас не вижу открытых дел на сегодня или без срока. Выберем что-нибудь для себя?", [[FOCUS, TALK]]
    index %= len(tasks)
    task = tasks[index]
    title = escape(str(task["text"])[:300])
    due = task.get("due_date")
    when = "Без срока" if not due else "Срок · " + escape(str(due) + " " + str(task.get("due_time") or "")[:5])
    rows = [[("Попробую", "start_task")]]
    if len(tasks) > 1:
        rows[0].append(("Другое дело", f"task:{(index + 1) % len(tasks)}"))
    return (f"{when}\n<b>{title}</b>\n\nЧто здесь можно начать за пять минут?",
            rows + [[("Лучше отдохну", "tired"), HOME]])


async def jamaat_preview(profile: Profile, text: str) -> tuple[str, list[list[Button]]]:
    now = profile.now
    request = c.jamaat_request(text, now)
    if not request:
        return await page(profile, "jamaat", {})
    if profile.tz_name != "Asia/Tashkent":
        return "Для расчёта в Асаке проверьте часовой пояс профиля.", [[FAJR, HOME]]
    at, minutes = request
    return await preview(profile, at, minutes)


async def preview(profile: Profile, at: datetime, minutes: int, *, estimate: bool = False) -> tuple[str, list[list[Button]]]:
    now = profile.now
    wake, body = await c.departure(at, minutes, now)
    if not wake:
        return body + "\nСообщение не назначено.", [[("Как указать время", "jamaat"), FAJR]]
    uid = profile.telegram_id
    if estimate:
        body = body.replace("Джамаат по вашим данным", "Джамаат ориентировочно")
        body += "\nПеред подтверждением уточните время в мечети."
    existing = c.load(uid)
    if existing.get("morning") or existing.get("daily_fajr"):
        return body + "\n\nУже есть утреннее сообщение. Изменить его можно через /fajr.", [[FAJR]]
    token = secrets.token_hex(8)
    cache.put(uid, ("jamaat_preview",), (token, at, minutes), 300)
    return (body + "\n\nПоставьте будильник на телефоне. Прислать ещё и одно сообщение в Telegram? "
            "Подтверждение действует 5 минут.",
            [[(f"Да, в {wake:%H:%M}", "prepare:" + token)], [("Без сообщения", "close"), FAJR]])


async def confirm_jamaat(profile: Profile, token: str) -> bool:
    uid = profile.telegram_id
    saved = cache.get(uid, ("jamaat_preview",))
    if not saved or token != saved[0] or profile.tz_name != "Asia/Tashkent":
        return False
    _, at, minutes = saved
    wake, _ = await c.departure(at, minutes, profile.now)
    data = c.load(uid)
    if (not wake or wake <= profile.now or not data or data.get("morning") or data.get("daily_fajr")
            or cache.get(uid, ("jamaat_preview",)) != saved):
        return False
    cache.invalidate(uid, "jamaat_preview")
    data["morning"] = wake.strftime("%Y-%m-%d:%H:%M")
    c.save(uid, data)
    return True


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
    if key == "checks":
        from .. import jes_checks
        return jes_checks.summary(), [[("Обновить", "checks"), HOME]]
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
    if key == "dialog":
        return ("О чём вам сейчас хочется поговорить? Ответьте на это сообщение или напишите /talk и текст. "
                "Беседу ведёт Gemini через Vertex. В этом режиме нет доступа к делам и счетам. "
                "JES держит последние четыре обмена в памяти до 15 минут бездействия.",
                [[("Завершить беседу", "end_dialog")]])
    if key == "talk":
        return ("Как вы сейчас, сэр? Можно просто поболтать.", CHAT_ROWS)
    if key == "good":
        return ("Расскажите, что хочется запомнить из сегодняшнего дня. Что вас зацепило?",
                [[("Что-то получилось", "win"), ("Приятная мелочь", "moment")], [TALK, CLOSE]])
    if key == "win":
        return ("Здорово, что получилось, сэр. Что оказалось самым интересным в процессе?", [[TALK, CLOSE]])
    if key == "moment":
        return ("Это было что-то неожиданное или просто спокойная минута для себя?", [[TALK, CLOSE]])
    if key == "sad":
        return ("Мне жаль, что сейчас тяжело. Не обязательно сразу находить слова. "
                "Что вам ближе — немного поддержки или вместе подумать, как сделать чуть легче?",
                [[DIALOG], [LISTEN, ("Помоги немного", "relief")], [("Хочу отвлечься", "distract")], [FAITH, CLOSE]])
    if key == "listen":
        return ("Можно просто погрустить. Вам не нужно оправдываться, подводить итоги или обещать, "
                "что завтра всё исправите. Если захочется, начните с «Мне сейчас…». Можно и помолчать.",
                [[DIALOG], [("Мне всё ещё тяжело", "comfort"), ("Стало полегче", "better")], [FAITH, CLOSE]])
    if key == "comfort":
        return ("Слышу вас. Тяжело, когда ждёшь от себя многого, а сил мало. "
                "Даже в такой день вы заслуживаете доброго отношения к себе.", [[("Хочу отвлечься", "distract"), FAITH], [CLOSE]])
    if key == "relief":
        return ("Давайте выберем, что помогло бы прямо сейчас. Одного вполне достаточно.",
                [[("Немного тишины", "tired"), ("Побыть с близкими", "family")], [TASK, LISTEN]])
    if key == "family":
        return ("Может, предложить кому-то из домашних выпить вместе чаю? "
                "Если захочется поговорить, можно начать с простого «Как прошёл твой день?»", [[LISTEN, CLOSE]])
    if key == "distract":
        return ("Представьте, что у вас есть час на свой проект и любая помощь. "
                "Что интереснее сделать первым?", [[("Придумать дизайн", "design"), ("Упростить рутину", "automate")], [TALK, CLOSE]])
    if key == "better":
        return ("Рад, что чуть отпустило. Можно остановиться здесь.", [[TALK, CLOSE]])
    if key == "tired":
        if 6 <= profile.now.hour < 20:
            return ("Похоже, вы устали. Если есть минутка, отведите взгляд от экрана и просто передохните.",
                    [[LISTEN, ("Ещё работаю", "office")], [TALK, CLOSE]])
        return ("Если дела на сегодня закончены, можно спокойно лечь. "
                "Перед сном проверьте будильник на телефоне.", [[FAJR], [("Ещё работаю", "office"), LISTEN], [CLOSE]])
    if key.startswith("task:") and key[5:].isdigit() and len(key) <= 9:
        return await task_page(profile, int(key[5:]))
    if key == "start_task":
        return ("Откройте то, с чего начнёте. Через пять минут можно решить, продолжать ли. "
                "Я оставил задачу открытой.", [[FOCUS, CLOSE]])
    if key == "office":
        return ("Бывает, дел полно, а начать трудно. Что сейчас ближе?",
                [[TASK], [("Автоматизация", "automate"), ("Сайт или дизайн", "design")],
                 [("Перерыв", "tired"), TALK], [HOME]])
    if key == "at_home":
        return ("Чего сейчас больше хочется дома?", [[("Побыть с близкими", "family"), ("Свой проект", "distract")],
                [("Потянуло в CS2", "game"), ("Выдохнуть", "tired")], [TALK, EVENING]])
    if key == "scroll":
        return ("Может, просто хочется сменить обстановку? Можно отложить телефон на пару минут. Где вы сейчас?",
                [[("На работе", "office"), ("Дома", "at_home")], [TALK, CLOSE]])
    if key == "game":
        return ("Хочется сыграть или просто трудно остановиться? Если матч идёт, можно доиграть и выйти из очереди. "
                "Если он закончился, встаньте из-за стола до того, как решите, начинать ли ещё один.",
                [[("На сегодня хватит", "evening"), ("Сменить занятие", "focus")], [HOME]])
    if key == "focus":
        choices = [("На работе", "office"), ("Дома", "at_home")]
        if not data.get("work_start", 9) <= profile.now.hour < data.get("work_end", 19):
            choices.reverse()
        return ("Скучно, сэр? Что сейчас больше подойдёт?",
                [choices, [TALK, TASK], [("IT и проекты", "it"), ("Права", "drive")],
                 [("Размяться", "move"), ("Отдохнуть", "tired")], [HOME]])
    if key in {"automate", "design"}:
        idea = ("Какое действие вы сегодня повторили несколько раз? Запишите один пример входных данных "
                "без личной информации и какой результат хотите получить автоматически." if key == "automate" else
                "Откройте один свой сайт с телефона. Что на первом экране вы бы убрали, чтобы стало понятнее, куда нажать?")
        return idea, [[("Попробовал", f"mark:{today}:it:1"), ("Ещё идея", "it")], [FOCUS, HOME]]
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
    if key.startswith("ready:"):
        _, day, prep = key.split(":") if key.count(":") == 2 else ("", "", "")
        if day in {str(today), str(today + timedelta(days=1))} and prep in {"15", "20", "25", "30"} and profile.tz_name == "Asia/Tashkent":
            at_day = date.fromisoformat(day)
            pair = await c.asaka(at_day)
            times = c.mosque_estimate(data, at_day, pair, profile.tz) if pair else None
            if times:
                return await preview(profile, times[0], int(prep) + data["walk_minutes"] + data.get("walk_margin", 0), estimate=True)
        return "Нужно заново проверить расписание.", [[FAJR]]
    if key == "jamaat":
        return ("Укажите время джамаата в вашей мечети и сколько минут нужно на сборы и дорогу вместе. "
                "Пример с условным временем\n\n<code>джамаат завтра 06:40 за 25 минут</code>\n\n"
                "Можно указать «сегодня». Сначала я покажу расчёт. Ничего не включу без подтверждения.",
                [[FAJR, HOME]])
    if key in {"daily", "fajr"}:
        delay = c.fajr_delay(data)
        timing = f"через {delay} мин после начала фаджра" if delay else "в начале фаджра"
    if key == "daily":
        return (f"Присылать одно сообщение каждое утро {timing} по расписанию Асаки? "
                "Время меняется по дням. Если расписания на дату нет, сообщение не придёт. "
                "Оставьте включённым будильник на телефоне.",
                [[("Да, каждое утро", "daily_on")], [("Отмена", "fajr")]])
    if key == "fajr":
        lines = ["<b>Асака · Андижанская область</b>"]
        prompt, prep_rows = [], []
        next_mosque = None
        for day in (today, today + timedelta(days=1)):
            pair = await c.asaka(day)
            info = f"фаджр {pair[0]}, восход {pair[1]}" if pair else "не удалось проверить время"
            lines.append(f'<a href="{c.calendar_url(day)}">{day:%d.%m}</a> · {info}')
            if pair and data.get("daily_fajr"):
                target = c.fajr_notification(data, day, pair, profile.tz)
                if target:
                    lines.append(f"Сообщение JES · <b>{target:%H:%M}</b>")
            if pair and profile.tz_name == "Asia/Tashkent" and not next_mosque:
                times = c.mosque_estimate(data, day, pair, profile.tz)
                if times and times[1] > profile.now:
                    next_mosque = day, *times
            if pair and len(pair) >= 6 and day == today:
                lines.append(f"Зухр {pair[2]} · Аср {pair[3]} · Магриб {pair[4]} · Иша {pair[5]}")
            if (pair and not prompt and profile.tz_name == "Asia/Tashkent" and not data.get("morning")
                    and not data.get("daily_fajr") and (day > today or (
                        data.get("jamaat_after") and pair[0] > profile.now.strftime("%H:%M")))):
                token = f"{day}:{pair[0]}"
                prompt = [[(f"Один раз · {day:%d.%m} в {pair[0]}", "once:" + token)]]
        if next_mosque:
            day, prayer, leave = next_mosque
            margin = data.get("walk_margin", 0)
            reserve = f"запас {margin} мин" if margin else "без запаса"
            lines.append(f"\n<b>Ориентир на {day:%d.%m}</b>\nЕсли азан совпадает с расписанием, "
                         f"джамаат примерно в {prayer:%H:%M} (+{data['jamaat_after']} мин). "
                         f"Выйти к {leave:%H:%M} ({data['walk_minutes']} мин пешком, {reserve}). "
                         "Точное время уточните в мечети.")
            if not data.get("morning") and not data.get("daily_fajr"):
                lines.append("Сколько минут заложить на сборы? Дорогу и запас добавлю отдельно.")
                prep_rows = [[(f"{n} мин", f"ready:{day}:{n}") for n in (15, 20, 25, 30)]]
        if data.get("morning"):
            token = data["morning"]
            lines.append(f"\nЗапланировано одно сообщение на {escape(token[:10])} в {escape(token[11:])}.")
            prompt = [[("Отменить сообщение", "cancel:" + token)]]
        elif data.get("daily_fajr"):
            lines.append(f"\nВключено сообщение каждое утро {timing} по расписанию Асаки.")
            prompt = [[("Выключить утренние сообщения", "daily_off")]]
        elif prompt:
            prompt.append([(f"Каждый день {timing}", "daily")])
        lines.append("\nЭто расписание Namozvaqti.uz. Время меняется по датам. "
                     "Звонков нет, проверьте будильник на телефоне.")
        return "\n".join(lines), prompt + prep_rows + [[("Указать время джамаата", "jamaat")], [("О времени молитвы", "window")], [EVENING, HOME]]
    if key == "window":
        return ('В ханафитской традиции время утреннего намаза начинается с истинного рассвета и длится до восхода солнца. '
                'Сверяйте оба времени на конкретный день.\n\n'
                '<a href="https://muslim.uz/uz/e/post/30477-28-09-2018-y-ustozlarga-ehtirom-1-oktyabr-ustoz-va-murabbiylar-kuni?page=2&amp;per-page=1">Управление мусульман Узбекистана</a>',
                [[FAJR, HOME]])
    if key == "private":
        return ("<b>Личные сведения на сервере</b>\n" + escape(data.get("private") or "Пока пусто.") +
                "\n\nЭта запись не добавляется в подсказку для ИИ.", [[("Стереть эту запись", "forget")], [("Назад", "settings")]])
    if key == "forget":
        return ("Удалить эту личную запись с сервера? Предпочтения и отметки сохранятся.",
                [[("Удалить", "forget_yes"), ("Отмена", "private")]])
    if key == "settings":
        return ("<b>Мои настройки</b>\n" + escape(data.get("preferences", "")) +
                "\n\nДружеский вопрос возможен в вечерней сводке раз в 4 дня или реже, если не нажимать кнопки. При новой отметке удаляются записи старше 90 дней. Ответы на вопросы о настроении здесь не записываются.",
                [[("Убрать вечерние кнопки" if data.get("buttons", True) else "Вернуть вечерние кнопки", "toggle")],
                 [("Не начинать беседу" if data.get("friendly") else "Иногда начинать беседу", "toggle_chat")],
                 [("Личные сведения", "private")],
                 [("Проверки JES", "checks")],
                 [("Стереть отметки", "clear")], [HOME]])
    if key == "clear":
        return ("Стереть только личные отметки за все дни? Расходы и задачи сохранятся.", [[("Стереть", "erase"), ("Отмена", "settings")]])
    return ("<b>Что вам сейчас нужно, сэр?</b>\nМожно выбрать что-то одно.",
            [[TALK, ("Мне грустно", "sad")], [PAUSE, FOCUS], [EVENING, FAJR], [MONEY], [("Мои настройки", "settings"), ("Закрыть", "close")]])


DIALOG_RULES = "Вы JES, личный ИИ-помощник. Пользователь хочет поговорить. Отвечайте на его языке и в выбранной им форме обращения, по-русски обычно на «вы». Откликнитесь на конкретные слова. Дайте человеку договорить. При просьбе просто послушать не давайте советов или заданий. Не используйте банальные ободрения, не приписывайте человеку чувства, события и диагнозы. Не утверждайте, что видите его экран, слышите его или что-то сделали. Не судите о вере. Предпочитайте 2–4 естественные фразы и максимум один уместный вопрос. Без отчётов и меню. Если просьба касается опасности или срочной помощи, приоритет у безопасности. У вас нет инструментов в этой беседе."
DIALOG = ("Поговорить с ИИ", "dialog")
DIALOG_TTL = 15 * 60


def dialog_text(message: Message) -> str | None:
    """Continue only explicit conversation. Other messages still reach the normal assistant."""
    text = (message.text or "").strip()
    if text.lower().startswith("/talk "):
        return text[6:].strip()
    if not text or text.startswith("/"):
        return None
    reply = getattr(message, "reply_to_message", None)
    last = cache.get(message.chat.id, ("jes_dialog",))
    if reply:
        if last and reply.message_id == last[0]:
            return text
        markup = getattr(reply, "reply_markup", None)
        if any(btn.callback_data == "comp:end_dialog" for row in getattr(markup, "inline_keyboard", []) for btn in row):
            return text
    if len(text) > 18 and any(w in text.lower() for w in (
        "просто выслушай", "просто послушай", "хочу выговориться", "хочется выговориться",
        "просто поговори со мной", "просто хочу поделиться", "shunchaki meni tingla",
    )):
        return text
    return None


async def dialog_reply(message: Message) -> None:
    from .. import ai as models, gcloud
    from ..context import ai
    from ..secrets_guard import mask

    uid = message.chat.id
    text = dialog_text(message)
    if not text:
        return
    prior = cache.get(uid, ("jes_dialog",))
    reply = getattr(message, "reply_to_message", None)
    contents = list(prior[1]) if prior and (not reply or reply.message_id == prior[0]) else []
    contents.append({"role": "user", "parts": [{"text": mask(text)[:4000]}]})
    try:
        if not gcloud.deposit_guard_enabled() or gcloud.guard_block_reason():
            raise gcloud.CloudBudgetGuardError("check billing")
        with models.vertex_only():
            result = await ai.agent_step(contents, system=DIALOG_RULES, tools=[],
                                         model=models.smart_model(), thinking_budget=0, max_tokens=512)
        if not result.text or result.calls:
            raise ValueError("empty conversation")
    except Exception:
        await screen.send_note(message.bot, uid, "Сейчас свободный разговор недоступен. "
                               "Можно выбрать поддержку без ИИ.", keyboard([[LISTEN, CLOSE]]), ttl=900)
        return
    answer = mask(result.text)[:3000]
    contents.append({"role": "model", "parts": [{"text": answer}]})
    mid = await screen.send_note(message.bot, uid, escape(answer) +
                                 "\n\n<i>Продолжить — ответьте на это сообщение или напишите /talk и текст.</i>",
                                 keyboard([[("Завершить беседу", "end_dialog")]]), parse_mode="HTML",
                                 disable_web_page_preview=True, ttl=DIALOG_TTL)
    if mid:
        cache.put(uid, ("jes_dialog",), (mid, contents[-8:]), DIALOG_TTL)


def request(message: Message) -> dict | bool:
    if not message.from_user or message.chat.type != "private" or message.chat.id != message.from_user.id:
        return False
    key = c.intent(message.text or "")
    if dialog_text(message):
        key = "dialog_reply"
    if not key:
        return False
    data = c.load(message.chat.id)
    return {"comp_key": key, "comp_data": data} if data else False


@router.message(request)
async def show(message: Message, comp_key: str, comp_data: dict) -> None:
    if comp_key == "dialog_reply":
        await dialog_reply(message)
        return
    profile = await get_profile(message.from_user)
    if comp_key == "calculate":
        body, rows = await jamaat_preview(profile, message.text or "")
    else:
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
    if key == "chat:close":
        key = "close"
    elif key.startswith("chat:"):
        key = key[5:]
        data = c.load(uid)
        data["unanswered"] = 0
        c.save(uid, data)
    if key in {"record", "jamaat", "dialog"}:
        await state.clear()
    if key == "end_dialog":
        prior = cache.get(uid, ("jes_dialog",))
        if prior and prior[0] == msg.message_id:
            cache.invalidate(uid, "jes_dialog")
        key = "close"
    if key == "close":
        await answer_now(callback)
        await msg.delete()
        return
    profile = await get_profile(callback.from_user)
    data = c.load(uid)
    if key in {"daily_on", "daily_off"}:
        if key == "daily_on" and (data.get("morning") or profile.tz_name != "Asia/Tashkent"):
            await answer_now(callback, "Проверьте время и сообщения в /fajr", alert=True)
            return
        data["daily_fajr"] = key == "daily_on"
        data.pop("fajr_backup", None)
        c.save(uid, data)
        key = "fajr"
    elif key.startswith("prepare:"):
        if not await confirm_jamaat(profile, key[8:]):
            await answer_now(callback, "Не назначено. Проверьте /fajr и повторите расчёт.", alert=True)
            return
        data = c.load(uid)
        key = "fajr"
    elif key.startswith(("once:", "cancel:")):
        tomorrow = profile.today + timedelta(days=1)
        action, token = key.split(":", 1)
        day = profile.today if token.startswith(str(profile.today) + ":") else tomorrow
        pair = await c.asaka(day) if action == "once" else None
        data = c.load(uid)
        if action == "cancel" and token == data.get("morning"):
            data.pop("morning")
            c.save(uid, data)
        elif (action == "once" and pair and token == f"{day}:{pair[0]}" and profile.tz_name == "Asia/Tashkent"
              and not data.get("daily_fajr") and token > profile.now.strftime("%Y-%m-%d:%H:%M")):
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
    elif key in {"toggle", "toggle_chat", "forget_yes", "erase"}:
        if key == "toggle_chat":
            data["friendly"] = not data.get("friendly", False)
            data["unanswered"] = 0
        elif key == "forget_yes":
            data.pop("private", None)
        elif key == "toggle":
            data["buttons"] = not data.get("buttons", True)
        else:
            data["days"] = {}
        c.save(uid, data)
        key = "settings"
    await answer_now(callback)
    body, rows = await page(profile, key, data)
    if key == "dialog":
        cache.put(uid, ("jes_dialog",), (msg.message_id, []), DIALOG_TTL)
    try:
        await msg.edit_text(body, reply_markup=keyboard(rows), parse_mode="HTML", disable_web_page_preview=True)
    except Exception as exc:
        if "message is not modified" not in str(exc).lower():
            raise
