"""Вечный гибридный мозг Джарвиса (Jarvis Brain):
- Локальная база `DATA_DIR/jarvis_brain.db` (SQLite FTS5 BM25 + `sqlite-vec` векторный KNN + RRF-слияние);
- Два векторных пространства:
  1) локальный 256-мерный мультиязычный n-gram вектор ($0, работает оффлайн и после окончания бонуса, ловит падежи и опечатки);
  2) семантический 256-мерный вектор Gemini (`ai.embed`, когда доступен);
- Временная актуальность фактов в стиле Graphiti (`valid_from` / `valid_until`);
- Ночной «Dream»-цикл в стиле HKUDS/nanobot (03:30): сжимает дневные диалоги, заметки и документы
  в вечный журнал `HISTORY_{uid}.md`, обновляет чистые факты памяти и учится на журнале промахов `miss_log`;
- Session-Kind Gating (идея OpenClaw): служебные сводки и кроны никогда не загрязняют память.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import struct
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import jarvis_memory, services

logger = logging.getLogger(__name__)

DIM = 256
_TZ_DEFAULT = timezone(timedelta(hours=5))
_TOKEN_RE = re.compile(r"[a-zа-яё0-9']{2,}", re.I)
_RECALL_HINT_RE = re.compile(
    r"(?:помнишь|вспомни|раньше|недавно|прошл\w+|говорили|обсуждали|договор|документ|файл|выписк|ссылк|стать|"
    r"что\s+я\s+(?:писал|скидывал|сохранял|отправлял)|найди\s+в\s+памяти|eslaysanmi|avval|oldingi|shartnoma|hujjat)",
    re.IGNORECASE,
)
_VEC_AVAILABLE: bool | None = None
_BG_INDEX_TASKS: set[asyncio.Task[Any]] = set()


def _mask(text: str) -> str:
    try:
        from .secrets_guard import mask

        return mask(text)
    except Exception:
        return text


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


def db_path() -> Path | None:
    base = _data_dir()
    return base / "jarvis_brain.db" if base is not None else None


def _pack_vec(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def local_embed(text: str, *, dim: int = DIM) -> list[float]:
    """Быстрый детерминированный 256-мерный вектор ($0, мультиязычный RU/UZ/EN: слова + символьные 3-граммы).
    Отлично ловит морфологию («договор»/«договора»/«договору») и опечатки голосового ввода («Асилбек»/«Асельбек»)."""
    vec = [0.0] * dim
    norm = " ".join(str(text or "").casefold().replace("ё", "е").split())
    tokens = _TOKEN_RE.findall(norm)
    if not tokens:
        return vec
    for tok in tokens[:240]:
        # Вес полного слова + основы (первые 5 символов) + символьных 3-грамм
        features: list[tuple[str, float]] = [(f"w:{tok}", 2.0)]
        if len(tok) >= 5:
            features.append((f"s:{tok[:5]}", 1.5))
        padded = f"^{tok}$"
        for i in range(max(0, len(padded) - 2)):
            features.append((padded[i : i + 3], 0.8))
        for feat, weight in features:
            digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=4).digest()
            idx = int.from_bytes(digest[:2], "little") % dim
            sign = 1.0 if (digest[2] & 1) else -1.0
            vec[idx] += sign * weight
    norm_l2 = math.sqrt(sum(v * v for v in vec))
    if norm_l2 > 1e-9:
        vec = [v / norm_l2 for v in vec]
    return vec


def _connect() -> tuple[sqlite3.Connection, bool] | None:
    global _VEC_AVAILABLE
    path = db_path()
    if path is None:
        return None
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    vec_ok = False
    if _VEC_AVAILABLE is not False:
        try:
            import sqlite_vec  # type: ignore

            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            vec_ok = True
            _VEC_AVAILABLE = True
        except Exception:
            _VEC_AVAILABLE = False
            logger.debug("sqlite-vec extension unavailable; using FTS5 + Python fallback", exc_info=True)
    _ensure_schema(conn, vec_ok)
    return conn, vec_ok


def _ensure_schema(conn: sqlite3.Connection, vec_ok: bool) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uid INTEGER NOT NULL,
            kind TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL,
            meta_json TEXT NOT NULL DEFAULT '{}',
            valid_from TEXT NOT NULL,
            valid_until TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(uid, content_hash)
        );
        CREATE INDEX IF NOT EXISTS idx_entries_uid_kind ON entries(uid, kind, created_at);

        CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
            title, content, content='entries', content_rowid='id',
            tokenize='unicode61 remove_diacritics 2'
        );

        CREATE TRIGGER IF NOT EXISTS entries_ai AFTER INSERT ON entries BEGIN
            INSERT INTO entries_fts(rowid, title, content) VALUES (new.id, new.title, new.content);
        END;
        CREATE TRIGGER IF NOT EXISTS entries_ad AFTER DELETE ON entries BEGIN
            INSERT INTO entries_fts(entries_fts, rowid, title, content) VALUES('delete', old.id, old.title, old.content);
        END;
        CREATE TRIGGER IF NOT EXISTS entries_au AFTER UPDATE ON entries BEGIN
            INSERT INTO entries_fts(entries_fts, rowid, title, content) VALUES('delete', old.id, old.title, old.content);
            INSERT INTO entries_fts(rowid, title, content) VALUES (new.id, new.title, new.content);
        END;
        """
    )
    if vec_ok:
        conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS entries_vec_local USING vec0(entry_id INTEGER PRIMARY KEY, embedding float[{DIM}])")
        conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS entries_vec_ai USING vec0(entry_id INTEGER PRIMARY KEY, embedding float[{DIM}])")
    conn.commit()


