"""Production guard, constrained model routing, conversation and read-only turns."""
import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from bot import ai, billing, cache, companion, gcloud, gcp_billing, image_gen
from bot.agent_tools_extra import relevant_history
from bot.handlers import agent, companion as ui
from bot.profile import Profile


@pytest.fixture
def owner(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("VERTEX_API_KEY", "test")
    monkeypatch.delenv("ALLOW_AI_STUDIO", raising=False)
    monkeypatch.setattr(companion.access, "is_owner", lambda x: x == 271)
    monkeypatch.setattr(gcloud, "_state", {})
    monkeypatch.setattr(gcloud, "_today", lambda: date(2026, 10, 10))
    monkeypatch.setattr(gcp_billing, "configured", lambda: True)
    monkeypatch.setattr(billing, "_state", None)
    gcloud.set_trial_dates(expires_at=date(2026, 12, 29), start_date=date(2026, 9, 29))
    gcloud.set_deposit_guard(True)
    companion.save(271, {"enabled": True, "adaptive_chat": True})
    cache.invalidate(271)
    yield Profile(telegram_id=271, lang="ru", tz_name="Asia/Tashkent", currency="UZS", first_name="Test", username="test")
    cache.invalidate(271)


def report():
    now = datetime.now(timezone.utc).isoformat()
    return dict(currency="USD", as_of=now, last_export_at=now, credit={"used_usd": 10})


def test_billing_pause(owner, monkeypatch):
    fresh = report()
    monkeypatch.setattr(gcp_billing, "cached", lambda: fresh)
    assert gcloud.guard_block_reason() is None
    assert gcloud.headers()
    monkeypatch.setattr(gcloud, "_today", lambda: date(2026, 12, 28))
    assert gcloud.guard_block_reason()
    with pytest.raises(gcloud.CloudBudgetGuardError):
        gcloud.headers()


@pytest.mark.parametrize("change", ["stale", "deposit", "missing", "currency", "reserve", "disabled_export"])
def test_deposit_stops_every_route(owner, monkeypatch, change):
    data = report()
    if change == "stale":
        data["as_of"] = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat()
    elif change == "deposit":
        data["deposit"] = {"started": True, "used_usd": 0.01}
    elif change == "missing":
        data = None
    elif change == "currency":
        data["currency"] = "EUR"
    elif change == "reserve":
        data["credit"] = {"used_usd": 296}
    elif change == "disabled_export":
        monkeypatch.setattr(gcp_billing, "configured", lambda: False)
    monkeypatch.setattr(gcp_billing, "cached", lambda: data)
    assert gcloud.guard_block_reason()
    with pytest.raises(gcloud.CloudBudgetGuardError):
        gcloud.headers()
    with pytest.raises(image_gen.ImageError):
        asyncio.run(image_gen.generate("test", client=object()))
    assert not asyncio.run(gcloud.probe(object()))[0]


def test_prices_and_levels():
    assert billing.cost("gemini-4-neon", {"promptTokenCount": 1000, "candidatesTokenCount": 1000}) == pytest.approx(.018)
    assert billing.cost(ai.HYDROGEN, {"promptTokenCount": 1000, "thoughtsTokenCount": 1000}) == pytest.approx(.009)
    assert billing.cost("gemini-nano-banana-2.1", {"candidatesTokenCount": 1200, "candidatesTokensDetails": [
        {"modality": "IMAGE", "tokenCount": 1100}, {"modality": "TEXT", "tokenCount": 100}]}) == pytest.approx(.03375)
    for model in ("gemini-4-neon", ai.HYDROGEN):
        assert ai.thinking_config(model, 0) == {"thinkingLevel": "low"}
        out = ai._adapt(model, {"generationConfig": {"temperature": .2, "thinkingConfig": {"thinkingBudget": 1536}}})
        assert out["generationConfig"] == {"thinkingConfig": {"thinkingLevel": "medium"}}


def test_cooldown_after_overload(owner, monkeypatch):
    monkeypatch.setattr(gcp_billing, "cached", report)
    monkeypatch.setattr(ai, "_hydrogen_pause", 0)
    calls = []

    async def test():
        svc = ai.AIService(agent.settings)

        async def post(model, payload, attempts):
            calls.append((model, attempts))
            if model == ai.HYDROGEN:
                svc._last_vertex_status = 429
                return None
            return {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}

        monkeypatch.setattr(svc, "_post_vertex", post)
        token = ai.use_owner_model("pro", [], text_only=True)
        try:
            for _ in range(2):
                await svc.agent_step([], system="", tools=[])
        finally:
            ai.reset_smart(token)
            await svc.close()
        assert calls == [(ai.HYDROGEN, 1), (ai.FAST_CHAT, 2), (ai.FAST_CHAT, 3)]
        token = ai.use_owner_model("pro", [], text_only=True)
        assert ai._smart_turn.get() != ai.HYDROGEN
        ai.reset_smart(token)

    asyncio.run(test())


def test_readonly_does_not_handoff_or_write(owner):
    attempts = []

    async def step(contents, **kw):
        names = {tool["name"] for tool in kw["tools"]}
        assert "calculate" in names and not names.intersection({"add_finance_entries", "load_tools", "hand_off", "remember_about_me"})
        attempts.append(True)
        if len(attempts) == 1:
            call = {"name": "hand_off", "args": {"module": "finance"}}
            return ai.AgentStep([{"functionCall": call}], "", [(call["name"], call["args"])])
        return ai.AgentStep([], "84 000", [])

    async def tool(*args):
        pytest.fail("read-only turn attempted to write")

    text = "Обед 31к вместо 38к на 12 дней. Ничего не записывай."
    assert agent.looks_like_command(text)
    result = asyncio.run(agent.run_agent(owner, text, [], snapshot="", step_fn=step, run_tool=tool))
    assert result.text == "84 000" and not result.ctx.handoff
    assert not agent.read_only_request("Не надо каждый день, напомни только завтра в 18:30")


def test_dialog_isolated_and_bounded(owner, monkeypatch):
    from bot import context
    calls, messages = [], []
    monkeypatch.setattr(gcp_billing, "cached", report)

    async def capture(bot, uid, body, kb, **kw):
        messages.append(body)
        return len(messages)

    async def chat(contents, **kw):
        assert kw["tools"] == [] and ai._vertex_only.get()
        calls.append(len(contents))
        return ai.AgentStep([], "Тест <b>", [])

    monkeypatch.setattr(context.ai, "agent_step", chat)
    monkeypatch.setattr(ui.screen, "send_note", capture)
    msg = SimpleNamespace(text="/talk Хочу выговориться", bot=None, chat=SimpleNamespace(type="private", id=271),
                          from_user=SimpleNamespace(id=271), reply_to_message=None)
    assert ui.request(msg)["comp_key"] == "dialog_reply"
    for i in range(6):
        asyncio.run(ui.dialog_reply(msg))
        msg.reply_to_message = SimpleNamespace(message_id=i + 1)
        msg.text = "Хорошо, послушай"
    assert calls == [1, 3, 5, 7, 9, 9]
    assert "&lt;b&gt;" in messages[-1]
    msg.chat.id = 272
    assert not ui.request(msg)
    assert not cache.get(272, ("jes_dialog",))


def test_older_context_by_topic():
    lines = ["Обсудили Клевер, дальше поиск", "Другое событие"] + [f"день {i}" for i in range(12)]
    assert relevant_history(lines, "Как дела?") == lines[-12:]
    assert relevant_history(lines, "Проект Клевер — где остановились?") == lines[:1] + lines[-12:]
