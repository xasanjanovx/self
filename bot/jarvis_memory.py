"""Живая долгая память Джарвиса (Jarvis Memory):
- тихий фоновый экстрактор устойчивых фактов после содержательных диалогов (на 3.1-flash-lite, ~$0.0001);
- трекер «открытых хвостов» и обещаний («жду ответа от X», «обещал скинуть до четверга»);
- стартовая сборка личного досье из заметок, задач, долгов, целей и привычек;
- журнал трений/промахов (отмены undo, поправки «нет, не так») для самодиагностики.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import services
from .context import db

logger = logging.getLogger(__name__)

_BG_TASKS: set[asyncio.Task[Any]] = set()
MAX_OPEN_LOOPS = 15
MAX_MISS_LOG = 100
_TRIVIAL_RE = re.compile(
    r"^(?:ок|окей|да|нет|спасибо|рахмат|rahmat|привет|салом|salom|привет,? джес|готово|понял|хорошо|ясно|супер|круто|ха|yo'q|ha|ok|thanks|hi)[\s!.?]*$",
    re.IGNORECASE,
)
_CORRECTION_RE = re.compile(
    r"^\s*(?:нет[, !]+(?:не так|не то|друго|неправ)|не\s+то\b|неправильно|ошибся|ты\s+перепутал|yo'q[,\s]+noto'g'ri|noto'g'ri)",
    re.IGNORECASE,
)


def _data_dir() -> Path | None:
    folder = (os.getenv("DATA_DIR") or "").strip()
    if not folder:
        return None
    p = Path(folder)
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return p


def _mask(text: str) -> str:
    try:
        from .secrets_guard import mask

        return mask(text)
    except Exception:
        return text


# ------------------------------------------------------------------ open loops
def _loops_path(uid: int) -> Path | None:
    base = _data_dir()
    return base / f"open_loops_{int(uid)}.json" if base is not None else None


def load_loops(uid: int, *, only_open: bool = True) -> list[dict[str, Any]]:
    path = _loops_path(uid)
    if path is None or not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        items = raw if isinstance(raw, list) else []
    except (OSError, ValueError):
        return []
    if only_open:
        return [it for it in items if isinstance(it, dict) and it.get("status", "open") == "open"]
    return [it for it in items if isinstance(it, dict)]


def _save_loops(uid: int, items: list[dict[str, Any]]) -> None:
    path = _loops_path(uid)
    if path is None:
        return
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items[-MAX_OPEN_LOOPS * 2 :], ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        logger.debug("jarvis_memory: save loops failed", exc_info=True)


def add_loop(uid: int, text: str, *, who: str = "", due: str = "") -> dict[str, Any] | None:
    clean = " ".join(_mask(str(text or "")).split())[:160]
    if len(clean) < 5:
        return None
    items = load_loops(uid, only_open=False)
    low = clean.lower()
    for it in items:
        if it.get("status", "open") == "open":
            ex = str(it.get("text") or "").lower()
            if ex in low or low in ex:
                if due and not it.get("due"):
                    it["due"] = due[:30]
                    _save_loops(uid, items)
                return it
    entry = {
        "id": uuid.uuid4().hex[:8],
        "text": clean,
        "who": " ".join(_mask(str(who or "")).split())[:60],
        "due": " ".join(str(due or "").split())[:30],
        "status": "open",
        "created_at": datetime.now(timezone(timedelta(hours=5))).strftime("%Y-%m-%d"),
    }
    items.append(entry)
    open_items = [x for x in items if x.get("status", "open") == "open"]
    if len(open_items) > MAX_OPEN_LOOPS:
        oldest_ids = {x["id"] for x in open_items[:-MAX_OPEN_LOOPS]}
        items = [x for x in items if x.get("id") not in oldest_ids]
    _save_loops(uid, items)
    return entry


def close_loop(uid: int, query_or_id: str) -> int:
    q = str(query_or_id or "").strip().lower()
    if not q:
        return 0
    items = load_loops(uid, only_open=False)
    closed = 0
    for it in items:
        if it.get("status", "open") != "open":
            continue
        hay = f"{it.get('id', '')} {it.get('text', '')} {it.get('who', '')}".lower()
        if q == str(it.get("id") or "").lower() or q in hay:
            it["status"] = "done"
            closed += 1
    if closed:
        _save_loops(uid, items)
    return closed


def loops_prompt_block(uid: int) -> str:
    loops = load_loops(uid, only_open=True)
    if not loops:
        return ""
    lines = []
    for lp in loops[-8:]:
        who = f" ({lp['who']})" if lp.get("who") else ""
        due = f" [до {lp['due']}]" if lp.get("due") else ""
        lines.append(f"• [{lp['id']}] {lp['text']}{who}{due}")
    return "ОТКРЫТЫЕ ХВОСТЫ И ДОГОВОРЁННОСТИ (напоминай при случае, закрывай когда решено):\n" + "\n".join(lines)


# ------------------------------------------------------------------ miss / friction log
def _miss_path(uid: int) -> Path | None:
    base = _data_dir()
    return base / f"miss_log_{int(uid)}.jsonl" if base is not None else None


def is_user_correction(text: str) -> bool:
    return bool(_CORRECTION_RE.search(str(text or "")))


def log_miss(
    uid: int,
    kind: str,
    *,
    user_text: str = "",
    bot_reply: str = "",
    tools: list[str] | None = None,
    note: str = "",
) -> None:
    path = _miss_path(uid)
    if path is None:
        return
    rec = {
        "at": datetime.now(timezone(timedelta(hours=5))).isoformat(timespec="seconds"),
        "kind": str(kind or "other")[:32],
        "user": _mask(" ".join(str(user_text or "").split()))[:180],
        "reply": _mask(" ".join(str(bot_reply or "").split()))[:180],
        "tools": list(tools or [])[:8],
        "note": _mask(str(note or ""))[:140],
    }
    try:
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        lines.append(json.dumps(rec, ensure_ascii=False))
        path.write_text("\n".join(lines[-MAX_MISS_LOG:]) + "\n", encoding="utf-8")
    except OSError:
        logger.debug("jarvis_memory: log_miss failed", exc_info=True)


def recent_misses(uid: int, limit: int = 10) -> list[dict[str, Any]]:
    path = _miss_path(uid)
    if path is None or not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        for ln in path.read_text(encoding="utf-8").splitlines()[-limit:]:
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    out.append(obj)
            except ValueError:
                continue
    except OSError:
        return []
    return out


# ------------------------------------------------------------------ silent background extractor
def should_extract(user_text: str) -> bool:
    clean = " ".join(str(user_text or "").split())
    if len(clean) < 18 or _TRIVIAL_RE.match(clean):
        return False
    if clean.startswith("/"):
        return False
    return True


async def extract_and_update_memory(uid: int, user_text: str, reply_text: str) -> dict[str, Any]:
    """Тихий фоновый экстрактор устойчивых фактов и открытых хвостов (3.1-flash-lite, ~$0.0001)."""
    if not should_extract(user_text):
        return {"skipped": "trivial"}
    if not db.available("user_memory"):
        return {"skipped": "no_db"}

    from . import agent_tools_extra as extra
    from .ai import extract_json, fast_lite_model
    from .context import ai

    mem = await services.user_memory(uid)
    current_facts = extra.parse_facts(mem.get("facts") or "")
    open_loops = load_loops(uid, only_open=True)

    prompt = (
        "Ты — фоновый модуль долгой памяти личного ассистента JES. Проанализируй обмен репликами и вытащи ТОЛЬКО то, "
        "что полезно помнить через неделю/месяц. НЕ сохраняй разовые траты, разовую еду, разовые мелкие команды или секреты/пароли.\n"
        "Что сохранять в facts_add (коротко, по 1 факту, до 100 знаков):\n"
        "- люди и кто они («Асилбек — брат», «Дильшод — заказчик по сайту»)\n"
        "- проекты, работа, бизнес, цели, привычки, предпочтения, даты, расписание, город, стиль общения\n"
        "Что писать в loops_add (открытые договорённости/ожидания без жёсткой задачи): "
        "«жду ответа от X», «обещал отправить документ до четверга», «надо обсудить цену с Y».\n"
        "Если пользователь сообщил, что старый факт неверен — добавь ключевое слово в facts_forget. "
        "Если открытый хвост закрыт — добавь его id или ключевое слово в loops_close.\n"
        "Если ничего нового и важного нет — верни пустые списки.\n"
        'Ответ СТРОГО JSON: {"facts_add":[],"facts_forget":[],"loops_add":[{"text":"","who":"","due":""}],"loops_close":[]}\n\n'
        + ("ТЕКУЩИЕ ФАКТЫ:\n" + "\n".join(f"- {f}" for f in current_facts[-25:]) + "\n\n" if current_facts else "")
        + ("ОТКРЫТЫЕ ХВОСТЫ:\n" + "\n".join(f"- [{l['id']}] {l['text']}" for l in open_loops[-10:]) + "\n\n" if open_loops else "")
        + f"ПОЛЬЗОВАТЕЛЬ: {_mask(user_text)[:600]}\n"
        + f"АССИСТЕНТ: {_mask(reply_text)[:400]}"
    )

    try:
        raw = await ai.generate(
            [{"text": prompt}],
            model=fast_lite_model(),
            temperature=0.0,
            json_mode=True,
            thinking_budget=0,
            max_tokens=512,
        )
        data = extract_json(raw)
    except Exception as exc:
        logger.debug("jarvis_memory: background extract skipped (%s)", exc)
        return {"error": str(exc)[:100]}

    if not isinstance(data, dict):
        return {"skipped": "bad_json"}

    add = [str(x).strip() for x in (data.get("facts_add") or []) if str(x or "").strip()][:5]
    forget = [str(x).strip() for x in (data.get("facts_forget") or []) if str(x or "").strip()][:5]
    loops_add = [x for x in (data.get("loops_add") or []) if isinstance(x, dict) and str(x.get("text") or "").strip()][:3]
    loops_close = [str(x).strip() for x in (data.get("loops_close") or []) if str(x or "").strip()][:5]

    if add or forget:
        merged = extra.merge_facts(current_facts, add, forget)
        if len(merged) >= extra.MEMORY_COMPACT_THRESHOLD:
            merged = await extra.compact_facts_llm(merged)
        await services.save_user_memory(uid, {"facts": "\n".join(merged)})

    added_loops = 0
    for lp in loops_add:
        if add_loop(uid, str(lp.get("text") or ""), who=str(lp.get("who") or ""), due=str(lp.get("due") or "")):
            added_loops += 1
    closed_loops = sum(close_loop(uid, q) for q in loops_close)

    if add or forget or added_loops or closed_loops:
        logger.info("jarvis_memory: uid=%s +%d/-%d facts, +%d/-%d loops", uid, len(add), len(forget), added_loops, closed_loops)
    return {"facts_add": add, "facts_forget": forget, "loops_added": added_loops, "loops_closed": closed_loops}


def schedule_background_extraction(uid: int, user_text: str, reply_text: str) -> None:
    """Запустить извлечение памяти в фоне без задержки ответа пользователю."""
    if not should_extract(user_text):
        return
    try:
        from . import gcloud

        if not gcloud.vertex_key() and not gcloud.studio_allowed():
            return
        loop = asyncio.get_running_loop()
    except Exception:
        return

    async def _run() -> None:
        try:
            await extract_and_update_memory(uid, user_text, reply_text)
        except Exception:
            logger.debug("jarvis_memory bg task failed", exc_info=True)

    task = loop.create_task(_run(), name=f"jarvis-mem-{uid}")
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)


# ------------------------------------------------------------------ one-time dossier bootstrap
async def bootstrap_dossier(profile) -> dict[str, Any]:  # noqa: ANN001
    """Собрать стартовое личное досье из существующих заметок, задач, целей, долгов, регулярных платежей,
    питания и истории реплик. Безопасно объединяет с уже сохранёнными фактами."""
    from . import agent_tools_extra as extra
    from .ai import extract_json, smart_model
    from .context import ai

    uid = profile.telegram_id
    notes, tasks, goals, recurring, nprofile, mem, deadlines = await asyncio.gather(
        services.notes(uid),
        services.tasks(uid),
        services.goals(uid),
        services.recurring(uid),
        services.nutrition_profile(uid),
        services.user_memory(uid),
        services.debt_due_rows(uid),
        return_exceptions=True,
    )

    def _ok(val: Any, default: Any) -> Any:
        return default if isinstance(val, Exception) or val is None else val

    notes_list = _ok(notes, [])
    tasks_list = _ok(tasks, [])
    goals_list = _ok(goals, [])
    rec_list = _ok(recurring, [])
    nprof = _ok(nprofile, {})
    mem_dict = _ok(mem, {})
    dl_list = _ok(deadlines, [])
    existing = extra.parse_facts(mem_dict.get("facts") or "")

    raw_sections: list[str] = []
    if existing:
        raw_sections.append("УЖЕ В ПАМЯТИ:\n" + "\n".join(f"- {f}" for f in existing))
    if notes_list:
        raw_sections.append("ЗАМЕТКИ:\n" + "\n".join(f"- {_mask(str(r.get('text') or ''))[:140]}" for r in notes_list[:25]))
    if goals_list:
        raw_sections.append("ЦЕЛИ:\n" + "\n".join(f"- {r.get('title')} (kind={r.get('kind')}, target={r.get('target_value')})" for r in goals_list[:15]))
    if rec_list:
        raw_sections.append("РЕГУЛЯРНЫЕ ПЛАТЕЖИ:\n" + "\n".join(f"- {r.get('title')}: {r.get('amount')} (день {r.get('day_of_month')})" for r in rec_list[:15]))
    if dl_list:
        raw_sections.append("КОНТРАГЕНТЫ ПО ДОЛГАМ:\n" + "\n".join(f"- {r.get('person')} ({r.get('side')}, до {r.get('due_date')})" for r in dl_list[:15]))
    if tasks_list:
        raw_sections.append("АКТИВНЫЕ ЗАДАЧИ:\n" + "\n".join(f"- {_mask(str(r.get('text') or ''))[:100]}" for r in tasks_list[:20]))
    if isinstance(nprof, dict) and nprof.get("daily_calories"):
        raw_sections.append(f"ПИТАНИЕ: цель {nprof.get('daily_calories')} ккал, вес {nprof.get('weight_kg')} кг")
    recent_txt = str(mem_dict.get("recent") or "").strip()
    if recent_txt:
        raw_sections.append("НЕДАВНИЕ РЕПЛИКИ:\n" + _mask(recent_txt)[-2500:])

    if not raw_sections:
        return {"ok": False, "error": "no source data"}

    prompt = (
        "Ты составляешь стартовое личное досье владельца для его ИИ-ассистента JES. "
        "Из сырых данных ниже выдели 10–22 САМЫХ ПОЛЕЗНЫХ устойчивых фактов (коротко, 1 факт = 1 строка до 110 знаков): "
        "люди и кем они приходятся, проекты/каналы/бизнес, постоянные финансовые обязательства и цели, "
        "привычки, город/график/намаз, предпочтения. "
        "НЕ копируй одноразовые мелкие задачи, НЕ включай пароли/токены/коды, НЕ выдумывай ничего от себя. "
        "Верни строго JSON-массив строк.\n\n" + "\n\n".join(raw_sections)
    )
    raw = await ai.generate(
        [{"text": prompt}],
        model=smart_model(),
        temperature=0.1,
        json_mode=True,
        thinking_budget=256,
        max_tokens=1500,
    )
    parsed = extract_json(raw)
    if not isinstance(parsed, list):
        return {"ok": False, "error": "invalid model output"}
    new_facts = [str(x).strip() for x in parsed if str(x or "").strip()][:24]
    merged = extra.merge_facts(existing, new_facts, [])
    await services.save_user_memory(uid, {"facts": "\n".join(merged)})
    return {"ok": True, "before": len(existing), "after": len(merged), "facts": merged}


__all__ = [
    "load_loops", "add_loop", "close_loop", "loops_prompt_block",
    "is_user_correction", "log_miss", "recent_misses",
    "should_extract", "extract_and_update_memory", "schedule_background_extraction",
    "bootstrap_dossier",
]
