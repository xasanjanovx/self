"""Мгновенные команды JES — без Gemini (26.09.2026, его выбор «Мгновенные команды»).

«Джес, позвони маме», «открой ютуб», «фонарик», «пауза», «громче», «будильник на шесть тридцать», «таймер на пять минут»:
фразу распознаёт локальный русский распознаватель (wakeword, ~0.1 с), разбор — здесь, действие — те же инструменты
телефона. Быстрее (~0.3 с после конца фразы против ~1–1.5 с) и бесплатно. Всё, что не разобрали уверенно
(узбекский, вопросы), уходит в Gemini как раньше. С 27.09 здесь же «позвони мне» (звонит помощник JES в Telegram)
и «вызови такси [до …]» (Яндекс Go).

Распознаватель пишет строчными, без знаков и числа — словами («семь тридцать»).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_UNITS = {
    "ноль": 0, "один": 1, "одна": 1, "одну": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6, "семь": 7,
    "восемь": 8, "девять": 9, "десять": 10, "одиннадцать": 11, "двенадцать": 12, "тринадцать": 13, "четырнадцать": 14,
    "пятнадцать": 15, "шестнадцать": 16, "семнадцать": 17, "восемнадцать": 18, "девятнадцать": 19,
}
_TENS = {"двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50}
_POLITE = {"пожалуйста", "please", "срочно", "быстро", "сейчас", "ка", "давай", "мне-ка"}

_CALL = re.compile(r"^(?:позвони|позвонить|позвоните|набери|набрать|звони|звякни|вызови|сделай звонок)\s+(.+)$")
_NOT_PERSON = {"такси", "скорую", "полицию"}
_SELF = {"мне", "меня", "себе"}
_TAXI = re.compile(r"^(?:вызови|вызвать|закажи|заказать|нужно|нужен|поймай)?\s*(?:мне\s+)?такси(?:\s+(?:до|в|на|к|ко)\s+(.+))?$")
_OPEN = re.compile(r"^(?:открой|открою|открыть|запусти|запустить)\s+(?:приложение\s+)?(.+)$")
_FLASH_ON = re.compile(r"^(?:включи\s+|зажги\s+)?фонарик$")
_FLASH_OFF = re.compile(r"^(?:выключи|погаси|отключи|убери)\s+фонарик$")
_MEDIA = [
    (re.compile(r"^(?:пауза|на паузу|поставь на паузу|останови(?: музыку| видео)?|стоп(?: музыка)?)$"), "pause"),
    (re.compile(r"^(?:продолжи|продолжай|играй|включи музыку|воспроизведи)$"), "play"),
    (re.compile(r"^(?:следующая|следующий|следующую|следующая песня|следующий трек|дальше|переключи)$"), "next"),
    (re.compile(r"^(?:предыдущая|предыдущий|предыдущую|предыдущая песня|предыдущий трек)$"), "previous"),
]
_VOLUME = [
    (re.compile(r"^(?:громче|погромче|сделай громче|сделай погромче|прибавь(?: звук| громкость)?)$"), "up"),
    (re.compile(r"^(?:тише|потише|сделай тише|сделай потише|убавь(?: звук| громкость)?)$"), "down"),
    (re.compile(r"^(?:выключи звук|без звука|убери звук)$"), "mute"),
]
# 28.09: «включи лайв режим» — живой голос до полуночи и после дневного лимита (его выбор); «выключи» — снова по лимиту
_LIVE_ON = re.compile(r"^(?:включи|вруби|давай|перейди\s+(?:в|на))\s+(?:лайв|лайф|live|живой|быстрый)(?:\s+режим)?$|^(?:лайв|быстрый|живой)\s+режим$")
_LIVE_OFF = re.compile(r"^(?:выключи|отключи|убери)\s+(?:лайв|лайф|live|живой|быстрый)(?:\s+режим)?$|^(?:включи\s+)?экономный\s+режим$")
# 29.09: «запомни, здесь мой дом» — место для напоминаний по месту (bot/geo.py)
_PLACE_HERE = re.compile(r"^(?:запомни|сохрани|отметь)\s+(?:что\s+)?(?:здесь|тут|это)\s+(?:мой|моя|мое|моё)?\s*(дом|работа|офис|дача|спортзал|зал|мечеть|школа|магазин)$")
# 29.09: «продолжи урок(и) [английского]», «продолжи видео» — YouTube с того места, где он остановился (bot/lessons.py)
_RESUME = re.compile(r"^(?:продолжи|продолжить|давай продолжим|включи где остановился)\s+(?:смотреть\s+)?(?:урок|уроки|урока|видео|ролик)(?:\s+(.+))?$")
# 02.10: умный дом — «включи свет», «выключи кондиционер», «включи тв», «поставь кондиционер на двадцать четыре» (bot/smarthome.py)
_HOME_TARGET = r"(?:[a-zа-яё0-9]+\s+){0,3}?(?:свет|лампу|лампа|люстру|люстра|подсветку|ночник|торшер|светильник|тв|телевизор|телик|телек|кондиционер|кондей|кондер)(?:\s+[a-zа-яё0-9]+){0,3}"
_HOME_ON = re.compile(rf"^(?:включи|вруби|зажги|запусти)\s+({_HOME_TARGET})$")
_HOME_OFF = re.compile(rf"^(?:выключи|выруби|отключи|погаси|потуши)\s+({_HOME_TARGET})$")
_HOME_TEMP = re.compile(r"^(?:поставь|установи|сделай|выставь)\s+((?:[a-zа-яё]+\s+){0,2}?(?:кондиционер|кондей|кондер)\w*)\s+(?:на\s+)?(.+?)(?:\s+градус\w*)?$")
_HOME_STOP = {"фонарик", "звук", "музыку", "будильник", "таймер", "лайв", "режим"}
# «поставь музыку Шахзоды», «включи Бенома», «включи видео про…» — YouTube (Music) по запросу
_PLAY = re.compile(r"^(?:поставь|включи|вруби|запусти|сыграй)\s+(?:(музыку|песню|песни|трек|клип|видео)\s*)?(.*)$")
_PLAY_SKIP = {"будильник", "таймер", "фонарик", "звук", "громкость", "свет", "вайфай", "wifi", "блютуз", "bluetooth", "интернет",
              "камеру", "камера", "экран", "режим", "не", "уведомления", "яркость", "геолокацию", "навигатор", "приложение", "задачу"}
_ALARM = re.compile(r"^(?:поставь\s+|заведи\s+|установи\s+)?будильник\s+(?:на|в)\s+(.+)$|^разбуди(?:\s+меня)?\s+(?:в|на)\s+(.+)$")
_TIMER = re.compile(r"^(?:поставь\s+|заведи\s+|установи\s+)?таймер\s+на\s+(.+)$|^засеки\s+(.+)$")


@dataclass
class Command:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    said: str = ""


def _clean(text: str) -> str:
    words = [w for w in re.findall(r"[a-zа-яё0-9]+", text.lower().replace("ё", "е")) if w not in _POLITE]
    return " ".join(words)


def numbers(words: list[str]) -> list[int]:
    """«семь тридцать пять» → [7, 35]; «двадцать» → [20]; цифры тоже."""
    out: list[int] = []
    i = 0
    while i < len(words):
        w = words[i]
        if w.isdigit():
            out.append(int(w))
        elif w in _TENS:
            value = _TENS[w]
            if i + 1 < len(words) and words[i + 1] in _UNITS and _UNITS[words[i + 1]] < 10:
                value += _UNITS[words[i + 1]]
                i += 1
            out.append(value)
        elif w in _UNITS:
            out.append(_UNITS[w])
        elif w in {"полчаса"}:
            out.append(30)
        i += 1
    return out


def _alarm_time(rest: str) -> str | None:
    words = rest.split()
    nums = numbers(words)
    if not nums or nums[0] > 23 or (len(nums) > 1 and nums[1] > 59):
        return None
    # в числах только время: «в семь тридцать утра», «на шесть часов», «в пять сорок пять»
    if any(w not in _UNITS and w not in _TENS and not w.isdigit() and w not in {"утра", "вечера", "дня", "ночи", "часов", "часа", "час",
                                                                              "минут", "минуты", "ровно", "и"} for w in words):
        return None
    hour, minute = nums[0], nums[1] if len(nums) > 1 else 0
    if ("вечера" in words or "дня" in words) and hour < 12:
        hour += 12
    if "ночи" in words and hour == 12:
        hour = 0
    return f"{hour:02d}:{minute:02d}"


def _timer_seconds(rest: str) -> int | None:
    words = rest.split()
    if rest in {"полчаса"}:
        return 1800
    nums = numbers(words)
    value = nums[0] if nums else (1 if words and words[-1] in {"минуту", "час", "секунду"} else None)
    if value is None or value <= 0:
        return None
    unit = words[-1] if words else ""
    if unit.startswith("сек"):
        return value
    if unit.startswith("час"):
        return value * 3600
    if unit.startswith("мин"):
        return value * 60
    return None


# 02.10: ТВ на Android TV через приложение (инструмент tv_control): «включи тв», «громче на телевизоре», «следующий канал», «открой ютуб на тв»…
_TVW = re.compile(r"^(?:тв|телевизор\w*|телик\w*|телек\w*)$")
_TV_UP = {"громче", "погромче", "прибавь", "добавь", "увеличь"}
_TV_DOWN = {"тише", "потише", "убавь", "уменьши", "приглуши"}
_TV_MUTE = re.compile(r"\b(?:выключи звук|отключи звук|убери звук|без звука|заглуши|включи звук|верни звук|mute)\b")
_TV_CHANNEL = re.compile(r"^(?:(?:включи|переключи|поставь)\s+)?(следующий|предыдущий|дальше)\s+канал$|^(?:переключи|поменяй)\s+канал$|^канал\s+(вперед|назад|плюс|минус)$")
_TV_KEYS = {"назад": "back", "домой": "home", "главная": "home", "главный": "home", "ок": "ok", "окей": "ok", "вверх": "up", "вниз": "down",
            "влево": "left", "вправо": "right", "меню": "menu", "пауза": "play_pause", "плей": "play_pause", "воспроизведи": "play_pause"}
_TV_APPS = {"ютуб": "youtube", "youtube": "youtube", "ютюб": "youtube", "нетфликс": "netflix", "netflix": "netflix", "кинопоиск": "kinopoisk", "prime": "prime"}


def _parse_tv(t: str) -> Command | None:
    if m := _TV_CHANNEL.match(t):
        word = m.group(1) or m.group(2) or "дальше"
        return Command("tv_control", {"action": "channel_down" if word in {"предыдущий", "назад", "минус"} else "channel_up"}, t)
    words = t.split()
    if not any(_TVW.match(w) for w in words):
        return None
    rest = [w for w in words if not _TVW.match(w) and w not in {"на", "в", "мне", "а", "у", "сделай", "пожалуйста"}]
    if not rest:
        return None
    if _TV_MUTE.search(" ".join(words)):
        return Command("tv_control", {"action": "mute"}, t)
    steps = [str(n) for n in numbers(rest) if 1 <= n <= 30]
    first = rest[0]
    if first in _TV_UP or first in _TV_DOWN:
        args: dict[str, Any] = {"action": "volume_up" if first in _TV_UP else "volume_down"}
        if steps:
            args["value"] = steps[0]
        return Command("tv_control", args, t)
    if first in {"включи", "вруби", "запусти", "открой"} and len(rest) >= 2 and rest[1] in _TV_APPS:
        return Command("tv_control", {"action": "app", "value": _TV_APPS[rest[1]]}, t)
    if rest[0] in _TV_APPS and len(rest) == 1:
        return Command("tv_control", {"action": "app", "value": _TV_APPS[rest[0]]}, t)
    if any(w in {"hdmi", "хдми"} for w in rest):
        n = next((str(x) for x in numbers(rest) if 1 <= x <= 4), "")
        return Command("tv_control", {"action": "input", "value": n}, t) if n else None
    if len(rest) == 1 and rest[0] in _TV_KEYS:
        return Command("tv_control", {"action": "key", "value": _TV_KEYS[rest[0]]}, t)
    if len(rest) == 1 and rest[0] in {"включи", "вруби", "зажги"}:
        return Command("tv_control", {"action": "on"}, t)
    if len(rest) == 1 and rest[0] in {"выключи", "выруби", "отключи", "погаси"}:
        return Command("tv_control", {"action": "off"}, t)
    return None


def parse(text: str) -> Command | None:
    """Фраза (уже без имени JES) → команда телефона или None (тогда — Gemini)."""
    t = _clean(text)
    if not t:
        return None
    if m := re.fullmatch(r"(?:запиши|отправь|отправить)\s+голосовое(?:\s+сообщение)?\s+(.+)", t):
        return Command("telegram_record_voice", {"who": m.group(1), "variants": []}, t)
    if re.fullmatch(r"(?:(?:сделай|сними|сфотографируй|сфоткай|сфотографируйся|сфоткайся)\s+)?(?:мне\s+)?(?:селфи|selfie)", t):
        return Command("take_photo", {"camera": "front"}, t)
    if re.fullmatch(r"(?:сделай|сними|сфоткай)\s+(?:фото|фотографию|снимок)(?:\s+на\s+(?:основную|заднюю)\s+камеру)?", t):
        return Command("take_photo", {"camera": "back"}, t)
    if cmd := _parse_tv(t):
        return cmd
    if m := _TAXI.match(t):
        # «вызови такси» / «такси до вокзала»: без адреса — Яндекс Go от его места (27.09: Live подставлял «меня», «куда»)
        return Command("taxi", {"to": (m.group(1) or "").strip()}, t)
    if m := _CALL.match(t):
        who = m.group(1).strip()
        if who.split()[0] in _SELF:
            return Command("phone_call", {"who": "мне", "variants": []}, t)  # «позвони мне (в телеграм)» — звонит помощник JES
        telegram = bool(re.search(r"\b(?:телеграм\w*|telegram|аюграм\w*|ayugram)\b", who))
        who = re.sub(r"\b(?:(?:через|по|в)\s+)?(?:телеграм\w*|telegram|аюграм\w*|ayugram)\b", "", who).strip()
        if not who or who.split()[0] in _NOT_PERSON or len(who.split()) > 3:
            return None
        return Command("telegram_call" if telegram else "phone_call", {"who": who, "variants": []}, t)
    if m := _OPEN.match(t):
        name = m.group(1).strip()
        if len(name.split()) > 3:
            return None
        return Command("open_app", {"name": name, "variants": []}, t)
    if _FLASH_ON.match(t):
        return Command("flashlight", {"on": True}, t)
    if _FLASH_OFF.match(t):
        return Command("flashlight", {"on": False}, t)
    for rx, command in _MEDIA:
        if rx.match(t):
            return Command("media", {"command": command}, t)
    for rx, direction in _VOLUME:
        if rx.match(t):
            return Command("set_volume", {"direction": direction}, t)
    if m := _ALARM.match(t):
        when = _alarm_time((m.group(1) or m.group(2) or "").strip())
        return Command("set_alarm", {"time": when}, t) if when else None
    if m := _TIMER.match(t):
        seconds = _timer_seconds((m.group(1) or m.group(2) or "").strip())
        return Command("set_timer", {"seconds": seconds}, t) if seconds else None
    if m := _PLACE_HERE.match(t):
        return Command("save_place_here", {"name": m.group(1).strip()}, t)
    if m := _RESUME.match(t):
        return Command("resume_video", {"query": (m.group(1) or "").strip()}, t)
    if _LIVE_ON.match(t):
        return Command("live_mode", {"on": True}, t)
    if _LIVE_OFF.match(t):
        return Command("live_mode", {"on": False}, t)
    if m := _HOME_TEMP.match(t):
        nums = numbers(m.group(2).split())
        if nums and 16 <= nums[0] <= 30:
            return Command("home_control", {"target": m.group(1).strip(), "action": "temperature", "value": str(nums[0])}, t)
    for rx, action in ((_HOME_ON, "on"), (_HOME_OFF, "off")):
        if (m := rx.match(t)) and not (set(m.group(1).split()) & _HOME_STOP):
            return Command("home_control", {"target": m.group(1).strip(), "action": action}, t)
    if m := _PLAY.match(t):
        what, query = m.group(1) or "", (m.group(2) or "").strip()
        words = query.split()
        if not words or words[0] in _PLAY_SKIP or len(words) > 6 or (not what and len(words) > 3):
            return None
        return Command("play_media", {"query": query, "kind": "video" if what in {"клип", "видео"} else "music"}, t)
    return None


# Простые вопросы — отвечаем сами (время, дата, заряд, будильник) или агентом бота (погода, «сколько потратил»);
# команды бота («запиши обед 40 тысяч», «напомни…», «добавь задачу…») — агент бота молча, телефон вибрирует.
# Дешевле Live в 2–10 раз (26.09, его выбор). Только русские фразы — узбекские идут в Gemini Live, как раньше.
_Q_TIME = re.compile(r"^(?:сколько|который)\s+(?:сейчас\s+)?(?:времени|час)|^(?:какое\s+)?время\s+сейчас$|^сколько\s+время$")
_Q_DATE = re.compile(r"^(?:какое|какой)\s+(?:сегодня\s+)?(?:число|день\s+недели|день|дата)(?:\s+сегодня)?$|^какой\s+сегодня\s+день")
_Q_BATTERY = re.compile(r"^(?:сколько|какой)\s+(?:у\s+меня\s+)?(?:заряд|зарядки|заряда|батареи)|^заряд\s+батареи")
_Q_ALARM = re.compile(r"^(?:на\s+сколько|во\s+сколько|когда)\s+(?:у\s+меня\s+)?(?:стоит\s+)?будильник|^(?:какой|когда)\s+(?:завтра\s+)?будильник")
# 04.10: «сколько я сегодня пользовался телефоном?» — с самого телефона (device["screen"], JES 2.22), без модели и токенов
_Q_SCREEN = re.compile(r"^сколько\s+(?:времени\s+)?(?:я\s+)?(?:сегодня\s+)?(?:сидел|сижу|пользовал\w*|провел\w*|провёл\w*|был|нахожусь|потратил\s+времени)"
                       r"(?:\s+\w+){0,3}\s*(?:в\s+телефоне|телефоном|за\s+телефоном|с\s+телефоном|в\s+телефон\w*)|"
                       r"^(?:сколько|какое)\s+(?:у\s+меня\s+)?экранн\w+\s+врем|^экранное\s+время")
_Q_BOT = re.compile(r"^(?:какая|какой)\s+(?:сейчас\s+|сегодня\s+|завтра\s+)?погода|^погода(?:\s+(?:сегодня|завтра))?$|"
                    r"^сколько\s+(?:я\s+)?(?:потратил|заработал|съел|калорий|осталось)|^какой\s+(?:у\s+меня\s+)?(?:баланс|курс)|"
                    r"^(?:какие|что)\s+(?:у\s+меня\s+)?(?:задачи|дела|планы|встречи)|"
                    r"^что\s+у\s+меня\s+(?:сегодня|завтра|послезавтра|на\s+неделе|в\s+\w+)|^(?:когда|во\s+сколько)\s+(?:у\s+меня\s+)?встреча")
_C_BOT = re.compile(r"^(?:запиши|добавь|внеси|напомни|отметь|потратил|купил|заплатил|получил|съел|выпил|создай\s+задачу|"
                    r"поставь\s+задачу|удали\s+последн)")


def quick(text: str) -> str | None:
    """Вид простой фразы: time | date | battery | alarm | screen (отвечаем сами), ask (агент бота + голос), do (агент бота молча)."""
    t = _clean(text)
    if not t or len(t.split()) > 14:
        return None
    for rx, kind in ((_Q_SCREEN, "screen"), (_Q_TIME, "time"), (_Q_DATE, "date"), (_Q_BATTERY, "battery"), (_Q_ALARM, "alarm"),
                     (_Q_BOT, "ask"), (_C_BOT, "do")):
        if rx.search(t):
            return kind
    return None


_MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")
_DAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")


def local_answer(kind: str, now: Any, device: dict[str, Any], alarm: dict[str, Any] | None = None) -> str | None:
    """Ответ без модели: время, дата, заряд, будильник."""
    if kind == "time":
        return f"Сейчас {now:%H:%M}."
    if kind == "date":
        return f"Сегодня {_DAYS[now.weekday()]}, {now.day} {_MONTHS[now.month - 1]}."
    if kind == "battery":
        level = device.get("battery")
        if level is None:
            return None
        return f"Заряд {int(level)} процентов" + (", заряжается." if device.get("charging") else ".")
    if kind == "alarm":
        if not alarm or not (alarm.get("on") or alarm.get("enabled")) or not alarm.get("wake_at"):
            return "Будильник выключен."
        when = "завтра" if alarm.get("day") != now.date().isoformat() else "сегодня"
        return f"Будильник {when} в {alarm.get('wake_at')}" + (f", такбир в {alarm['takbir']}." if alarm.get("takbir") else ".")
    if kind == "screen":
        return screen_answer(device.get("screen"))
    return None


def _plural(n: int, one: str, few: str, many: str) -> str:
    n100, n10 = n % 100, n % 10
    return one if n10 == 1 and n100 != 11 else few if 2 <= n10 <= 4 and not 12 <= n100 <= 14 else many


def spoken_minutes(m: float) -> str:
    """107 → «1 час 47 минут» (для голоса)."""
    m = int(round(m))
    h, mm = divmod(m, 60)
    parts = []
    if h:
        parts.append(f"{h} {_plural(h, 'час', 'часа', 'часов')}")
    if mm or not h:
        parts.append(f"{mm} {_plural(mm, 'минута', 'минуты', 'минут')}")
    return " ".join(parts)


def screen_answer(s: Any) -> str | None:
    """«Сколько я сидел в телефоне?» по данным с телефона (device["screen"]); данных нет — None (ответит модель через phone_usage)."""
    if not isinstance(s, dict):
        return None
    if s.get("allowed") is False:
        return "Нет доступа к истории использования: откройте JES, Настройки, Разрешения, «История использования»."
    total = s.get("total_min")
    if total is None:
        return None
    text = f"Сегодня в телефоне {spoken_minutes(float(total))}"
    top = [t for t in s.get("top") or [] if isinstance(t, dict) and t.get("app")][:3]
    if top:
        text += ". Больше всего — " + ", ".join(f"{t['app']} {spoken_minutes(float(t.get('min') or 0))}" for t in top)
    pickups = int(s.get("pickups") or 0)
    if pickups:
        text += f". Брали телефон {pickups} {_plural(pickups, 'раз', 'раза', 'раз')}"
    return text + "."


def succeeded(result: Any) -> bool:
    """Инструмент сделал своё (не ошибка, не «спроси», не «разблокируй») — Gemini не нужен."""
    return isinstance(result, dict) and not (result.get("error") or result.get("ask_exactly") or result.get("need_unlock"))


__all__ = ["Command", "parse", "numbers", "succeeded", "quick", "local_answer"]
