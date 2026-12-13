"""Личные настройки и короткие подсказки. Не требуют генерации текста."""
from __future__ import annotations

import json
import os
import re
import secrets
from statistics import median
import time

import httpx
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import access, cache, finance as fin
from .categories import label


def _path(uid: int) -> Path | None:
    root = os.getenv("DATA_DIR")
    if root and access.is_owner(uid):
        return Path(root) / f"companion_{int(uid)}.json"
    return None


def load(uid: int) -> dict[str, Any]:
    path = _path(uid)
    if path:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("enabled") is True:
                return data
        except (ValueError, OSError):
            pass
    return {}


def save(uid: int, data: dict[str, Any]) -> None:
    path = _path(uid)
    if not path:
        raise ValueError("private profile unavailable")
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as out:
        tmp.chmod(0o600)
        json.dump(data, out, ensure_ascii=False)
    tmp.replace(path)


HABITS = {
    "off": "Завершил игру или отдых", "care": "Вечерний уход", "alarm": "Проверил будильник",
    "up": "Встал на фаджр", "it": "Занимался IT", "move": "Был активен", "drive": "Готовился к правам",
}


def mark(data: dict, day: date, key: str, value: bool) -> None:
    if key not in HABITS:
        raise ValueError(key)
    log = data.setdefault("days", {})
    items = set(log.get(day.isoformat(), []))
    if value:
        items.add(key)
    else:
        items.discard(key)
    log[day.isoformat()] = sorted(items)
    data["days"] = {k: v for k, v in log.items() if k >= (day - timedelta(days=89)).isoformat() and v}


def progress(data: dict, day: date) -> str:
    days = data.get("days", {})
    recent = [set(days.get((day - timedelta(days=i)).isoformat(), [])) for i in range(7)]
    counts = [f"{title} — {sum(k in d for d in recent)}" for k, title in HABITS.items() if any(k in d for d in recent)]
    if not counts:
        return "Пока нет отметок. Начните с одной, когда будет удобно."
    pairs = [(recent[i], recent[i - 1]) for i in range(1, 7) if "off" in recent[i] and recent[i - 1]]
    if pairs:
        counts.append(f"После вечеров с отметкой о завершении отдыха вы отметили подъём {sum('up' in b for _, b in pairs)} раз из {len(pairs)} утр с записями.")
    return "Отметки за 7 дней\n" + "\n".join(counts) + "\nПропуск отметки ничего не говорит о самом дне."


def next_step(data: dict, day: date) -> str:
    done = data.get("days", {}).get(day.isoformat(), [])
    if "off" not in done:
        return "Если сейчас играете, закончите текущий матч и выйдите из очереди. Если уже отдыхаете без экрана, этот шаг сделан."
    if "alarm" not in done:
        return "Сверьте завтрашний фаджр с расписанием и проверьте будильник. Оставьте телефон там, где придётся встать, чтобы его выключить."
    if "care" not in done:
        return "Остался вечерний уход. Что из привычного можно подготовить за минуту?"
    return "Главное на вечер готово, сэр. Остальное можно оставить на завтра."


def historical_costs(entries: list[dict], today: date, currency: str) -> str:
    """Ориентир для редких записей. Не экстраполируем неполную историю на текущий месяц."""
    keys = ("transport", "food")
    rows = [(day, row["category"], value) for row in entries if row.get("category") in keys
            and row.get("entry_type") == "expense" and not fin.is_transfer(row)
            and (day := fin._entry_date(row)) and day <= today and (value := float(row.get("amount") or 0)) > 0]
    if not rows:
        return ""
    last = max(day for day, _, _ in rows)
    start = last - timedelta(days=29)
    rows = [row for row in rows if row[0] >= start]
    days = len({day for day, _, _ in rows})
    if days < 5:
        return ""
    lines = [f"Архив · {start:%d.%m.%Y}–{last:%d.%m.%Y}",
             f"Дорога и кафе отмечены в {days} из 30 дней. Цены могли измениться."]
    groups = {}
    for key in keys:
        values = [v for _, k, v in rows if k == key]
        if not values:
            continue
        lines.append(f"{label(key, 'ru', with_emoji=False)} · {fin.fmt_money(sum(values))} {currency}, "
                     f"записей {len(values)}, медиана {fin.fmt_money(median(values))}")
        if len(values) >= 5:
            groups[key] = values
    if groups:
        key = max(groups, key=lambda k: sum(groups[k]))
        amount = median(groups[key])
        target = round(amount * .9)
        if target > 0 and target < amount:
            option = "сравните цены на дорогу" if key == "transport" else "сравните цены на такой же обед в двух кафе"
            lines.append(f"Эксперимент на три дня · {option}. Если трижды заплатить по {fin.fmt_money(target)} "
                         f"вместо {fin.fmt_money(amount)}, разница составит {fin.fmt_money(3*(amount-target))} {currency}.")
    return "\n".join(lines)


