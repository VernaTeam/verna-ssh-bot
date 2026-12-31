"""🧰 systemd services on an allowlist: live state icons, actions, logs, add from running units."""

from __future__ import annotations

import re
import shlex

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

import db
import runtime as R
import texts as T
from handlers.stream import journal_cmd, launch_stream
from ssh_client import SSHError

router = Router(name="services")

SERVICE_RE = re.compile(r"^[A-Za-z0-9@._:\\-]{1,96}$")
SSH_SERVICE_NAMES = {"ssh", "sshd", "ssh.service", "sshd.service", "ssh.socket"}
PICK_PAGE = 24
STATE_ICONS = {"active": "🟢", "inactive": "🔴", "failed": "⚠️", "activating": "🟡",
               "deactivating": "🟡", "reloading": "🟡"}

# user id -> (server, services) shown in the last list; callbacks carry an index into it
_cache: dict[int, tuple[str, list[str]]] = {}
_pick: dict[int, tuple[str, list[str]]] = {}


class AddService(StatesGroup):
    name = State()


def is_ssh_service(s: str) -> bool:
    return s.strip().lower() in SSH_SERVICE_NAMES


async def _states(server: str, services: list[str]) -> list[str]:
    if not services:
        return []
    args = " ".join(shlex.quote(s) for s in services)
    try:
        res = await R.clients[server].run(f"systemctl is-active {args}", timeout=20,
                                          track_cwd=False)
        lines = res.output.splitlines()
    except SSHError:
        lines = []
    return [lines[i].strip() if i < len(lines) else "?" for i in range(len(services))]


async def _render(uid: int) -> tuple[str, object] | None:
    server = R.active_server(uid)
    if server is None:
        return None
    services = await db.list_services(server)
    _cache[uid] = (server, services)
    states = await _states(server, services)
    rows = [[(f"{STATE_ICONS.get(st, '⚪️')} {s}"[:60], f"svc:o:{i}")]
            for i, (s, st) in enumerate(zip(services, states))]
    rows.append([(T.BTN_SVC_ADD, "svc:add"), (T.BTN_REFRESH, "svc:list")])
    rows.append([R.back_to_panel(server)])
    title = T.SVC_TITLE if services else T.SVC_EMPTY
    return title.format(server=R.esc(server)), R.kb(*rows)


@router.callback_query(F.data.startswith("p:svc:"))
async def cb_open_panel(cb: CallbackQuery) -> None:
    if await R.panel_server(cb):
        await R.safe_edit(cb.message, *await _render(cb.from_user.id))
        await cb.answer()


@router.callback_query(F.data == "svc:list")
async def cb_list(cb: CallbackQuery) -> None:
    view = await _render(cb.from_user.id)
    if view is None:
        await cb.answer(T.NO_SERVER, show_alert=True)
        return
    await R.safe_edit(cb.message, *view)
    await cb.answer()


def _resolve(cb: CallbackQuery) -> tuple[str, str] | None:
    """(server, service) for an index callback, or None if the list is stale."""
    idx = int(cb.data.rsplit(":", 1)[1])
    server, services = _cache.get(cb.from_user.id, (None, []))
    if server != R.active_server(cb.from_user.id) or idx >= len(services):
        return None
    return server, services[idx]


@router.callback_query(F.data.startswith("svc:o:"))
async def cb_open(cb: CallbackQuery) -> None:
    hit = _resolve(cb)
    if hit is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    server, svc = hit
    idx = cb.data.rsplit(":", 1)[1]
    q = shlex.quote(svc)
    try:
        res = await R.clients[server].run(
            f"systemctl is-active {q}; systemctl is-enabled {q} 2>/dev/null || echo unknown",
            timeout=20, track_cwd=False)
        state, _, enabled = res.output.partition("\n")
    except SSHError as e:
        await cb.answer(R.short(str(e), 150), show_alert=True)
        return
    text = T.SVC_CARD.format(
        svc=R.esc(svc), state=f"{STATE_ICONS.get(state.strip(), '⚪️')} {R.esc(state.strip())}",
        enabled=R.esc(enabled.strip() or "?"))
    await R.safe_edit(cb.message, text, R.kb(
        [(T.BTN_SVC_STATUS, f"svc:do:status:{idx}"), (T.BTN_SVC_LOGS, f"svc:do:logs:{idx}")],
        [(T.BTN_SVC_RESTART, f"svc:do:restart:{idx}"), (T.BTN_SVC_LIVE, f"svc:live:{idx}")],
        [(T.BTN_SVC_START, f"svc:do:start:{idx}"), (T.BTN_SVC_STOP, f"svc:stop:{idx}")],
        [(T.BTN_SVC_REMOVE, f"svc:rm:{idx}"), (T.BACK, "svc:list")],
    ))
    await cb.answer()


