"""Server registry from chat: add (wizard), select, inspect, edit, re-key, delete, health of all."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import replace

import aiosqlite
import asyncssh
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

import crypto
import db
import probes
import runtime as R
import texts as T
from ssh_client import ServerConfig, SSHClient, SSHError, fingerprint

router = Router(name="servers")

NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$")
_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9._-]{0,31}$")
_TARGET_RE = re.compile(
    r"^(?:(?P<user>[^@\s]+)@)?(?:\[(?P<v6>[0-9A-Fa-f:]+)\]|(?P<host>[^:\s]+))(?::(?P<port>\d+))?$"
)


class AddServer(StatesGroup):
    host = State()
    port = State()
    username = State()
    auth = State()
    secret = State()
    passphrase = State()
    name = State()


class EditServer(StatesGroup):
    value = State()


def parse_target(text: str) -> dict | None:
    """'user@host:port' / 'host' / '[v6]:port' / bare IPv6 -> {host, user?, port?}."""
    text = text.strip()
    if text.count(":") >= 2 and "[" not in text and "@" not in text:
        return {"host": text} if re.fullmatch(r"[0-9A-Fa-f:]+", text) else None
    m = _TARGET_RE.match(text)
    if not m:
        return None
    host = m["v6"] or m["host"]
    if not m["v6"] and not _HOST_RE.match(host):
        return None
    out: dict = {"host": host}
    if m["user"]:
        if not _USER_RE.match(m["user"]):
            return None
        out["username"] = m["user"]
    if m["port"]:
        port = int(m["port"])
        if not 1 <= port <= 65535:
            return None
        out["port"] = port
    return out


def _home_of(username: str) -> str:
    return "/root" if username == "root" else f"/home/{username}"


def suggest_name(host: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", host).strip("-")[:32] or "server"
    name, i = base, 2
    while name in R.SERVERS:
        suffix = f"-{i}"
        name = base[: 32 - len(suffix)] + suffix
        i += 1
    return name


async def _delete_msg(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


# ---------- list / card ----------

def list_view(uid: int) -> tuple[str, object]:
    active = R.active_server(uid)
    rows = [[(("✅ " if n == active else "") + n, f"sv:o:{n}")] for n in sorted(R.SERVERS)]
    rows.append([(T.BTN_ADD_SERVER, "sv:add")])
    return (T.SERVERS_TITLE if R.SERVERS else T.SERVERS_EMPTY), R.kb(*rows)


@router.message(F.text == T.BTN_SERVERS)
@router.message(Command("servers"))
async def cmd_servers(message: Message) -> None:
    text, markup = list_view(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "sv:list")
async def cb_list(cb: CallbackQuery) -> None:
    await R.safe_edit(cb.message, *list_view(cb.from_user.id))
    await cb.answer()


# ---------- server panel: every option of one server ----------

def panel_view(uid: int, name: str) -> tuple[str, object]:
    cfg = R.SERVERS[name]
    direct = R.is_direct(uid)
    terminal = (T.PANEL_TERMINAL_ON.format(cwd=R.esc(R.clients[name].cwd)) if direct
                else T.PANEL_TERMINAL_OFF)
    text = T.PANEL.format(name=R.esc(name), address=R.esc(cfg.address), terminal=terminal)
    markup = R.kb(
        [(T.BTN_DASHBOARD, f"p:dash:{name}"),
         (T.BTN_TERMINAL_ON if direct else T.BTN_TERMINAL_OFF, f"p:term:{name}")],
        [(T.BTN_FILES, f"p:files:{name}"), (T.BTN_SERVICES, f"p:svc:{name}")],
        [(T.BTN_LIVE, f"p:live:{name}"), (T.BTN_SRV_BUTTONS, f"p:cc:{name}")],
        [(T.BTN_TOOLS, f"p:tools:{name}"), (T.BTN_SRV_SETTINGS, f"sv:s:{name}")],
        [(T.BTN_ALL_SERVERS, "sv:list")],
    )
    return text, markup


def _settings_view(name: str) -> tuple[str, object]:
    cfg = R.SERVERS[name]
    text = T.SERVER_CARD.format(
        name=R.esc(name),
        address=R.esc(cfg.address),
        auth=T.AUTH_KEY if cfg.private_key else T.AUTH_PASSWORD,
        path=R.esc(cfg.default_path),
        restart=f"<code>{R.esc(cfg.restart_command)}</code>" if cfg.restart_command else T.NOT_SET,
        fp=R.esc(fingerprint(cfg.host_key)) if cfg.host_key else T.FP_PENDING,
    )
    markup = R.kb(
        [(T.BTN_EDIT_NAME, f"sv:en:{name}"), (T.BTN_EDIT_HOST, f"sv:eh:{name}")],
        [(T.BTN_EDIT_PORT, f"sv:eo:{name}"), (T.BTN_EDIT_USER, f"sv:eu:{name}")],
        [(T.BTN_EDIT_CRED, f"sv:ec:{name}"), (T.BTN_REKEY, f"sv:rk:{name}")],
        [(T.BTN_EDIT_RESTART, f"sv:er:{name}"), (T.BTN_EDIT_PATH, f"sv:ep:{name}")],
        [(T.BTN_TEST, f"sv:t:{name}")],
        [(T.BTN_DELETE, f"sv:d:{name}"), R.back_to_panel(name)],
    )
    return text, markup


async def _name_from(cb: CallbackQuery, prefix: str) -> str | None:
    name = cb.data[len(prefix):]
    if name not in R.SERVERS:
        await cb.answer(T.EXPIRED, show_alert=True)
        return None
    return name


@router.callback_query(F.data.startswith("sv:o:"))
async def cb_open(cb: CallbackQuery) -> None:
    if name := await _name_from(cb, "sv:o:"):
        await R.set_active(cb.from_user.id, name)
        await R.safe_edit(cb.message, *panel_view(cb.from_user.id, name))
        await cb.answer()


@router.callback_query(F.data.startswith("p:term:"))
async def cb_terminal(cb: CallbackQuery) -> None:
    if name := await R.panel_server(cb):
        await R.set_direct(cb.from_user.id, not R.is_direct(cb.from_user.id))
        await R.safe_edit(cb.message, *panel_view(cb.from_user.id, name))
        await cb.answer()


@router.callback_query(F.data.startswith("sv:s:"))
async def cb_settings(cb: CallbackQuery) -> None:
    if name := await _name_from(cb, "sv:s:"):
        await R.safe_edit(cb.message, *_settings_view(name))
        await cb.answer()


@router.callback_query(F.data.startswith("sv:t:"))
async def cb_test(cb: CallbackQuery) -> None:
    name = await _name_from(cb, "sv:t:")
    if not name:
        return
    await cb.answer()
    msg = await cb.message.answer(T.SERVER_TESTING.format(name=R.esc(name)))
    client = R.new_client(R.SERVERS[name])
    started = time.monotonic()
    try:
        fp = await client.test()
    except SSHError as e:
        await R.safe_edit(msg, R.error_text(e, name))
        return
    ms = round((time.monotonic() - started) * 1000)
    await R.safe_edit(msg, T.SERVER_TEST_OK.format(name=R.esc(name), ms=ms, fp=R.esc(fp)))


# ---------- delete ----------

@router.callback_query(F.data.startswith("sv:d:"))
async def cb_delete(cb: CallbackQuery) -> None:
    if name := await _name_from(cb, "sv:d:"):
        await R.safe_edit(cb.message, T.SERVER_DELETE_CONFIRM.format(name=R.esc(name)),
                          R.kb([(T.YES, f"sv:do:{name}"), (T.NO, f"sv:s:{name}")]))
        await cb.answer()


@router.callback_query(F.data.startswith("sv:do:"))
async def cb_delete_ok(cb: CallbackQuery) -> None:
    if name := await _name_from(cb, "sv:do:"):
        await db.delete_server(name)
        await R.reload_servers()
        await R.load_users()
        R.log.warning("server deleted by %s: %s", cb.from_user.id, name)
        text, markup = list_view(cb.from_user.id)
        await R.safe_edit(cb.message, f"{T.SERVER_DELETED.format(name=R.esc(name))}\n\n{text}", markup)
        await cb.answer()


# ---------- re-key (trust a new host key) ----------

@router.callback_query(F.data.startswith("sv:rk:"))
async def cb_rekey(cb: CallbackQuery) -> None:
    if name := await _name_from(cb, "sv:rk:"):
        await R.safe_edit(cb.message, T.REKEY_CONFIRM.format(name=R.esc(name)),
                          R.kb([(T.YES, f"sv:rko:{name}"), (T.NO, f"sv:s:{name}")]))
        await cb.answer()


@router.callback_query(F.data.startswith("sv:rko:"))
async def cb_rekey_ok(cb: CallbackQuery) -> None:
    name = await _name_from(cb, "sv:rko:")
    if not name:
        return
    await cb.answer()
    await db.update_server(name, host_key=None)
    await R.reload_servers()
    R.log.warning("host key reset by %s: %s", cb.from_user.id, name)
    try:
        fp = await R.new_client(R.SERVERS[name]).test()   # learns + persists the new key
    except SSHError as e:
        await R.safe_edit(cb.message, R.error_text(e, name))
        return
    await R.reload_servers()
    await R.safe_edit(cb.message, T.REKEY_DONE.format(name=R.esc(name), fp=R.esc(fp)),
                      R.kb([(T.BACK, f"sv:s:{name}")]))


# ---------- edit one field ----------

_EDIT_FIELDS = {"sv:en:": "name", "sv:eh:": "host", "sv:eo:": "port", "sv:eu:": "username",
                "sv:er:": "restart", "sv:ep:": "path"}


def _edit_prompt(field: str, name: str) -> str:
    cfg = R.SERVERS[name]
    if field == "restart":
        return T.ASK_RESTART.format(name=R.esc(name))
    if field == "path":
        return T.ASK_PATH
    template, value = {
        "name": (T.ASK_EDIT_NAME, name),
        "host": (T.ASK_EDIT_HOST, cfg.host),
        "port": (T.ASK_EDIT_PORT, cfg.port),
        "username": (T.ASK_EDIT_USER, cfg.username),
    }[field]
    return template.format(value=R.esc(str(value)))


@router.callback_query(F.data.func(lambda d: d[:6] in _EDIT_FIELDS))
async def cb_edit_field(cb: CallbackQuery, state: FSMContext) -> None:
    field = _EDIT_FIELDS[cb.data[:6]]
    name = await _name_from(cb, cb.data[:6])
    if not name:
        return
    await state.set_state(EditServer.value)
    await state.update_data(name=name, field=field)
    await cb.message.answer(_edit_prompt(field, name))
    await cb.answer()


async def _save_connection_field(message: Message, name: str, **changes) -> bool:
    """Test the new host/port/username first; nothing is saved if the connection fails."""
    cfg = R.SERVERS[name]
    new_host = changes.get("host", cfg.host) != cfg.host
    # A different host has a different key by nature; the port or user do not change it.
    candidate = replace(cfg, **changes, host_key=None if new_host else cfg.host_key)
    progress = await message.answer(T.ADD_TESTING)
    try:
        client, fp = await _test(candidate)
    except SSHError as e:
        await R.safe_edit(progress, T.EDIT_FAILED.format(err=R.error_text(e, name)))
        return False
    if new_host:
        changes["host_key"] = client.cfg.host_key
    await db.update_server(name, **changes)
    await R.reload_servers()
    await R.safe_edit(progress, T.HOST_REPINNED.format(fp=R.esc(fp)) if new_host else T.SAVED)
    return True


async def _apply_edit(message: Message, name: str, field: str, value: str) -> str | None:
    """Validate and save. Returns the server's name afterwards, or None to ask again."""
    cfg = R.SERVERS[name]
    if field == "restart":
        await db.update_server(name, restart_command=None if value in ("-", "") else value)
    elif field == "path":
        if not value.startswith("/"):
            await message.answer(T.BAD_PATH)
            return None
        await db.update_server(name, default_path=value)
        R.clients[name].cwd = value
    elif field == "name":
        if not NAME_RE.match(value):
            await message.answer(T.BAD_NAME)
            return None
        if value != name:
            if value in R.SERVERS or await db.server_exists(value):
                await message.answer(T.NAME_TAKEN)
                return None
            await R.rename_server(name, value)
        return value
    elif field == "host":
        target = parse_target(value)
        if target is None or set(target) != {"host"}:
            await message.answer(T.BAD_HOST)
            return None
        await _save_connection_field(message, name, host=target["host"])
    elif field == "port":
        if not value.isdigit() or not 1 <= int(value) <= 65535:
            await message.answer(T.BAD_PORT)
            return None
        await _save_connection_field(message, name, port=int(value))
    elif field == "username":
        if not _USER_RE.match(value):
            await message.answer(T.BAD_USER)
            return None
        changes = {"username": value}
        if cfg.default_path == _home_of(cfg.username):   # still the old user's home: follow the user
            changes["default_path"] = _home_of(value)
        if await _save_connection_field(message, name, **changes) and "default_path" in changes:
            R.clients[name].cwd = changes["default_path"]
    return name