def week_insight(entries: list[dict], day: date, currency: str, *, detail: bool = False) -> str:
    period = fin.period_for("week", day)
    stats = fin.compute_stats(entries, period)
    lines = []
    if not stats.days_with_expense:
        lines.append("За 7 дней нет записей о расходах. По ним нельзя судить об экономии.")
        if not detail:
            return lines[0] + "\nНачните с дороги и обеда. Укажите свои суммы в одном сообщении, например «такси 25к, обед 40к»."
        last = max((d for row in entries if row.get("entry_type") == "expense" and not fin.is_transfer(row)
                    and float(row.get("amount") or 0) > 0 and (d := fin._entry_date(row)) and d <= day), default=None)
        if last is None:
            return lines[0] + "\nЧтобы начать, напишите свои суммы, например «такси 25к, обед 40к»."
        period = fin.period_for("week", last)
        stats = fin.compute_stats(entries, period)
        lines.append("Последняя неделя с записями")
    if detail:
        lines.append(f"{period.start:%d.%m.%Y}–{period.end:%d.%m.%Y} · записано {fin.fmt_money(stats.expense)} {currency}")
    lines.append(f"Расходы отмечены в {stats.days_with_expense} из 7 дней.")
    prev = fin.compute_stats(entries, fin.period_for("week", period.prev_end))
    current = {k: (v, n) for k, v, n in stats.by_category}
    prior = {k: (v, n) for k, v, n in prev.by_category}
    keys = [k for k in ("transport", "food") if k in current]
    if not keys:
        keys = [stats.by_category[0][0]]
    for key in keys:
        total, n = current[key]
        name = label(key, "ru", with_emoji=False)
        line = f"{name} · {fin.fmt_money(total)} за {n} оп."
        if detail:
            line += f" · в среднем {fin.fmt_money(total/n)}"
        if key in prior and min(prev.days_with_expense, stats.days_with_expense) >= 4:
            before, old_n = prior[key]
            diff = total - before
            if abs(diff) >= 1:
                line += f" ({'+' if diff > 0 else '−'}{fin.fmt_money(abs(diff))} к прошлой неделе)"
                if detail:
                    line += f"\nЧисло операций {old_n} → {n}, средняя сумма {fin.fmt_money(before/old_n)} → {fin.fmt_money(total/n)}."
        lines.append(line)
    if stats.days_with_expense < 3:
        lines.append("Для вывода мало записей. Попробуйте три дня отмечать дорогу и обед сразу после оплаты.")
    else:
        key = max(keys, key=lambda k: current[k][0])
        amount, count = current[key]
        step = min(2, count)
        option = {"transport": "сравните цены маршрутов до заказа",
                  "food": "сравните цены на один и тот же обед в двух местах"}.get(key, "сравните цены перед покупкой")
        count_text = "одна покупка обойдётся" if step == 1 else "две покупки обойдутся"
        lines.append(f"Идея на неделю · {option}. Если {count_text} на 20% дешевле среднего, "
                     f"останется около {fin.fmt_money(amount/count*step*.2)} {currency}.")
    if detail and (stats.days_with_expense < 3 or period.end != day):
        if reference := historical_costs(entries, day, currency):
            lines.append("\n" + reference)
    return "\n".join(lines)


