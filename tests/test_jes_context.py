"""Диалоги JES без сетевых запросов и реальных изменений."""
import asyncio

import pytest

from bot import agent_tools as tools, tool_router, services
from bot.ai import AgentStep
from bot.handlers import agent, inbox
from bot.profile import Profile


PROFILE = Profile(telegram_id=987654, lang="ru", tz_name="Asia/Tashkent", currency="UZS", first_name="Тест", username="t")


def call(name, **args):
    return AgentStep([{"functionCall": {"name": name, "args": args}}], "", [(name, args)])


def dialogue(text, steps, runner, **kwargs):
    async def model(contents, **options):
        step = steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    return asyncio.run(agent.run_agent(PROFILE, text, [], snapshot="", step_fn=model, run_tool=runner, **kwargs))


@pytest.mark.parametrize("first,tool,reply,required", [
    ("Что я ел?", "list_calorie_logs", "удали вторую", "delete_calorie_logs"),
    ("Покажи расходы", "list_finance_entries", "исправь первую", "update_finance_entry"),
    ("Покажи цели", "list_goals", "ikkinchisini o‘chir", "delete_goals"),
    ("Разбуди", "ask_user", "да, в 6:30", "set_wake"),
    ("Покажи долги", "list_debts", "а кому первому отдать?", "set_debt_deadline"),
])
def test_followup(first, tool, reply, required):
    history = [{"role": "user", "parts": [{"text": first}]}, {"role": "model", "parts": call(tool).parts}]
    offered = tool_router.select_tools(tools.declarations(), reply, history=history)
    assert required in {d["name"] for d in offered}


def test_dynamic_selection_and_access():
    seen = []

    async def runner(name, args, ctx):
        seen.append(name)
        return {"ok": True}

    result = dialogue("мой бюджет", [
        call("load_tools", domains=["wake_prayer", "vacancy_channel"]),
        call("vacancy_publish_now"), call("get_wake"), AgentStep([], "ответ", []),
    ], runner)
    assert seen == ["get_wake"]
    assert "vacancy_publish_now" not in str(result.contents[2])
    assert not tool_router.select_tools([{"name": "vacancy_publish_now"}], "очередь вакансий")


def test_duplicate_actions_and_distinct_arguments():
    seen = []

    async def runner(name, args, ctx):
        seen.append(args)
        return {"ok": True}

    step = call("add_task", text="А")
    step.parts[0]["functionCall"]["id"] = "test-1"
    res = dialogue("задачи", [step, call("add_task", text="А"), call("add_task", text="Б"),
                               AgentStep([], "Две задачи", [])], runner)
    assert seen == [{"text": "А"}, {"text": "Б"}]
    assert res.contents[2]["parts"][0]["functionResponse"]["id"] == "test-1"
    assert res.contents[4]["parts"][0]["functionResponse"]["response"]["already_executed"]


def test_tool_failure_does_not_block_correction():
    seen = []

    async def runner(name, args, ctx):
        seen.append(name)
        return {"error": "сбой"} if len(seen) == 1 else {"ok": True}

    dialogue("добавь задачу", [call("add_task"), call("add_task"), AgentStep([], "Готово", [])], runner)
    assert seen == ["add_task", "add_task"]


def test_interrupted_response_keeps_history_and_does_not_replay():
    async def runner(name, args, ctx):
        ctx.mutated = True
        return {"ok": True}

    result = dialogue("добавь задачу", [call("add_task"), TimeoutError()], runner)
    assert result.steps == 2 and result.ctx.mutated and "перед повтором" in result.text
    assert result.contents[-1]["parts"][0]["text"] == result.text


@pytest.mark.parametrize("ask_first", [True, False])
def test_wait_for_clarification(ask_first):
    one = call("ask_user", question="Какую?", options=["А", "Б"])
    two = call("delete_tasks", ids=["1"])
    if not ask_first:
        one, two = two, one
    batch = AgentStep(one.parts + two.parts, "", one.calls + two.calls)
    res = dialogue("удали задачу", [batch], None)
    assert res.ctx.calls == ["ask_user"]
    assert len(res.contents[-2]["parts"]) == 2


def test_recover_malformed_call():
    res = dialogue("список", [AgentStep([], "", [], "MALFORMED_FUNCTION_CALL"), AgentStep([], "Ответ", [])], None)
    assert res.text == "Ответ" and len(res.contents) == 2