def index_entry(
    uid: int,
    kind: str,
    content: str,
    *,
    title: str = "",
    meta: dict[str, Any] | None = None,
    valid_from: str = "",
    valid_until: str = "",
    ai_embedding: list[float] | None = None,
    source_session: str = "user",
) -> int | None:
    """Проиндексировать фрагмент в вечный мозг (с Session-Kind Gating и маскировкой секретов)."""
    # Session-Kind Gating (OpenClaw): служебные кроны/пульсы не засоряют память
    if source_session in {"cron", "heartbeat", "system_noise"}:
        return None
    clean_content = " ".join(_mask(str(content or "")).split())[:3500]
    clean_title = " ".join(_mask(str(title or "")).split())[:180]
    if len(clean_content) < 12:
        return None

    opened = _connect()
    if opened is None:
        return None
    conn, vec_ok = opened
    try:
        now = datetime.now(_TZ_DEFAULT)
        v_from = (valid_from or now.strftime("%Y-%m-%d"))[:10]
        v_until = str(valid_until or "")[:10]
        chash = hashlib.sha256(f"{kind}|{clean_title.lower()}|{clean_content.lower()}".encode("utf-8")).hexdigest()[:24]
        meta_s = json.dumps(meta or {}, ensure_ascii=False)[:600]

        row = conn.execute("SELECT id FROM entries WHERE uid=? AND content_hash=?", (int(uid), chash)).fetchone()
        if row:
            entry_id = int(row["id"])
            if v_until:
                conn.execute("UPDATE entries SET valid_until=? WHERE id=?", (v_until, entry_id))
        else:
            cur = conn.execute(
                "INSERT INTO entries(uid, kind, title, content, meta_json, valid_from, valid_until, content_hash, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (int(uid), str(kind)[:24], clean_title, clean_content, meta_s, v_from, v_until, chash, now.isoformat(timespec="seconds")),
            )
            entry_id = int(cur.lastrowid)

        if vec_ok:
            lvec = local_embed(f"{clean_title} {clean_content}")
            conn.execute("INSERT OR REPLACE INTO entries_vec_local(entry_id, embedding) VALUES (?, ?)", (entry_id, _pack_vec(lvec)))
            if ai_embedding and len(ai_embedding) == DIM:
                conn.execute("INSERT OR REPLACE INTO entries_vec_ai(entry_id, embedding) VALUES (?, ?)", (entry_id, _pack_vec(ai_embedding)))
        conn.commit()
        return entry_id
    except Exception:
        logger.debug("jarvis_brain: index_entry failed", exc_info=True)
        return None
    finally:
        conn.close()


