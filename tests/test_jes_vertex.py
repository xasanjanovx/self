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
    monkeypatch.setattr(ai, "_model_pauses", {})
    gcloud._load()["jes_gemini4"] = True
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
        token = ai.use_owner_model("smart")
        try:
            for _ in range(2):
                await svc.agent_step([], system="", tools=[{"name": "test"}])
        finally:
            ai.reset_smart(token)
        assert calls == [(ai.HYDROGEN, 1), (ai.FAST_CHAT, 2), (ai.FAST_CHAT, 3)]
        token = ai.use_owner_model("smart")
        try:
            await svc.agent_step([], system="", tools=[])
            assert calls[-1] == (ai.FAST_CHAT, 2)
        finally:
            ai.reset_smart(token)
            await svc.close()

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


def test_routes_both_tiers_including_previous_signatures(owner, monkeypatch):
    from bot import tool_router
    gcloud._load()["jes_gemini4"] = True
    monkeypatch.setattr(gcp_billing, "cached", report)
    monkeypatch.setattr(ai, "_model_pauses", {})
    assert ai.smart_model() == ai.HYDROGEN and ai.analysis_model() == ai.ARGON
    assert billing.cost(ai.ARGON, {"promptTokenCount": 1000, "candidatesTokenCount": 1000}) == pytest.approx(.024)
    assert tool_router.choose_tier("Распланируй проект")[0] == "pro"
    assert tool_router.choose_tier("Запиши обед 30к")[0] == "smart"
    assert tool_router.choose_tier("Смотри", has_doc=True)[0] == "pro"
    calls = []

    async def step(contents, **kw):
        calls.append(ai._smart_turn.get())
        return ai.AgentStep([{"text": "ok"}], "ok", [])

    async def go():
        history = [{"role": "model", "parts": [{"text": "предыдущий ответ", "thoughtSignature": "old"}]}]
        for text in ["Проанализируй расходы", "Привет", "Сравни два решения", "Как дела"]:
            await agent.run_agent(owner, text, history, snapshot="", step_fn=step)
            assert ai._smart_turn.get() is None
        assert calls == [ai.ARGON, ai.HYDROGEN, ai.ARGON, ai.HYDROGEN]

    asyncio.run(go())


def test_failover_does_not_switch_model_mid_tool(owner, monkeypatch):
    gcloud._load()["jes_gemini4"] = True
    monkeypatch.setattr(ai, "_model_pauses", {})
    calls = []

    async def go():
        svc = ai.AIService(agent.settings)
        assert svc.agent_model == svc.text_model == svc.transcribe_model == svc.vision_model == ai.HYDROGEN
        history = [{"role": "model", "parts": [{"text": "ok", "thoughtSignature": "previous"}]},
                   {"role": "user", "parts": [{"text": "next"}]}]

        async def busy(model, payload, attempts):
            calls.append(model)
            svc._last_vertex_status = 429
            return None

        monkeypatch.setattr(svc, "_post_vertex", busy)
        try:
            await svc._vertex_route(ai.ARGON, {"contents": history})
            assert calls == [ai.ARGON, ai.HYDROGEN, ai.FAST_CHAT]
            history += [{"role": "model", "parts": [{"functionCall": {"name": "calculate"}, "thoughtSignature": "sig"}]},
                        {"role": "user", "parts": [{"functionResponse": {"name": "calculate"}}]}]
            await svc._vertex_route(ai.ARGON, {"contents": history})
            assert calls[3:] == [ai.ARGON]
            calls.clear()
            ai._model_pauses.clear()

            async def auth(model, payload, attempts):
                calls.append(model)
                svc._last_vertex_status = 403
                return None

            monkeypatch.setattr(svc, "_post_vertex", auth)
            await svc._vertex_route(ai.ARGON, {"contents": []})
            assert calls == [ai.ARGON]
        finally:
            await svc.close()

    asyncio.run(go())


def test_background_checks_bounded_and_idempotent(owner, monkeypatch):
    import json
    from bot import jes_checks as checks
    gcloud._load().update(jes_gemini4=True, project="123")
    monkeypatch.setattr(gcp_billing, "cached", lambda: {**report(), "net_cost_usd": 0.0})
    groups = checks.cases()
    assert len(groups) == 8 and sum(len(g[3]) for g in groups.values()) == 70
    answers = {checks.payload(g)["contents"][0]["parts"][0]["text"]: [v for _, v in g[3]] for g in groups.values()}
    calls = []

    class Fake:
        async def _post_vertex(self, model, body, *, attempts, kind):
            assert attempts == 1 and kind == "jes_checks" and "tools" not in body
            calls.append(model)
            self._last_vertex_status = 200
            result = answers[body["contents"][0]["parts"][0]["text"]]
            return {"usageMetadata": {"promptTokenCount": 100},
                    "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(result)}]}}]}

    assert not checks.permitted(checks.read(), checks.BATCH_LIMIT + .01)
    asyncio.run(checks.run_batch(Fake(), interval=0))
    asyncio.run(checks.run_batch(Fake(), interval=0))
    assert len(calls) == 8 and ai.ARGON in calls and ai.HYDROGEN in calls
    result = checks.read()
    assert result["state"] == "done" and all(not j["missed"] for j in result["jobs"].values())
    assert "22/22" in checks.summary()
    assert not checks.score({"candidates": []}, groups["memory"])
    assert companion.intent("/start checks") == "checks"


def test_background_guard_and_pending_restart(owner, monkeypatch):
    from bot import jes_checks as checks
    gcloud._load().update(jes_gemini4=True, project="123")
    monkeypatch.setattr(gcp_billing, "cached", lambda: None)
    asyncio.run(checks.run_batch(object(), interval=0))
    assert checks.read()["state"] == "paused"
    checks.save({"jobs": {"memory": {"attempts": [{"model": ai.ARGON, "status": "pending"}]}},
                 "usd": .07, "state": "running", "pauses": {}})
    asyncio.run(checks.run_batch(object(), interval=0))
    assert checks.read()["state"] == "paused" and checks.read()["usd"] == .07