def test_big_file_and_large_signature_keep_context():
    history = [{"role": "user", "parts": [{"text": "[файл: отчёт]" + "X" * 30000}]},
               {"role": "model", "parts": [{"text": "Итог", "thoughtSignature": "Y" * 30000}]}]
    kept = agent.trim_history(history)
    assert len(kept) == 2 and kept[0]["parts"][0]["text"].startswith("[файл: отчёт]")
    assert kept[-1]["parts"] == [{"text": "Итог"}]


def test_snapshot_survives_partial_outage(monkeypatch):
    async def failed(*args):
        raise TimeoutError()

    async def available(*args):
        return ["Задача 123"]

    for name in ("finance_snapshot", "budgets", "recurring", "reminders", "nutrition_profile",
                 "today_calorie_logs", "debt_deadlines"):
        monkeypatch.setattr(services, name, failed)
    monkeypatch.setattr(tools.agent_tools_assistant, "snapshot_lines", available)
    text = asyncio.run(tools.snapshot(PROFILE))
    assert "Задача 123" in text and "Нет доступа" in text and "0 ккал" not in text


def test_no_retry_into_finance_parser(monkeypatch):
    calls = []

    async def fail(*args, **kwargs):
        calls.append(1)
        return False

    async def asleep(*args):
        return False

    monkeypatch.setattr(inbox.wake_h, "handle_awake_text", asleep)
    monkeypatch.setattr(agent, "handle_command", fail)
    assert not asyncio.run(inbox.route_text(None, None, PROFILE, "Такси 30000? https://example.com"))
    assert calls == [1]


def test_uzbek_variants_and_compound_commands():
    for text in ("o‘chir", "oʻchir", "o’chir", "oʼchir", "o'chir"):
        assert agent.looks_like_command(text)
    assert "wake_prayer" in tool_router.detect_domains("soat oltida uyg‘ot")
    assert agent.looks_like_command("такси 30000, потом напомни про отчёт")
    assert "system_cloud" not in tool_router.detect_domains("Такси 30000")
    assert "recall_deeds" in {d["name"] for d in tool_router.select_tools(tools.declarations(), "Что я делал вчера?")}


@pytest.mark.parametrize("request_text", ["нет, 35000", "Yo‘q, 30 000", "Нет, оплатил картой"])
def test_correction_is_not_new_expense(request_text):
    assert agent.looks_like_command(request_text)


def test_billing_controls_stay_owner_only():
    for owner in (True, False):
        decls = tool_router.select_tools(tools.declarations(), "Настройки Google Cloud", is_owner=owner)
        tool_router.expand_tools(decls, ["system_cloud"], tools.declarations(), is_owner=owner)
        assert ("set_gcloud_info" in {d["name"] for d in decls}) is owner


def test_vacancy_singleton_array_and_retry(monkeypatch):
    from bot.context import ai

    answers = iter(['[{"headline":"A"},{"headline":"B"}]', '[{"headline":"Barista kerak"}]'])

    async def fake(*args, **kwargs):
        return next(answers)

    monkeypatch.setattr(ai, "generate", fake)
    card = asyncio.run(ai.rewrite_vacancy("Barista kerak"))
    assert card.headline == "Barista kerak"


def test_food_photo_question_does_not_fall_back_to_logging(monkeypatch):
    seen = []

    async def photo(message):
        return (b"image", "image/png", "id")

    async def nothing(*args, **kwargs):
        return None

    async def handle(*args, **kwargs):
        seen.append(kwargs["photo"])
        return False

    monkeypatch.setattr(inbox, "get_photo_bytes", photo)
    monkeypatch.setattr(inbox, "show_progress", nothing)
    monkeypatch.setattr(inbox, "message_text", lambda m: "Сколько ккал в этом плове?")
    monkeypatch.setattr(inbox, "_not_understood", nothing)
    monkeypatch.setattr(services, "photo_intent", nothing)
    monkeypatch.setattr(agent, "handle_command", handle)
    monkeypatch.setattr(inbox.nutri, "looks_like_food", lambda text: True)
    monkeypatch.setattr(inbox.nutrition_h, "handle_photo", lambda *a, **kw: pytest.fail("unexpected food log"))
    asyncio.run(inbox.handle_photo_message(None, None, PROFILE))
    assert seen == [(b"image", "image/png", "id")]
