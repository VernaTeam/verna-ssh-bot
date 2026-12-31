"""🛡 UFW management. The SSH port is never closed or deleted, and is opened before every enable."""

from __future__ import annotations

import re

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

import runtime as R
import texts as T
from ssh_client import SSHError

router = Router(name="firewall")

PORT_RE = re.compile(r"^(\d{1,5})(?::(\d{1,5}))?(?:/(tcp|udp))?$")
RULE_RE = re.compile(r"^\[\s*(\d+)\]\s+(.+)$")

_rules: dict[int, tuple[str, list[tuple[int, str]]]] = {}   # uid -> (server, [(num, rule)])


class FirewallState(StatesGroup):
    port = State()


def parse_port(text: str) -> str | None:
    """'8443', '8443/tcp', '6000:6010/udp' -> normalized ufw spec, else None."""
    m = PORT_RE.match(text.strip().lower())
    if not m:
        return None
    lo, hi, proto = int(m[1]), m[2] and int(m[2]), m[3]
    if not 1 <= lo <= 65535 or (hi is not None and not lo < hi <= 65535):
        return None
    if hi is not None and not proto:
        return None   # ufw requires a protocol for ranges
    spec = f"{lo}:{hi}" if hi else str(lo)
    return f"{spec}/{proto}" if proto else spec


def touches_port(spec: str, port: int) -> bool:
    nums = spec.split("/")[0].split(":")
    lo = int(nums[0])
    hi = int(nums[1]) if len(nums) > 1 else lo
    return lo <= port <= hi


def _menu_kb():
    return R.kb(
        [(T.BTN_FW_STATUS, "fw:status")],
        [(T.BTN_FW_OPEN, "fw:open"), (T.BTN_FW_CLOSE, "fw:close")],
        [(T.BTN_FW_DELETE, "fw:rules")],
        [(T.BTN_FW_ENABLE, "fw:enable"), (T.BTN_FW_DISABLE, "fw:disable")],
        [(T.BACK, "tl:menu")],
    )


async def _server(cb: CallbackQuery) -> str | None:
    name = R.active_server(cb.from_user.id)
    if name is None:
        await cb.answer(T.NO_SERVER, show_alert=True)
    return name


async def _ufw(target: Message, uid: int, server: str, cmd: str, title: str) -> None:
    s = R.SERVERS[server].sudo
    full = f"command -v ufw >/dev/null || {{ echo '{T.FW_NO_UFW}'; exit 1; }}; " + cmd.format(s=s)
    await R.run_and_report(target, uid, full, server=server,
                           header=f"🛡 {title} · <b>{R.esc(server)}</b>", display=title,
                           track_cwd=False)


@router.callback_query(F.data == "fw:menu")
async def cb_menu(cb: CallbackQuery) -> None:
    name = await _server(cb)
    if not name:
        return
    await R.safe_edit(cb.message, T.FW_TITLE.format(server=R.esc(name), port=R.SERVERS[name].port),
                      _menu_kb())
    await cb.answer()


@router.callback_query(F.data == "fw:status")
async def cb_status(cb: CallbackQuery) -> None:
    if name := await _server(cb):
        await cb.answer(T.RUNNING)
        await _ufw(cb.message, cb.from_user.id, name, "{s}ufw status verbose", T.BTN_FW_STATUS)


@router.callback_query(F.data.in_({"fw:open", "fw:close"}))
async def cb_ask_port(cb: CallbackQuery, state: FSMContext) -> None:
    if not await _server(cb):
        return
    action = "allow" if cb.data == "fw:open" else "deny"
    await state.set_state(FirewallState.port)
    await state.update_data(action=action)
    await cb.message.answer(T.FW_ASK_OPEN if action == "allow" else T.FW_ASK_CLOSE)
    await cb.answer()


@router.message(FirewallState.port, F.text)
async def port_value(message: Message, state: FSMContext) -> None:
    spec = parse_port(message.text)
    if spec is None:
        await message.answer(T.FW_BAD_PORT)
        return
    action = (await state.get_data())["action"]
    await state.clear()
    server = R.active_server(message.from_user.id)
    if server is None:
        await message.answer(T.NO_SERVER)
        return
    if action == "deny" and touches_port(spec, R.SERVERS[server].port):
        await message.answer(T.FW_SSH_PROTECTED)
        return
    R.log.warning("ufw %s %s on %s by %s", action, spec, server, message.from_user.id)
    title = T.BTN_FW_OPEN if action == "allow" else T.BTN_FW_CLOSE
    await _ufw(message, message.from_user.id, server, f"{{s}}ufw {action} {spec}", f"{title} {spec}")


