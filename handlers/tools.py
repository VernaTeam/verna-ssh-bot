"""Dashboard and the 🛠 tools menu: restart project, reboot with watch, diagnostics, cleanup."""

from __future__ import annotations

import asyncio
import time

from aiogram import F, Router
from aiogram.types import CallbackQuery

import probes
import runtime as R
import texts as T
from ssh_client import SSHError

router = Router(name="tools")

REBOOT_WATCH_SECONDS = 300


# ---------- dashboard ----------

async def _dashboard_text(name: str) -> str:
    try:
        res = await R.clients[name].run(probes.STATUS_CMD, timeout=30, track_cwd=False)
    except SSHError as e:
        return R.error_text(e, name)
    return probes.render_status(name, probes.parse_status(res.output), R.esc)


def _dash_kb(name: str):
    return R.kb([(T.BTN_REFRESH, f"p:dash:{name}"), R.back_to_panel(name)])


@router.callback_query(F.data.startswith("p:dash:"))
async def cb_dashboard(cb: CallbackQuery) -> None:
    name = await R.panel_server(cb)
    if not name:
        return
    await cb.answer(T.RUNNING)
    await R.safe_edit(cb.message, await _dashboard_text(name), _dash_kb(name))


# ---------- tools menu ----------

def _tools_view(name: str) -> tuple[str, object]:
    return T.TOOLS_TITLE.format(server=R.esc(name)), R.kb(
        [(T.BTN_RESTART_PROJECT, "tl:restart"), (T.BTN_REBOOT, "tl:reboot")],
        [(T.BTN_PORTS, "tl:ports"), (T.BTN_PROCS, "tl:procs")],
        [(T.BTN_DISK, "tl:disk"), (T.BTN_UPDATES, "tl:updates")],
        [(T.BTN_LOGINS, "tl:logins"), (T.BTN_PING, "tl:ping")],
        [(T.BTN_FIREWALL, "fw:menu"), (T.BTN_CLEAN, "tl:clean")],
        [R.back_to_panel(name)],
    )


@router.callback_query(F.data.startswith("p:tools:"))
async def cb_tools_open(cb: CallbackQuery) -> None:
    if name := await R.panel_server(cb):
        await R.safe_edit(cb.message, *_tools_view(name))
        await cb.answer()


@router.callback_query(F.data == "tl:menu")
async def cb_tools(cb: CallbackQuery) -> None:
    name = R.active_server(cb.from_user.id)
    if name is None:
        await cb.answer(T.NO_SERVER, show_alert=True)
        return
    await R.safe_edit(cb.message, *_tools_view(name))
    await cb.answer()


async def _server_or_alert(cb: CallbackQuery) -> str | None:
    name = R.active_server(cb.from_user.id)
    if name is None:
        await cb.answer(T.NO_SERVER, show_alert=True)
    return name


# Read-only diagnostics: callback -> (title, command builder taking the sudo prefix)
_DIAG = {
    "tl:ports": (T.BTN_PORTS, lambda s: f"{s}ss -tulpn 2>/dev/null || {s}netstat -tulpn"),
    "tl:procs": (T.BTN_PROCS,
                 lambda s: "ps -eo pid,user,pcpu,pmem,etime,comm --sort=-pcpu | head -n 20"),
    "tl:disk": (T.BTN_DISK,
                lambda s: "df -h -x tmpfs -x devtmpfs 2>/dev/null; echo; "
                          f"{s}du -xh / --max-depth=2 2>/dev/null | sort -rh | head -n 15"),
    "tl:updates": (T.BTN_UPDATES,
                   lambda s: "if command -v apt >/dev/null; then "
                             "n=$(apt list --upgradable 2>/dev/null | tail -n +2 | wc -l); "
                             "echo \"upgradable: $n\"; apt list --upgradable 2>/dev/null | tail -n +2 | head -n 40; "
                             "[ -f /var/run/reboot-required ] && echo '⚠️ reboot required'; "
                             "elif command -v dnf >/dev/null; then dnf -q check-update | head -n 40; "
                             "else echo 'unknown package manager'; fi"),
    "tl:logins": (T.BTN_LOGINS,
                  lambda s: "who; echo; last -n 15 -a 2>/dev/null | head -n 17; echo; "
                            f"{s}lastb -n 10 -a 2>/dev/null | head -n 12"),
}


@router.callback_query(F.data.in_(set(_DIAG)))
async def cb_diag(cb: CallbackQuery) -> None:
    name = await _server_or_alert(cb)
    if not name:
        return
    title, build = _DIAG[cb.data]
    await cb.answer(T.RUNNING)
    await R.run_and_report(cb.message, cb.from_user.id, build(R.SERVERS[name].sudo),
                           header=f"{title} · <b>{R.esc(name)}</b>", display=title,
                           track_cwd=False)


# ---------- ping ----------

async def tcp_ping(host: str, port: int, timeout: float = 5.0) -> tuple[bool, str]:
    start = time.monotonic()
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True, f"{(time.monotonic() - start) * 1000:.0f}"
    except asyncio.TimeoutError:
        return False, "timeout"
    except OSError as e:
        return False, e.strerror or str(e)


@router.callback_query(F.data == "tl:ping")
async def cb_ping(cb: CallbackQuery) -> None:
    name = await _server_or_alert(cb)
    if not name:
        return
    await cb.answer()
    cfg = R.SERVERS[name]
    ok, info = await tcp_ping(cfg.host, cfg.port)
    tpl = T.PING_OK if ok else T.PING_FAIL
    await cb.message.answer(tpl.format(name=R.esc(name), host=R.esc(cfg.host), port=cfg.port,
                                       ms=info, err=R.esc(info)))


