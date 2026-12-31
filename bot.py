"""
Verna SSH: a Telegram bot for managing Linux servers over SSH/SFTP (aiogram 3 + asyncssh).

Admin-only, private chats only. Servers are added from chat with encrypted
credentials and pinned host keys. Run: python bot.py
"""

from __future__ import annotations

import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import CallbackQuery, ErrorEvent, Message, TelegramObject

import commands
import config
import db
import runtime as R
import texts as T
from handlers import common, files, firewall, servers, services, stream, terminal, tools

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # Persian logs on a cp1256 console

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        RotatingFileHandler(config.AUDIT_LOG, maxBytes=5 * 1024 * 1024, backupCount=5,
                            encoding="utf-8"),
    ],
)
logging.getLogger("asyncssh").setLevel(logging.WARNING)
logging.getLogger("aiogram.event").setLevel(logging.WARNING)
log = logging.getLogger("sshbot")


class AdminMiddleware(BaseMiddleware):
    """Drop everything that is not from an admin in a private chat."""

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        user = getattr(event, "from_user", None)
        if user is None or user.id not in config.ADMIN_IDS:
            if user is not None:
                log.warning("Unauthorized access: id=%s username=%s", user.id, user.username)
            return None
        message = event.message if isinstance(event, CallbackQuery) else event
        if isinstance(message, Message) and message.chat.type != ChatType.PRIVATE:
            if isinstance(event, Message):
                await event.answer(T.NOT_PRIVATE)
            return None
        return await handler(event, data)


class MenuResetMiddleware(BaseMiddleware):
    """A main-menu button pressed mid-wizard abandons the wizard instead of being read as input."""

    async def __call__(self, handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        state = data.get("state")
        if (isinstance(event, Message) and event.text in T.MENU_BUTTONS
                and state is not None and await state.get_state() is not None):
            await state.clear()
        return await handler(event, data)


async def on_error(event: ErrorEvent) -> bool:
    log.exception("Unhandled error: %s", event.exception, exc_info=event.exception)
    update = event.update
    target = update.message or (update.callback_query.message if update.callback_query else None)
    try:
        if update.callback_query:
            await update.callback_query.answer()
        if target is not None:
            await target.answer(T.INTERNAL_ERROR)
    except Exception:
        pass
    return True


def build_dispatcher() -> Dispatcher:
    dp = Dispatcher()
    for observer in (dp.message, dp.callback_query):
        observer.outer_middleware(AdminMiddleware())
    dp.message.outer_middleware(MenuResetMiddleware())
    dp.errors.register(on_error)
    # Order matters: state-specific handlers before catch-alls; terminal is the text catch-all.
    dp.include_routers(common.router, servers.router, tools.router, firewall.router,
                       services.router, stream.router, files.router, terminal.router)
    return dp


async def main() -> None:
    session = None
    if config.BOT_API_URL:
        session = AiohttpSession(api=TelegramAPIServer.from_base(config.BOT_API_URL))
    bot = Bot(token=config.BOT_TOKEN, session=session,
              default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = build_dispatcher()

    await db.init()
    await R.load_settings()
    await R.load_users()
    await R.reload_servers()
    if (config.BASE_DIR / "servers.json").exists():
        log.warning("servers.json is no longer read; add servers from chat (🖥 سرورها).")
    log.info("Bot starting. Servers: %s. Admins: %s", sorted(R.SERVERS), sorted(config.ADMIN_IDS))

    try:
        delay = 5
        while True:
            try:
                await commands.setup_menu(bot, config.ADMIN_IDS)
                await dp.start_polling(bot)
                break   # clean stop (signal)
            except (TelegramNetworkError, OSError) as e:
                # Network drops can kill start_polling; reconnect instead of dying.
                log.warning("Polling stopped (%s); reconnecting in %ss", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 120)
    finally:
        for c in R.clients.values():
            await c.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
