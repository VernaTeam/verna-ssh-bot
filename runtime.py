"""
Shared in-process state and helpers used by every handler module.

- SERVERS / clients: decrypted server registry and one SSHClient per server.
- Per-admin state (active server, terminal mode) is cached here and persisted in db.
- settings: tunables cached from db.settings.
"""

from __future__ import annotations

import asyncio
import html
import itertools
import logging
import time
from datetime import datetime

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

import crypto
import db
import texts as T
from ssh_client import AuthError, HostKeyMismatch, ServerConfig, SSHClient, SSHError

log = logging.getLogger("sshbot")

SERVERS: dict[str, ServerConfig] = {}
clients: dict[str, SSHClient] = {}
settings: dict[str, int] = {}
_users: dict[int, dict] = {}

OUTPUT_INLINE_LIMIT = 3500
MAX_RUNS_PER_USER = 4
_runs: dict[int, tuple[int, asyncio.Task]] = {}     # run id -> (user id, task)
_run_ids = itertools.count(1)

esc = html.escape


# ---------- settings ----------

async def load_settings() -> None:
    settings.clear()
    settings.update(await db.get_settings())


# ---------- server registry ----------

def server_from_row(row: dict) -> ServerConfig:
    secret = crypto.decrypt(row["secret_enc"])
    passphrase = crypto.decrypt(row["passphrase_enc"]) if row["passphrase_enc"] else None
    return ServerConfig(
        name=row["name"],
        host=row["host"],
        port=row["port"],
        username=row["username"],
        password=secret if row["auth_type"] == "password" else None,
        private_key=secret if row["auth_type"] == "key" else None,
        key_passphrase=passphrase,
        host_key=row.get("host_key"),
        restart_command=row["restart_command"],
        default_path=row["default_path"],
    )


async def _persist_host_key(name: str, key: str) -> None:
    await db.update_server(name, host_key=key)
    if name in SERVERS:
        SERVERS[name].host_key = key


def new_client(cfg: ServerConfig) -> SSHClient:
    return SSHClient(cfg, settings.get("connect_timeout", 15), on_host_key=_persist_host_key)


async def reload_servers() -> None:
    """Rebuild the registry from the database and sync the client pool."""
    merged: dict[str, ServerConfig] = {}
    for row in await db.list_servers():
        try:
            merged[row["name"]] = server_from_row(row)
        except Exception as e:   # undecryptable row (wrong secret.key) -> skip, don't crash
            log.error("Skipping server %s: %s", row.get("name"), e)
    SERVERS.clear()
    SERVERS.update(merged)
    for name, cfg in SERVERS.items():
        if name in clients:
            clients[name].update_config(cfg)      # keeps cwd; reconnects if needed
            clients[name].connect_timeout = settings.get("connect_timeout", 15)
        else:
            clients[name] = new_client(cfg)
    for name in [n for n in clients if n not in SERVERS]:
        await clients.pop(name).close()


async def rename_server(old: str, new: str) -> None:
    await db.rename_server(old, new)
    if old in clients:
        clients[new] = clients.pop(old)   # keeps the connection and cwd
    await reload_servers()
    await load_users()


# ---------- per-admin state ----------

async def load_users() -> None:
    _users.clear()
    _users.update(await db.list_user_states())


def active_server(uid: int) -> str | None:
    name = _users.get(uid, {}).get("server")
    if name in SERVERS:
        return name
    return next(iter(sorted(SERVERS)), None)


async def set_active(uid: int, name: str | None) -> None:
    _users.setdefault(uid, {"server": None, "direct": False})["server"] = name
    await db.set_user_server(uid, name)


def is_direct(uid: int) -> bool:
    return _users.get(uid, {}).get("direct", False)


async def set_direct(uid: int, value: bool) -> None:
    _users.setdefault(uid, {"server": None, "direct": False})["direct"] = value
    await db.set_user_direct(uid, value)


def client_for(uid: int) -> SSHClient | None:
    name = active_server(uid)
    return clients.get(name) if name else None


async def panel_server(cb: CallbackQuery) -> str | None:
    """Server named by a `p:<screen>:<name>` button; it becomes the active one.

    Carrying the name means a button on an old panel acts on that panel's server,
    not on whichever server was selected last.
    """
    name = cb.data.split(":", 2)[2]
    if name not in SERVERS:
        await cb.answer(T.EXPIRED, show_alert=True)
        return None
    await set_active(cb.from_user.id, name)
    return name


def back_to_panel(name: str) -> tuple[str, str]:
    return (T.BTN_PANEL, f"sv:o:{name}")


async def require_client(target: Message, uid: int) -> SSHClient | None:
    c = client_for(uid)
    if c is None:
        await target.answer(T.NO_SERVER)
    return c


def run_timeout() -> int:
    return settings.get("command_timeout", 300)


# ---------- formatting ----------

