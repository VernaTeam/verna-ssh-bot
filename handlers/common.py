"""/start, /help, /cancel, settings, and callbacks shared by every screen."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

import db
import runtime as R
import texts as T
from handlers.servers import list_view

router = Router(name="common")


class SettingState(StatesGroup):
    value = State()


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    # A message carries one keyboard: this one only installs the reply keyboard,
    # which stays after the message is deleted. The server list is what the user sees.
    carrier = await message.answer(T.START, reply_markup=R.main_kb())
    await carrier.delete()
    text, markup = list_view(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@router.message(Command("help"))
@router.message(F.text == T.BTN_HELP)
async def cmd_help(message: Message) -> None:
    await message.answer(T.HELP, reply_markup=R.main_kb())


@router.message(Command("cancel"))
@router.message(F.text == T.BTN_CANCEL)
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(T.CANCELLED, reply_markup=R.main_kb())


@router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery) -> None:
    await cb.answer()


@router.callback_query(F.data == "close")
async def cb_close(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await R.safe_edit(cb.message, T.CANCELLED)
    await cb.answer()


@router.callback_query(F.data.startswith("run:stop:"))
async def cb_run_stop(cb: CallbackQuery) -> None:
    run_id = int(cb.data.rsplit(":", 1)[1])
    if R.cancel_run(run_id, cb.from_user.id):
        await cb.answer(T.RUN_STOPPING)
    else:
        await cb.answer(T.RUN_GONE)


# ---------- settings ----------

def _settings_kb():
    return R.kb(*[[(f"{label}: {R.settings.get(key)}", f"set:{key}")]
                  for key, label in T.SETTING_LABELS.items()])


@router.message(Command("settings"))
@router.message(F.text == T.BTN_SETTINGS)
async def cmd_settings(message: Message) -> None:
    await message.answer(T.SETTINGS_TITLE, reply_markup=_settings_kb())


@router.callback_query(F.data.startswith("set:"))
async def cb_setting_pick(cb: CallbackQuery, state: FSMContext) -> None:
    key = cb.data.split(":", 1)[1]
    if key not in db.SETTING_BOUNDS:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    lo, hi = db.SETTING_BOUNDS[key]
    await state.set_state(SettingState.value)
    await state.update_data(key=key)
    await cb.message.answer(T.SETTING_ASK.format(
        label=T.SETTING_LABELS[key], value=R.settings.get(key), lo=lo, hi=hi))
    await cb.answer()


@router.message(SettingState.value, F.text)
async def setting_value(message: Message, state: FSMContext) -> None:
    key = (await state.get_data())["key"]
    lo, hi = db.SETTING_BOUNDS[key]
    raw = message.text.strip()
    if not raw.isdigit() or not lo <= int(raw) <= hi:
        await message.answer(T.SETTING_BAD.format(lo=lo, hi=hi))
        return
    await state.clear()
    await db.set_setting(key, int(raw))
    await R.load_settings()
    if key == "connect_timeout":
        for c in R.clients.values():
            c.connect_timeout = R.settings[key]
    R.log.info("setting %s=%s by %s", key, raw, message.from_user.id)
    await message.answer(T.SETTING_SAVED.format(label=T.SETTING_LABELS[key], value=raw),
                         reply_markup=_settings_kb())
