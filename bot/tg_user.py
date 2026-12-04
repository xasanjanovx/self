"""Telegram от имени владельца (его личный аккаунт) — для голосового JES на телефоне.

Бот и аккаунт-помощник «JES» не могут писать маме от лица пользователя, поэтому здесь
отдельный Telethon-клиент под его собственным аккаунтом: найти чат, отправить сообщение,
прочитать непрочитанное.

Вход — из приложения на телефоне (номер → код из Telegram → облачный пароль, если есть):
см. login_start / login_finish. Сессия хранится в DATA_DIR/tg_user.session (том docker-compose,
переживает пересборку) или задаётся переменной TG_USER_SESSION. API id/hash — TG_USER_API_ID /
TG_USER_API_HASH, по умолчанию те же, что у аккаунта-помощника (TG_CALLER_API_ID / _HASH).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from . import names

logger = logging.getLogger(__name__)

DIALOGS_TTL = 300.0

_client: Any = None
_me: Any = None
_lock = asyncio.Lock()
_login: dict[str, Any] = {}
_dialogs: tuple[float, list[dict[str, Any]]] = (0.0, [])
_contacts: tuple[float, list[dict[str, Any]]] = (0.0, [])


def data_dir() -> Path:
    path = Path(os.getenv("DATA_DIR") or "/app/data")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _session_file() -> Path:
    return data_dir() / "tg_user.session"


def _creds() -> tuple[int, str] | None:
    api_id = os.getenv("TG_USER_API_ID") or os.getenv("TG_CALLER_API_ID")
    api_hash = os.getenv("TG_USER_API_HASH") or os.getenv("TG_CALLER_API_HASH")
    if not api_id or not api_hash:
        return None
    try:
        return int(api_id), api_hash.strip()
    except ValueError:
        return None


def _saved_session() -> str:
    try:
        text = _session_file().read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return text or (os.getenv("TG_USER_SESSION") or "").strip()


def configured() -> bool:
    return _creds() is not None and bool(_saved_session())


def _new_client(session: str = "") -> Any:
    from telethon import TelegramClient  # type: ignore
    from telethon.sessions import StringSession  # type: ignore

    creds = _creds()
    if creds is None:
        raise RuntimeError("нет TG_CALLER_API_ID / TG_CALLER_API_HASH")
    kwargs: dict[str, Any] = {"device_model": "Jarvis Phone", "app_version": "1.0"}
    try:
        return TelegramClient(StringSession(session), creds[0], creds[1], receive_updates=False, **kwargs)
    except TypeError:  # старый Telethon без receive_updates
        return TelegramClient(StringSession(session), creds[0], creds[1], **kwargs)


def display_name(entity: Any) -> str:
    """Имя чата или человека. 09.10: «шрифтовые» буквы (𝑀𝑎𝑠ℎ𝑥𝑢𝑟𝑏𝑒𝑘) и значки — в обычный текст: голос иначе читает набор знаков."""
    title = getattr(entity, "title", None)
    if title:
        return names.plain(title) or str(title)
    parts = [getattr(entity, "first_name", None) or "", getattr(entity, "last_name", None) or ""]
    name = names.plain(" ".join(p for p in parts if p).strip())
    return name or (getattr(entity, "username", None) or "") or str(getattr(entity, "id", ""))


async def client() -> Any | None:
    """Подключённый и авторизованный клиент владельца или None (не вошёл / сессия отозвана)."""
    global _client, _me
    if _client is not None and _client.is_connected():
        return _client
    if not configured():
        return None
    async with _lock:
        if _client is not None and _client.is_connected():
            return _client
        c = _new_client(_saved_session())
        await c.connect()
        if not await c.is_user_authorized():
            await c.disconnect()
            logger.warning("tg_user: session is not authorized any more")
            return None
        _client, _me = c, await c.get_me()
        logger.info("tg_user connected as %s (id=%s)", display_name(_me), getattr(_me, "id", None))
        return _client


async def edit_post(channel: str, message_id: int, html: str) -> dict[str, Any]:
    """Править подпись/текст поста в канале от имени владельца (07.10: бот не может поставить премиум-эмодзи в канал — Telegram их там
    отбрасывает, а Premium-аккаунт владельца может). html — как у бота (<tg-emoji emoji-id>, <b>, <blockquote>, <a href>); медиа поста
    не трогаем. → {"ok": True} или {"ok": False, "error": not_connected | not_premium | <ошибка>}."""
    c = await client()
    if c is None:
        return {"ok": False, "error": "not_connected"}
    if not getattr(_me, "premium", False):
        return {"ok": False, "error": "not_premium"}
    try:
        entity = await c.get_entity(channel)
        await c.edit_message(entity, int(message_id), html, parse_mode="html", link_preview=False)
    except Exception as exc:
        name = type(exc).__name__
        if name == "MessageNotModifiedError":
            return {"ok": True}
        logger.warning("tg_user: правка поста %s/%s не вышла: %s: %s", channel, message_id, name, exc)
        return {"ok": False, "error": f"{name}: {str(exc)[:100]}"}
    return {"ok": True}


async def edit_rich_post(channel: str, message_id: int, rich_html: str) -> dict[str, Any]:
    """Обновить Rich-пост в канале от имени Premium-аккаунта владельца, чтобы Telegram сохранил все
    `<tg-emoji>` (включая премиум-иконки внутри `<tg-button-row>`). Баннер (`PageBlockPhoto` / `banner`)
    подхватывается прямо из уже отправленного сообщения без повторной загрузки."""
    c = await client()
    if c is None:
        return {"ok": False, "error": "not_connected"}
    if not getattr(_me, "premium", False):
        return {"ok": False, "error": "not_premium"}
    try:
        from telethon.tl import functions, types  # type: ignore

        entity = await c.get_entity(channel)
        msg = await c.get_messages(entity, ids=int(message_id))
        if msg is None:
            await asyncio.sleep(0.5)
            msg = await c.get_messages(entity, ids=int(message_id))
        files: list[Any] = []
        rm = getattr(msg, "rich_message", None) if msg is not None else None
        photos = list(getattr(rm, "photos", None) or []) if rm is not None else []
        if photos:
            p = photos[0]
            inp_photo = types.InputPhoto(id=p.id, access_hash=p.access_hash, file_reference=p.file_reference)
            files.append(types.InputRichFilePhoto(id="banner", photo=inp_photo))
        await c(functions.messages.EditMessageRequest(
            peer=entity,
            id=int(message_id),
            rich_message=types.InputRichMessageHTML(html=rich_html, files=files or None),
        ))
    except Exception as exc:
        name = type(exc).__name__
        if name == "MessageNotModifiedError":
            return {"ok": True}
        logger.warning("tg_user: Rich-правка поста %s/%s не вышла: %s: %s", channel, message_id, name, exc)
        return {"ok": False, "error": f"{name}: {str(exc)[:100]}"}
    return {"ok": True}


async def status() -> dict[str, Any]:
    if _creds() is None:
        return {"connected": False, "reason": "no_api_credentials"}
    if not configured():
        return {"connected": False, "pending_login": bool(_login)}
    try:
        c = await client()
    except Exception as exc:
        logger.warning("tg_user status failed", exc_info=True)
        return {"connected": False, "error": f"{type(exc).__name__}: {exc}"}
    if c is None:
        return {"connected": False, "reason": "session_revoked"}
    return {"connected": True, "name": display_name(_me), "username": getattr(_me, "username", None)}


# ------------------------------------------------------------------ login (из приложения)
async def login_start(phone: str) -> dict[str, Any]:
    phone = "+" + "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(phone) < 8:
        return {"error": "Неверный номер"}
    await login_cancel()
    c = _new_client()
    await c.connect()
    sent = await c.send_code_request(phone)
    _login.update({"client": c, "phone": phone, "hash": sent.phone_code_hash, "at": time.monotonic()})
    logger.info("tg_user: login code requested (%s)", type(sent.type).__name__)
    return {"status": "code_sent"}


async def login_finish(code: str | None = None, password: str | None = None) -> dict[str, Any]:
    from telethon.errors import (PasswordHashInvalidError, PhoneCodeExpiredError,  # type: ignore
                                 PhoneCodeInvalidError, SessionPasswordNeededError)

    c = _login.get("client")
    if c is None or time.monotonic() - float(_login.get("at") or 0) > 600:
        await login_cancel()
        return {"error": "Вход устарел — начни заново с номера"}
    try:
        if password:
            await c.sign_in(password=password)
        else:
            digits = "".join(ch for ch in str(code or "") if ch.isdigit())
            if not digits:
                return {"error": "Введи код из Telegram"}
            await c.sign_in(_login["phone"], digits, phone_code_hash=_login["hash"])
    except SessionPasswordNeededError:
        return {"status": "password_needed"}
    except PhoneCodeInvalidError:
        return {"error": "Код неверный"}
    except PhoneCodeExpiredError:
        await login_cancel()
        return {"error": "Код устарел — запроси новый"}
    except PasswordHashInvalidError:
        return {"status": "password_needed", "error": "Пароль неверный"}
    session = c.session.save()
    _session_file().write_text(session, encoding="utf-8")
    try:
        os.chmod(_session_file(), 0o600)
    except OSError:
        pass
    me = await c.get_me()
    await c.disconnect()
    _login.clear()
    await _drop_client()
    logger.info("tg_user: logged in as %s", display_name(me))
    return {"status": "ok", "name": display_name(me)}


async def login_cancel() -> None:
    c = _login.get("client")
    _login.clear()
    if c is not None:
        try:
            await c.disconnect()
        except Exception:
            pass


async def logout() -> dict[str, Any]:
    c = await client()
    if c is not None:
        try:
            await c.log_out()
        except Exception:
            logger.warning("tg_user log_out failed", exc_info=True)
    _session_file().unlink(missing_ok=True)
    await _drop_client()
    return {"status": "logged_out"}


async def _drop_client() -> None:
    global _client, _me, _dialogs, _contacts
    c, _client, _me, _dialogs = _client, None, None, (0.0, [])
    _contacts = (0.0, [])
    if c is not None:
        try:
            await c.disconnect()
        except Exception:
            pass


async def stop() -> None:
    await login_cancel()
    await _drop_client()


# ------------------------------------------------------------------ chats
async def dialogs(*, fresh: bool = False) -> list[dict[str, Any]]:
    """Личные чаты и группы владельца (без каналов): id, имя, username, непрочитанные."""
    global _dialogs
    stamp, cached = _dialogs
    if cached and not fresh and time.monotonic() - stamp < DIALOGS_TTL:
        return cached
    c = await client()
    if c is None:
        return []
    out: list[dict[str, Any]] = []
    async for d in c.iter_dialogs(limit=None):
        if d.is_channel and not d.is_group:
            continue
        entity = d.entity
        if getattr(entity, "bot", False) or getattr(entity, "is_self", False) or getattr(entity, "deleted", False):
            continue
        out.append({
            "id": d.id,
            "name": display_name(entity),
            "username": getattr(entity, "username", None) or "",
            "kind": "group" if d.is_group else "user",
            "unread": int(d.unread_count or 0),
            "mentions": int(getattr(d.dialog, "unread_mentions_count", 0) or 0),
            "muted": bool(getattr(getattr(d.dialog, "notify_settings", None), "mute_until", None)),
            "_peer": d.input_entity,
            "_last_date": getattr(d, "date", None),
        })
    _dialogs = (time.monotonic(), out)
    return out


async def _fetch_contacts(c: Any) -> list[Any]:
    from telethon.tl.functions.contacts import GetContactsRequest

    return list((await c(GetContactsRequest(hash=0))).users)


def _person(entity: Any) -> dict[str, Any] | None:
    if any(getattr(entity, flag, False) for flag in ("bot", "is_self", "deleted", "broadcast")):
        return None
    return {"id": entity.id, "name": display_name(entity),
            "username": getattr(entity, "username", None) or "", "phone": getattr(entity, "phone", None) or "",
            "kind": "group" if getattr(entity, "title", None) else "user", "unread": 0, "muted": False, "_peer": entity}


async def contacts(*, fresh: bool = False) -> list[dict[str, Any]]:
    """Contacts of the Telegram account, including people without a recent chat."""
    global _contacts
    stamp, cached = _contacts
    if stamp and not fresh and time.monotonic() - stamp < DIALOGS_TTL:
        return cached
    c = await client()
    if c is None:
        return []
    people = [person for entity in await _fetch_contacts(c) if (person := _person(entity)) is not None]
    _contacts = (time.monotonic(), people)
    return people


def _phone_digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


async def contact_by_phone(numbers: list[str]) -> dict[str, Any]:
    """Exact complete-number match; never imports or changes Telegram contacts."""
    wanted = {_phone_digits(n) for n in numbers if len(_phone_digits(n)) >= 7}
    found = [p for p in await contacts() if _phone_digits(p.get("phone")) in wanted]
    return {"match": found[0], "clear": True} if len(found) == 1 else {}


def public(chat: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in chat.items() if not k.startswith("_")}


# «Избранное» (Saved Messages) — чат с самим собой: в dialogs() его нет, поэтому «прочитай избранное», «напиши себе» раньше не находили чат
_SELF_NORMS = {names.norm(w) for w in (
    "избранное", "избранные", "избранном", "избранный", "в избранное", "из избранного", "сохранённые", "сохраненные", "сохранённое",
    "saved messages", "saved", "себе", "самому себе", "saqlangan xabarlar", "saqlangan", "saqlanganlar", "ozimga", "o'zimga", "sevimlilar")}


def is_self_query(queries: list[Any]) -> bool:
    return any(names.norm(q) in _SELF_NORMS for q in queries if q)


def _self_chat() -> dict[str, Any]:
    return {"id": int(getattr(_me, "id", 0) or 0), "name": "Избранное", "username": "", "kind": "user", "unread": 0, "muted": False, "_peer": "me"}


def _peer(chat: dict[str, Any]) -> Any:
    me_id = getattr(_me, "id", None)
    if chat.get("_peer"):
        return chat["_peer"]
    return "me" if me_id and chat.get("id") == me_id else chat["id"]


async def find_chat(queries: list[str], alias: str | None = None) -> dict[str, Any]:
    """{"match": чат} | {} — лучший чат сразу, без «кому именно?»: сначала люди, недавние переписки чуть выше."""
    if is_self_query(queries):
        return {"match": _self_chat()} if await client() is not None else {}
    # Explicit Telegram handles can address a user with no existing conversation.
    for query in queries:
        handle = re.fullmatch(r"(?:@|https?://t\.me/)([A-Za-z][A-Za-z0-9_]{3,31})/?", str(query or "").strip())
        if handle:
            c = await client()
            if c is None:
                return {}
            try:
                person = _person(await c.get_entity("@" + handle.group(1)))
            except ValueError:
                return {}
            return {"match": person, "clear": True} if person is not None else {}
    chats = await dialogs()
    people = [c for c in chats if c["kind"] == "user"]
    recent = {names.norm(c.get("name")): 0.03 for c in chats[:10]}
    found = names.pick(queries, people, name_keys=("name", "username"), boosts=recent, alias=alias)
    if not found.get("clear"):
        try:
            saved = await contacts()
            all_people = {p["id"]: p for p in saved}
            all_people.update({p["id"]: p for p in people})
            # Preserve phone numbers when a Telegram contact also has a dialog.
            for p in saved:
                all_people[p["id"]] = {**all_people[p["id"]], "phone": p.get("phone", "")}
            found = names.pick(queries, list(all_people.values()), name_keys=("name", "username", "phone"), boosts=recent, alias=alias) or found
        except Exception:
            logger.warning("tg_user contact lookup failed", exc_info=True)
    if not found:
        found = names.pick(queries, chats, name_keys=("name", "username"), boosts=recent, alias=alias)
    return found


async def latest_incoming(limit: int = 1, tz: Any = None) -> dict[str, Any]:
    """Newest incoming personal messages; pinned dialogs do not define chronology."""
    from datetime import datetime, timezone

    c = await client()
    if c is None:
        return {"error": "Telegram не подключён"}
    limit = max(1, min(limit, 15))
    chats = [p for p in await dialogs(fresh=True) if p["kind"] == "user"]
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    chats.sort(key=lambda p: p.get("_last_date") or oldest, reverse=True)
    candidates: list[tuple[Any, dict[str, Any]]] = []
    complete = True
    for chat in chats:
        last_date = chat.get("_last_date")
        if len(candidates) >= limit and last_date is not None and last_date <= candidates[limit - 1][0]:
            break
        scanned = 0
        selected = 0
        try:
            async for msg in c.iter_messages(_peer(chat), limit=100):
                scanned += 1
                if getattr(msg, "out", False) or getattr(msg, "action", None) is not None:
                    continue
                if not (getattr(msg, "message", None) or getattr(msg, "media", None)):
                    continue
                when = getattr(msg, "date", None)
                if when is not None:
                    if len(candidates) >= limit and when <= candidates[limit - 1][0]:
                        break
                    candidates.append((when, {"chat": chat["name"], **_msg_view(msg, me_id=getattr(_me, "id", None),
                                                                                 chat_name=chat["name"], tz=tz)}))
                    candidates.sort(key=lambda item: item[0], reverse=True)
                    candidates = candidates[:limit]
                    selected += 1
                    if selected >= limit:
                        break
                else:
                    complete = False
            else:
                complete = complete and scanned < 100
        except Exception:
            complete = False
            logger.warning("tg_user latest incoming lookup failed", exc_info=True)
    return {"messages": [m for _, m in candidates], "scope": "личные переписки",
            "search_complete": complete, "note": "Часть истории недоступна — не называй результат точно последним." if not complete else ""}


async def send(chat: dict[str, Any], text: str, *, reply_to: int | None = None) -> bool:
    c = await client()
    if c is None:
        return False
    kwargs = {"reply_to": reply_to} if reply_to else {}
    await c.send_message(_peer(chat), text, **kwargs)
    return True


def _tz(tz: Any = None) -> Any:
    """Часовой пояс для времени сообщений. 09.10: сервер живёт по UTC, и JES называл время на 5 часов раньше («пришло в 04:56» вместо 09:56)."""
    if tz is not None:
        return tz
    from zoneinfo import ZoneInfo

    try:
        return ZoneInfo(os.getenv("OWNER_TZ") or os.getenv("APP_TIMEZONE") or "Asia/Tashkent")
    except Exception:
        return None


def _msg_view(msg: Any, *, me_id: int | None, chat_name: str, tz: Any = None) -> dict[str, Any]:
    sender = "я" if getattr(msg, "out", False) or getattr(msg, "sender_id", None) == me_id else chat_name
    sender_entity = getattr(msg, "sender", None)
    if sender != "я" and sender_entity is not None:
        sender = display_name(sender_entity)
    text = getattr(msg, "message", "") or ""
    if not text and getattr(msg, "media", None) is not None:
        text = "[" + type(msg.media).__name__.replace("MessageMedia", "").lower() + "]"
    when = getattr(msg, "date", None)
    return {"id": getattr(msg, "id", None), "from": sender, "text": text[:1500],
            "mentioned": bool(getattr(msg, "mentioned", False)),
            "time": when.astimezone(_tz(tz)).strftime("%d.%m %H:%M") if when else ""}


async def recent(chat: dict[str, Any], limit: int = 6, tz: Any = None, *, incoming_only: bool = False) -> list[dict[str, Any]]:
    c = await client()
    if c is None:
        return []
    me_id = getattr(_me, "id", None)
    out = []
    kwargs = {}
    if incoming_only and chat.get("kind") == "user" and chat.get("id") != me_id:
        kwargs["from_user"] = _peer(chat)
    async for m in c.iter_messages(_peer(chat), limit=limit, **kwargs):
        if incoming_only and (getattr(m, "out", False) or getattr(m, "action", None)):
            continue
        out.append(_msg_view(m, me_id=me_id, chat_name=chat["name"], tz=tz))
    return list(reversed(out))


async def search(query: str, limit: int = 8, tz: Any = None) -> list[dict[str, Any]]:
    """Поиск по всем его чатам, группам и каналам (как строка поиска в Telegram): свежие совпадения первыми."""
    c = await client()
    if c is None:
        return []
    me_id = getattr(_me, "id", None)
    out = []
    async for m in c.iter_messages(None, search=query, limit=limit):
        chat = getattr(m, "chat", None)
        name = getattr(chat, "title", None) or " ".join(x for x in (getattr(chat, "first_name", None), getattr(chat, "last_name", None)) if x) or "чат"
        out.append(_msg_view(m, me_id=me_id, chat_name=name, tz=tz))
    return out


async def unread(limit_chats: int = 8, per_chat: int = 3, tz: Any = None) -> list[dict[str, Any]]:
    """Непрочитанное: личные чаты первыми, затем группы без звука в конце."""
    chats = [c for c in await dialogs(fresh=True) if c["unread"] > 0]
    chats.sort(key=lambda c: (c["kind"] != "user", c["muted"]))
    out = []
    for chat in chats[:limit_chats]:
        try:
            msgs = await recent(chat, limit=min(per_chat, chat["unread"]), tz=tz)
        except Exception:
            logger.warning("tg_user recent failed for %s", chat["id"], exc_info=True)
            msgs = []
        out.append({"chat": chat["name"], "kind": chat["kind"], "unread": chat["unread"], "messages": msgs})
    return out


async def attention(limit_chats: int = 10, tz: Any = None) -> list[dict[str, Any]]:
    """Unread private messages and actual unread group mentions, without marking read."""
    c = await client()
    if c is None:
        return []
    chats = [d for d in await dialogs(fresh=True)
             if (d["kind"] == "user" and d["unread"] > 0) or (d["kind"] == "group" and d.get("mentions", 0) > 0)]
    chats.sort(key=lambda d: (d["kind"] != "user", d.get("muted", False)))
    out = []
    for chat in chats[:limit_chats]:
        try:
            if chat["kind"] == "group":
                from telethon.tl.functions.messages import GetUnreadMentionsRequest
                result = await c(GetUnreadMentionsRequest(peer=_peer(chat), offset_id=0, add_offset=0, limit=10, max_id=0, min_id=0))
                people = {u.id: u for u in getattr(result, "users", [])}
                messages = []
                for m in reversed(result.messages):
                    if not getattr(m, "mentioned", False) or getattr(m, "out", False):
                        continue
                    view = _msg_view(m, me_id=getattr(_me, "id", None), chat_name=chat["name"], tz=tz)
                    sender = people.get(getattr(m, "sender_id", None))
                    if sender is not None:
                        view["from"] = display_name(sender)
                    messages.append(view)
            else:
                messages = await recent(chat, limit=min(5, chat["unread"]), tz=tz, incoming_only=True)
            out.append({"chat": chat["name"], "chat_id": chat["id"], "kind": chat["kind"],
                        "reason": "упоминание" if chat["kind"] == "group" else "личное сообщение", "messages": messages})
        except Exception:
            logger.warning("Telegram attention failed for one chat", exc_info=True)
            out.append({"chat": chat["name"], "chat_id": chat["id"], "error": "Не удалось прочитать этот чат"})
    return out


async def send_voice(chat: dict[str, Any], wav: bytes) -> bool:
    """Encode original microphone audio to Opus; never synthesize or rewrite it."""
    import asyncio
    import io
    c = await client()
    if c is None:
        return False
    process = await asyncio.create_subprocess_exec("ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
                                                  "-vn", "-c:a", "libopus", "-b:a", "32k", "-ac", "1", "-f", "ogg", "pipe:1",
                                                  stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        ogg, errors = await asyncio.wait_for(process.communicate(wav), 20)
    except BaseException:
        process.kill(); await process.wait(); raise
    if process.returncode or not ogg.startswith(b"OggS"):
        raise RuntimeError("Не удалось подготовить оригинальное голосовое сообщение")
    audio = io.BytesIO(ogg); audio.name = "voice.ogg"
    await c.send_file(_peer(chat), audio, voice_note=True)
    return True


async def latest(limit_chats: int = 4, tz: Any = None) -> list[dict[str, Any]]:
    """Последние сообщения в его переписках (даже прочитанные): «что мне последнее писали», когда непрочитанного нет.
    Свежие личные переписки первыми; в каждой — последнее входящее и ответ после него, если был."""
    chats = [c for c in await dialogs() if c["kind"] == "user"][:limit_chats]
    results = await asyncio.gather(*(recent(c, limit=2, tz=tz) for c in chats), return_exceptions=True)
    out = []
    for chat, msgs in zip(chats, results):
        if isinstance(msgs, Exception) or not msgs:
            continue
        out.append({"chat": chat["name"], "kind": chat["kind"], "messages": msgs})
    return out


async def missed_calls(hours: int = 48, chats_limit: int = 12, tz: Any = None) -> list[dict[str, Any]]:
    """Пропущенные звонки Telegram за последние hours часов: кто и когда (звонки лежат в переписке сервисными сообщениями; поиск по
    всем чатам Telegram такой фильтр не принимает — смотрим свежие личные переписки). Наш же аккаунт-помощник (подъём) не в счёт."""
    from datetime import datetime, timedelta, timezone

    from . import caller

    c = await client()
    if c is None:
        return []
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    chats = [d for d in await dialogs() if d["kind"] == "user" and d["id"] != caller.helper_id][:chats_limit]

    async def one(chat: dict[str, Any]) -> dict[str, Any] | None:
        times = []
        async for m in c.iter_messages(_peer(chat), limit=15):
            if m.date < since:
                break
            action = getattr(m, "action", None)
            if type(action).__name__ == "MessageActionPhoneCall" and not m.out and type(getattr(action, "reason", None)).__name__.endswith("Missed"):
                times.append(m.date)
        if not times:
            return None
        return {"from": chat["name"], "count": len(times), "last": times[0].astimezone(_tz(tz)).strftime("%d.%m %H:%M")}

    found = await asyncio.gather(*(one(d) for d in chats), return_exceptions=True)
    return [r for r in found if isinstance(r, dict)]


__all__ = ["configured", "status", "login_start", "login_finish", "logout", "stop", "dialogs", "find_chat", "send", "recent", "unread", "latest",
           "missed_calls", "search", "public",
           "edit_post", "edit_rich_post"]
