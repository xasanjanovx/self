"""Contact and incoming-message regressions; no real Telegram connection or sends."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from bot import live_call, phone, tg_user
from tests.test_phone_live import _profile


def run(coro):
    return asyncio.run(coro)


async def value(x):
    return x


def person(uid, name, phone_number=""):
    return NS(id=uid, first_name=name, last_name="", username="", phone=phone_number)


@pytest.fixture
def connected(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(tg_user, "_contacts", (0, []))
    monkeypatch.setattr(tg_user, "_me", NS(id=999))
    monkeypatch.setattr(tg_user, "client", lambda: value(NS()))
    monkeypatch.setattr(tg_user, "dialogs", lambda **kw: value([]))
    monkeypatch.setattr(tg_user, "_fetch_contacts", lambda c: value([]))
    monkeypatch.setattr(phone, "_contacts", {})


def test_contact_without_dialog_can_be_found(connected, monkeypatch):
    monkeypatch.setattr(tg_user, "_fetch_contacts", lambda c: value([person(12, "Алишер")]))
    result = run(tg_user.find_chat(["Алишер"]))
    assert result["match"]["id"] == 12 and result["clear"]


def test_explicit_username_resolves_without_dialogs(connected, monkeypatch):
    calls = []

    async def entity(handle):
        calls.append(handle)
        return person(22, "Сирож")

    monkeypatch.setattr(tg_user, "client", lambda: value(NS(get_entity=entity)))
    assert run(tg_user.find_chat(["@siroj_test"]))["match"]["id"] == 22
    assert calls == ["@siroj_test"]


def test_phonebook_name_bridges_to_exact_telegram_number(connected, monkeypatch):
    phone.save_contacts(77, [{"n": "Алишер", "p": ["+998 90 123 45 67"]}])
    monkeypatch.setattr(tg_user, "_fetch_contacts", lambda c: value([person(32, "Друг из Ташкента", "998901234567")]))
    turn = phone.PhoneTurn(uid=77, device={})
    assert run(phone._find_telegram_chat(turn, ["Алишер"]))["match"]["id"] == 32
    assert run(tg_user.contact_by_phone(["+7 90 123 45 67"])) == {}


def test_duplicate_numbers_do_not_choose_a_recipient(connected, monkeypatch):
    monkeypatch.setattr(tg_user, "_fetch_contacts", lambda c: value([person(1, "A", "998901234567"), person(2, "B", "998901234567")]))
    assert run(tg_user.contact_by_phone(["+998901234567"])) == {}


def test_counts_telegram_contacts_separately_from_phonebook(connected, monkeypatch):
    phone.save_contacts(77, [{"n": "Телефон", "p": ["+998900000000"]}])
    monkeypatch.setattr(tg_user, "_fetch_contacts", lambda c: value([person(1, "A"), person(2, "B")]))
    out = run(phone._telegram_contacts(phone.PhoneTurn(uid=77, device={}), NS(), {}))
    assert out == {"telegram_contacts_count": 2, "phone_contacts_count": 1}
    assert "telegram_contacts" in {t["name"] for t in live_call.tool_declarations("phone")}


def message(text, hour, *, out=False):
    return NS(message=text, date=datetime(2026, 10, 19, hour, tzinfo=timezone.utc), out=out,
              sender_id=999 if out else 1, sender=None, media=None, action=None)


def setup_history(monkeypatch, histories, order):
    chats = [{"id": i, "name": f"Чат {i}", "kind": "user", "_last_date": histories[i][0].date} for i in order]
    monkeypatch.setattr(tg_user, "dialogs", lambda **kw: value(chats))

    async def messages(peer, **kwargs):
        for msg in histories[peer][:kwargs["limit"]]:
            yield msg

    monkeypatch.setattr(tg_user, "client", lambda: value(NS(iter_messages=messages)))


def test_latest_ignores_pinned_order_and_outgoing_and_keeps_multiple_from_same_chat(connected, monkeypatch):
    setup_history(monkeypatch, {1: [message("старое закреплённое", 5)],
                               2: [message("моё", 20, out=True), message("новейшее", 19), message("предыдущее", 18)],
                               3: [message("другой чат", 17)]}, [1, 3, 2])
    out = run(tg_user.latest_incoming(limit=2))
    assert [m["text"] for m in out["messages"]] == ["новейшее", "предыдущее"]
    assert out["search_complete"]


def test_capped_history_does_not_claim_definitive_latest(connected, monkeypatch):
    outgoing = [message("исходящее", 20, out=True) for _ in range(100)]
    setup_history(monkeypatch, {1: outgoing, 2: [message("кандидат", 10)]}, [1, 2])
    out = run(tg_user.latest_incoming())
    assert out["messages"][0]["text"] == "кандидат" and not out["search_complete"]


def test_latest_tool_does_not_fall_back_to_unread(connected, monkeypatch):
    monkeypatch.setattr(tg_user, "configured", lambda: True)
    monkeypatch.setattr(tg_user, "latest_incoming", lambda **kw: value({"messages": ["latest"]}))

    async def forbidden(**kw):
        raise AssertionError("must not replace latest with unread")

    monkeypatch.setattr(tg_user, "unread", forbidden)
    result = run(phone._telegram_read(phone.PhoneTurn(uid=77, device={}), NS(profile=_profile()), {"mode": "latest"}))
    assert result == {"messages": ["latest"]}
