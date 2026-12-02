"""Свободный ввод без выбранного раздела: сам определяем, куда отправить.

Порядок: быстрые правила (регулярки/ключевые слова — дёшево и мгновенно) →
всё остальное отдаём агенту «JES», который сам решает: выполнить команду,
ответить на вопрос по данным, передать запись парсеру или просто поговорить.
Голос транскрибируется один раз."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from aiogram import Router
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from .. import access, cache, capture, doc_reader, lessons
from .. import plan as plan_mod
from .. import emoji as pe
from .. import finance as fin
from .. import nutrition as nutri
from .. import screen as screen_mod
from .. import services
from .. import vacancy as vac
from ..context import ai
from ..profile import Profile, h
from . import agent
from . import finance as finance_h
from . import nutrition as nutrition_h
from . import plan as plan_h
from . import vacancy as vacancy_h
from . import wake as wake_h
from .common import get_photo_bytes, get_profile, message_text, safe_delete, show_progress, transcribe_audio
from .menu import send_main_menu

router = Router(name="inbox")
logger = logging.getLogger(__name__)

_QUESTION_HINTS = ("сколько", "qancha", "статист", "потратил", "sarfladim", "итог за", "сравни", "какой баланс", "balans qancha")


def _is_question(text: str) -> bool:
    low = text.lower()
    if fin.parse_local(text) is not None:
        return False
    return "?" in low or any(w in low for w in _QUESTION_HINTS)


async def _not_understood(message: Message, profile: Profile, transcript: str | None = None) -> None:
    """Сюда попадаем только если JES недоступен (ошибка AI) или сообщение без текста."""
    if transcript:
        notice = profile.tr(f"JES сейчас недоступен, не смог обработать: «{h(transcript[:80])}». Повтори через минуту.",
                            f"JES hozir ishlamayapti: «{h(transcript[:80])}». Bir daqiqadan so'ng qaytaring.")
    else:
        notice = profile.tr("JES сейчас недоступен — повтори через минуту.", "JES hozir ishlamayapti — bir daqiqadan so'ng qaytaring.")
    # возвращаем главный экран (мог остаться «⏳ …») и показываем короткую подсказку
    await send_main_menu(message, profile)
    await screen_mod.send_ephemeral(message.bot, message.chat.id, f"{pe.CROSS} {notice}", keep_previous=True, ttl=60)


_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
# Буфер альбомов (media_group_id): несколько фото, отправленных пачкой, собираем в один ход агента
_ALBUMS: dict[str, dict[str, Any]] = {}
_ALBUM_WAIT_S = 1.1


MENU_WORDS = {"start", "/start", "menu", "/menu", "меню", "menyu", "главная", "bosh sahifa"}


async def route_text(
    message: Message,
    state: FSMContext,
    profile: Profile,
    text: str,
    *,
    transcript: str | None = None,
    has_photo: bool = False,
    skip_finance: bool = False,
    skip_food: bool = False,
) -> bool:
    """Возвращает True, если сообщение обработано."""
    low = text.lower().strip()
    source = "voice_ai" if transcript else "text"
    if low in MENU_WORDS:
        await safe_delete(message)
        await send_main_menu(message, profile, force_new=True)
        return True
    voice = transcript is not None
    # подъём: «проснулся / ещё 10 минут» — раньше всех остальных правил
    if await wake_h.handle_awake_text(message, profile, text):
        await safe_delete(message)
        return True
    if cache.get(profile.telegram_id, ("agent_ask",)):
        # Джарвис ждёт ответ на свой вопрос — любой текст («вторую», «25000», «да, долг») идёт ему
        if await agent.handle_command(message, state, profile, text, voice=voice):
            return True
    if lessons.find_links(text):
        # 30.09: ссылка на видео/плейлист YouTube — только агент (save_video: запомнит и спросит «цель или задача?»);
        # цифры из ссылки не должны уходить в разбор трат/еды
        if await agent.handle_command(message, state, profile, text, voice=voice):
            return True
    if _URL_RE.search(text) and not (vac.looks_like_vacancy(text) and access.is_owner(profile.telegram_id)):
        # Обычные веб-ссылки идут сразу агенту (fetch_url прочтёт страницу)
        if await agent.handle_command(message, state, profile, text, voice=voice):
            return True
    # 07.10: раздел вакансий — только у владельца; у остальных текст про вакансию — обычный текст
    owner_vacancy = vac.looks_like_vacancy(text) and access.is_owner(profile.telegram_id)
    if agent.looks_like_command(text) and not owner_vacancy:
        if await agent.handle_command(message, state, profile, text, voice=voice):
            return True
    if owner_vacancy:
        await vacancy_h.process_vacancy(message, state, profile, text)
        return True
    # Быстрые пути — только когда локальные правила разбирают фразу сами (мгновенно и без ошибок роутинга).
    # «Срок долга Uzum до 5 октября» раньше уходил в финансовый парсер из-за слова «долг» и цифры «5» —
    # теперь такое решает агент: он видит долги, память и может уточнить кнопками.
    if not skip_finance and fin.local_finance(text) and not _is_question(text):
        await finance_h.handle_finance_text(message, state, profile, text, source=source, reroute=False)
        return True
    if not skip_food and nutri.looks_like_food(text) and not _is_question(text) and not fin.looks_like_finance(text):
        await nutrition_h.handle_text(message, state, profile, text, transcript=transcript, reroute=False)
        return True
    # Всё остальное — «Джарвис»: команды без ключевых слов, траты с контекстом, вопросы по данным,
    # уточнения к предыдущей реплике («вторую», «да, её»), свободный чат.
    return await agent.handle_command(message, state, profile, text, voice=voice)


async def handle_photo_message(message: Message, state: FSMContext, profile: Profile) -> None:
    """Фото: вакансия по подписи → договорённость с JES
    (expect_photo) → еда или «другое».

    Раньше любое фото считалось едой: пообещал JES «пришли фото челленджа — отмечу», а фото ушло
    в калории. Теперь JES видит фото сам, если есть договорённость, подпись-просьба или на фото не еда."""
    caption = message_text(message)
    if caption and vac.looks_like_vacancy(caption) and access.is_owner(profile.telegram_id):
        await vacancy_h.process_vacancy(message, state, profile, caption)
        return
    await show_progress(message, profile.tr("⏳ Смотрю фото…", "⏳ Rasmni ko'ryapman…"))
    try:
        photo = await get_photo_bytes(message)
    except Exception:
        logger.exception("photo download failed")
        await nutrition_h.handle_photo(message, state, profile)
        return
    intent = await services.photo_intent(profile.telegram_id)
    to_agent = bool(intent) or bool(caption and not nutri.looks_like_food(caption))
    if not to_agent and not caption:
        try:
            to_agent = await ai.classify_photo(photo[0], photo[1]) == "other"
        except Exception:
            logger.warning("photo classify failed", exc_info=True)
    if to_agent:
        text = "(прислал фото)" + (f" {caption}" if caption else "")
        if intent:
            text += f"\n[договорённость о фото: {intent}]"
        if await agent.handle_command(message, state, profile, text, photo=photo):
            return
    await nutrition_h.handle_photo(message, state, profile, photo=photo)


async def _flush_album(group_id: str) -> None:
    await asyncio.sleep(_ALBUM_WAIT_S)
    bucket = _ALBUMS.pop(group_id, None)
    if not bucket:
        return
    messages: list[Message] = bucket["messages"]
    state: FSMContext = bucket["state"]
    profile: Profile = bucket["profile"]
    first = messages[0]
    captions = [message_text(m) for m in messages if message_text(m)]
    caption = " ".join(captions).strip()

    if len(messages) == 1:
        await handle_photo_message(first, state, profile)
        return

    await show_progress(first, profile.tr(f"⏳ Разбираю {len(messages)} фото…", f"⏳ {len(messages)} ta rasmni ko'ryapman…"))
    photos: list[tuple[bytes, str]] = []
    for m in messages[:6]:
        try:
            raw, mime, _fid = await get_photo_bytes(m)
            photos.append((raw, mime))
        except Exception:
            logger.warning("album photo download failed", exc_info=True)
    if not photos:
        await _not_understood(first, profile)
        return
    intent = await services.photo_intent(profile.telegram_id)
    text = f"(прислал альбом из {len(photos)} фото)" + (f" {caption}" if caption else "")
    if intent:
        text += f"\n[договорённость о фото: {intent}]"
    ok = await agent.handle_command(first, state, profile, text, own_message=False, photos=photos)
    for m in messages:
        await safe_delete(m)
    if not ok:
        await _not_understood(first, profile)


async def handle_document_message(message: Message, state: FSMContext, profile: Profile) -> None:
    """Документ (PDF, Excel, Word, CSV, текст, фото-файл) → разбор через doc_reader и передача JES."""
    doc = message.document
    if doc is None:
        return
    fname = str(doc.file_name or "file")
    mime = str(doc.mime_type or "")
    size = int(doc.file_size or 0)
    if size > doc_reader.MAX_PDF_BYTES:
        await safe_delete(message)
        await screen_mod.send_ephemeral(
            message.bot, message.chat.id,
            profile.tr("⚠️ Файл больше 15 МБ — пришли файл поменьше.", "⚠️ Fayl 15 MB dan katta — kichikroq fayl yuboring."),
            ttl=30,
        )
        return

    await show_progress(message, profile.tr(f"⏳ Читаю файл «{h(fname[:30])}»…", f"⏳ «{h(fname[:30])}» faylini o'qiyapman…"))
    try:
        tg_file = await message.bot.get_file(doc.file_id)
        buf = await message.bot.download_file(str(tg_file.file_path or ""))
        raw = buf.read()
    except Exception:
        logger.exception("document download failed")
        await safe_delete(message)
        await _not_understood(message, profile)
        return

    parsed = doc_reader.parse_document(raw, fname, mime)
    caption = message_text(message)
    if parsed.kind == "unsupported":
        await safe_delete(message)
        await send_main_menu(message, profile)
        await screen_mod.send_ephemeral(message.bot, message.chat.id, f"⚠️ {h(parsed.summary_hint)}", ttl=45)
        return

    if parsed.kind == "image" and parsed.inline_blob:
        text = f"[файл: {fname}]" + (f" {caption}" if caption else " (прислал изображение файлом)")
        ok = await agent.handle_command(message, state, profile, text, photos=[parsed.inline_blob])
    elif parsed.kind == "pdf" and parsed.inline_blob:
        text = (
            f"[файл: {fname}, PDF]\n"
            + (f"Запрос пользователя: {caption}" if caption else "Проанализируй этот PDF: если это банковская выписка/чек — извлеки операции; иначе дай чёткую выжимку главного.")
        )
        ok = await agent.handle_command(message, state, profile, text, document=parsed.inline_blob)
    else:
        text = (
            f"[файл: {fname} ({parsed.kind})]\n"
            + (f"Запрос пользователя: {caption}\n\n" if caption else "Проанализируй содержимое файла (если это таблица/выписка операций — извлеки и предложи/запиши траты; иначе дай суть):\n\n")
            + f"СОДЕРЖИМОЕ ФАЙЛА:\n{parsed.text}"
        )
        ok = await agent.handle_command(message, state, profile, text)

    if not ok:
        await safe_delete(message)
        await _not_understood(message, profile)


@router.message()
async def fallback(message: Message, state: FSMContext) -> None:
    profile = await get_profile(message.from_user)
    raw_text = message_text(message)
    # 30.09: ответ на сообщение с планом дня (текстом или голосом) — поменять план: «убери прогулку», «добавь звонок в 15:00», «сделал урок»
    reply = message.reply_to_message
    to_plan = bool(reply and access.is_owner(profile.telegram_id) and plan_mod.is_plan_message(profile.telegram_id, reply.message_id))

    if message.photo:
        if message.media_group_id:
            gid = str(message.media_group_id)
            bucket = _ALBUMS.get(gid)
            if bucket is None:
                _ALBUMS[gid] = {"messages": [message], "state": state, "profile": profile}
                asyncio.create_task(_flush_album(gid))
            else:
                bucket["messages"].append(message)
            return
        await handle_photo_message(message, state, profile)
        return

    if message.document:
        await handle_document_message(message, state, profile)
        return

    if raw_text:
        if to_plan and await plan_h.handle_reply(message, profile, raw_text):
            return
        if await route_text(message, state, profile, raw_text):
            return
        await safe_delete(message)
        await _not_understood(message, profile)
        return

    if message.voice or message.audio:
        await show_progress(message, profile.tr("⏳ Распознаю голос…", "⏳ Ovoz aniqlanmoqda…"))
        try:
            transcript = await transcribe_audio(message)
        except Exception:
            logger.exception("transcribe failed")
            transcript = ""
        if transcript and to_plan and await plan_h.handle_reply(message, profile, transcript):
            return
        if transcript and access.is_owner(profile.telegram_id) and (capture.open_for(profile.telegram_id) or capture.eligible(transcript)):
            # 30.09: несколько дел голосом — собираем пачку, добавляем сразу и составляем план дня (bot/capture.py)
            await capture.push(message, state, profile, transcript)
            return
        if transcript and await route_text(message, state, profile, transcript, transcript=transcript):
            return
        await safe_delete(message)
        await _not_understood(message, profile, transcript=transcript or None)
        return

    await safe_delete(message)
    await _not_understood(message, profile)
