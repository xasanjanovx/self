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
