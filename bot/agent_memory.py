"""Постоянная память диалога агента JES на диске (DATA_DIR/agent_history/{uid}.json).

Переживает перезапуски и деплои контейнера: JES больше не забывает контекст разговора
после обновления бота. В тестах (без DATA_DIR) работает только in-memory и диск не трогает.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DISK_TTL_S = 24 * 3600.0  # сутки помним контекст даже после перезапуска сервера


def _path(uid: int) -> Path | None:
    folder = (os.getenv("DATA_DIR") or "").strip()
    if not folder:
        return None
    base = Path(folder) / "agent_history"
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return base / f"{int(uid)}.json"


def load_disk_history(uid: int, *, ttl_s: float = DISK_TTL_S) -> list[dict[str, Any]]:
    path = _path(uid)
    if path is None or not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return []
        saved_at = float(raw.get("saved_at") or 0.0)
        if ttl_s > 0 and time.time() - saved_at > ttl_s:
            return []
        items = raw.get("messages")
        return items if isinstance(items, list) else []
    except (OSError, ValueError):
        logger.debug("agent_memory: load failed for %s", uid, exc_info=True)
        return []


def save_disk_history(uid: int, messages: list[dict[str, Any]]) -> None:
    path = _path(uid)
    if path is None:
        return
    try:
        payload = {"saved_at": time.time(), "messages": messages}
        text = json.dumps(payload, ensure_ascii=False)
        # Маскируем потенциальные ключи/токены, если модуль защиты доступен
        try:
            from . import secrets_guard

            if hasattr(secrets_guard, "mask"):
                text = secrets_guard.mask(text)
        except Exception:
            pass
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except OSError:
        logger.debug("agent_memory: save failed for %s", uid, exc_info=True)


def clear_disk_history(uid: int) -> None:
    path = _path(uid)
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


__all__ = ["load_disk_history", "save_disk_history", "clear_disk_history", "DISK_TTL_S"]