def mark_superseded(uid: int, fragment: str, *, until: str = "") -> int:
    """Graphiti-стиль: пометить устаревший факт датой окончания актуальности (не удаляя историю).
    Сравнение идёт в Python через casefold(), т.к. SQLite lower() не работает для кириллицы."""
    frag = str(fragment or "").strip().casefold()
    if len(frag) < 3:
        return 0
    opened = _connect()
    if opened is None:
        return 0
    conn, _ = opened
    try:
        end_date = (until or datetime.now(_TZ_DEFAULT).strftime("%Y-%m-%d"))[:10]
        rows = conn.execute("SELECT id, content FROM entries WHERE uid=? AND valid_until=''", (int(uid),)).fetchall()
        ids = [int(r["id"]) for r in rows if frag in str(r["content"] or "").casefold()]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        conn.execute(f"UPDATE entries SET valid_until=? WHERE id IN ({placeholders})", [end_date, *ids])
        conn.commit()
        return len(ids)
    finally:
        conn.close()


def _fts_query(raw: str) -> str:
    tokens = [t for t in _TOKEN_RE.findall(str(raw or "").casefold().replace("ё", "е")) if len(t) >= 2][:10]
    if not tokens:
        return ""
    # Prefix-match для длинных корней → ловит падежи (договор* найдёт договора/договору)
    parts = [f'"{t[:6]}"*' if len(t) >= 5 else f'"{t}"' for t in tokens]
    return " OR ".join(parts)


def search_sync(
    uid: int,
    query: str,
    *,
    kinds: list[str] | None = None,
    limit: int = 6,
    ai_query_embedding: list[float] | None = None,
    only_current: bool = False,
) -> list[dict[str, Any]]:
    """Гибридный поиск: FTS5 BM25 + sqlite-vec (локальный + AI) → Reciprocal Rank Fusion (RRF) + бонус актуальности."""
    q = str(query or "").strip()
    if not q:
        return []
    opened = _connect()
    if opened is None:
        return []
    conn, vec_ok = opened
    try:
        k_filter = {str(k) for k in (kinds or []) if k}
        rrf_scores: dict[int, float] = {}
        k_const = 60.0

        # 1) FTS5 BM25
        fts_q = _fts_query(q)
        if fts_q:
            try:
                rows = conn.execute(
                    "SELECT e.id, bm25(entries_fts) AS rank_score "
                    "FROM entries_fts JOIN entries e ON e.id = entries_fts.rowid "
                    "WHERE entries_fts MATCH ? AND e.uid = ? "
                    "ORDER BY rank_score LIMIT 24",
                    (fts_q, int(uid)),
                ).fetchall()
                for rank, r in enumerate(rows, 1):
                    eid = int(r["id"])
                    rrf_scores[eid] = rrf_scores.get(eid, 0.0) + 1.3 / (k_const + rank)
            except sqlite3.OperationalError:
                pass

        # 2) sqlite-vec локальный мультиязычный вектор (всегда доступен)
        if vec_ok:
            lvec_bytes = _pack_vec(local_embed(q))
            try:
                vrows = conn.execute(
                    "SELECT v.entry_id, v.distance "
                    "FROM entries_vec_local v JOIN entries e ON e.id = v.entry_id "
                    "WHERE v.embedding MATCH ? AND k = 24 AND e.uid = ? "
                    "ORDER BY v.distance",
                    (lvec_bytes, int(uid)),
                ).fetchall()
                for rank, r in enumerate(vrows, 1):
                    if float(r["distance"]) < 1.38:
                        eid = int(r["entry_id"])
                        rrf_scores[eid] = rrf_scores.get(eid, 0.0) + 1.0 / (k_const + rank)
            except sqlite3.OperationalError:
                pass

            # 3) sqlite-vec AI-эмбеддинг (если есть)
            if ai_query_embedding and len(ai_query_embedding) == DIM:
                try:
                    arows = conn.execute(
                        "SELECT v.entry_id, v.distance "
                        "FROM entries_vec_ai v JOIN entries e ON e.id = v.entry_id "
                        "WHERE v.embedding MATCH ? AND k = 24 AND e.uid = ? "
                        "ORDER BY v.distance",
                        (_pack_vec(ai_query_embedding), int(uid)),
                    ).fetchall()
                    for rank, r in enumerate(arows, 1):
                        eid = int(r["entry_id"])
                        rrf_scores[eid] = rrf_scores.get(eid, 0.0) + 1.5 / (k_const + rank)
                except sqlite3.OperationalError:
                    pass

        if not rrf_scores:
            return []

        placeholders = ",".join("?" for _ in rrf_scores)
        fetched = conn.execute(
            f"SELECT id, kind, title, content, meta_json, valid_from, valid_until, created_at "
            f"FROM entries WHERE uid = ? AND id IN ({placeholders})",
            [int(uid), *rrf_scores.keys()],
        ).fetchall()

        results: list[dict[str, Any]] = []
        for r in fetched:
            if k_filter and r["kind"] not in k_filter:
                continue
            if only_current and r["valid_until"]:
                continue
            score = rrf_scores.get(int(r["id"]), 0.0)
            # Небольшой бонус активным (не устаревшим) записям
            if not r["valid_until"]:
                score *= 1.15
            results.append({
                "id": int(r["id"]),
                "kind": r["kind"],
                "title": r["title"],
                "content": r["content"],
                "valid_from": r["valid_from"],
                "valid_until": r["valid_until"],
                "created_at": r["created_at"],
                "score": round(score, 5),
            })
        results.sort(key=lambda x: (-x["score"], x["created_at"]), reverse=False)
        return results[: max(1, min(limit, 15))]
    finally:
        conn.close()


