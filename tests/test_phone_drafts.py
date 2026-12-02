"""Native preview protocol; all phone/Telegram transports are fakes."""
import asyncio
from types import SimpleNamespace

import pytest

from bot import phone, phone_drafts


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(phone_drafts, "_jobs", {})
    phone.set_pending(987654, None)


def draft(text="Буду через десять минут"):
    return {"kind": "tg", "chat_id": 42, "username": "alisher_test", "name": "Алишер", "text": text}


def test_confirmation_waits_until_native_preview_is_verified():
    async def scenario():
        emitted = []
        turn = phone.PhoneTurn(987654, {"native_drafts_v1": True})

        async def emit(payload):
            emitted.append(payload["action"])

        turn.emit = emit
        task = asyncio.create_task(phone.prepare_native_draft(turn, draft()))
        await asyncio.sleep(0)
        assert not task.done() and emitted[0]["type"] == "message_draft_prepare"
        token = emitted[0]["id"]
        assert phone_drafts.event(turn.uid, token, "ready", {})
        out = await task
        assert out == {"status": "awaiting_confirmation", "ask_exactly": "Отправить?", "preview_opened": True}

    asyncio.run(scenario())


def test_locked_draft_never_exposes_or_opens_message_text():
    async def scenario():
        turn = phone.PhoneTurn(987654, {"native_drafts_v1": True, "locked": True})

        async def forbidden(payload):
            raise AssertionError("locked phone must not receive draft content")

        turn.emit = forbidden
        out = await phone.prepare_native_draft(turn, draft("Секретное содержание"))
        assert out["status"] == "locked" and "Алишер" in out["ask_exactly"]
        assert "Секретное" not in str(out)
        assert (await phone.execute_pending(turn, phone.get_pending(turn.uid)))["ask_exactly"] == out["ask_exactly"]

    asyncio.run(scenario())


def test_send_is_only_a_native_action_and_confirmation_cannot_be_replayed(monkeypatch):
    async def forbidden(*args):
        raise AssertionError("native sends must never fall back to Telethon")

    monkeypatch.setattr(phone.tg_user, "send", forbidden)

    async def scenario():
        turn = phone.PhoneTurn(987654, {"native_drafts_v1": True})
        actions = []

        async def emit(payload):
            action = payload["action"]; actions.append(action)
            state = "ready" if action["type"] == "message_draft_prepare" else "submitted"
            assert phone_drafts.event(turn.uid, action["id"], state, {})

        turn.emit = emit
        await phone.prepare_native_draft(turn, draft())
        result = await phone._confirm_send(turn, SimpleNamespace(), {})
        assert result["status"] == "submitted" and "доставка не подтверждена" in result["note"]
        assert "error" in await phone._confirm_send(turn, SimpleNamespace(), {})
        assert [a["type"] for a in actions] == ["message_draft_prepare", "message_draft_send"]

    asyncio.run(scenario())


def test_event_cannot_cross_accounts_or_skip_confirmation():
    async def scenario():
        token = phone_drafts.create(1)
        assert not phone_drafts.event(2, token, "ready", {})
        assert not phone_drafts.event(1, token, "submitted", {})
        assert phone_drafts.event(1, token, "ready", {})
        assert not phone_drafts.event(1, token, "ready", {})
        assert phone_drafts.sending(1, token)
        assert not phone_drafts.sending(1, token)
        assert phone_drafts.event(1, token, "submitted", {})
        assert not phone_drafts.event(1, token, "submitted", {})

    asyncio.run(scenario())


def test_timeout_blocks_late_ready_and_never_retries_send():
    async def scenario():
        token = phone_drafts.create(1)
        assert phone_drafts.event(1, token, "ready", {})
        assert phone_drafts.sending(1, token)
        result = await phone_drafts.wait(1, token, timeout=.001)
        assert result["state"] == "unknown"
        assert not phone_drafts.event(1, token, "submitted", {})
        assert not phone_drafts.sending(1, token)

    asyncio.run(scenario())


def test_cancellation_invalidates_pending_confirmation():
    async def scenario():
        turn = phone.PhoneTurn(987654, {"native_drafts_v1": True})
        actions = []

        async def emit(payload):
            action = payload["action"]; actions.append(action)
            if action["type"] == "message_draft_prepare": phone_drafts.event(turn.uid, action["id"], "ready", {})

        turn.emit = emit
        await phone.prepare_native_draft(turn, draft())
        assert (await phone._cancel_send(turn, SimpleNamespace(), {}))["cancelled"]
        assert "error" in await phone._confirm_send(turn, SimpleNamespace(), {})
        assert actions[-1]["type"] == "message_draft_cancel"
        assert not phone_drafts.event(turn.uid, actions[-1]["id"], "ready", {})

    asyncio.run(scenario())


def test_voice_edit_replaces_only_the_previous_owned_draft():
    async def scenario():
        turn = phone.PhoneTurn(987654, {"native_drafts_v1": True})
        actions = []

        async def emit(payload):
            action=payload["action"]; actions.append(action)
            if action["type"] == "message_draft_prepare": phone_drafts.event(turn.uid, action["id"], "ready", {})

        turn.emit=emit
        await phone.prepare_native_draft(turn,draft("Первый текст"))
        first=phone.get_pending(turn.uid)["draft_id"]
        await phone.prepare_native_draft(turn,draft("Исправленный текст"))
        assert actions[-1]["replace_text"] == "Первый текст"
        assert actions[-1]["text"] == "Исправленный текст" and actions[-1]["id"] != first
        assert not phone_drafts.event(turn.uid,first,"ready",{})

    asyncio.run(scenario())
