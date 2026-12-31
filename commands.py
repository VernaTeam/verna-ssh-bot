"""Telegram command menu (the blue Menu button), set per admin chat only.

Non-admins are ignored by the bot, so the default scope is left empty: the menu
does not advertise anything to strangers who find the bot.
"""

from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault, MenuButtonCommands

import texts as T

logger = logging.getLogger(__name__)

# /start first; every entry has a handler.
ADMIN_COMMANDS: dict[str, str] = {
    "start": T.CMD_START,
    "servers": T.CMD_SERVERS,
    "settings": T.CMD_SETTINGS,
    "help": T.CMD_HELP,
    "cancel": T.CMD_CANCEL,
}


def build() -> list[BotCommand]:
    return [BotCommand(command=c, description=d) for c, d in ADMIN_COMMANDS.items()]


async def setup_menu(bot: Bot, admin_ids) -> None:
    """Install the menu on startup. A failure here must never stop the bot."""
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        await bot.delete_my_commands(scope=BotCommandScopeDefault())
        for admin_id in admin_ids:
            try:
                await bot.set_my_commands(build(), scope=BotCommandScopeChat(chat_id=admin_id))
            except TelegramAPIError:
                # Telegram refuses a chat the admin never opened; /start fixes it.
                logger.warning("Could not set the menu for admin %s (no /start yet?)",
                               admin_id)
    except TelegramAPIError:
        logger.exception("Failed to install the command menu")


if __name__ == "__main__":
    items = build()
    assert items[0].command == "start"
    for item in items:
        assert 1 <= len(item.command) <= 32 and item.command.islower(), item.command
        assert item.command.replace("_", "").isalnum(), item.command
        assert 1 <= len(item.description) <= 256, item.command
    print(f"commands.py OK ({len(items)} commands)")