@router.callback_query(F.data == "fw:rules")
async def cb_rules(cb: CallbackQuery) -> None:
    name = await _server(cb)
    if not name:
        return
    try:
        res = await R.clients[name].run(f"{R.SERVERS[name].sudo}ufw status numbered", timeout=20,
                                        track_cwd=False)
    except SSHError as e:
        await cb.answer(R.short(str(e), 180), show_alert=True)
        return
    rules = []
    for line in res.output.splitlines():
        m = RULE_RE.match(line.strip())
        if m:
            rules.append((int(m[1]), " ".join(m[2].split())))
    if not rules:
        await cb.answer(T.FW_RULES_EMPTY, show_alert=True)
        return
    _rules[cb.from_user.id] = (name, rules)
    rows = [[(f"[{n}] {r}"[:60], f"fw:rd:{i}")] for i, (n, r) in enumerate(rules[:40])]
    rows.append([(T.BACK, "fw:menu")])
    await R.safe_edit(cb.message, T.FW_RULES_TITLE, R.kb(*rows))
    await cb.answer()


def _rule(cb: CallbackQuery) -> tuple[str, int, str] | None:
    server, rules = _rules.get(cb.from_user.id, (None, []))
    idx = int(cb.data.rsplit(":", 1)[1])
    if server != R.active_server(cb.from_user.id) or idx >= len(rules):
        return None
    return server, *rules[idx]


def _is_ssh_rule(rule: str, ssh_port: int) -> bool:
    target = rule.split()[0]
    if target.lower() in ("openssh", "ssh"):
        return True
    try:
        return touches_port(target, ssh_port)
    except ValueError:
        return False


@router.callback_query(F.data.startswith("fw:rd:"))
async def cb_rule_delete(cb: CallbackQuery) -> None:
    hit = _rule(cb)
    if hit is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    server, _, rule = hit
    if _is_ssh_rule(rule, R.SERVERS[server].port) and "ALLOW" in rule.upper():
        await cb.answer(T.FW_SSH_PROTECTED, show_alert=True)
        return
    idx = cb.data.rsplit(":", 1)[1]
    await R.safe_edit(cb.message, T.FW_DELETE_CONFIRM.format(rule=R.esc(rule)),
                      R.kb([(T.YES, f"fw:rdok:{idx}"), (T.NO, "fw:rules")]))
    await cb.answer()


@router.callback_query(F.data.startswith("fw:rdok:"))
async def cb_rule_delete_ok(cb: CallbackQuery) -> None:
    hit = _rule(cb)
    if hit is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    server, num, rule = hit
    _rules.pop(cb.from_user.id, None)   # numbers shift after a delete
    await cb.answer(T.RUNNING)
    await R.safe_edit(cb.message, T.FW_DELETE_CONFIRM.format(rule=R.esc(rule)))
    R.log.warning("ufw delete [%s] %s on %s by %s", num, rule, server, cb.from_user.id)
    await _ufw(cb.message, cb.from_user.id, server, f"{{s}}ufw --force delete {num}",
               f"{T.BTN_FW_DELETE} [{num}]")


@router.callback_query(F.data.in_({"fw:enable", "fw:disable"}))
async def cb_toggle(cb: CallbackQuery) -> None:
    name = await _server(cb)
    if not name:
        return
    if cb.data == "fw:enable":
        text = T.FW_ENABLE_CONFIRM.format(port=R.SERVERS[name].port)
    else:
        text = T.FW_DISABLE_CONFIRM
    await R.safe_edit(cb.message, text, R.kb([(T.YES, cb.data + "ok"), (T.NO, "fw:menu")]))
    await cb.answer()


@router.callback_query(F.data.in_({"fw:enableok", "fw:disableok"}))
async def cb_toggle_ok(cb: CallbackQuery) -> None:
    name = await _server(cb)
    if not name:
        return
    await cb.answer(T.RUNNING)
    port = R.SERVERS[name].port
    R.log.warning("ufw %s on %s by %s", cb.data, name, cb.from_user.id)
    if cb.data == "fw:enableok":
        # ALWAYS allow SSH first, then enable: prevents lockout.
        cmd = f"{{s}}ufw allow {port}/tcp && {{s}}ufw --force enable && {{s}}ufw status verbose"
        title = T.BTN_FW_ENABLE
    else:
        cmd = "{s}ufw disable"
        title = T.BTN_FW_DISABLE
    await R.safe_edit(cb.message, T.FW_TITLE.format(server=R.esc(name), port=port), _menu_kb())
    await _ufw(cb.message, cb.from_user.id, name, cmd, title)


if __name__ == "__main__":
    assert parse_port("8443") == "8443"
    assert parse_port("8443/TCP") == "8443/tcp"
    assert parse_port("6000:6010/udp") == "6000:6010/udp"
    assert parse_port("6000:6010") is None and parse_port("70000") is None
    assert parse_port("22; rm -rf /") is None
    assert touches_port("20:30/tcp", 22) and not touches_port("80", 22)
    assert _is_ssh_rule("22/tcp ALLOW IN Anywhere", 22)
    assert _is_ssh_rule("OpenSSH ALLOW IN Anywhere", 2222)
    assert not _is_ssh_rule("80/tcp ALLOW IN Anywhere", 22)
    assert RULE_RE.match("[ 3] 443/tcp (v6)   ALLOW IN    Anywhere (v6)")
    print("firewall.py OK")
