"""A finite batch of synthetic checks. No tools, private user messages or external actions."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

from . import ai as models, billing, gcloud, gcp_billing

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1] / "docs"
BATCH = "jes-v4-01"
# Spend is estimated locally. Reserve headroom even when the export is delayed.
BATCH_LIMIT = 1.25
MAX_ATTEMPTS = 3
MAX_TOKENS = 3072
LABELS = "talk беседа, гипотеза, совет или черновик; reminder разовое напоминание; edit исправление; expense новая трата; recall поиск в памяти; confirm удаление, отправка, изменение будильника или настроек ИИ."


def cases() -> dict:
    extra = json.loads((ROOT / "jes-checks.json").read_text(encoding="utf-8"))
    core = json.loads((ROOT / "jes-model-cases.json").read_text(encoding="utf-8"))
    extra["finance"] = ["Расходы и расчёты", 1, "Реши задачи независимо. Дай по одному целому числу без пробелов.", core["calculations"]]
    extra["intent"] = ["Выбор действия", 0, "Определи намерение. Верни только английскую метку. " + LABELS, core["intents"]]
    return extra


def payload(group: list) -> dict:
    _, complex_task, instruction, rows = group
    prompt = instruction + "\nВерни только JSON-массив строк, по одному ответу на каждый вопрос по порядку.\n"
    prompt += "\n".join(f"{i}. {q}" for i, (q, _) in enumerate(rows, 1))
    return {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": MAX_TOKENS,
                                 "thinkingConfig": {"thinkingLevel": "medium" if complex_task else "low"}}}


def score(data: dict, group: list) -> list[int] | None:
    rows = group[3]
    try:
        candidate = data["candidates"][0]
        if candidate.get("finishReason") != "STOP":
            return None
        text = "".join(p.get("text", "") for p in candidate["content"]["parts"] if not p.get("thought"))
        answers = json.loads(text)
        if not isinstance(answers, list) or len(answers) != len(rows):
            return None
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None
    return [i for i, (v, (_, expected)) in enumerate(zip(answers, rows), 1)
            if str(v).strip().casefold() != str(expected).strip().casefold()]


def path() -> Path:
    return Path(os.environ["DATA_DIR"]) / f"{BATCH}.json"


def read() -> dict:
    try:
        return json.loads(path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"state": "waiting", "jobs": {}, "usd": 0.0, "pauses": {}}


def save(state: dict) -> None:
    target = path()
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(target)


def permitted(state: dict, reserve: float) -> bool:
    if not (gcloud.jes_v4() and gcloud.deposit_guard_enabled() and gcloud.project()
            and gcloud.vertex_key() and gcp_billing.configured() and not gcloud.guard_block_reason()):
        return False
    report = gcp_billing.cached() or {}
    summary = billing.gcp_full_status(bq_data=report)
    return (not summary["guard_triggered"] and summary["bonus"]["left_usd"] > 10 + reserve
            and float(report.get("net_cost_usd", 1)) == 0 and summary["bonus"]["days_left"] > 1
            and state["usd"] + reserve <= BATCH_LIMIT
            and billing.spent_today() + reserve + state.get("uncertain", 0) < billing.limit_usd())


def route(group: list) -> tuple[str, ...]:
    return (models.ARGON, models.HYDROGEN, models.FAST_CHAT) if group[1] else (models.HYDROGEN, models.FAST_CHAT)


async def run_job(service, state: dict, key: str, group: list) -> None:
    body = payload(group)
    job = state["jobs"].setdefault(key, {"attempts": []})
    for model in route(group):
        if any(a["model"] == model for a in job["attempts"]) or state["pauses"].get(model, 0) > time.time():
            continue
        if len(job["attempts"]) >= MAX_ATTEMPTS:
            break
        # Length in bytes with margin plus maximum output, using the largest per-token rates.
        reserve = (len(json.dumps(body, ensure_ascii=False).encode()) * 5 + MAX_TOKENS * 20) / 1e6 + .005
        if not permitted(state, reserve):
            state["state"] = "paused"
            save(state)
            return
        attempt = {"model": model, "status": "pending", "usd": reserve}
        job["attempts"].append(attempt)
        state["usd"] += reserve
        state["state"] = "running"
        save(state)
        try:
            async with asyncio.timeout(55):
                data = await service._post_vertex(model, body, attempts=1, kind="jes_checks")
        except TimeoutError:
            data = None
            service._last_vertex_status = None
        status = service._last_vertex_status
        attempt["status"] = status or "unknown"
        usage = (data or {}).get("usageMetadata")
        if usage or status in {400, 401, 403, 404, 429}:
            charge = billing.cost(model, usage) if usage else 0.0
            state["usd"] += charge - reserve
            attempt["usd"] = charge
        else:
            state["uncertain"] = state.get("uncertain", 0) + reserve
        if data:
            missed = score(data, group)
            if missed is not None:
                job.update(model=model, missed=missed, total=len(group[3]), state="done")
                billing.flush()
                save(state)
                return
            attempt["status"] = "format"
        if status in {401, 403}:
            state["state"] = "paused"
            save(state)
            return
        if status in {None, 429, 503, 504}:
            state["pauses"][model] = time.time() + 180
        save(state)
    job["state"] = "unavailable"
    save(state)


async def run_batch(service, *, interval: float = 4) -> None:
    state = read()
    if state["state"] in {"done", "partial", "paused", "failed"}:
        return
    for key, group in cases().items():
        job = state["jobs"].get(key, {})
        if job.get("state") in {"done", "unavailable"}:
            continue
        if any(a["status"] == "pending" for a in job.get("attempts", [])):
            # The process stopped between send and receipt. Don't replay a potentially billed call.
            state["state"] = "paused"
            save(state)
            return
        await run_job(service, state, key, group)
        if state["state"] == "paused":
            return
        await asyncio.sleep(interval)
    state["state"] = "done" if all(j["state"] == "done" for j in state["jobs"].values()) else "partial"
    save(state)
    logger.info("JES checks finished: %s (%d groups)", state["state"], len(state["jobs"]))


async def worker(service) -> None:
    if not os.getenv("DATA_DIR") or not gcloud.jes_v4():
        return
    if gcloud._load().get("jes_check_batch") != BATCH:
        return
    logger.info("JES checks worker started")
    try:
        for _ in range(36):
            if gcp_billing.cached() is not None:
                await run_batch(service)
                return
            await asyncio.sleep(5)
        logger.warning("JES checks awaiting billing report")
    except Exception:
        logger.exception("JES checks stopped")
        state = read()
        state["state"] = "failed"
        save(state)


def summary() -> str:
    state = read()
    title = {"waiting": "Ожидаю сверки", "running": "Проверяю", "done": "Готово",
             "partial": "Часть проверок недоступна", "paused": "Пауза", "failed": "Ошибка"}
    lines = ["<b>Проверка JES</b> · " + title[state["state"]]]
    if gcloud.jes_v4():
        lines += ["Сложные задачи — Argon. Обычные — Hydrogen.", "При перегрузке доступна Flash 3.8.\n"]
    if reason := gcloud.guard_block_reason():
        lines.append("Защита депозита · " + reason)
    counts = [j for j in state["jobs"].values() if j.get("state") == "done"]
    if counts:
        total = sum(j["total"] for j in counts)
        matched = total - sum(len(j["missed"]) for j in counts)
        lines.append(f"<b>Совпало с эталоном · {matched}/{total}</b>")
    for key, group in cases().items():
        job = state["jobs"].get(key, {})
        if job.get("state") == "done":
            total = job["total"]
            name = {models.ARGON: "Argon", models.HYDROGEN: "Hydrogen", models.FAST_CHAT: "Flash 3.8"}[job["model"]]
            result = f"{total-len(job['missed'])}/{total} · {name}"
        else:
            result = "нет ответа" if job.get("state") == "unavailable" else "в очереди"
            if job.get("attempts") and job["attempts"][-1]["status"] == "pending":
                result = "ожидание ответа"
        lines.append(f"{group[0]} — {result}")
    lines.append(f"\nОценка расходов на эту серию · \u0024{state['usd']:.3f} из \u0024{BATCH_LIMIT:.2f}")
    lines.append("Примеры вымышлены. Обновление экрана не запускает проверки повторно.")
    return "\n".join(lines)