async def search(
    uid: int,
    query: str,
    *,
    kinds: list[str] | None = None,
    limit: int = 6,
    use_ai_embed: bool = True,
    only_current: bool = False,
) -> list[dict[str, Any]]:
    ai_vec: list[float] | None = None
    if use_ai_embed:
        try:
            from .context import ai

            ai_vec = await asyncio.wait_for(ai.embed(query, dim=DIM), timeout=1.8)
        except Exception:
            ai_vec = None
    return search_sync(uid, query, kinds=kinds, limit=limit, ai_query_embedding=ai_vec, only_current=only_current)


def schedule_index(uid: int, kind: str, content: str, *, title: str = "", meta: dict[str, Any] | None = None) -> None:
    """Асинхронная индексация (с опциональным AI-эмбеддингом) без задержки ответа пользователю."""
    if not content or len(str(content).strip()) < 12:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        index_entry(uid, kind, content, title=title, meta=meta)
        return

    async def _run() -> None:
        ai_vec: list[float] | None = None
        try:
            from .context import ai

            ai_vec = await asyncio.wait_for(ai.embed(f"{title} {content}"[:1500], dim=DIM), timeout=3.0)
        except Exception:
            ai_vec = None
        index_entry(uid, kind, content, title=title, meta=meta, ai_embedding=ai_vec)

    task = loop.create_task(_run(), name=f"brain-idx-{uid}")
    _BG_INDEX_TASKS.add(task)
    task.add_done_callback(_BG_INDEX_TASKS.discard)


def stats(uid: int) -> dict[str, Any]:
    opened = _connect()
    if opened is None:
        return {"total": 0, "vec_enabled": False, "by_kind": {}}
    conn, vec_ok = opened
    try:
        rows = conn.execute("SELECT kind, COUNT(*) AS cnt FROM entries WHERE uid=? GROUP BY kind", (int(uid),)).fetchall()
        by_kind = {str(r["kind"]): int(r["cnt"]) for r in rows}
        return {"total": sum(by_kind.values()), "vec_enabled": vec_ok, "by_kind": by_kind}
    finally:
        conn.close()


def should_auto_recall(text: str) -> bool:
    return len(str(text or "").strip()) >= 10 and bool(_RECALL_HINT_RE.search(str(text or "")))


def recall_prompt_block(uid: int, query: str, *, limit: int = 3) -> str:
    """Компактный блок найденных фрагментов из вечного мозга, если пользователь ссылается на прошлое/документы."""
    if not should_auto_recall(query):
        return ""
    hits = search_sync(uid, query, limit=limit)
    if not hits:
        return ""
    lines = []
    for h in hits:
        tag = f"[{h['kind']} · {h['valid_from']}]"
        head = f"{h['title']}: " if h.get("title") else ""
        lines.append(f"• {tag} {head}{h['content'][:220]}")
    return "ИЗ ВЕЧНОЙ ПАМЯТИ И ДОКУМЕНТОВ (найдено по запросу):\n" + "\n".join(lines)


