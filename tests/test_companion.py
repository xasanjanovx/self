"""Offline owner features with a temporary private profile."""
import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from bot import companion as c, finance, weekly
from bot.ai import AgentStep
from bot.handlers import agent, companion as ui
from bot.profile import Profile


@pytest.fixture()
def owner(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(c.access, "is_owner", lambda uid: uid == 271)
    c.save(271, {"enabled": True, "buttons": True, "preferences": "example"})
    return Profile(telegram_id=271, lang="ru", tz_name="Asia/Tashkent", currency="UZS", first_name="Test", username="tt")


def test_private(owner):
    def msg(uid, kind="private"):
        return SimpleNamespace(from_user=SimpleNamespace(id=uid), chat=SimpleNamespace(type=kind, id=uid), text="/pause")

    assert ui.request(msg(271))["comp_key"] == "pause"
    assert not ui.request(msg(270))
    assert not ui.request(msg(271, "group"))
    assert c.prompt(270) == ""
    assert "example" in c.prompt(271)
    assert not c.load(270)


@pytest.mark.parametrize("text,key", [
    ("Джес, мне скучно!", "focus"), ("я сорвался", "reset"), ("снова сорвался", "reset"),
    ("мне грустно", "sad"), ("меня тянет", "urge"), ("/start pause", "pause"), ("/start jes", "home"),
    ("Фаджр завтра?", "fajr"), ("перенеси на завтра", None), ("Мне грустно, позвони другу", None),
    ("такси 25000", None), ("я устал", "tired"), ("помоги остановиться", "urge"),
])
def test_local_requests(text, key):
    assert c.intent(text) == key


def test_checkins(owner):
    day = owner.today
    data = c.load(271)
    c.mark(data, day - timedelta(days=90), "it", True)
    c.mark(data, day - timedelta(days=1), "off", True)
    for _ in range(2):
        c.mark(data, day, "up", True)
    c.save(271, data)
    assert len(c.load(271)["days"]) == 2
    assert "1 раз из 1" in c.progress(data, day)
    c.mark(data, day, "up", False)
    assert "Встал" not in c.progress(data, day)
    assert "example" in c.load(271)["preferences"]


def test_schedule_validates_city_day_year_and_order():
    page = ('<title>Намоз вақтлари Асака. | Oylik намоз вақти | Декабр-2026 | Namozvaqti.uz</title>'
            '<tr><td style="x">14 Ду</td><td>06:04</td><td>07:29</td><td>12:10</td><td>15:04</td>'
            '<td>16:46</td><td>18:07</td></tr>')
    day = date(2026, 12, 14)
    assert c.parse_asaka(page, day) == ("06:04", "07:29", "12:10", "15:04", "16:46", "18:07")
    assert not c.parse_asaka(page, day.replace(day=1))
    for bad in ("2026", "Асака", "06:04", "07:29", "Декабр"):
        assert not c.parse_asaka(page.replace(bad, "20:15"), day)


def test_manual_morning_no_repeat_or_late_send(owner):
    now = datetime(2026, 12, 14, 6, 4)
    data = c.load(271)
    data["morning"] = "2026-12-14:06:04"
    c.save(271, data)
    assert not c.consume_morning(271, now - timedelta(seconds=1))
    assert c.consume_morning(271, now + timedelta(seconds=1))
    assert not c.consume_morning(271, now + timedelta(seconds=30))
    c.save(271, data)
    assert not c.consume_morning(271, now + timedelta(hours=4))
    assert "morning" not in c.load(271)


def test_money_no_false_saving(owner):
    d = owner.today
    rows = [{"entry_date": (d - timedelta(days=30)).isoformat(), "amount": 20000, "entry_type": "expense", "category": "transport"}]
    result = c.week_insight(rows, d, "UZS", detail=True)
    assert "нет записей" in result and "20 000" in result and "Последняя неделя" in result
    f = {"start": d - timedelta(days=6), "end": d, "insight": c.week_insight(rows,d,"UZS"),
         "money": {"spent": 0, "change_pct": -100}}
    text = weekly.text(owner, f)
    assert "100%" not in text and "нет записей" in text
    assert "20 000" not in text


def test_money_comparison_excludes_transfers(owner):
    entries = [{"entry_type": "expense", "category": "food", "amount": 50000 if i < 7 else 30000,
                "entry_date": (owner.today - timedelta(days=i)).isoformat()} for i in range(14)]
    entries.append({"entry_type": "expense", "category": "transfer", "amount": 99999999,
                    "entry_date": owner.today.isoformat(), "note": "[x:cash>card]"})
    result = c.week_insight(entries, owner.today, "UZS", detail=True)
    for expected in ("350 000", "+140 000", "30 000 → 50 000", "20 000"):
        assert expected in result
    assert [i["category"] for i in finance.parse_local("дорога 12000, обед 35000")] == ["transport", "food"]


def test_model_cannot_self_confirm(owner):
    async def step(contents, **kw):
        name, args = "delete_finance_entries", {"ids": ["8"], "confirm": True}
        return AgentStep([{"functionCall": {"name": name, "args": args}}], "", [(name,args)])

    async def tool(*args):
        pytest.fail("must wait for the owner")

    r = asyncio.run(agent.run_agent(owner, "Удали расход", [], snapshot="", step_fn=step, run_tool=tool))
    action = r.ctx.ask["approval"]
    token = c.store_approval(271, action)
    assert not c.take_approval(272, token)
    assert not c.take_approval(271, "fake")
    assert c.take_approval(271, token) == action
    assert not c.take_approval(271, token)


def test_message_preview():
    assert not c.important("telegram_account", {"action": "read"})
    assert c.important("telegram_account", {"action": "send"})
    data = c.prepare_approval("telegram_account", {"action":"send", "text":"Привет", "who":"Али", "variants":["Алекс"]})
    assert "Али" in data["question"] and "Привет" in data["question"]
    assert "variants" not in data["approval"][1]


def test_pages_offline(owner, monkeypatch):
    async def unavailable(*args):
        return None

    monkeypatch.setattr(c, "asaka", unavailable)
    for key in ("home", "pause", "urge", "sad", "faith", "tired", "game", "evening", "focus", "it", "drive",
                "move", "settings", "window", "record", "fajr", "progress", "clear"):
        text, rows = asyncio.run(ui.page(owner, key, c.load(271)))
        buttons = ui.keyboard(rows)
        assert text and all(len(b.callback_data.encode()) <= 64 for row in buttons.inline_keyboard for b in row)
        if key == "fajr":
            assert "не удалось проверить" in text
            assert "once:" not in str(buttons)


def test_city_source_and_reminder(owner, monkeypatch):
    from bot import places, prayer

    async def slots(day):
        return ("06:04", "07:29", "12:10", "15:04", "16:46", "18:07")

    monkeypatch.setattr(c, "asaka", slots)
    city = places.city("asaka")
    values = asyncio.run(prayer.timings(owner.today, latitude=city[3], longitude=city[4]))
    assert values["Fajr"] == "06:04" and values["Asr"] == "15:04"
    text, rows = asyncio.run(ui.page(owner, "fajr", c.load(271)))
    assert "07:29" in text
    token = rows[0][0][1].removeprefix("once:")
    assert token == f"{owner.today + timedelta(days=1)}:06:04"
    text, rows = asyncio.run(ui.page(owner, "fajr", {"morning":token}))
    assert rows[0][0][1] == "cancel:" + token


def test_archive_uses_median_and_shows_old_dates():
    d = date(2026, 11, 20)
    rows = [{"entry_date": str(d - timedelta(days=n)), "category": "food", "entry_type": "expense", "amount": amount}
            for n, amount in enumerate([40000, 42000, 40000, 36000, 230000])]
    result = c.week_insight(rows, date(2026, 12, 13), "UZS", detail=True)
    assert "Архив · 22.10.2026–20.11.2026" in result
    assert "медиана 40 000" in result and "по 36 000" in result and "12 000 UZS" in result
    assert not c.historical_costs(rows[:2], d, "UZS")


@pytest.mark.parametrize("text,key", [
    ("/start talk", "talk"), ("Джес, давай поговорим", "talk"), ("просто побудь рядом", "listen"),
    ("мне сегодня очень грустно, не знаю почему", "sad"), ("на работе скучно", "office"),
    ("мне скучно дома, хочется в cs2", "at_home"), ("тянет в инстаграм", "scroll"),
    ("мне грустно, запиши обед 20000", None), ("Джамаат завтра в 06:30 за 20 минут", "calculate"),
    ("джамаат 88:70 за 50", "calculate"), ("такси после джамаата 20к", None),
])
def test_new_local_phrases(text, key):
    assert c.intent(text) == key


def test_chat_cadence_and_privacy(owner):
    now = owner.now.replace(hour=21)
    data = {**c.load(271), "private": "secret", "friendly": True}
    c.save(271, data)
    assert "secret" not in c.prompt(271)
    assert c.chat_due(data, now, {})
    assert not c.chat_due(data, now.replace(hour=22), {})
    for pref in ("brief_evening", "proactive"):
        assert not c.chat_due(data, now, {pref: False})
    for pref in ("buttons", "friendly"):
        assert not c.chat_due({**data, pref: False}, now, {})
    for days in (8, 14, 14):
        c.chat_sent(271, now.date())
        data = c.load(271)
        assert not c.chat_due(data, now + timedelta(days=days - 1), {})
        assert c.chat_due({**data, "unanswered": 0}, now + timedelta(days=4), {})
        now += timedelta(days=days)
        assert c.chat_due(data, now, {})


def test_task_choice_on_request_only(owner, monkeypatch):
    async def tasks(uid):
        assert uid == 271
        return [{"text": "future", "due_date": str(owner.today + timedelta(days=1))},
                {"text": "done", "done": True}, {"text": "backlog"},
                {"text": "today", "due_date": str(owner.today)},
                {"text": "<task>", "due_date": str(owner.today - timedelta(days=1))}]

    monkeypatch.setattr(ui.services, "tasks", tasks)
    for index, title in enumerate(["&lt;task&gt;", "today", "backlog"]):
        text, rows = asyncio.run(ui.page(owner, f"task:{index}", {}))
        assert title in text and "future" not in text
        assert "mark:" not in str(rows)
    daytime = SimpleNamespace(today=owner.today, now=owner.now.replace(hour=11))
    assert "будильник" not in asyncio.run(ui.page(daytime, "tired", {}))[0]
    for key in ("sad", "listen", "comfort"):
        text, rows = asyncio.run(ui.page(owner, key, {}))
        assert "task:" not in str(rows) and "отчёт" not in text


def test_mosque_time_parsing():
    now = datetime(2026, 1, 30, 0, 30)
    assert c.jamaat_request("джамаат 6:32 за 15", now) == (now.replace(hour=6, minute=32), 15)
    for text in ("джамаат 06:45 за 0", "джамаат 06:45 за 181", "джамаат 6:60 за 20", "джамаат 24:00 за 20"):
        assert not c.jamaat_request(text, now)
    for cfg in ({}, {"jamaat_after": 40, "walk_minutes": 3}):
        assert not c.mosque_estimate(cfg, now.date(), ("06:00", "06:40"), None)


def test_mosque_estimate_and_confirm(owner, monkeypatch):
    async def slots(day):
        return "06:05", "07:10", "12:00", "15:30", "17:00", "18:10"

    monkeypatch.setattr(c, "asaka", slots)
    data = {**c.load(271), "jamaat_after": 40, "walk_minutes": 3}
    c.save(271, data)
    tomorrow = owner.today + timedelta(days=1)
    text, rows = asyncio.run(ui.page(owner, "fajr", data))
    assert "примерно в 06:45" in text and "06:42" in text
    text, rows = asyncio.run(ui.page(owner, f"ready:{tomorrow}:15", data))
    assert "06:27" in text and "ориентировочно" in text
    token = rows[0][0][1].removeprefix("prepare:")
    assert "morning" not in c.load(271)
    assert not asyncio.run(ui.confirm_jamaat(owner, "bad"))
    assert asyncio.run(ui.confirm_jamaat(owner, token))
    assert c.load(271)["morning"] == f"{tomorrow}:06:27"
    assert not asyncio.run(ui.confirm_jamaat(owner, token))


def test_manual_jamaat_stale_and_invalid(owner, monkeypatch):
    async def slots(day):
        return "06:05", "07:10"

    monkeypatch.setattr(c, "asaka", slots)
    for at in ("06:04", "07:10", "07:32"):
        text, rows = asyncio.run(ui.jamaat_preview(owner, f"джамаат завтра {at} за 20"))
        assert "prepare:" not in str(rows)
    text, rows = asyncio.run(ui.jamaat_preview(owner, "джамаат завтра 06:40 за 25 минут"))
    token = rows[0][0][1][8:]
    assert "06:15" in text
    asyncio.run(ui.jamaat_preview(owner, "джамаат завтра 06:45 за 10"))
    assert not asyncio.run(ui.confirm_jamaat(owner, token))
    assert "morning" not in c.load(271)


def test_daily_fajr_refresh_no_repeat_or_wrong_date(owner, monkeypatch):
    start = datetime(2026, 12, 31, 6, 11, tzinfo=owner.tz)
    uid = owner.telegram_id

    async def slots(day):
        return ("06:12" if day == start.date() else "06:20", "07:37", "12:19", "15:14", "16:56", "18:17")

    async def down(day):
        return None

    def due(now):
        return asyncio.run(c.daily_fajr_due(uid, now))

    monkeypatch.setattr(c, "asaka", slots)
    assert not due(start + timedelta(minutes=1))
    c.save(uid, {**c.load(uid), "daily_fajr": True})
    assert not due(start)
    monkeypatch.setattr(c, "asaka", down)
    assert due(start + timedelta(minutes=1))
    c.mark_fajr_sent(uid, start)
    assert not due(start + timedelta(minutes=2))
    next_day = start + timedelta(days=1)
    assert not due(next_day + timedelta(minutes=1))
    monkeypatch.setattr(c, "asaka", slots)
    assert not due(next_day + timedelta(minutes=1))
    assert due(next_day + timedelta(minutes=9))
    assert not due(next_day + timedelta(minutes=21))
    body, rows = asyncio.run(ui.page(owner, "fajr", c.load(uid)))
    assert "каждое утро" in body and "daily_off" in str(rows) and "once:" not in str(rows)


def test_calendar_month_cache(owner, monkeypatch):
    import httpx
    requests = []

    async def fake(client, url):
        requests.append(url)
        title = "декабр-2026" if "/12/" in url else "январ-2026"
        cells = "<td>06:12</td><td>07:37</td><td>12:19</td><td>15:14</td><td>16:56</td><td>18:17</td>"
        html = f"<title>Асака {title}</title>" + "".join(f"<tr><td>{n} day</td>{cells}</tr>" for n in (1,30,31))
        return httpx.Response(200, text=html, request=httpx.Request("GET", url))

    monkeypatch.setattr(c, "_calendar", {})
    monkeypatch.setattr(httpx.AsyncClient, "get", fake)
    for day in (30, 31):
        assert asyncio.run(c.asaka(date(2026, 12, day)))[0] == "06:12"
    assert len(requests) == 1
    assert asyncio.run(c.asaka(date(2027, 1, 1))) is None
    assert len(requests) == 2 and "/1/" in requests[-1]


def test_daily_fajr_delay_and_exit(owner, monkeypatch):
    now = datetime(2026, 12, 14, 6, 4, tzinfo=owner.tz)
    data = {**c.load(271), "daily_fajr": True, "fajr_delay": 6, "jamaat_after": 40,
            "walk_minutes": 3, "walk_margin": 1}
    c.save(271, data)

    async def slots(day):
        return ("06:04" if day == now.date() else "06:06", "07:29", "12:19", "15:14", "16:56", "18:17")

    monkeypatch.setattr(c, "asaka", slots)
    assert not asyncio.run(c.daily_fajr_due(271, now + timedelta(minutes=5)))
    assert asyncio.run(c.daily_fajr_due(271, now + timedelta(minutes=6)))
    profile = SimpleNamespace(today=now.date(), now=now, tz=owner.tz, tz_name=owner.tz_name)
    text, rows = asyncio.run(ui.page(profile, "fajr", data))
    for value in ["06:10", "06:12", "06:40", "06:44"]:
        assert value in text
    assert "daily_off" in str(rows) and "ready:" not in str(rows)
    c.mark_fajr_sent(271, now)
    assert not asyncio.run(c.daily_fajr_due(271, now + timedelta(minutes=7)))
    assert not asyncio.run(c.daily_fajr_due(271, now + timedelta(days=1, minutes=6)))
    assert asyncio.run(c.daily_fajr_due(271, now + timedelta(days=1, minutes=8)))
