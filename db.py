"""
SQLite persistence (aiosqlite, WAL).

A fresh connection is opened per call. Volume is tiny (a handful of rows), so this
is simple and avoids shared-connection concurrency issues.

Tables:
- servers          every server, credentials Fernet-encrypted, pinned host key (TOFU)
- service_allow    systemd units allowed to be managed, per server
- custom_commands  global command buttons, run on the user's active server
- user_state       per-admin active server + direct-command mode (survives restarts)
- settings         tunables editable from the bot
"""

from __future__ import annotations

import aiosqlite

from config import DB_PATH, SEED_SETTINGS

_SCHEMA = """
CREATE TABLE IF NOT EXISTS custom_commands (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    title     TEXT NOT NULL UNIQUE,
    command   TEXT NOT NULL,
    streaming INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS servers (
    name            TEXT PRIMARY KEY,
    host            TEXT NOT NULL,
    port            INTEGER NOT NULL DEFAULT 22,
    username        TEXT NOT NULL,
    auth_type       TEXT NOT NULL,          -- 'password' | 'key'
    secret_enc      TEXT NOT NULL,          -- Fernet token: password OR private-key text
    passphrase_enc  TEXT,                   -- Fernet token: key passphrase (optional)
    restart_command TEXT,
    default_path    TEXT NOT NULL DEFAULT '/root'
);

CREATE TABLE IF NOT EXISTS service_allow (
    server  TEXT NOT NULL,
    service TEXT NOT NULL,
    UNIQUE(server, service)
);

CREATE TABLE IF NOT EXISTS user_state (
    user_id INTEGER PRIMARY KEY,
    server  TEXT,
    direct  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""

# Columns added after the first release; applied with ALTER TABLE on old databases.
_MIGRATIONS: dict[str, dict[str, str]] = {
    "servers": {
        "host_key": "TEXT",   # pinned OpenSSH public host key; NULL = not pinned yet
    },
}

MAX_CUSTOM_COMMANDS = 30

# Bounds for settings edited from chat: key -> (min, max)
SETTING_BOUNDS: dict[str, tuple[int, int]] = {
    "command_timeout": (10, 3600),
    "connect_timeout": (3, 120),
    "max_upload_mb": (1, 2000),
    "max_send_mb": (1, 2000),
    "stream_minutes": (1, 120),
}

_SERVER_EDITABLE = {
    "host", "port", "username", "auth_type", "secret_enc", "passphrase_enc",
    "restart_command", "default_path", "host_key",
}


def _connect() -> aiosqlite.Connection:
    return aiosqlite.connect(DB_PATH)


async def init() -> None:
    async with _connect() as conn:
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.executescript(_SCHEMA)
        for table, cols in _MIGRATIONS.items():
            cur = await conn.execute(f"PRAGMA table_info({table})")
            existing = {r[1] for r in await cur.fetchall()}
            for col, decl in cols.items():
                if col not in existing:
                    await conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        for key, value in SEED_SETTINGS.items():
            await conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES(?,?)", (key, value)
            )
        await conn.commit()


# ---------- settings ----------

async def get_settings() -> dict[str, int]:
    async with _connect() as conn:
        cur = await conn.execute("SELECT key, value FROM settings")
        values = {k: int(v) for k, v in await cur.fetchall()}
    return {**SEED_SETTINGS, **values}


async def set_setting(key: str, value: int) -> None:
    lo, hi = SETTING_BOUNDS[key]
    if not lo <= value <= hi:
        raise ValueError(f"{key} must be between {lo} and {hi}")
    async with _connect() as conn:
        await conn.execute(
            "INSERT INTO settings(key, value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        await conn.commit()


# ---------- user state ----------

async def get_user_state(user_id: int) -> dict:
    async with _connect() as conn:
        cur = await conn.execute(
            "SELECT server, direct FROM user_state WHERE user_id=?", (user_id,)
        )
        row = await cur.fetchone()
    if row is None:
        return {"server": None, "direct": False}
    return {"server": row[0], "direct": bool(row[1])}


async def set_user_server(user_id: int, server: str | None) -> None:
    async with _connect() as conn:
        await conn.execute(
            "INSERT INTO user_state(user_id, server) VALUES(?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET server=excluded.server",
            (user_id, server),
        )
        await conn.commit()


async def set_user_direct(user_id: int, direct: bool) -> None:
    async with _connect() as conn:
        await conn.execute(
            "INSERT INTO user_state(user_id, direct) VALUES(?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET direct=excluded.direct",
            (user_id, int(direct)),
        )
        await conn.commit()


async def list_user_states() -> dict[int, dict]:
    async with _connect() as conn:
        cur = await conn.execute("SELECT user_id, server, direct FROM user_state")
        return {uid: {"server": s, "direct": bool(d)} for uid, s, d in await cur.fetchall()}


# ---------- custom commands ----------

_CMD_COLS = "id, title, command, streaming"


async def count_commands() -> int:
    async with _connect() as conn:
        cur = await conn.execute("SELECT COUNT(*) FROM custom_commands")
        (n,) = await cur.fetchone()
        return n


async def add_command(title: str, command: str, streaming: bool = False) -> None:
    """Raises aiosqlite.IntegrityError if the title already exists."""
    async with _connect() as conn:
        await conn.execute(
            "INSERT INTO custom_commands(title, command, streaming) VALUES(?,?,?)",
            (title, command, int(streaming)),
        )
        await conn.commit()


async def list_commands() -> list[dict]:
    async with _connect() as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute(f"SELECT {_CMD_COLS} FROM custom_commands ORDER BY id")
        return [dict(r) for r in await cur.fetchall()]


async def get_command(cmd_id: int) -> dict | None:
    async with _connect() as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute(
            f"SELECT {_CMD_COLS} FROM custom_commands WHERE id=?", (cmd_id,)
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def get_command_by_title(title: str) -> dict | None:
    async with _connect() as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute(
            f"SELECT {_CMD_COLS} FROM custom_commands WHERE title=?", (title,)
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def delete_command(cmd_id: int) -> None:
    async with _connect() as conn:
        await conn.execute("DELETE FROM custom_commands WHERE id=?", (cmd_id,))
        await conn.commit()


# ---------- servers (encrypted credentials) ----------

async def add_server(
    name: str,
    host: str,
    port: int,
    username: str,
    auth_type: str,
    secret_enc: str,
    default_path: str,
    passphrase_enc: str | None = None,
    restart_command: str | None = None,
    host_key: str | None = None,
) -> None:
    """Insert a server. secret_enc/passphrase_enc must already be encrypted."""
    async with _connect() as conn:
        await conn.execute(
            """INSERT INTO servers
               (name, host, port, username, auth_type, secret_enc,
                passphrase_enc, restart_command, default_path, host_key)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (name, host, port, username, auth_type, secret_enc,
             passphrase_enc, restart_command, default_path, host_key),
        )
        await conn.commit()