# ---------- restart project ----------

@router.callback_query(F.data == "tl:restart")
async def cb_restart(cb: CallbackQuery) -> None:
    name = await _server_or_alert(cb)
    if not name:
        return
    cmd = R.SERVERS[name].restart_command
    if not cmd:
        await cb.answer()
        await cb.message.answer(T.NO_RESTART_CMD.format(name=R.esc(name)))
        return
    await cb.answer()
    await cb.message.answer(
        T.RESTART_CONFIRM.format(name=R.esc(name), cmd=R.esc(cmd)),
        reply_markup=R.kb([(T.YES, f"tl:restartok:{name}"), (T.NO, "close")]),
    )


@router.callback_query(F.data.startswith("tl:restartok:"))
async def cb_restart_ok(cb: CallbackQuery) -> None:
    name = cb.data.split(":", 2)[2]
    if name not in R.SERVERS or not R.SERVERS[name].restart_command:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    await cb.answer(T.RUNNING)
    await R.safe_edit(cb.message, T.RESTART_CONFIRM.format(
        name=R.esc(name), cmd=R.esc(R.SERVERS[name].restart_command)))
    R.log.warning("RESTART PROJECT on %s by %s", name, cb.from_user.id)
    await R.run_and_report(cb.message, cb.from_user.id, R.SERVERS[name].restart_command,
                           server=name, header=f"{T.BTN_RESTART_PROJECT} · <b>{R.esc(name)}</b>",
                           track_cwd=False)


# ---------- reboot (with watch until it is back) ----------

@router.callback_query(F.data == "tl:reboot")
async def cb_reboot(cb: CallbackQuery) -> None:
    name = await _server_or_alert(cb)
    if not name:
        return
    await cb.answer()
    await cb.message.answer(
        T.REBOOT_CONFIRM.format(name=R.esc(name)),
        reply_markup=R.kb([(T.YES, f"tl:rebootok:{name}"), (T.NO, "close")]),
    )


@router.callback_query(F.data.startswith("tl:rebootok:"))
async def cb_reboot_ok(cb: CallbackQuery) -> None:
    name = cb.data.split(":", 2)[2]
    if name not in R.SERVERS:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    await cb.answer()
    cfg = R.SERVERS[name]
    client = R.clients[name]
    # Detach the reboot so the command returns before the connection drops.
    cmd = f"nohup sh -c 'sleep 2; {cfg.sudo}systemctl reboot || {cfg.sudo}reboot' >/dev/null 2>&1 &"
    if not cfg.is_root:
        cmd = f"{cfg.sudo}true && {cmd}"   # fail fast if passwordless sudo is missing
    try:
        res = await client.run(cmd, timeout=20, track_cwd=False)
        if res.exit_status != 0:
            await R.safe_edit(cb.message, T.REBOOT_FAILED.format(out=R.esc(res.output[:1500])))
            return
    except SSHError as e:
        await R.safe_edit(cb.message, R.error_text(e, name))
        return
    R.log.warning("REBOOT %s by %s", name, cb.from_user.id)
    await client.close()
    start = time.monotonic()
    await R.safe_edit(cb.message, T.REBOOT_SENT.format(name=R.esc(name), s=0))
    went_down = False
    await asyncio.sleep(8)
    while (elapsed := time.monotonic() - start) < REBOOT_WATCH_SECONDS:
        up, _ = await tcp_ping(cfg.host, cfg.port, timeout=4)
        if not up:
            went_down = True
        elif went_down or elapsed > 60:
            try:
                await R.new_client(cfg).test()
                await R.safe_edit(cb.message, T.REBOOT_BACK.format(name=R.esc(name), s=round(elapsed)))
                return
            except SSHError:
                pass   # port open but sshd not ready yet
        await R.safe_edit(cb.message, T.REBOOT_SENT.format(name=R.esc(name), s=round(elapsed)))
        await asyncio.sleep(6)
    await R.safe_edit(cb.message, T.REBOOT_NOT_BACK.format(name=R.esc(name), s=REBOOT_WATCH_SECONDS))


# ---------- conservative cleanup ----------

def _clean_cmd(sudo: str) -> str:
    return (
        "echo \"free before: $(df -h / | awk 'NR==2{print $4}')\"; "
        f"command -v apt-get >/dev/null && {sudo}apt-get clean; "
        f"command -v journalctl >/dev/null && {sudo}journalctl --vacuum-time=7d 2>&1 | tail -n 1; "
        f"{sudo}find /tmp /var/tmp -xdev -type f -atime +7 -delete 2>/dev/null; "
        "echo \"free after:  $(df -h / | awk 'NR==2{print $4}')\""
    )


@router.callback_query(F.data == "tl:clean")
async def cb_clean(cb: CallbackQuery) -> None:
    name = await _server_or_alert(cb)
    if not name:
        return
    await cb.answer()
    await cb.message.answer(T.CLEAN_CONFIRM,
                            reply_markup=R.kb([(T.YES, f"tl:cleanok:{name}"), (T.NO, "close")]))


@router.callback_query(F.data.startswith("tl:cleanok:"))
async def cb_clean_ok(cb: CallbackQuery) -> None:
    name = cb.data.split(":", 2)[2]
    if name not in R.SERVERS:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    await cb.answer(T.RUNNING)
    await R.safe_edit(cb.message, T.CLEAN_CONFIRM)
    R.log.warning("clean by %s on %s", cb.from_user.id, name)
    await R.run_and_report(cb.message, cb.from_user.id, _clean_cmd(R.SERVERS[name].sudo),
                           server=name, header=f"{T.BTN_CLEAN} · <b>{R.esc(name)}</b>",
                           display=T.BTN_CLEAN, track_cwd=False)
