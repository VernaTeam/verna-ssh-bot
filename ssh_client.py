"""
SSH/SFTP client layer.

One SSHClient == one reusable connection to one server.
- Commands open their own channel on the shared connection, so a long command
  never blocks file browsing; only connection setup is serialized.
- Working directory is tracked across commands with an output marker, so `cd`
  persists like a real shell.
- stdin is /dev/null and pagers are disabled, so a command that waits for input
  ends immediately instead of hanging until the timeout.
- Host keys are pinned: the first successful connection records the server's key
  (trust on first use) and every later connection must present the same key.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import re
import shlex
import stat as statmod
from dataclasses import dataclass, replace
from typing import Awaitable, Callable, Optional

import asyncssh

log = logging.getLogger(__name__)

# Unique marker used to extract exit code + new cwd from command output.
_MARKER = "===SSHBOT_5f3a9c==="
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-Z\\-_]|\r(?!\n)")
_ENV_PREFIX = (
    "export PAGER=cat GIT_PAGER=cat SYSTEMD_PAGER= SYSTEMD_COLORS=0 "
    "DEBIAN_FRONTEND=noninteractive TERM=dumb 2>/dev/null\n"
)


@dataclass
class ServerConfig:
    name: str
    host: str
    port: int = 22
    username: str = "root"
    password: Optional[str] = None
    private_key: Optional[str] = None        # OpenSSH/PEM private key text
    key_passphrase: Optional[str] = None
    host_key: Optional[str] = None           # pinned OpenSSH public host key; None = learn on connect
    restart_command: Optional[str] = None
    default_path: str = "/root"

    @property
    def is_root(self) -> bool:
        return self.username == "root"

    @property
    def sudo(self) -> str:
        return "" if self.is_root else "sudo -n "

    @property
    def address(self) -> str:
        return f"{self.username}@{self.host}:{self.port}"


@dataclass
class CommandResult:
    output: str          # stdout + stderr interleaved, ANSI stripped
    exit_status: int
    cwd: str


class SSHError(Exception):
    pass


class AuthError(SSHError):
    pass


class HostKeyMismatch(SSHError):
    pass


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def fingerprint(public_key: str) -> str:
    try:
        return asyncssh.import_public_key(public_key).get_fingerprint()
    except (asyncssh.KeyImportError, ValueError):
        return "?"


HostKeyCallback = Callable[[str, str], Awaitable[None]]   # (server name, openssh key)


class SSHClient:
    def __init__(
        self,
        cfg: ServerConfig,
        connect_timeout: int = 15,
        on_host_key: HostKeyCallback | None = None,
    ):
        self.cfg = cfg
        self.connect_timeout = connect_timeout
        self.on_host_key = on_host_key
        self.cwd = cfg.default_path
        self._conn: Optional[asyncssh.SSHClientConnection] = None
        self._sftp: Optional[asyncssh.SFTPClient] = None
        self._lock = asyncio.Lock()   # serializes connect only

    def update_config(self, cfg: ServerConfig) -> None:
        """Swap config in place; drops the connection if anything connection-related changed."""
        conn_fields = ("host", "port", "username", "password", "private_key",
                       "key_passphrase", "host_key")
        changed = any(getattr(cfg, f) != getattr(self.cfg, f) for f in conn_fields)
        self.cfg = cfg
        if changed:
            self._drop()

    # ---------- connection management ----------

    def _connect_options(self) -> dict:
        client_keys = None
        if self.cfg.private_key:
            try:
                client_keys = [asyncssh.import_private_key(
                    self.cfg.private_key, self.cfg.key_passphrase)]
            except (asyncssh.KeyImportError, ValueError) as e:
                raise AuthError(f"Invalid private key: {e}") from e
        if self.cfg.host_key:
            try:
                known_hosts = ([asyncssh.import_public_key(self.cfg.host_key)], [], [])
            except (asyncssh.KeyImportError, ValueError) as e:
                raise SSHError(f"Stored host key is invalid: {e}") from e
        else:
            known_hosts = None
        return dict(
            host=self.cfg.host,
            port=self.cfg.port,
            username=self.cfg.username,
            password=self.cfg.password,
            client_keys=client_keys,
            known_hosts=known_hosts,
            agent_path=None,           # never fall back to the bot host's ssh-agent
            keepalive_interval=30,
            keepalive_count_max=3,
            login_timeout=self.connect_timeout,
        )

    async def _open_connection(self) -> asyncssh.SSHClientConnection:
        try:
            conn = await asyncio.wait_for(
                asyncssh.connect(**self._connect_options()),
                timeout=self.connect_timeout + 5,
            )
        except asyncio.TimeoutError as e:
            raise SSHError(f"Connection timeout to {self.cfg.host}:{self.cfg.port}") from e
        except asyncssh.HostKeyNotVerifiable as e:
            raise HostKeyMismatch(
                "Host key changed! The server presented a different key than the pinned one."
            ) from e
        except asyncssh.PermissionDenied as e:
            raise AuthError("Authentication failed (wrong password/key or user).") from e
        except (asyncssh.Error, OSError) as e:
            raise SSHError(f"Connection failed: {e}") from e

        if not self.cfg.host_key:
            server_key = conn.get_server_host_key()
            if server_key is not None:
                key_text = server_key.export_public_key("openssh").decode().strip()
                self.cfg = replace(self.cfg, host_key=key_text)
                log.info("Pinned host key for %s: %s", self.cfg.name,
                         server_key.get_fingerprint())
                if self.on_host_key:
                    await self.on_host_key(self.cfg.name, key_text)
        return conn

    async def _ensure_conn(self) -> asyncssh.SSHClientConnection:
        async with self._lock:
            if self._conn is None or self._conn.is_closed():
                self._sftp = None
                self._conn = await self._open_connection()
                log.info("Connected to %s (%s)", self.cfg.name, self.cfg.host)
            return self._conn

    async def _ensure_sftp(self) -> asyncssh.SFTPClient:
        conn = await self._ensure_conn()
        async with self._lock:
            if self._sftp is None:
                try:
                    self._sftp = await conn.start_sftp_client()
                except (asyncssh.Error, OSError) as e:
                    raise SSHError(f"SFTP unavailable: {e}") from e
            return self._sftp

    def _drop(self) -> None:
        if self._sftp is not None:
            self._sftp.exit()
            self._sftp = None
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    async def close(self) -> None:
        conn = self._conn
        self._drop()
        if conn is not None:
            try:
                await conn.wait_closed()
            except Exception:
                pass

    async def test(self) -> str:
        """Open a fresh connection, run a trivial command, return the host-key fingerprint."""
        conn = await self._open_connection()
        try:
            await asyncio.wait_for(conn.run("true", check=False), timeout=15)
            key = conn.get_server_host_key()
            return key.get_fingerprint() if key else "?"
        except (asyncssh.Error, OSError, asyncio.TimeoutError) as e:
            raise SSHError(f"Test command failed: {e}") from e
        finally:
            conn.close()

    # ---------- command execution ----------

    def _wrap(self, command: str, track_cwd: bool) -> str:
        cd = f"cd -- {shlex.quote(self.cwd)} 2>/dev/null || cd\n"
        if not track_cwd:
            return f"{_ENV_PREFIX}{cd}{command}"
        return (
            f"{_ENV_PREFIX}{cd}"
            f"{command}\n"
            f"__rc=$?\n"
            f"printf '\\n%s%s:%s\\n' '{_MARKER}' \"$__rc\" \"$(pwd)\""
        )

    async def run(self, command: str, timeout: float = 300,
                  track_cwd: bool = True) -> CommandResult:
        """Run a command in the tracked cwd. Cancelling the awaiting task kills the channel."""
        wrapped = self._wrap(command, track_cwd)
        process = None
        last_err: Optional[Exception] = None
        # Retry only the channel open: once the command started it is never re-run.
        for attempt in (1, 2):
            try:
                conn = await self._ensure_conn()
                process = await conn.create_process(
                    wrapped, stdin=asyncssh.DEVNULL, stderr=asyncssh.STDOUT,
                    encoding="utf-8", errors="replace",
                )
                break
            except (asyncssh.ChannelOpenError, asyncssh.ConnectionLost,
                    asyncssh.DisconnectError, OSError) as e:
                last_err = e
                self._drop()
                log.warning("Channel open failed on %s (attempt %d): %s",
                            self.cfg.name, attempt, e)
        if process is None:
            raise SSHError(f"Command failed: {last_err}")

        try:
            res = await asyncio.wait_for(process.wait(check=False), timeout=timeout)
        except asyncio.TimeoutError as e:
            self._kill(process)
            raise SSHError(f"Command timed out after {timeout:.0f}s.") from e
        except asyncio.CancelledError:
            self._kill(process)
            raise
        except (asyncssh.Error, OSError) as e:
            self._drop()
            raise SSHError(f"Connection lost during command: {e}") from e
        return self._parse(res, track_cwd)

    @staticmethod
    def _kill(process: asyncssh.SSHClientProcess) -> None:
        for fn in (lambda: process.send_signal("KILL"), process.close):
            try:
                fn()
            except Exception:
                pass

    def _parse(self, res: asyncssh.SSHCompletedProcess, track_cwd: bool) -> CommandResult:
        out = res.stdout or ""
        exit_status = res.exit_status if res.exit_status is not None else -1
        if track_cwd:
            idx = out.rfind(_MARKER)
            if idx != -1:
                tail = out[idx + len(_MARKER):].split("\n", 1)[0]
                out = out[:idx]
                rc_str, _, new_cwd = tail.partition(":")
                if rc_str.strip().lstrip("-").isdigit():
                    exit_status = int(rc_str)
                if new_cwd.strip():
                    self.cwd = new_cwd.strip()
        out = strip_ansi(out).rstrip()
        return CommandResult(output=out or "(بدون خروجی)", exit_status=exit_status, cwd=self.cwd)

    async def open_stream(self, command: str):
        """Open a DEDICATED connection and start a process for live streaming.

        Closing that connection is the only reliable way to stop `tail -f` and
        friends without a PTY. Returns (conn, process); the caller MUST close conn.
        """
        conn = await self._open_connection()
        try:
            process = await conn.create_process(
                self._wrap(command, track_cwd=False),
                stdin=asyncssh.DEVNULL, stderr=asyncssh.STDOUT,
                encoding="utf-8", errors="replace",
            )
        except (asyncssh.Error, OSError) as e:
            conn.close()
            raise SSHError(f"Stream failed to start: {e}") from e
        return conn, process

    # ---------- SFTP file operations ----------

    async def _sftp_call(self, fn):
        sftp = await self._ensure_sftp()
        try:
            return await fn(sftp)
        except asyncssh.SFTPNoSuchFile as e:
            raise SSHError("No such file or directory.") from e
        except asyncssh.SFTPPermissionDenied as e:
            raise SSHError("Permission denied.") from e
        except asyncssh.SFTPError as e:
            raise SSHError(f"SFTP: {e.reason}") from e
        except (asyncssh.Error, OSError) as e:
            self._drop()
            raise SSHError(f"Connection lost: {e}") from e

    async def list_dir(self, path: str) -> list[dict]:
        """Sorted entries [{name, is_dir, size, mtime}], directories first."""
        async def op(sftp: asyncssh.SFTPClient):
            names = await sftp.readdir(path)
            entries = []
            links = []
            for n in names:
                fname = n.filename
                if isinstance(fname, bytes):
                    fname = fname.decode("utf-8", "replace")
                if fname in (".", ".."):
                    continue
                e = {"name": fname, "is_dir": n.attrs.type == asyncssh.FILEXFER_TYPE_DIRECTORY,
                     "size": n.attrs.size or 0, "mtime": n.attrs.mtime or 0, "link": False}
                if n.attrs.type == asyncssh.FILEXFER_TYPE_SYMLINK:
                    e["link"] = True
                    links.append(e)
                entries.append(e)

            async def resolve(e: dict) -> None:
                try:
                    attrs = await sftp.stat(posixpath.join(path, e["name"]))
                    e["is_dir"] = attrs.type == asyncssh.FILEXFER_TYPE_DIRECTORY
                    e["size"] = attrs.size or 0
                except (asyncssh.SFTPError, OSError):
                    pass   # dangling link: keep as a file
            await asyncio.gather(*(resolve(e) for e in links[:200]))
            entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
            return entries
        return await self._sftp_call(op)

    async def stat(self, path: str) -> dict:
        async def op(sftp):
            a = await sftp.stat(path)
            return {"size": a.size or 0, "is_dir": a.type == asyncssh.FILEXFER_TYPE_DIRECTORY,
                    "mtime": a.mtime or 0,
                    "mode": statmod.filemode(a.permissions) if a.permissions else "?"}
        return await self._sftp_call(op)

    async def exists(self, path: str) -> bool:
        return await self._sftp_call(lambda sftp: sftp.exists(path))

    async def read_head(self, path: str, max_bytes: int) -> bytes:
        async def op(sftp):
            async with sftp.open(path, "rb") as f:
                return await f.read(max_bytes)
        return await self._sftp_call(op)

    async def download(self, remote_path: str, local_path: str) -> None:
        await self._sftp_call(lambda sftp: sftp.get(remote_path, local_path))

    async def upload(self, local_path: str, remote_path: str) -> None:
        await self._sftp_call(lambda sftp: sftp.put(local_path, remote_path))

    async def mkdir(self, remote_path: str) -> None:
        await self._sftp_call(lambda sftp: sftp.mkdir(remote_path))

    async def rename(self, old: str, new: str) -> None:
        await self._sftp_call(lambda sftp: sftp.rename(old, new))

    async def remove(self, remote_path: str) -> None:
        """Remove a file or a whole directory tree."""
        async def op(sftp):
            if await sftp.isdir(remote_path):
                await sftp.rmtree(remote_path)
            else:
                await sftp.remove(remote_path)
        await self._sftp_call(op)

    @staticmethod
    def join(base: str, name: str) -> str:
        return posixpath.normpath(posixpath.join(base, name))


if __name__ == "__main__":
    c = SSHClient(ServerConfig(name="t", host="127.0.0.1"))
    c.cwd = "/tmp/a b"

    class _Res:
        exit_status = 0
        stdout = f"hello\x1b[31m red\x1b[0m\nline2\n\n{_MARKER}3:/var/log\n"
    r = c._parse(_Res, True)
    assert r.output == "hello red\nline2", repr(r.output)
    assert r.exit_status == 3 and r.cwd == "/var/log" and c.cwd == "/var/log"
    assert "cd -- /var/log 2>" in c._wrap("ls", True)
    c.cwd = "/tmp/a b"
    assert "cd -- '/tmp/a b'" in c._wrap("ls", True)

    class _Empty:
        exit_status = 0
        stdout = f"\n{_MARKER}0:/root\n"
    assert c._parse(_Empty, True).output == "(بدون خروجی)"
    assert SSHClient.join("/a/b", "..") == "/a"
    assert ServerConfig(name="x", host="h", username="ubuntu").sudo == "sudo -n "
    print("ssh_client.py OK")
