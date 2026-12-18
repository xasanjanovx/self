"""Точка входа: сборка бота, middlewares, роутеры, фоновые задачи."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import (AnswerCallbackQuery, EditMessageCaption, EditMessageText, SendDocument, SendMessage, SendPhoto,
                             SendVoice, TelegramMethod)
from aiogram.types import BotCommand

from . import emoji as pe
from . import i18n
from . import screen as screen_mod
from .context import ai, db, settings
from .handlers import build_router
from .middlewares import AccessMiddleware, DedupeMiddleware, SecretsMiddleware, TidyMiddleware, global_error_handler
from .workers import brief_worker, cloud_billing_worker, jarvis_background_worker, proactive_worker, reminder_worker, report_worker, vacancy_feed_worker, vacancy_guard_worker, wake_worker

logger = logging.getLogger(__name__)
background_tasks: list[asyncio.Task[Any]] = []


async def _localize(method: TelegramMethod[Any]) -> None:
    """Английский интерфейс: текст/подпись/кнопки → английский (bot/i18n.py). Для остальных языков
    только убираем служебные маркеры KEEP."""
    from aiogram.types import InlineKeyboardMarkup

    if isinstance(method, AnswerCallbackQuery):
        uid = i18n.callback_user(method.callback_query_id)
        if uid and i18n.lang_of(uid) == "en" and i18n.needs(method.text):
            method.text = await i18n.translate(method.text)
        return
    field = "text" if isinstance(method, (SendMessage, EditMessageText)) else (
        "caption" if isinstance(method, (SendPhoto, SendDocument, SendVoice, EditMessageCaption)) else None)
    value = getattr(method, field, None) if field else None
    lang = i18n.lang_of(getattr(method, "chat_id", None))
    if lang != "en":
        if field and value:
            setattr(method, field, i18n.strip_keep(value))
        return
    markup = getattr(method, "reply_markup", None)
    buttons = [b for row in markup.inline_keyboard for b in row] if isinstance(markup, InlineKeyboardMarkup) else []
    texts = [value] + [b.text for b in buttons]
    out = await i18n.translate_many(texts)
    if field and value:
        setattr(method, field, out[0])
    for button, text in zip(buttons, out[1:]):
        if text and text != button.text:
            button.text = text[:64]


class PremiumBot(Bot):
    """Переводит интерфейс для английского и подменяет обычные эмодзи на премиум во всех исходящих текстах."""

    async def __call__(self, method: TelegramMethod[Any], request_timeout: int | None = None) -> Any:
        try:
            await _localize(method)
        except Exception:
            logger.warning("localize failed", exc_info=True)
        try:
            if isinstance(method, (SendMessage, EditMessageText)) and method.text:
                method.text = pe.premiumize(method.text)
            elif isinstance(method, (SendPhoto, SendDocument, SendVoice, EditMessageCaption)) and method.caption:
                method.caption = pe.premiumize(method.caption)
        except Exception:
            logger.debug("premiumize failed", exc_info=True)
        try:
            return await super().__call__(method, request_timeout=request_timeout)
        except TelegramForbiddenError as exc:
            # 29.09: заблокировал бота — запоминаем, дальше ему ничего не шлём (и не тратим ИИ на его сводки)
            chat_id = getattr(method, "chat_id", None)
            if "blocked" in str(exc).lower() and isinstance(chat_id, int) and chat_id > 0:
                from . import blocked

                blocked.mark(chat_id, "bot was blocked")
            raise


async def on_startup(bot: Bot) -> None:
    from .context import set_bot

    set_bot(bot)
    await db.connect()
    missing = await db.health_check()
    if missing:
        logger.error("Missing tables: %s — run sql/schema.sql and sql/migrations/* in Supabase", ", ".join(missing))
    screen_mod.configure_persistence(load=db.get_screen_message_id, save=db.set_screen_message_id)
    if db.available("ephemeral_messages"):
        screen_mod.configure_trash(db)
    from . import access

    await access.refresh(force=True)
    from . import secrets_guard

    # ключи, которые раньше успели попасть в память и журнал (до перехвата), — замаскировать; фоном, запуск не ждёт
    asyncio.get_running_loop().create_task(secrets_guard.scrub_existing(access.user_ids()), name="scrub-secrets")
    try:
        await ai.ensure_models()
    except Exception:
        logger.exception("Failed to resolve Gemini models at startup")
    try:
        from . import gcp_billing

        if gcp_billing.configured():
            async with asyncio.timeout(10):
                await gcp_billing.fetch(force=True)
    except Exception:
        logger.warning("Startup BigQuery billing warm-up skipped/failed", exc_info=True)
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="menu", description="Главное меню / Asosiy menyu"),
                BotCommand(command="clear", description="Очистить чат / Chatni tozalash"),
                BotCommand(command="dashboard", description="Аналитика / Tahlil"),
                BotCommand(command="help", description="Помощь / Yordam"),
            ]
        )
        await bot.set_my_commands(
            [BotCommand(command="menu", description="Main menu"),
             BotCommand(command="clear", description="Clean chat"),
             BotCommand(command="dashboard", description="Analytics"), BotCommand(command="help", description="Help")],
            language_code="en",
        )
        # 07.10: /vacancy — только в чате владельца (раздел вакансий у остальных скрыт)
        from aiogram.types import BotCommandScopeChat

        for owner_id in sorted(settings.allowed_telegram_ids):
            await bot.set_my_commands(
                [BotCommand(command="menu", description="Главное меню / Asosiy menyu"),
                 BotCommand(command="brief", description="Шеф-бриф дня (Pro)"),
                 BotCommand(command="inbox", description="Важные чаты Telegram (секретарь)"),
                 BotCommand(command="clear", description="Очистить чат / Chatni tozalash"),
                 BotCommand(command="talk", description="Поговорить с JES"),
                 BotCommand(command="checks", description="Проверки JES и расход на них"),
                 BotCommand(command="cloud", description="Google Cloud баланс ($300 + $30)"),
                 BotCommand(command="vacancy", description="Вакансии (админ)"),
                 BotCommand(command="dashboard", description="Аналитика / Tahlil"),
                 BotCommand(command="help", description="Помощь / Yordam")],
                scope=BotCommandScopeChat(chat_id=owner_id),
            )
    except Exception:
        logger.warning("set_my_commands failed", exc_info=True)
    background_tasks.append(asyncio.create_task(report_worker(bot), name="report-worker"))
    background_tasks.append(asyncio.create_task(brief_worker(bot), name="brief-worker"))
    background_tasks.append(asyncio.create_task(reminder_worker(bot), name="reminder-worker"))
    background_tasks.append(asyncio.create_task(proactive_worker(bot), name="proactive-worker"))
    background_tasks.append(asyncio.create_task(wake_worker(bot), name="wake-worker"))
    background_tasks.append(asyncio.create_task(vacancy_feed_worker(bot), name="vacancy-feed-worker"))
    background_tasks.append(asyncio.create_task(vacancy_guard_worker(bot), name="vacancy-guard-worker"))
    background_tasks.append(asyncio.create_task(cloud_billing_worker(bot), name="cloud-billing-worker"))
    background_tasks.append(asyncio.create_task(jarvis_background_worker(bot), name="jarvis-bg-worker"))
    from . import jes_checks
    background_tasks.append(asyncio.create_task(jes_checks.worker(ai), name="jes-checks"))
    try:
        from . import phone_api

        await phone_api.start()  # голосовой Джарвис на телефоне (нужен JARVIS_TOKEN)
    except Exception:
        logger.exception("phone api failed to start")
    from . import call_assistant

    # аккаунт Джарвиса — в сети сразу (входящие звонки), не мешая старту бота
    background_tasks.append(asyncio.create_task(call_assistant.start_listening(), name="caller-start"))
    logger.info("Bot started. Owner: %s, members: %s", sorted(settings.allowed_telegram_ids) or "everyone", len(access.user_ids()) - len(settings.allowed_telegram_ids))


async def on_shutdown() -> None:
    for task in background_tasks:
        task.cancel()
    for task in background_tasks:
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    background_tasks.clear()
    from . import billing, caller, phone_api

    billing.flush()
    await caller.stop()
    try:
        await phone_api.stop()
    except Exception:
        logger.warning("phone api stop failed", exc_info=True)
    await ai.close()


class _MaskSecrets(logging.Filter):
    """Ключи и пароли в файл ошибок не пишем."""

    def filter(self, record: logging.LogRecord) -> bool:
        from .secrets_guard import mask

        try:
            record.msg, record.args = mask(record.getMessage()), ()
        except Exception:
            pass
        return True


def _keep_errors() -> None:
    """28.09: предупреждения и ошибки — ещё и в файл DATA_DIR/logs/errors.log (2 МБ × 4): логи контейнера пропадают при
    каждой выкладке, и искать ошибки за прошлые дни было не по чему."""
    from logging.handlers import RotatingFileHandler

    from .tg_user import data_dir

    try:
        folder = data_dir() / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(folder / "errors.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        handler.setLevel(logging.WARNING)
        handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s"))
        handler.addFilter(_MaskSecrets())
        logging.getLogger().addHandler(handler)
    except Exception:
        logger.warning("errors.log не открылся", exc_info=True)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    _keep_errors()
    # httpx логирует каждый запрос на INFO — это шум
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    bot = PremiumBot(token=settings.telegram_bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    dp = Dispatcher()

    access = AccessMiddleware(settings)
    dp.message.outer_middleware(access)
    dp.message.outer_middleware(SecretsMiddleware())  # ключи и пароли — мимо ИИ, журналов и памяти
    dp.callback_query.outer_middleware(access)
    dp.callback_query.middleware(DedupeMiddleware(window=1.2))
    tidy = TidyMiddleware()  # чистый чат: его сообщения и присланное «в чат» не копятся
    dp.message.middleware(tidy)
    dp.callback_query.middleware(tidy)
    dp.errors.register(global_error_handler)

    dp.include_router(build_router())
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    await bot.delete_webhook(drop_pending_updates=False)
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
