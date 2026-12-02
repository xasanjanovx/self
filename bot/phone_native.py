"""Correlated, bounded acknowledgements for native calls and photographs."""
from __future__ import annotations

import asyncio
import secrets
import time
from typing import Any

_jobs: dict[tuple[int, str], dict[str, Any]] = {}
TTL = 40


def create(uid: int) -> str:
    for key, job in list(_jobs.items()):
        if time.monotonic() - job["at"] > TTL:
            _jobs.pop(key, None)
    token = secrets.token_hex(16)
    _jobs[uid, token] = {"at": time.monotonic(), "event": asyncio.Event(), "state": "pending"}
    return token


def event(uid: int, token: str, state: str, data: dict[str, Any]) -> bool:
    job = _jobs.get((uid, token))
    if not job or job["state"] != "pending" or time.monotonic()-job["at"] > TTL:
        return False
    if state not in {"submitted", "saved", "error", "locked"}:
        return False
    job.update(state=state, error=str(data.get("error") or "")[:300])
    job["event"].set()
    return True


async def wait(uid: int, token: str, timeout: float = 18) -> dict[str, Any]:
    job = _jobs[uid, token]
    try:
        await asyncio.wait_for(job["event"].wait(), timeout)
    except asyncio.TimeoutError:
        job["state"] = "unknown"
        return {"state": "unknown", "error": "Телефон не подтвердил действие. Проверьте его; автоматического повтора нет."}
    return {"state": job["state"], "error": job.get("error", "")}
