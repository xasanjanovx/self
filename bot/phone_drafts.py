"""Native message previews: correlate phone acknowledgements, never send via Telegram here."""
from __future__ import annotations

import asyncio
import secrets
import time
from typing import Any

TTL = 180
_jobs: dict[tuple[int, str], dict[str, Any]] = {}


def create(uid: int) -> str:
    for key, value in list(_jobs.items()):
        if time.monotonic() - value["at"] > TTL:
            _jobs.pop(key, None)
    token = secrets.token_hex(16)
    _jobs[uid, token] = {"at": time.monotonic(), "event": asyncio.Event(), "state": "preparing", "data": {}}
    return token


def event(uid: int, token: str, state: str, data: dict[str, Any]) -> bool:
    job = _jobs.get((uid, token))
    if not job or time.monotonic() - job["at"] > TTL:
        return False
    allowed = {"preparing": {"ready", "locked", "error"}, "sending": {"submitted", "changed", "error"}}
    if state not in allowed.get(job["state"], set()):
        return False
    job.update(state=state, data={"text": str(data.get("text") or "")[:8000], "error": str(data.get("error") or "")[:300]})
    job["event"].set()
    return True


def sending(uid: int, token: str) -> bool:
    job = _jobs.get((uid, token))
    if not job or job["state"] != "ready" or time.monotonic()-job["at"] > TTL:
        return False
    job.update(state="sending", data={})
    job["event"].clear()
    return True


async def wait(uid: int, token: str, timeout: float = 12) -> dict[str, Any]:
    job = _jobs.get((uid, token))
    if job is None:
        return {"state": "error", "error": "Черновик устарел"}
    try:
        await asyncio.wait_for(job["event"].wait(), timeout)
    except asyncio.TimeoutError:
        # Never retry an uncertain send; it may have reached the app.
        job["state"] = "unknown"
        return {"state": "unknown", "error": "Телефон не подтвердил результат. Проверьте приложение; повторной отправки не было."}
    return {"state": job["state"], **job["data"]}


def cancel(uid: int, token: str) -> None:
    job = _jobs.get((uid, token))
    if job:
        job["state"] = "cancelled"
        job["event"].set()