# ------------------------------------------------------------------ initial backfill
async def seed_brain_from_supabase(profile) -> dict[str, Any]:  # noqa: ANN001
    """Одноразовая индексация существующих заметок, фактов памяти, целей и недавних реплик в jarvis_brain.db."""
    from . import agent_tools_extra as extra

    uid = profile.telegram_id
    notes, goals, mem = await asyncio.gather(
        services.notes(uid),
        services.goals(uid),
        services.user_memory(uid),
        return_exceptions=True,
    )
    added = 0
    if isinstance(mem, dict):
        for fact in extra.parse_facts(mem.get("facts") or ""):
            if index_entry(uid, "fact", fact, title="Личное досье"):
                added += 1
        for line in str(mem.get("recent") or "").splitlines():
            if len(line.strip()) >= 15 and index_entry(uid, "exchange", line.strip(), title="Диалог"):
                added += 1
    if isinstance(notes, list):
        for n in notes[:100]:
            txt = str(n.get("text") or "").strip()
            v_from = str(n.get("created_at") or "")[:10]
            if txt and index_entry(uid, "note", txt, title="Заметка", valid_from=v_from):
                added += 1
    if isinstance(goals, list):
        for g in goals[:40]:
            txt = f"Цель: {g.get('title')} (тип={g.get('kind')}, цель={g.get('target_value')})"
            if index_entry(uid, "fact", txt, title="Цель"):
                added += 1
    return {"ok": True, "indexed": added, "stats": stats(uid)}


# ------------------------------------------------------------------ nightly Dream consolidation (HKUDS/nanobot)
def _dream_state_path(uid: int) -> Path | None:
    base = _data_dir()
    return base / f"dream_state_{int(uid)}.json" if base is not None else None


def last_dream_date(uid: int) -> str:
    p = _dream_state_path(uid)
    if p is None or not p.exists():
        return ""
    try:
        return str(json.loads(p.read_text(encoding="utf-8")).get("last_date") or "")
    except Exception:
        return ""