def _action_cmd(sudo: str, action: str, svc: str) -> str:
    q = shlex.quote(svc)
    if action == "status":
        return f"systemctl status {q} --no-pager -l -n 20"
    if action == "logs":
        return f"{sudo}journalctl -u {q} -n 100 --no-pager -o short-iso"
    return (f"{sudo}systemctl {action} {q} && echo '— OK —' || echo '— FAILED —'; "
            f"sleep 1; systemctl is-active {q}")


async def _do(cb: CallbackQuery, server: str, action: str, svc: str) -> None:
    R.log.warning("systemctl %s %s on %s by %s", action, svc, server, cb.from_user.id)
    await R.run_and_report(cb.message, cb.from_user.id,
                           _action_cmd(R.SERVERS[server].sudo, action, svc), server=server,
                           header=f"🧰 {action} <code>{R.esc(svc)}</code>",
                           display=f"{action} {svc}", track_cwd=False)


@router.callback_query(F.data.startswith("svc:do:"))
async def cb_do(cb: CallbackQuery) -> None:
    action = cb.data.split(":")[2]
    hit = _resolve(cb)
    if hit is None or action not in {"status", "logs", "restart", "start", "stop"}:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    server, svc = hit
    if action == "stop" and is_ssh_service(svc):
        await cb.answer(T.SVC_SSH_BLOCKED, show_alert=True)
        return
    await cb.answer(T.RUNNING)
    await _do(cb, server, action, svc)


@router.callback_query(F.data.startswith("svc:stop:"))
async def cb_stop(cb: CallbackQuery) -> None:
    hit = _resolve(cb)
    if hit is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    if is_ssh_service(hit[1]):
        await cb.answer(T.SVC_SSH_BLOCKED, show_alert=True)
        return
    idx = cb.data.rsplit(":", 1)[1]
    await R.safe_edit(cb.message, T.SVC_STOP_CONFIRM.format(svc=R.esc(hit[1])),
                      R.kb([(T.YES, f"svc:do:stop:{idx}"), (T.NO, f"svc:o:{idx}")]))
    await cb.answer()


@router.callback_query(F.data.startswith("svc:live:"))
async def cb_live(cb: CallbackQuery) -> None:
    hit = _resolve(cb)
    if hit is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    await cb.answer()
    server, svc = hit
    await launch_stream(cb.message, cb.from_user.id, journal_cmd(R.SERVERS[server].sudo, svc))


@router.callback_query(F.data.startswith("svc:rm:"))
async def cb_remove(cb: CallbackQuery) -> None:
    hit = _resolve(cb)
    if hit is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    idx = cb.data.rsplit(":", 1)[1]
    await R.safe_edit(cb.message, T.SVC_REMOVE_CONFIRM.format(svc=R.esc(hit[1])),
                      R.kb([(T.YES, f"svc:rmok:{idx}"), (T.NO, f"svc:o:{idx}")]))
    await cb.answer()


@router.callback_query(F.data.startswith("svc:rmok:"))
async def cb_remove_ok(cb: CallbackQuery) -> None:
    hit = _resolve(cb)
    if hit is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    await db.delete_service(*hit)
    R.log.info("service-allow remove by %s on %s: %s", cb.from_user.id, *hit)
    view = await _render(cb.from_user.id)
    if view is not None:
        await R.safe_edit(cb.message, f"{T.SVC_REMOVED}\n\n{view[0]}", view[1])
    await cb.answer()