def prompt(uid: int) -> str:
    data = load(uid)
    if not data:
        return ""
    return (
        "Предпочтения владельца. Тон спокойный, доброжелательный, деловой. Обращайтесь на вы. "
        "Предлагайте один посильный шаг, без споров, стыда, оценки личности, навязчивых советов и видео. "
        "Если человеку грустно, сначала откликнитесь на то, что он рассказал. "
        "Дайте ему договорить. Если просит просто побыть рядом, никаких заданий и планов. "
        "В обычной беседе можно задать один тёплый вопрос по смыслу. Не превращайте её в отчёт. "
        "При скуке уточните контекст, если нужно. Не притворяйтесь, что видите экран или знаете местоположение. "
        "Время джамаата узнавайте у владельца, не подменяйте его временем начала фаджра. Не обещайте лечение, изменение роста или внешности. "
        "Вопросы ислама разбирайте в ханафитской традиции, со ссылкой на проверенный источник. "
        "Не выносите личных фетв и не судите о вере. Если источник не проверен, скажите об этом. "
        "Нужны отдельные подтверждения важных действий. Не считайте пропущенную отметку неудачей. "
        + str(data.get("preferences") or "")[:700]
    )


_MONTHS = "январ феврал март апрел май июн июл август сентябр октябр ноябр декабр".split()
_calendar: dict[tuple[int, int], tuple[float, str]] = {}


def calendar_url(day: date) -> str:
    return f"https://namozvaqti.uz/oz/oylik/{day.month}/asaka"


def parse_asaka(page: str, day: date) -> tuple[str, ...] | None:
    """Не подставлять расписание другой даты при недоступности источника."""
    title = re.search(r"<title>([^<]+)</title>", page, re.I)
    if not title or "асака" not in title[1].lower() or f"{_MONTHS[day.month-1]}-{day.year}" not in title[1].lower():
        return None
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", page, re.S | re.I):
        cells = [re.sub("<[^>]+>", "", c).strip() for c in re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S | re.I)]
        if len(cells) < 7 or not cells[0].startswith(f"{day.day} "):
            continue
        times = cells[1:7]
        if all(re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t) for t in times) and times == sorted(set(times)):
            return tuple(times)
    return None


async def asaka(day: date) -> tuple[str, ...] | None:
    key = (day.year, day.month)
    until, html = _calendar.get(key, (0, ""))
    if time.monotonic() >= until:
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                page = await client.get(calendar_url(day))
                page.raise_for_status()
                html = page.text
        except httpx.HTTPError:
            html = ""
        if not parse_asaka(html, day):
            _calendar[key] = (time.monotonic() + 180, "")
            return None
        if len(_calendar) >= 3:
            _calendar.clear()
        _calendar[key] = (time.monotonic() + 21600, html)
    return parse_asaka(html, day)


def chat_due(data: dict, now: datetime, settings: dict) -> bool:
    """Only inside an existing evening brief. Back off if buttons are ignored."""
    if not (data.get("friendly") and data.get("buttons") and settings.get("proactive", True)
            and settings.get("brief_evening", True) and 18 <= now.hour < 22):
        return False
    if not data.get("last_chat"):
        return True
    try:
        last = date.fromisoformat(data["last_chat"])
    except (TypeError, ValueError):
        return False
    interval = (4, 8, 14)[min(2, max(0, data.get("unanswered", 0)))]
    return (now.date() - last).days >= interval


def chat_sent(uid: int, day: date) -> None:
    data = load(uid)
    if data:
        data["last_chat"] = day.isoformat()
        data["unanswered"] = min(2, data.get("unanswered", 0) + 1)
        data["chat_index"] = data.get("chat_index", 0) + 1
        save(uid, data)


def available_tasks(tasks: list[dict], day: date) -> list[dict]:
    rows = [t for t in tasks if not t.get("done") and str(t.get("text") or "").strip()
            and (not t.get("due_date") or str(t["due_date"]) <= day.isoformat())]
    return sorted(rows, key=lambda t: (str(t.get("due_date") or "9999-12-31"), str(t.get("due_time") or "24:00")))