@router.message(EditServer.value, F.text)
async def edit_value(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    name, field = data["name"], data["field"]
    if name not in R.SERVERS:
        await state.clear()
        await message.answer(T.EXPIRED)
        return
    result = await _apply_edit(message, name, field, message.text.strip())
    if result is None:
        return
    await state.clear()
    await R.reload_servers()
    R.log.info("server %s: %s changed by %s", result, field, message.from_user.id)
    text, markup = _settings_view(result)
    await message.answer(text, reply_markup=markup)


# ---------- health of all servers ----------

async def _all_status() -> str:
    async def probe(name: str) -> str:
        try:
            res = await R.clients[name].run(probes.STATUS_CMD, timeout=30, track_cwd=False)
            c = probes.compact(probes.parse_status(res.output))
            return T.ALL_STATUS_ROW_OK.format(name=R.esc(name), **c)
        except SSHError as e:
            return T.ALL_STATUS_ROW_FAIL.format(name=R.esc(name), err=R.esc(R.short(str(e), 70)))

    rows = await asyncio.gather(*(probe(n) for n in sorted(R.SERVERS)))
    return "\n".join([T.ALL_STATUS_TITLE, ""] + list(rows))


_ALL_KB = R.kb([(T.BTN_REFRESH, "sv:all")])


@router.message(F.text == T.BTN_ALL_STATUS)
async def cmd_all(message: Message) -> None:
    if not R.SERVERS:
        await message.answer(T.NO_SERVER)
        return
    msg = await message.answer(T.ALL_STATUS_WAIT)
    await R.safe_edit(msg, await _all_status(), _ALL_KB)


@router.callback_query(F.data == "sv:all")
async def cb_all(cb: CallbackQuery) -> None:
    await cb.answer(T.RUNNING)
    await R.safe_edit(cb.message, await _all_status(), _ALL_KB)


# ---------- add-server wizard (also reused for changing credentials) ----------

@router.callback_query(F.data == "sv:add")
async def cb_add(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(AddServer.host)
    await state.update_data(mode="add")
    await cb.message.answer(T.ASK_HOST)
    await cb.answer()


@router.callback_query(F.data.startswith("sv:ec:"))
async def cb_change_cred(cb: CallbackQuery, state: FSMContext) -> None:
    name = await _name_from(cb, "sv:ec:")
    if not name:
        return
    await state.clear()
    await state.update_data(mode="cred", name=name)
    await _ask_auth(cb.message, state)
    await cb.answer()


async def _ask_next(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    if "port" not in data:
        await state.set_state(AddServer.port)
        await message.answer(T.ASK_PORT)
    elif "username" not in data:
        await state.set_state(AddServer.username)
        await message.answer(T.ASK_USER)
    else:
        await _ask_auth(message, state)


async def _ask_auth(message: Message, state: FSMContext) -> None:
    await state.set_state(AddServer.auth)
    await message.answer(T.ASK_AUTH, reply_markup=R.kb(
        [("🔑 " + T.AUTH_PASSWORD, "sva:password"), ("📄 " + T.AUTH_KEY, "sva:key")],
        [(T.BTN_CANCEL, "close")],
    ))


@router.message(AddServer.host, F.text)
async def add_host(message: Message, state: FSMContext) -> None:
    target = parse_target(message.text)
    if target is None:
        await message.answer(T.BAD_HOST)
        return
    await state.update_data(**target)
    await _ask_next(message, state)


@router.message(AddServer.port, F.text)
async def add_port(message: Message, state: FSMContext) -> None:
    raw = message.text.strip()
    if raw in ("-", ""):
        port = 22
    elif raw.isdigit() and 1 <= int(raw) <= 65535:
        port = int(raw)
    else:
        await message.answer(T.BAD_PORT)
        return
    await state.update_data(port=port)
    await _ask_next(message, state)


@router.message(AddServer.username, F.text)
async def add_username(message: Message, state: FSMContext) -> None:
    raw = message.text.strip()
    user = "root" if raw in ("-", "") else raw
    if not _USER_RE.match(user):
        await message.answer(T.BAD_USER)
        return
    await state.update_data(username=user)
    await _ask_next(message, state)


@router.callback_query(AddServer.auth, F.data.startswith("sva:"))
async def cb_auth(cb: CallbackQuery, state: FSMContext) -> None:
    auth_type = cb.data.split(":", 1)[1]
    await state.update_data(auth_type=auth_type)
    await state.set_state(AddServer.secret)
    await R.safe_edit(cb.message, T.ASK_PASSWORD if auth_type == "password" else T.ASK_KEY)
    await cb.answer()


async def _accept_secret(message: Message, state: FSMContext, secret: str) -> None:
    data = await state.get_data()
    if data["auth_type"] == "key":
        try:
            asyncssh.import_private_key(secret)
        except (asyncssh.KeyImportError, ValueError) as e:
            if "assphrase" in str(e):
                await state.update_data(secret=secret)
                await state.set_state(AddServer.passphrase)
                await message.answer(T.ASK_PASSPHRASE)
            else:
                await message.answer(T.BAD_KEY)
            return
    await state.update_data(secret=secret, passphrase=None)
    await _after_secret(message, state)


@router.message(AddServer.secret, F.document)
async def add_secret_file(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await _delete_msg(message)
    if data.get("auth_type") != "key":
        await message.answer(T.PASSWORD_AS_TEXT)
        return
    if (message.document.file_size or 0) > 64 * 1024:
        await message.answer(T.BAD_KEY)
        return
    buf = await message.bot.download(message.document)
    await _accept_secret(message, state, buf.read().decode("utf-8", "replace"))


@router.message(AddServer.secret, F.text)
async def add_secret_text(message: Message, state: FSMContext) -> None:
    secret = message.text
    await _delete_msg(message)
    await _accept_secret(message, state, secret)


@router.message(AddServer.passphrase, F.text)
async def add_passphrase(message: Message, state: FSMContext) -> None:
    passphrase = message.text
    await _delete_msg(message)
    data = await state.get_data()
    try:
        asyncssh.import_private_key(data["secret"], passphrase)
    except (asyncssh.KeyImportError, asyncssh.KeyEncryptionError, ValueError):
        await message.answer(T.BAD_PASSPHRASE)
        return
    await state.update_data(passphrase=passphrase)
    await _after_secret(message, state)


async def _after_secret(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    if data["mode"] == "cred":
        await _finish_cred(message, state)
        return
    await state.set_state(AddServer.name)
    suggest = suggest_name(data["host"])
    await state.update_data(suggest=suggest)
    await message.answer(T.ASK_NAME + "\n" + T.ASK_NAME_SUGGEST.format(suggest=R.esc(suggest)))


def _cfg_from(data: dict, name: str, base: ServerConfig | None = None) -> ServerConfig:
    key = data["auth_type"] == "key"
    creds = dict(
        password=None if key else data["secret"],
        private_key=data["secret"] if key else None,
        key_passphrase=data.get("passphrase") if key else None,
    )
    if base is not None:
        return replace(base, **creds)
    username = data["username"]
    return ServerConfig(
        name=name, host=data["host"], port=data["port"], username=username,
        default_path=_home_of(username), **creds,
    )


async def _test(cfg: ServerConfig) -> tuple[SSHClient, str]:
    client = SSHClient(cfg, R.settings.get("connect_timeout", 15))
    return client, await client.test()


def _enc_creds(data: dict) -> dict:
    return dict(
        auth_type=data["auth_type"],
        secret_enc=crypto.encrypt(data["secret"]),
        passphrase_enc=crypto.encrypt(data["passphrase"]) if data.get("passphrase") else None,
    )


@router.message(AddServer.name, F.text)
async def add_name(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    raw = message.text.strip()
    name = data["suggest"] if raw == "-" else raw
    if not NAME_RE.match(name):
        await message.answer(T.BAD_NAME)
        return
    if name in R.SERVERS or await db.server_exists(name):
        await message.answer(T.NAME_TAKEN)
        return
    await state.clear()
    cfg = _cfg_from(data, name)
    progress = await message.answer(T.ADD_TESTING)
    try:
        client, fp = await _test(cfg)
    except SSHError as e:
        await R.safe_edit(progress, T.ADD_FAILED.format(err=R.error_text(e, name)))
        return
    try:
        await db.add_server(
            name=name, host=cfg.host, port=cfg.port, username=cfg.username,
            default_path=cfg.default_path, host_key=client.cfg.host_key, **_enc_creds(data),
        )
    except aiosqlite.IntegrityError:
        await R.safe_edit(progress, T.NAME_TAKEN)
        return
    await R.reload_servers()
    await R.set_active(message.from_user.id, name)
    R.log.info("server added by %s: %s (%s, %s)", message.from_user.id, name,
               cfg.address, data["auth_type"])
    await R.safe_edit(progress, T.ADD_DONE.format(name=R.esc(name), fp=R.esc(fp)))
    text, markup = panel_view(message.from_user.id, name)
    await message.answer(text, reply_markup=markup)


async def _finish_cred(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    name = data["name"]
    if name not in R.SERVERS:
        await message.answer(T.EXPIRED)
        return
    cfg = _cfg_from(data, name, base=R.SERVERS[name])
    progress = await message.answer(T.ADD_TESTING)
    try:
        await _test(cfg)   # pinned host key is still enforced here
    except SSHError as e:
        await R.safe_edit(progress, T.ADD_FAILED.format(err=R.error_text(e, name)))
        return
    await db.update_server(name, **_enc_creds(data))
    await R.reload_servers()
    R.log.warning("credentials changed by %s: %s (%s)", message.from_user.id, name,
                  data["auth_type"])
    await R.safe_edit(progress, T.CRED_DONE.format(name=R.esc(name)),
                      R.kb([(T.BACK, f"sv:s:{name}")]))


if __name__ == "__main__":
    assert parse_target("1.2.3.4") == {"host": "1.2.3.4"}
    assert parse_target("ubuntu@example.com:2222") == {
        "host": "example.com", "username": "ubuntu", "port": 2222}
    assert parse_target("[2001:db8::1]:22") == {"host": "2001:db8::1", "port": 22}
    assert parse_target("2001:db8::1") == {"host": "2001:db8::1"}
    assert parse_target("bad host") is None
    assert parse_target("h:70000") is None
    assert parse_target("-x") is None
    assert suggest_name("10.0.0.1") == "10-0-0-1"
    assert NAME_RE.match("vps-1") and not NAME_RE.match("سرور")
    print("servers.py OK")