# ---------- add ----------

@router.callback_query(F.data == "svc:add")
async def cb_add(cb: CallbackQuery) -> None:
    await R.safe_edit(cb.message, T.SVC_ADD_HOW, R.kb(
        [(T.BTN_SVC_PICK, "svc:pick:0")], [(T.BTN_SVC_TYPE, "svc:type")], [(T.BACK, "svc:list")]))
    await cb.answer()


@router.callback_query(F.data == "svc:type")
async def cb_type(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddService.name)
    await cb.message.answer(T.SVC_ASK_NAME)
    await cb.answer()


async def _add(uid: int, server: str, svc: str) -> None:
    await db.add_service(server, svc)
    R.log.info("service-allow add by %s on %s: %s", uid, server, svc)


@router.message(AddService.name, F.text)
async def add_typed(message: Message, state: FSMContext) -> None:
    svc = message.text.strip()
    if not SERVICE_RE.match(svc):
        await message.answer(T.SVC_BAD_NAME)
        return
    await state.clear()
    server = R.active_server(message.from_user.id)
    if server is None:
        await message.answer(T.NO_SERVER)
        return
    await _add(message.from_user.id, server, svc)
    view = await _render(message.from_user.id)
    await message.answer(f"{T.SVC_ADDED.format(svc=R.esc(svc))}\n\n{view[0]}",
                         reply_markup=view[1])


async def _pick_view(uid: int, page: int) -> tuple[str, object]:
    server, units = _pick[uid]
    allowed = set(await db.list_services(server))
    pages = max(1, (len(units) + PICK_PAGE - 1) // PICK_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = list(enumerate(units))[page * PICK_PAGE:(page + 1) * PICK_PAGE]
    rows, pair = [], []
    for i, u in chunk:
        short_name = u.removesuffix(".service")
        pair.append((("✅ " if short_name in allowed else "") + short_name[:28],
                     f"svc:pk:{i}:{page}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    rows.append(pair)
    if pages > 1:
        rows.append([("◀️", f"svc:pick:{page - 1}"), (f"{page + 1}/{pages}", "noop"),
                     ("▶️", f"svc:pick:{page + 1}")])
    rows.append([(T.BACK, "svc:list")])
    return T.SVC_PICK_TITLE.format(n=len(units)), R.kb(*rows)


@router.callback_query(F.data.startswith("svc:pick:"))
async def cb_pick(cb: CallbackQuery) -> None:
    uid = cb.from_user.id
    server = R.active_server(uid)
    if server is None:
        await cb.answer(T.NO_SERVER, show_alert=True)
        return
    page = int(cb.data.rsplit(":", 1)[1])
    if page == 0 or uid not in _pick or _pick[uid][0] != server:
        try:
            res = await R.clients[server].run(
                "systemctl list-units --type=service --state=running --no-legend --plain "
                "--no-pager | awk '{print $1}'", timeout=20, track_cwd=False)
        except SSHError as e:
            await cb.answer(R.short(str(e), 150), show_alert=True)
            return
        units = [u for u in res.output.split() if u.endswith(".service")]
        if not units:
            await cb.answer(T.SVC_PICK_EMPTY, show_alert=True)
            return
        _pick[uid] = (server, units)
    await R.safe_edit(cb.message, *await _pick_view(uid, page))
    await cb.answer()


@router.callback_query(F.data.startswith("svc:pk:"))
async def cb_pick_one(cb: CallbackQuery) -> None:
    uid = cb.from_user.id
    _, _, idx, page = cb.data.split(":")
    server = R.active_server(uid)
    if uid not in _pick or _pick[uid][0] != server or int(idx) >= len(_pick[uid][1]):
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    unit = _pick[uid][1][int(idx)]
    svc = unit.removesuffix(".service")
    if svc in await db.list_services(server):
        await db.delete_service(server, svc)
        await cb.answer(T.SVC_REMOVED)
    else:
        await _add(uid, server, svc)
        await cb.answer(T.SVC_ADDED.format(svc=svc))
    await R.safe_edit(cb.message, *await _pick_view(uid, int(page)))