def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def fmt_time(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "?"


def short(text: str, n: int = 60) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def error_text(e: Exception, server: str | None = None) -> str:
    if isinstance(e, HostKeyMismatch):
        return T.ERR_HOSTKEY.format(name=esc(server or "?"))
    if isinstance(e, AuthError):
        return T.ERR_AUTH
    return T.ERR_GENERIC.format(detail=esc(str(e)[:500]))


def kb(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    """Build an inline keyboard from rows of (text, callback_data)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows if row
    ])


def main_kb() -> ReplyKeyboardMarkup:
    """General options only; everything about a server lives in its inline panel."""
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text=T.BTN_SERVERS), KeyboardButton(text=T.BTN_ALL_STATUS)],
        [KeyboardButton(text=T.BTN_MY_BUTTONS), KeyboardButton(text=T.BTN_SETTINGS)],
        [KeyboardButton(text=T.BTN_HELP)],
    ], resize_keyboard=True)


# ---------- message helpers ----------

async def safe_edit(msg: Message, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    """Edit a message, ignoring "not modified" and waiting out flood limits once."""
    for _ in range(2):
        try:
            await msg.edit_text(text, reply_markup=reply_markup)
            return
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except TelegramBadRequest as e:
            if "not modified" not in str(e):
                log.debug("edit failed: %s", e)
            return


async def send_output(target: Message, header: str, body: str,
                      edit: Message | None = None, filename: str = "output.txt") -> None:
    """Show output as <pre>, or attach it as a file when too long.

    With `edit`, the result replaces that message (e.g. a "running…" placeholder).
    """
    if len(body) <= OUTPUT_INLINE_LIMIT:
        text = f"{header}\n<pre>{esc(body)}</pre>"
        if edit is not None:
            await safe_edit(edit, text)
        else:
            await target.answer(text)
        return
    note = f"{header}\n{T.OUTPUT_AS_FILE}"
    if edit is not None:
        await safe_edit(edit, note)
    else:
        await target.answer(note)
    await target.answer_document(
        BufferedInputFile(body.encode("utf-8", "replace"), filename=filename)
    )


def status_mark(rc: int) -> str:
    return "✅" if rc == 0 else f"❌ ({rc})"


# ---------- cancellable command runs ----------

def stop_run_kb(run_id: int) -> InlineKeyboardMarkup:
    return kb([(T.RUN_STOP, f"run:stop:{run_id}")])


def cancel_run(run_id: int, uid: int) -> bool:
    entry = _runs.get(run_id)
    if entry is None or entry[0] != uid:
        return False
    entry[1].cancel()
    return True


async def run_and_report(target: Message, uid: int, command: str, *,
                         server: str | None = None, header: str | None = None,
                         display: str | None = None, track_cwd: bool = True) -> None:
    """Run a command on `server` (default: active) with a cancellable progress message."""
    server = server or active_server(uid)
    if server is None:
        await target.answer(T.NO_SERVER)
        return
    if sum(1 for u, _ in _runs.values() if u == uid) >= MAX_RUNS_PER_USER:
        await target.answer(T.TOO_MANY_RUNS)
        return
    client = clients[server]
    shown = esc(short(display or command, 80))
    run_id = next(_run_ids)
    progress = await target.answer(
        T.RUN_WAIT.format(server=esc(server), command=shown), reply_markup=stop_run_kb(run_id)
    )
    log.info("CMD by %s on %s: %s", uid, server, command if display is None else display)
    task = asyncio.create_task(client.run(command, timeout=run_timeout(), track_cwd=track_cwd))
    _runs[run_id] = (uid, task)
    started = time.monotonic()
    try:
        await asyncio.wait({task})
    finally:
        _runs.pop(run_id, None)
    if task.cancelled():
        log.info("CMD cancelled by %s after %.0fs", uid, time.monotonic() - started)
        await safe_edit(progress, T.RUN_CANCELLED.format(command=shown))
        return
    exc = task.exception()
    if exc is not None:
        if not isinstance(exc, SSHError):
            raise exc
        await safe_edit(progress, error_text(exc, server))
        return
    res = task.result()
    head = header or T.RUN_HEADER.format(
        mark=status_mark(res.exit_status), server=esc(server),
        cwd=esc(res.cwd), command=shown,
    )
    if header and res.exit_status != 0:
        head = f"{header} {status_mark(res.exit_status)}"
    await send_output(target, head, res.output, edit=progress)


if __name__ == "__main__":
    assert human_size(512) == "512 B" and human_size(1536) == "1.5 KB"
    assert short("a  b\nc", 10) == "a b c" and short("x" * 70, 10).endswith("…")
    assert "MITM" in error_text(HostKeyMismatch("x"), "s1")
    assert error_text(SSHError("<b>")).endswith("&lt;b&gt;")
    k = kb([("a", "1"), ("b", "2")], [], [("c", "3")])
    assert len(k.inline_keyboard) == 2
    print("runtime.py OK")
