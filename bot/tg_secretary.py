"""Telegram-секретарь поверх `tg_user` (строго только чтение + черновики ответов, без автоотправок).

Умеет:
- triage_inbox: сканирует только живые личные чаты и упоминания в группах (без каналов и ботов),
  раскладывает по срочности (🔴 Срочно / 🟡 По делу / ⚪ Потом) и готовит черновики ответов;
- chat_brief: поднимает переписку с конкретным человеком/темой, вытаскивает договорённости,
  суммы, сроки и неотвеченные вопросы + готовит черновик ответа в стиле владельца.
"""
from __future__ import annotations

import html
import logging
from typing import Any

from . import emoji as pe
from . import tg_user
from .ai import extract_json, fast_lite_model, smart_model
from .context import ai
from .profile import Profile

logger = logging.getLogger(__name__)


def _mask(text: str) -> str:
    try:
        from .secrets_guard import mask

        return mask(text)
    except Exception:
        return text


def _h(value: Any) -> str:
    return html.escape(str(value or ""), quote=False)


def _format_chat_digest(chats: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for idx, ch in enumerate(chats, 1):
        name = _mask(str(ch.get("chat") or "Чат"))
        kind = "группа" if ch.get("kind") == "group" else "личка"
        unread = ch.get("unread") or len(ch.get("messages") or [])
        lines.append(f"[{idx}] {name} ({kind}, непрочит: {unread}):")
        for m in (ch.get("messages") or [])[-4:]:
            sender = _mask(str(m.get("from") or ""))
            when = str(m.get("at") or "")
            txt = _mask(" ".join(str(m.get("text") or "").split()))[:200]
            if txt:
                lines.append(f"  - {when} {sender}: {txt}")
    return "\n".join(lines)


async def triage_inbox(profile: Profile, *, limit_chats: int = 12) -> dict[str, Any]:
    """Разбор непрочитанных личных сообщений и упоминаний (только чтение, без отметки прочитанным)."""
    if not tg_user.configured():
        return {"ok": False, "error": "Telegram-аккаунт владельца не подключён"}
    chats = await tg_user.attention(limit_chats=limit_chats, tz=profile.tz)
    mode = "attention"
    if not chats:
        chats = await tg_user.unread(limit_chats=min(limit_chats, 8), per_chat=3, tz=profile.tz)
        mode = "unread"
    if not chats:
        chats = await tg_user.latest(limit_chats=5, tz=profile.tz)
        mode = "latest"
    if not chats:
        return {"ok": True, "mode": mode, "items": [], "summary": "Непрочитанных личных сообщений нет."}

    digest_text = _format_chat_digest(chats)
    lang_name = "узбекском (латиница)" if profile.lang == "uz" else "русском"
    prompt = (
        "Ты — личный секретарь владельца. Перед тобой сводка его личных чатов и упоминаний в Telegram (каналы и боты уже отфильтрованы). "
        f"Оцени каждый чат и верни строго JSON на {lang_name} языке. Ничего не выдумывай.\n"
        'Формат: {"items":[{"chat":"имя","priority":"urgent|normal|low","summary":"1 короткая строка сути (до 110 знаков)",'
        '"needs_reply":true,"draft":"короткий вежливый черновик ответа (если нужен ответ, иначе пустая строка)"}]}\n'
        "Правила приоритета:\n"
        "- urgent: прямой срочный вопрос, деньги/заказ/договорённость, семья/руководство, ждёт ответа сегодня;\n"
        "- normal: рабочее или личное по делу, но не горит;\n"
        "- low: рассылка, стикер, короткое «ок/спасибо», не требует ответа.\n\n"
        + digest_text[:6000]
    )
    items: list[dict[str, Any]] = []
    try:
        raw = await ai.generate(
            [{"text": prompt}],
            model=fast_lite_model(),
            temperature=0.1,
            json_mode=True,
            thinking_budget=0,
            max_tokens=1400,
        )
        parsed = extract_json(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
            for it in parsed["items"][:12]:
                if not isinstance(it, dict) or not str(it.get("chat") or "").strip():
                    continue
                prio = str(it.get("priority") or "normal").lower()
                if prio not in {"urgent", "normal", "low"}:
                    prio = "normal"
                items.append({
                    "chat": str(it["chat"]).strip()[:60],
                    "priority": prio,
                    "summary": str(it.get("summary") or "").strip()[:160],
                    "needs_reply": bool(it.get("needs_reply")),
                    "draft": str(it.get("draft") or "").strip()[:240],
                })
    except Exception as exc:
        logger.warning("tg_secretary triage AI failed (%s) — fallback to raw list", exc)
        for ch in chats[:8]:
            last_txt = ((ch.get("messages") or [{}])[-1].get("text") or "")[:120]
            items.append({
                "chat": str(ch.get("chat") or "Чат"),
                "priority": "normal",
                "summary": _mask(last_txt) or "новое сообщение",
                "needs_reply": True,
                "draft": "",
            })

    order = {"urgent": 0, "normal": 1, "low": 2}
    items.sort(key=lambda x: order.get(x["priority"], 1))
    return {"ok": True, "mode": mode, "total_chats": len(chats), "items": items}


def render_inbox_rich(data: dict[str, Any], lang: str = "ru") -> str:
    """Сформировать красивую Rich-карточку Telegram-секретаря (без фото, 100% премиум-эмодзи)."""
    uz = lang == "uz"
    if not data.get("ok"):
        return pe.premiumize(f"<h1>📬 Telegram-секретарь</h1>\n<blockquote>⚠️ {_h(data.get('error') or 'Ошибка')}</blockquote>") or ""
    items = data.get("items") or []
    mode = data.get("mode") or "attention"
    title = "📬 Telegram-kotib" if uz else "📬 Telegram-секретарь"
    if not items:
        body = "Muhim o'qilmagan xabarlar yo'q — hammasi tinch." if uz else "Важных непрочитанных сообщений нет — всё чисто."
        return pe.premiumize(f"<h1>{title}</h1>\n<blockquote>✅ {body}</blockquote>") or ""

    urgent = [i for i in items if i["priority"] == "urgent"]
    normal = [i for i in items if i["priority"] == "normal"]
    low = [i for i in items if i["priority"] == "low"]

    sub = (
        ("So'nggi shaxsiy chatlar (o'qilmagan yo'q)" if uz else "Непрочитанных нет — последние личные чаты")
        if mode == "latest"
        else (f"Jami {len(items)} chat · shoshilinch: {len(urgent)}" if uz else f"Всего чатов: {len(items)} · срочных: {len(urgent)}")
    )
    blocks = [f"<h1>{title}</h1>", f"<p><i>{_h(sub)}</i></p>"]

    def _add_group(icon: str, head_ru: str, head_uz: str, group: list[dict[str, Any]]) -> None:
        if not group:
            return
        blocks.append(f"<h3>{icon} {head_uz if uz else head_ru}</h3>")
        lines = []
        for it in group[:6]:
            line = f"<b>{_h(it['chat'])}</b> — {_h(it['summary'])}"
            if it.get("draft"):
                line += f"<br><i>✍️ {_h(it['draft'])}</i>"
            lines.append(line)
        blocks.append("<blockquote>" + "<br><br>".join(lines) + "</blockquote>")

    _add_group("🔴", "Срочно / ждут ответа", "Shoshilinch / javob kutmoqda", urgent)
    _add_group("🟡", "По делу", "Ish yuzasidan", normal)
    _add_group("⚪", "Можно потом", "Keyinroq", low[:4])

    res = "\n".join(blocks)
    return pe.premiumize(res) or res


async def chat_brief(
    profile: Profile,
    person_or_query: str,
    *,
    limit: int = 25,
    make_draft: bool = True,
) -> dict[str, Any]:
    """Поднять контекст переписки с человеком или по теме: договорённости, суммы, даты и черновик ответа."""
    if not tg_user.configured():
        return {"ok": False, "error": "Telegram-аккаунт владельца не подключён"}
    query = str(person_or_query or "").strip()
    if not query:
        return {"ok": False, "error": "укажи имя человека или тему поиска"}

    found = await tg_user.find_chat([query])
    chat = found.get("match")
    msgs: list[dict[str, Any]] = []
    source_label = query
    if chat is not None:
        source_label = str(chat.get("name") or query)
        msgs = await tg_user.recent(chat, limit=max(5, min(limit, 40)), tz=profile.tz)
    else:
        msgs = await tg_user.search(query, limit=min(limit, 15), tz=profile.tz)

    if not msgs:
        return {"ok": False, "error": f"переписка по запросу «{query}» не найдена"}

    transcript = "\n".join(
        f"{m.get('at', '')} | {'Я' if m.get('out') else _mask(str(m.get('from') or source_label))}: "
        f"{_mask(' '.join(str(m.get('text') or '').split()))[:260]}"
        for m in msgs if str(m.get("text") or "").strip()
    )
    if not transcript.strip():
        return {"ok": False, "error": f"в последних сообщениях с «{source_label}» нет текста"}

    lang_name = "узбекском (латиница)" if profile.lang == "uz" else "русском"
    prompt = (
        f"Ты — личный секретарь владельца. Проанализируй переписку с «{source_label}» и сделай чёткую выжимку на {lang_name} языке. "
        "Опирайся строго на текст переписки, не выдумывай суммы или даты.\n"
        'Верни строго JSON: {"summary":"суть переписки (2–3 предложения)","agreements":["договорённость/сумма/срок"],'
        '"open_questions":["что осталось без ответа"],"draft":"короткий естественный черновик ответа от имени владельца (если уместно, иначе пустая строка)"}'
        + ("" if make_draft else "\nПоле draft оставь пустым.")
        + f"\n\nПЕРЕПИСКА:\n{transcript[-7000:]}"
    )
    try:
        raw = await ai.generate(
            [{"text": prompt}],
            model=smart_model(),
            temperature=0.1,
            json_mode=True,
            thinking_budget=256,
            max_tokens=1200,
        )
        parsed = extract_json(raw)
        if isinstance(parsed, dict):
            return {
                "ok": True,
                "chat": source_label,
                "messages_analyzed": len(msgs),
                "summary": str(parsed.get("summary") or "").strip(),
                "agreements": [str(x).strip() for x in (parsed.get("agreements") or []) if str(x or "").strip()][:8],
                "open_questions": [str(x).strip() for x in (parsed.get("open_questions") or []) if str(x or "").strip()][:6],
                "draft": str(parsed.get("draft") or "").strip()[:256],
                "note": "ТОЛЬКО ЧТЕНИЕ: сообщение НЕ отправлено. Если владелец попросит отправить — сначала уточни/подтверди.",
            }
    except Exception as exc:
        logger.warning("tg_secretary chat_brief AI failed: %s", exc)
    return {
        "ok": True,
        "chat": source_label,
        "messages_analyzed": len(msgs),
        "recent_excerpt": transcript[-1500:],
    }


__all__ = ["triage_inbox", "render_inbox_rich", "chat_brief"]
