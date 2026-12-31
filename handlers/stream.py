"""📡 Live output: one message edited every few seconds, with a stop button and a hard ceiling."""

from __future__ import annotations

import asyncio
import collections
import itertools
import shlex
import time

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

import db
import runtime as R
import texts as T
from ssh_client import SSHClient, SSHError, strip_ansi

router = Router(name="stream")

STREAM_INTERVAL = 3.0          # seconds between edits (Telegram rejects faster)
STREAM_TAIL_CHARS = 3300
MAX_STREAMS_PER_USER = 3

_streams: dict[int, tuple[int, asyncio.Event]] = {}   # stream id -> (user id, stop event)
_ids = itertools.count(1)
_live_services: dict[int, list[str]] = {}              # user id -> services shown in the picker


class StreamState(StatesGroup):
    command = State()


def journal_cmd(sudo: str, unit: str | None = None) -> str:
    target = f" -u {shlex.quote(unit)}" if unit else ""
    return f"{sudo}journalctl{target} -f -n 30 --no-pager -o short-iso"


async def _run_stream(msg: Message, uid: int, server: str, client: SSHClient,
                      command: str, stop: asyncio.Event, sid: int) -> None:
    header = T.LIVE_HEADER.format(server=R.esc(server), command=R.esc(R.short(command, 50)))
    buf: collections.deque[str] = collections.deque(maxlen=300)
    stop_kb = R.kb([(T.RUN_STOP, f"ls:stop:{sid}")])
    max_seconds = R.settings.get("stream_minutes", 10) * 60
    conn = process = reader = None

    def body() -> str:
        text = "\n".join(buf)[-STREAM_TAIL_CHARS:]
        return f"<pre>{R.esc(text) or '…'}</pre>"

    try:
        try:
            conn, process = await client.open_stream(command)
        except SSHError as e:
            await R.safe_edit(msg, f"{header}\n{R.error_text(e, server)}")
            return

        async def read() -> None:
            try:
                async for line in process.stdout:
                    buf.append(strip_ansi(line.rstrip("\n")))
            except Exception:
                pass

        reader = asyncio.create_task(read())
        start = time.monotonic()
        last = ""
        while True:
            try:
                await asyncio.wait_for(stop.wait(), STREAM_INTERVAL)
            except asyncio.TimeoutError:
                pass
            done = stop.is_set() or reader.done() or time.monotonic() - start > max_seconds
            if done:
                break
            current = body()
            if current != last:
                await R.safe_edit(msg, f"{header}\n{current}", stop_kb)
                last = current

        reason = (T.LIVE_STOPPED if stop.is_set()
                  else T.LIVE_ENDED if reader.done()
                  else T.LIVE_TIMEOUT.format(m=max_seconds // 60))
        await R.safe_edit(msg, f"{header}\n{reason}\n{body()}")
    finally:
        _streams.pop(sid, None)
        if reader is not None:
            reader.cancel()
        if conn is not None:
            conn.close()   # closing the dedicated connection kills `tail -f` & co.
            try:
                await asyncio.wait_for(conn.wait_closed(), 5)
            except Exception:
                pass


async def launch_stream(target: Message, uid: int, command: str) -> None:
    server = R.active_server(uid)
    if server is None:
        await target.answer(T.NO_SERVER)
        return
    if sum(1 for u, _ in _streams.values() if u == uid) >= MAX_STREAMS_PER_USER:
        await target.answer(T.LIVE_LIMIT.format(n=MAX_STREAMS_PER_USER))
        return
    sid = next(_ids)
    stop = asyncio.Event()
    _streams[sid] = (uid, stop)
    R.log.info("STREAM by %s on %s: %s", uid, server, command)
    msg = await target.answer(T.LIVE_STARTING, reply_markup=R.kb([(T.RUN_STOP, f"ls:stop:{sid}")]))
    asyncio.create_task(_run_stream(msg, uid, server, R.clients[server], command, stop, sid))


@router.callback_query(F.data.startswith("ls:stop:"))
async def cb_stop(cb: CallbackQuery) -> None:
    entry = _streams.get(int(cb.data.rsplit(":", 1)[1]))
    if entry and entry[0] == cb.from_user.id:
        entry[1].set()
        await cb.answer(T.RUN_STOPPING)
    else:
        await cb.answer(T.RUN_GONE)


@router.callback_query(F.data.startswith("p:live:"))
async def cb_live_open(cb: CallbackQuery) -> None:
    server = await R.panel_server(cb)
    if not server:
        return
    services = await db.list_services(server)
    _live_services[cb.from_user.id] = services
    rows = [[(f"📜 {s}", f"ls:svc:{i}")] for i, s in enumerate(services[:20])]
    rows.append([(T.BTN_LIVE_JOURNAL, "ls:journal")])
    rows.append([(T.BTN_LIVE_CUSTOM, "ls:custom")])
    rows.append([R.back_to_panel(server)])
    await R.safe_edit(cb.message, T.LIVE_TITLE.format(server=R.esc(server)), R.kb(*rows))
    await cb.answer()


@router.callback_query(F.data.startswith("ls:svc:"))
async def cb_live_service(cb: CallbackQuery) -> None:
    idx = int(cb.data.rsplit(":", 1)[1])
    services = _live_services.get(cb.from_user.id, [])
    server = R.active_server(cb.from_user.id)
    if idx >= len(services) or server is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    await cb.answer()
    await launch_stream(cb.message, cb.from_user.id,
                        journal_cmd(R.SERVERS[server].sudo, services[idx]))


@router.callback_query(F.data == "ls:journal")
async def cb_live_journal(cb: CallbackQuery) -> None:
    server = R.active_server(cb.from_user.id)
    if server is None:
        await cb.answer(T.NO_SERVER, show_alert=True)
        return
    await cb.answer()
    await launch_stream(cb.message, cb.from_user.id, journal_cmd(R.SERVERS[server].sudo))


@router.callback_query(F.data == "ls:custom")
async def cb_live_custom(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(StreamState.command)
    await cb.message.answer(T.LIVE_ASK)
    await cb.answer()


@router.message(StreamState.command, F.text)
async def stream_command(message: Message, state: FSMContext) -> None:
    await state.clear()
    await launch_stream(message, message.from_user.id, message.text)