def _mark_dream_done(uid: int, day_iso: str, summary: str) -> None:
    p = _dream_state_path(uid)
    if p is not None:
        try:
            p.write_text(json.dumps({"last_date": day_iso, "summary": summary[:300]}, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    base = _data_dir()
    if base is not None and summary:
        hist = base / f"HISTORY_{int(uid)}.md"
        try:
            with hist.open("a", encoding="utf-8") as fh:
                fh.write(f"\n## {day_iso}\n{summary.strip()}\n")
        except OSError:
            pass


def _recent_day_entries(uid: int, since_date: str) -> list[dict[str, Any]]:
    opened = _connect()
    if opened is None:
        return []
    conn, _ = opened
    try:
        rows = conn.execute(
            "SELECT kind, title, content, created_at FROM entries "
            "WHERE uid=? AND valid_from >= ? AND kind IN ('exchange','note','doc','url') "
            "ORDER BY id DESC LIMIT 40",
            (int(uid), since_date[:10]),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


async def run_dream_cycle(profile, *, force: bool = False) -> dict[str, Any]:  # noqa: ANN001
    """Ночной «Dream»-цикл (03:30): консолидация дневных диалогов, документов, открытых хвостов и miss_log."""
    from . import agent_tools_extra as extra
    from .ai import extract_json, smart_model
    from .context import ai, db

    uid = profile.telegram_id
    today_iso = profile.today.isoformat()
    if not force and last_dream_date(uid) == today_iso:
        return {"skipped": "already_ran_today"}

    yesterday_iso = (profile.today - timedelta(days=1)).isoformat()
    day_items = _recent_day_entries(uid, yesterday_iso)
    open_loops = jarvis_memory.load_loops(uid, only_open=True)
    misses = jarvis_memory.recent_misses(uid, limit=8)
    mem = await services.user_memory(uid) if db.available("user_memory") else {}
    current_facts = extra.parse_facts(mem.get("facts") or "")

    if not day_items and not misses and not open_loops:
        _mark_dream_done(uid, today_iso, "")
        return {"skipped": "quiet_day"}

    sections: list[str] = []
    if day_items:
        sections.append("СОБЫТИЯ И ДИАЛОГИ ЗА ПОСЛЕДНИЕ СУТКИ:\n" + "\n".join(
            f"- [{r['kind']}] {r['title']}: {r['content'][:220]}" for r in day_items[:25]
        ))
    if current_facts:
        sections.append("ТЕКУЩЕЕ ДОСЬЕ:\n" + "\n".join(f"- {f}" for f in current_facts[-25:]))
    if open_loops:
        sections.append("ОТКРЫТЫЕ ХВОСТЫ:\n" + "\n".join(f"- [{l['id']}] {l['text']}" for l in open_loops))
    if misses:
        sections.append("ПОПРАВКИ И ОТМЕНЫ ПОЛЬЗОВАТЕЛЯ (чему научиться):\n" + "\n".join(
            f"- ({m['kind']}) {m.get('user', '')} | {m.get('note', '')}" for m in misses
        ))

    prompt = (
        "Ты — ночной модуль консолидации памяти («Dream») ассистента JES. Проанализируй сутки пользователя и:\n"
        "1) сделай короткую дневниковую запись (3–5 буллетов) для вечного архива HISTORY.md;\n"
        "2) выдели ТОЛЬКО новые устойчивые факты о пользователе (facts_add) или устаревшие (facts_forget);\n"
        "3) закрой открытые хвосты, которые явно решены (loops_close);\n"
        "4) если были поправки/отмены — сформулируй 0–1 короткое правило поведения (lesson, например «не путать трату и долг Uzum»).\n"
        "Ничего не выдумывай и не сохраняй пароли/секреты.\n"
        'Ответ СТРОГО JSON: {"journal":"...", "facts_add":[], "facts_forget":[], "loops_close":[], "lesson":""}\n\n'
        + "\n\n".join(sections)
    )

    try:
        raw = await ai.generate(
            [{"text": prompt}],
            model=smart_model(),
            temperature=0.1,
            json_mode=True,
            thinking_budget=256,
            max_tokens=1000,
        )
        data = extract_json(raw)
    except Exception as exc:
        logger.warning("jarvis_brain dream cycle failed: %s", exc)
        return {"ok": False, "error": str(exc)[:120]}

    if not isinstance(data, dict):
        return {"ok": False, "error": "bad_json"}

    journal = str(data.get("journal") or "").strip()
    add = [str(x).strip() for x in (data.get("facts_add") or []) if str(x or "").strip()][:6]
    forget = [str(x).strip() for x in (data.get("facts_forget") or []) if str(x or "").strip()][:5]
    loops_close = [str(x).strip() for x in (data.get("loops_close") or []) if str(x or "").strip()][:5]
    lesson = str(data.get("lesson") or "").strip()[:140]
    if lesson:
        add.append(f"Правило JES: {lesson}")

    if (add or forget) and db.available("user_memory"):
        merged = extra.merge_facts(current_facts, add, forget)
        if len(merged) >= extra.MEMORY_COMPACT_THRESHOLD:
            merged = await extra.compact_facts_llm(merged)
        await services.save_user_memory(uid, {"facts": "\n".join(merged)})
        for f in forget:
            mark_superseded(uid, f, until=today_iso)
        for f in add:
            index_entry(uid, "fact", f, title="Dream-факт", valid_from=today_iso)

    closed = sum(jarvis_memory.close_loop(uid, q) for q in loops_close)
    if journal:
        index_entry(uid, "dream", journal, title=f"Итоги {yesterday_iso}", valid_from=yesterday_iso)
    _mark_dream_done(uid, today_iso, journal)

    logger.info("jarvis_brain dream done uid=%s +%d/-%d facts, -%d loops", uid, len(add), len(forget), closed)
    return {"ok": True, "journal": journal, "facts_added": len(add), "facts_forgotten": len(forget), "loops_closed": closed}


__all__ = [
    "DIM", "db_path", "local_embed", "index_entry", "mark_superseded",
    "search_sync", "search", "schedule_index", "stats",
    "should_auto_recall", "recall_prompt_block",
    "seed_brain_from_supabase", "last_dream_date", "run_dream_cycle",
]