async def update_server(name: str, **fields) -> None:
    bad = set(fields) - _SERVER_EDITABLE
    if bad:
        raise ValueError(f"not editable: {sorted(bad)}")
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    async with _connect() as conn:
        await conn.execute(
            f"UPDATE servers SET {cols} WHERE name=?", (*fields.values(), name)
        )
        await conn.commit()


async def rename_server(old: str, new: str) -> None:
    """Rename everywhere in one transaction. Raises IntegrityError if `new` exists."""
    async with _connect() as conn:
        await conn.execute("UPDATE servers SET name=? WHERE name=?", (new, old))
        await conn.execute("UPDATE service_allow SET server=? WHERE server=?", (new, old))
        await conn.execute("UPDATE user_state SET server=? WHERE server=?", (new, old))
        await conn.commit()


async def list_servers() -> list[dict]:
    """All stored servers (raw rows, secrets still encrypted)."""
    async with _connect() as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT * FROM servers ORDER BY name")
        return [dict(r) for r in await cur.fetchall()]


async def server_exists(name: str) -> bool:
    async with _connect() as conn:
        cur = await conn.execute("SELECT 1 FROM servers WHERE name=?", (name,))
        return await cur.fetchone() is not None


async def delete_server(name: str) -> None:
    async with _connect() as conn:
        await conn.execute("DELETE FROM servers WHERE name=?", (name,))
        await conn.execute("DELETE FROM service_allow WHERE server=?", (name,))
        await conn.execute("UPDATE user_state SET server=NULL WHERE server=?", (name,))
        await conn.commit()


# ---------- service allowlist ----------

async def add_service(server: str, service: str) -> None:
    async with _connect() as conn:
        await conn.execute(
            "INSERT OR IGNORE INTO service_allow(server, service) VALUES(?,?)",
            (server, service),
        )
        await conn.commit()


async def list_services(server: str) -> list[str]:
    async with _connect() as conn:
        cur = await conn.execute(
            "SELECT service FROM service_allow WHERE server=? ORDER BY service", (server,)
        )
        return [r[0] for r in await cur.fetchall()]


async def delete_service(server: str, service: str) -> None:
    async with _connect() as conn:
        await conn.execute(
            "DELETE FROM service_allow WHERE server=? AND service=?", (server, service)
        )
        await conn.commit()


if __name__ == "__main__":
    import asyncio
    import tempfile
    from pathlib import Path

    import config

    async def _selftest() -> None:
        global DB_PATH
        with tempfile.TemporaryDirectory() as d:
            DB_PATH = Path(d) / "t.db"
            # Old (pre-host_key) schema must migrate in place.
            async with aiosqlite.connect(DB_PATH) as c:
                await c.execute(
                    "CREATE TABLE servers (name TEXT PRIMARY KEY, host TEXT NOT NULL, "
                    "port INTEGER NOT NULL DEFAULT 22, username TEXT NOT NULL, "
                    "auth_type TEXT NOT NULL, secret_enc TEXT NOT NULL, passphrase_enc TEXT, "
                    "restart_command TEXT, default_path TEXT NOT NULL DEFAULT '/root')"
                )
                await c.execute(
                    "INSERT INTO servers(name,host,username,auth_type,secret_enc) "
                    "VALUES('old','h','root','password','x')"
                )
                await c.commit()
            await init()
            await init()  # idempotent
            rows = await list_servers()
            assert rows[0]["name"] == "old" and rows[0]["host_key"] is None, rows
            await update_server("old", host_key="ssh-ed25519 AAAA", port=2222)
            assert (await list_servers())[0]["port"] == 2222
            await set_user_server(1, "old")
            await set_user_direct(1, True)
            assert await get_user_state(1) == {"server": "old", "direct": True}
            await add_service("old", "nginx")
            await rename_server("old", "new")
            assert (await list_servers())[0]["name"] == "new"
            assert await list_services("new") == ["nginx"] and await list_services("old") == []
            assert (await get_user_state(1))["server"] == "new"
            await rename_server("new", "old")
            await delete_server("old")
            assert await get_user_state(1) == {"server": None, "direct": True}
            s = await get_settings()
            assert s["command_timeout"] == config.SEED_SETTINGS["command_timeout"]
            await set_setting("command_timeout", 60)
            assert (await get_settings())["command_timeout"] == 60
            try:
                await set_setting("command_timeout", 1)
                raise AssertionError("bounds not enforced")
            except ValueError:
                pass
            await add_service("a", "nginx")
            await add_service("a", "nginx")
            assert await list_services("a") == ["nginx"]
            print("db.py OK")

    asyncio.run(_selftest())
