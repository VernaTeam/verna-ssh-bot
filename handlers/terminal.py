"""
🧩 Custom buttons (managed from the reply keyboard, run from a server panel) and the
catch-all text router that runs terminal commands.

This router MUST be included last: its plain-text handler matches everything.
"""

from __future__ import annotations

import re

import aiosqlite
from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

import db
import runtime as R
import texts as T
from handlers.stream import launch_stream

router = Router(name="terminal")

_BOT_COMMAND_RE = re.compile(r"^/[A-Za-z0-9_]{1,32}(@\w+)?$")


class AddCmdState(StatesGroup):
    title = State()
    command = State()
    mode = State()


# ---------- custom buttons ----------

def _kind(streaming: bool) -> str:
    return T.BTN_MODE_LIVE if streaming else T.BTN_MODE_ONCE


async def _list_view() -> tuple[str, object]:
    commands = await db.list_commands()
    rows = [[(f"{'📡' if c['streaming'] else '▶️'} {c['title']}"[:60], f"cc:o:{c['id']}")]
            for c in commands]
    rows.append([(T.BTN_CC_ADD, "cc:add")])
    return (T.CC_TITLE if commands else T.CC_EMPTY), R.kb(*rows)


@router.message(F.text == T.BTN_MY_BUTTONS)
async def cmd_my_buttons(message: Message) -> None:
    text, markup = await _list_view()
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "cc:list")
async def cb_list(cb: CallbackQuery) -> None:
    await R.safe_edit(cb.message, *await _list_view())
    await cb.answer()


@router.callback_query(F.data.startswith("cc:o:"))
async def cb_open(cb: CallbackQuery) -> None:
    c = await db.get_command(int(cb.data.rsplit(":", 1)[1]))
    if not c:
        await cb.answer(T.NOT_FOUND, show_alert=True)
        return
    await R.safe_edit(cb.message, T.CC_CARD.format(
        title=R.esc(c["title"]), kind=_kind(c["streaming"]), command=R.esc(c["command"])),
        R.kb([(T.BTN_DELETE, f"cc:del:{c['id']}"), (T.BACK, "cc:list")]))
    await cb.answer()


async def run_custom(target: Message, uid: int, c: dict) -> None:
    if c["streaming"]:
        await launch_stream(target, uid, c["command"])
    else:
        await R.run_and_report(target, uid, c["command"], display=f"🧩 {c['title']}")


@router.callback_query(F.data.startswith("p:cc:"))
async def cb_panel_buttons(cb: CallbackQuery) -> None:
    server = await R.panel_server(cb)
    if not server:
        return
    commands = await db.list_commands()
    rows = [[(f"{'📡' if c['streaming'] else '▶️'} {c['title']}"[:60], f"cc:run:{c['id']}")]
            for c in commands]
    rows.append([R.back_to_panel(server)])
    title = T.CC_RUN_TITLE if commands else T.CC_RUN_EMPTY
    await R.safe_edit(cb.message, title.format(server=R.esc(server)), R.kb(*rows))
    await cb.answer()


@router.callback_query(F.data.startswith("cc:run:"))
async def cb_run(cb: CallbackQuery) -> None:
    c = await db.get_command(int(cb.data.rsplit(":", 1)[1]))
    if not c:
        await cb.answer(T.NOT_FOUND, show_alert=True)
        return
    await cb.answer(T.RUNNING)
    await run_custom(cb.message, cb.from_user.id, c)


@router.callback_query(F.data.startswith("cc:del:"))
async def cb_delete(cb: CallbackQuery) -> None:
    c = await db.get_command(int(cb.data.rsplit(":", 1)[1]))
    if not c:
        await cb.answer(T.NOT_FOUND, show_alert=True)
        return
    await R.safe_edit(cb.message, T.CC_DELETE_CONFIRM.format(title=R.esc(c["title"])),
                      R.kb([(T.YES, f"cc:delok:{c['id']}"), (T.NO, f"cc:o:{c['id']}")]))
    await cb.answer()


@router.callback_query(F.data.startswith("cc:delok:"))
async def cb_delete_ok(cb: CallbackQuery) -> None:
    cmd_id = int(cb.data.rsplit(":", 1)[1])
    await db.delete_command(cmd_id)
    R.log.info("custom button deleted by %s: id=%s", cb.from_user.id, cmd_id)
    text, markup = await _list_view()
    await R.safe_edit(cb.message, f"{T.CC_DELETED}\n\n{text}", markup)
    await cb.answer()


@router.callback_query(F.data == "cc:add")
async def cb_add(cb: CallbackQuery, state: FSMContext) -> None:
    if await db.count_commands() >= db.MAX_CUSTOM_COMMANDS:
        await cb.answer(T.CC_LIMIT.format(n=db.MAX_CUSTOM_COMMANDS), show_alert=True)
        return
    await state.set_state(AddCmdState.title)
    await cb.message.answer(T.CC_ASK_TITLE)
    await cb.answer()


@router.message(AddCmdState.title, F.text)
async def add_title(message: Message, state: FSMContext) -> None:
    title = message.text.strip()
    if not title or len(title) > 32 or title in T.MENU_BUTTONS or title.startswith("/"):
        await message.answer(T.CC_BAD_TITLE)
        return
    if await db.get_command_by_title(title):
        await message.answer(T.CC_TAKEN)
        return
    await state.update_data(title=title)
    await state.set_state(AddCmdState.command)
    await message.answer(T.CC_ASK_COMMAND.format(title=R.esc(title)))


@router.message(AddCmdState.command, F.text)
async def add_command(message: Message, state: FSMContext) -> None:
    await state.update_data(command=message.text)
    await state.set_state(AddCmdState.mode)
    await message.answer(T.CC_ASK_MODE, reply_markup=R.kb(
        [(T.BTN_MODE_ONCE, "ccm:once"), (T.BTN_MODE_LIVE, "ccm:live")]))


@router.callback_query(AddCmdState.mode, F.data.startswith("ccm:"))
async def add_mode(cb: CallbackQuery, state: FSMContext) -> None:
    streaming = cb.data == "ccm:live"
    data = await state.get_data()
    await state.clear()
    try:
        await db.add_command(data["title"], data["command"], streaming)
    except aiosqlite.IntegrityError:
        await R.safe_edit(cb.message, T.CC_TAKEN)
        await cb.answer()
        return
    R.log.info("custom button added by %s: %s (live=%s)", cb.from_user.id, data["title"], streaming)
    await R.safe_edit(cb.message, T.CC_CREATED.format(title=R.esc(data["title"]),
                                                      kind=_kind(streaming)))
    await cb.answer()


# ---------- catch-all text: terminal command ----------

@router.message(F.text)
async def text_router(message: Message) -> None:
    uid = message.from_user.id
    text = message.text
    if text in T.LEGACY_BUTTONS:   # stale reply keyboard: never run its label as a command
        await message.answer(T.LEGACY_NOTICE, reply_markup=R.main_kb())
        return
    if _BOT_COMMAND_RE.match(text):   # unknown /command, not a path like /usr/bin/x
        await message.answer(T.HELP)
        return
    if R.is_direct(uid):
        await R.run_and_report(message, uid, text)
        return
    await message.answer(T.TERMINAL_IS_OFF, reply_markup=R.main_kb())