def jamaat_request(text: str, now: datetime) -> tuple[datetime, int] | None:
    match = re.fullmatch(
        r"джамаат\s+(?:(сегодня|завтра)\s+)?(?:в\s+)?([01]?[0-9]|2[0-3]):([0-5][0-9])\s+за\s+"
        r"([1-9][0-9]{0,2})(?:\s*мин(?:ут[уыа]?)?)?", text.strip(" .!?").lower())
    if not match or int(match[4]) > 180:
        return None
    at = now.replace(hour=int(match[2]), minute=int(match[3]), second=0, microsecond=0)
    if match[1] == "завтра" or (not match[1] and at <= now):
        at += timedelta(days=1)
    return at, int(match[4])


def mosque_estimate(data: dict, day: date, pair: tuple[str, ...], tz) -> tuple[datetime, datetime] | None:
    offset, walk = data.get("jamaat_after"), data.get("walk_minutes")
    if not isinstance(offset, int) or not isinstance(walk, int) or not 0 < walk < offset < 180:
        return None
    dawn, sunrise = [datetime.strptime(f"{day} {value}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
                     for value in pair[:2]]
    approx = dawn + timedelta(minutes=offset)
    if approx >= sunrise:
        return None
    margin = data.get("walk_margin", 0)
    if not isinstance(margin, int) or not 0 <= margin < offset - walk:
        return None
    return approx, approx - timedelta(minutes=walk + margin)


async def departure(at: datetime, minutes: int, now: datetime) -> tuple[datetime | None, str]:
    pair = await asaka(at.date())
    if not pair:
        return None, "Не удалось сверить расписание Асаки. Попробуйте позже."
    if not pair[0] <= at.strftime("%H:%M") < pair[1]:
        return None, (f"На {at:%d.%m} в расписании Асаки фаджр в {pair[0]}, восход в {pair[1]}. "
                      "Проверьте дату и время джамаата в мечети.")
    wake = at - timedelta(minutes=minutes)
    if wake <= now:
        return None, "На сборы и дорогу уже не хватает указанного времени. Проверьте дату или укажите «завтра»."
    return wake, (f"Джамаат по вашим данным · {at:%d.%m в %H:%M}\n"
                  f"Сборы и дорога · {minutes} мин\nПодъём · <b>{wake:%d.%m в %H:%M}</b>\n"
                  f"По расписанию Асаки фаджр в {pair[0]}, восход в {pair[1]}.")


def intent(text: str) -> str | None:
    word = " ".join(text.lower().strip(" .!?").split())
    word = re.sub(r"^(?:джес|jes|джесс)[, ]+", "", word)
    if word in {"/start checks", "/checks", "проверки jes"}:
        return "checks"
    if word in {"/start jes", "/start pause", "/start fajr", "/start saving", "/start evening", "/start focus", "/start talk"}:
        word = "/" + word.split()[1]
    if word in {"/talk", "давай поговорим", "поговори со мной", "давай поболтаем", "хочу просто поговорить",
                "просто поговорить", "хочу поговорить", "поболтаем", "как дела"}:
        return "talk"
    if word in {"просто поддержи", "без советов", "просто побудь рядом", "побудь рядом"}:
        return "listen"
    if word == "на работе скучно":
        return "office"
    if word == "дома скучно":
        return "at_home"
    if word in {"хочу в инстаграм", "тянет в инстаграм", "залип в инстаграме", "хочу открыть инстаграм"}:
        return "scroll"
    if word in {"джамаат", "/jamaat", "когда вставать на фаджр"}:
        return "jamaat"
    if re.match(r"^джамаат\s+(?:(?:сегодня|завтра)\s+)?(?:в\s+)?[0-9]", word):
        return "calculate"
    if word in {"/jes", "мой день", "как мне начать", "что делать сейчас"}:
        return "home"
    if word in {"/evening", "мой вечер", "я закончил играть", "вечер", "мои привычки"}:
        return "evening"
    if word in {"я сорвался", "я опять сорвался", "снова сорвался"}:
        return "reset"
    if word in {"мне грустно", "грустно", "мне плохо на душе", "мне просто грустно", "поддержи меня", "мне очень грустно", "мне одиноко"}:
        return "sad"
    if word in {"меня тянет", "помоги остановиться"}:
        return "urge"
    if word in {"/pause", "пауза", "мне трудно", "мне тяжело", "нужна поддержка"}:
        return "pause"
    if re.fullmatch(r"(?:мне |я )?(?:(?:просто|так|сейчас|сегодня|опять|снова|очень|что-то) ){0,4}"
                    r"(?:грустно|тоскливо|одиноко|расстроен|загрустил|тяжело на душе|плохо на душе)"
                    r"(?:,? (?:даже не знаю почему|не знаю почему|хочу просто поговорить|поддержи меня))?", word):
        return "sad"
    if re.fullmatch(r"(?:мне )?(?:(?:так|сейчас|сегодня|очень|опять|просто) ){0,3}скучно"
                    r"(?: (на работе|дома))?(?:,? (?:хочу|тянет|хочется) (?:в инстаграм|в cs2|играть|поиграть))?", word):
        if "на работе" in word:
            return "office"
        return "at_home" if "дома" in word else "focus"
    if word in {"я устал", "устал", "тяжёлый день", "очень устал", "нет сил"}:
        return "tired"
    if word in {"чем заняться", "я не знаю чем заняться", "/focus"}:
        return "focus"
    if word in {"/saving", "как сэкономить", "где сэкономить", "на чем сэкономить", "на чём сэкономить",
                "мои расходы за неделю", "разбери расходы", "на чем я могу сэкономить", "как мне экономить"}:
        return "saving"
    if word in {"/fajr", "фаджр", "когда фаджр", "фаджр завтра", "фаджр сегодня", "во сколько фаджр",
                "во сколько завтра фаджр", "бомдод", "bomdod", "bomdod qachon"}:
        return "fajr"
    if word in {"намаз", "время намаза", "время намазов", "расписание намазов", "namoz vaqtlari"}:
        return "fajr"
    if word in {"вера", "напомни о надежде", "я мунафик", "я лицемер", "мне стыдно"}:
        return "faith"
    if word in {"ещё катка", "еще катка", "хочу поиграть", "хочу в кс", "хочу в cs2", "хочу поиграть в cs2", "хочу играть", "ещё одну катку", "ещё матч"}:
        return "game"
    return None


_IMPORTANT = {
    "vacancy_publish_now": "Опубликовать вакансию в канале",
    "vacancy_schedule": "Запланировать публикацию в канале",
    "vacancy_toggle": "Изменить настройки канала",
    "set_ai_balance": "Изменить баланс ИИ",
    "set_gcloud_info": "Изменить настройки Google Cloud",
    "set_account_balance": "Изменить остаток счёта",
    "delete_finance_entries": "Удалить финансовые операции",
    "delete_tasks": "Удалить задачи",
    "delete_calorie_logs": "Удалить записи о питании",
    "delete_notes": "Удалить заметки",
    "delete_reminders": "Удалить напоминания",
    "delete_goals": "Удалить цели",
    "clear_unnamed_debt": "Обнулить долг без имени",
    "delete_by_query": "Удалить все совпадения по запросу",
    "telegram_account": "Отправить сообщение через Telegram",
    "set_wake": "Изменить будильник",
}


def important(name: str, args: dict) -> bool:
    if name == "telegram_account":
        return args.get("action") in {"send", "confirm"}
    return name in _IMPORTANT or name.startswith("delete_") or name == "clear_unnamed_debt"


def prepare_approval(name: str, args: dict) -> dict:
    args = dict(args)
    if name in {"vacancy_publish_now", "vacancy_schedule"}:
        from .agent_tools_vacancy import _pick_candidate

        item = _pick_candidate(args.get("vacancy_id"))
        if not item or not item.get("id"):
            return {"question": "В очереди нет такой карточки. Какую выбрать?", "options": []}
        args["vacancy_id"] = item["id"]
        preview = str((item.get("data") or {}).get("headline") or "") + " · " + str(item["id"])
    elif name == "telegram_account":
        if args.get("action") != "send" or not args.get("who") or not args.get("text"):
            return {"question": "Укажите получателя и текст сообщения заново.", "options": []}
        args = {k: args[k] for k in ("action", "who", "text")}
        preview = f"Кому — {args['who']}\n{args['text']}"
    else:
        if name == "delete_finance_entries":
            args["confirm"] = True
        fields = {"ids": "Номера записей", "query": "Поиск", "scopes": "Разделы", "amount": "Сумма", "bucket": "Счёт",
                  "enabled": "Включить", "fixed_time": "Время", "guard_enabled": "Защита депозита"}
        preview = "\n".join(f"{fields.get(k, k)} — {v}" for k, v in args.items() if k != "confirm")
        if name not in _IMPORTANT:
            preview = f"{name}\n{preview}"
    if len(preview) > 1400:
        return {"question": "Для проверки разделите запрос на части. Что сделать первым?", "options": []}
    return {"question": f"{_IMPORTANT.get(name, 'Удалить записи')}?\n{preview}",
            "approval": (name, args)}


def store_approval(uid: int, action: tuple) -> str:
    token = secrets.token_hex(10)
    cache.put(uid, ("comp_approval",), (token, action), 300)
    return token


def take_approval(uid: int, token: str) -> tuple | None:
    saved = cache.get(uid, ("comp_approval",))
    if saved and saved[0] == token:
        cache.invalidate(uid, "comp_approval")
        return saved[1]
    return None


def fajr_delay(data: dict) -> int:
    minutes = data.get("fajr_delay", 0)
    return minutes if isinstance(minutes, int) and 0 <= minutes <= 30 else 0


def fajr_notification(data: dict, day: date, pair: tuple[str, ...], tz) -> datetime | None:
    at = datetime.strptime(f"{day}:{pair[0]}", "%Y-%m-%d:%H:%M").replace(tzinfo=tz)
    at += timedelta(minutes=fajr_delay(data))
    if at.date() == day and at.strftime("%H:%M") < pair[1]:
        return at
    return None


async def daily_fajr_due(uid: int, now: datetime) -> bool:
    """Use only today's Asaka time. Recheck on a new date and after a restart."""
    data = load(uid)
    day = now.date().isoformat()
    if (not data.get("daily_fajr") or data.get("last_fajr") == day or now.hour >= 10
            or data.get("morning")):
        return False
    pair = await asaka(now.date())
    data = load(uid)
    if not data.get("daily_fajr") or data.get("last_fajr") == day or data.get("morning"):
        return False
    if pair:
        at = fajr_notification(data, now.date(), pair, now.tzinfo)
        if not at:
            return False
        token = at.strftime("%Y-%m-%d:%H:%M")
        if token != data.get("fajr_backup"):
            data["fajr_backup"] = token
            save(uid, data)
    else:
        token = str(data.get("fajr_backup") or "")
        if not token.startswith(day + ":"):
            return False
    try:
        at = datetime.strptime(token, "%Y-%m-%d:%H:%M").replace(tzinfo=now.tzinfo)
    except ValueError:
        return False
    return at <= now <= at + timedelta(minutes=5)


def mark_fajr_sent(uid: int, now: datetime) -> None:
    data = load(uid)
    if data:
        data["last_fajr"] = now.date().isoformat()
        save(uid, data)


def consume_morning(uid: int, now: datetime) -> bool:
    """Однократное напоминание с коротким окном. После долгого простоя не будим задним числом."""
    data = load(uid)
    if not data.get("morning"):
        return False
    try:
        at = datetime.strptime(data["morning"], "%Y-%m-%d:%H:%M").replace(tzinfo=now.tzinfo)
    except (TypeError, ValueError):
        return False
    if now < at:
        return False
    data.pop("morning")
    save(uid, data)
    return now - at <= timedelta(minutes=5)
