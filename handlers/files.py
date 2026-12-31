"""📂 File browser over SFTP, plus uploads. The browsed folder is the terminal's cwd."""

from __future__ import annotations

import os
import posixpath
import shlex
import tempfile
import time

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, Message

import runtime as R
import texts as T
from ssh_client import SSHClient, SSHError

router = Router(name="files")

PAGE_SIZE = 16
VIEW_BYTES = 3500
PROTECTED_DIRS = {"/", "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib64", "/opt",
                  "/proc", "/root", "/run", "/sbin", "/srv", "/sys", "/usr", "/var"}

# user id -> {"server", "path", "entries"}; callbacks carry an index into entries
_listing: dict[int, dict] = {}


class FileState(StatesGroup):
    goto = State()
    mkdir = State()
    rename = State()
    upload = State()


def _valid_name(name: str) -> bool:
    return bool(name) and "/" not in name and name not in (".", "..") and len(name) <= 255


async def _refresh(uid: int) -> SSHClient:
    server = R.active_server(uid)
    client = R.clients[server]
    entries = await client.list_dir(client.cwd)
    _listing[uid] = {"server": server, "path": client.cwd, "entries": entries}
    return client


def _render(uid: int, page: int = 0) -> tuple[str, object]:
    st = _listing[uid]
    entries = st["entries"]
    pages = max(1, (len(entries) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    st["page"] = page
    rows = [[(T.BTN_FB_UP, "fb:up"), (T.BTN_FB_HOME, "fb:home"), (T.BTN_REFRESH, "fb:ref")]]
    for i, e in list(enumerate(entries))[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
        link = "🔗" if e["link"] else ""
        if e["is_dir"]:
            rows.append([(f"📁{link} {e['name']}"[:60], f"fb:cd:{i}")])
        else:
            rows.append([(f"📄{link} {e['name']} · {R.human_size(e['size'])}"[:60], f"fb:f:{i}")])
    if pages > 1:
        rows.append([("◀️", f"fb:pg:{page - 1}"), (f"{page + 1}/{pages}", "noop"),
                     ("▶️", f"fb:pg:{page + 1}")])
    rows.append([(T.BTN_FB_GOTO, "fb:goto"), (T.BTN_FB_MKDIR, "fb:mkdir")])
    rows.append([(T.BTN_FB_UPLOAD, "fb:upload"), (T.BTN_FB_DIR_MENU, "fb:dir")])
    rows.append([R.back_to_panel(st["server"])])
    text = T.FB_HEADER.format(
        server=R.esc(st["server"]), path=R.esc(st["path"]), count=len(entries),
        page=T.FB_PAGE.format(p=page + 1, n=pages) if pages > 1 else "",
    ) + (T.FB_EMPTY if not entries else "")
    return text, R.kb(*rows)


async def _show(cb: CallbackQuery, page: int = 0, note: str = "") -> None:
    try:
        await _refresh(cb.from_user.id)
    except SSHError as e:
        await cb.answer(R.short(str(e), 180), show_alert=True)
        return
    text, markup = _render(cb.from_user.id, page)
    await R.safe_edit(cb.message, f"{note}\n\n{text}" if note else text, markup)
    await cb.answer()


def _entry(cb: CallbackQuery) -> tuple[SSHClient, dict] | None:
    """Resolve an index callback; None when the listing is stale."""
    uid = cb.from_user.id
    st = _listing.get(uid)
    idx = int(cb.data.rsplit(":", 1)[1])
    server = R.active_server(uid)
    if (st is None or st["server"] != server or idx >= len(st["entries"])
            or R.clients[server].cwd != st["path"]):
        return None
    return R.clients[server], st["entries"][idx]


@router.callback_query(F.data.startswith("p:files:"))
async def cb_files(cb: CallbackQuery) -> None:
    if await R.panel_server(cb):
        await _show(cb)


@router.callback_query(F.data == "fb:ref")
async def cb_refresh(cb: CallbackQuery) -> None:
    await _show(cb, _listing.get(cb.from_user.id, {}).get("page", 0))


@router.callback_query(F.data.startswith("fb:pg:"))
async def cb_page(cb: CallbackQuery) -> None:
    if cb.from_user.id not in _listing:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    text, markup = _render(cb.from_user.id, int(cb.data.rsplit(":", 1)[1]))
    await R.safe_edit(cb.message, text, markup)
    await cb.answer()


async def _chdir(cb: CallbackQuery, path: str) -> None:
    client = R.client_for(cb.from_user.id)
    if client is None:
        await cb.answer(T.NO_SERVER, show_alert=True)
        return
    old = client.cwd
    client.cwd = path
    try:
        await _refresh(cb.from_user.id)
    except SSHError as e:
        client.cwd = old
        await cb.answer(R.short(str(e), 180), show_alert=True)
        return
    text, markup = _render(cb.from_user.id)
    await R.safe_edit(cb.message, text, markup)
    await cb.answer()


@router.callback_query(F.data == "fb:up")
async def cb_up(cb: CallbackQuery) -> None:
    client = R.client_for(cb.from_user.id)
    await _chdir(cb, SSHClient.join(client.cwd, "..") if client else "/")


@router.callback_query(F.data == "fb:home")
async def cb_home(cb: CallbackQuery) -> None:
    client = R.client_for(cb.from_user.id)
    await _chdir(cb, client.cfg.default_path if client else "/")


@router.callback_query(F.data.startswith("fb:cd:"))
async def cb_cd(cb: CallbackQuery) -> None:
    hit = _entry(cb)
    if hit is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    client, e = hit
    await _chdir(cb, SSHClient.join(client.cwd, e["name"]))


# ---------- single file ----------

@router.callback_query(F.data.startswith("fb:f:"))
async def cb_file(cb: CallbackQuery) -> None:
    hit = _entry(cb)
    if hit is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    client, e = hit
    idx = cb.data.rsplit(":", 1)[1]
    try:
        info = await client.stat(SSHClient.join(client.cwd, e["name"]))
    except SSHError as ex:
        await cb.answer(R.short(str(ex), 180), show_alert=True)
        return
    await R.safe_edit(cb.message, T.FB_FILE_CARD.format(
        name=R.esc(e["name"]), size=R.human_size(info["size"]), mode=info["mode"],
        mtime=R.fmt_time(info["mtime"]),
    ), R.kb(
        [(T.BTN_FB_VIEW, f"fb:view:{idx}"), (T.BTN_FB_DOWNLOAD, f"fb:dl:{idx}")],
        [(T.BTN_FB_RENAME, f"fb:ren:{idx}"), (T.BTN_DELETE, f"fb:del:{idx}")],
        [(T.BACK, "fb:ref")],
    ))
    await cb.answer()


@router.callback_query(F.data.startswith("fb:view:"))
async def cb_view(cb: CallbackQuery) -> None:
    hit = _entry(cb)
    if hit is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    client, e = hit
    try:
        data = await client.read_head(SSHClient.join(client.cwd, e["name"]), VIEW_BYTES + 1)
    except SSHError as ex:
        await cb.answer(R.short(str(ex), 180), show_alert=True)
        return
    if b"\x00" in data[:1024]:
        await cb.answer(T.FB_BINARY, show_alert=True)
        return
    await cb.answer()
    more = T.FB_VIEW_MORE if len(data) > VIEW_BYTES or e["size"] > VIEW_BYTES else ""
    text = data[:VIEW_BYTES].decode("utf-8", "replace")
    await R.send_output(cb.message, T.FB_VIEW_HEADER.format(name=R.esc(e["name"]), more=more),
                        text or "(خالی)")


async def _send_remote(cb: CallbackQuery, client: SSHClient, remote: str, filename: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix="sshbot-")
    os.close(fd)
    try:
        await client.download(remote, tmp)
        R.log.info("download %s:%s by %s", client.cfg.name, remote, cb.from_user.id)
        await cb.message.answer_document(FSInputFile(tmp, filename=filename))
    except SSHError as ex:
        await cb.message.answer(R.error_text(ex, client.cfg.name))
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


@router.callback_query(F.data.startswith("fb:dl:"))
async def cb_download(cb: CallbackQuery) -> None:
    hit = _entry(cb)
    if hit is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    client, e = hit
    limit = R.settings.get("max_send_mb", 50)
    if e["size"] > limit * 1024 * 1024:
        await cb.answer(T.FB_TOO_BIG.format(size=R.human_size(e["size"]), limit=limit),
                        show_alert=True)
        return
    await cb.answer(T.FB_DOWNLOADING)
    await _send_remote(cb, client, SSHClient.join(client.cwd, e["name"]), e["name"])


@router.callback_query(F.data.startswith("fb:del:"))
async def cb_delete(cb: CallbackQuery) -> None:
    hit = _entry(cb)
    if hit is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    idx = cb.data.rsplit(":", 1)[1]
    await R.safe_edit(cb.message, T.FB_DELETE_CONFIRM.format(name=R.esc(hit[1]["name"])),
                      R.kb([(T.YES, f"fb:delok:{idx}"), (T.NO, f"fb:f:{idx}")]))
    await cb.answer()


@router.callback_query(F.data.startswith("fb:delok:"))
async def cb_delete_ok(cb: CallbackQuery) -> None:
    hit = _entry(cb)
    if hit is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    client, e = hit
    remote = SSHClient.join(client.cwd, e["name"])
    try:
        await client.remove(remote)
    except SSHError as ex:
        await cb.answer(R.short(str(ex), 180), show_alert=True)
        return
    R.log.warning("DELETE %s:%s by %s", client.cfg.name, remote, cb.from_user.id)
    await _show(cb, _listing[cb.from_user.id].get("page", 0), T.FB_DELETED)


@router.callback_query(F.data.startswith("fb:ren:"))
async def cb_rename(cb: CallbackQuery, state: FSMContext) -> None:
    hit = _entry(cb)
    if hit is None:
        await cb.answer(T.EXPIRED, show_alert=True)
        return
    client, e = hit
    await state.set_state(FileState.rename)
    await state.update_data(old=SSHClient.join(client.cwd, e["name"]), server=client.cfg.name)
    await cb.message.answer(T.FB_ASK_RENAME.format(name=R.esc(e["name"])))
    await cb.answer()


@router.message(FileState.rename, F.text)
async def rename_value(message: Message, state: FSMContext) -> None:
    new_name = message.text.strip()
    if not _valid_name(new_name):
        await message.answer(T.FB_BAD_NAME)
        return
    data = await state.get_data()
    await state.clear()
    client = R.clients.get(data["server"])
    if client is None:
        await message.answer(T.EXPIRED)
        return
    new = SSHClient.join(posixpath.dirname(data["old"]), new_name)
    try:
        await client.rename(data["old"], new)
    except SSHError as e:
        await message.answer(R.error_text(e, data["server"]))
        return
    R.log.info("rename %s -> %s by %s", data["old"], new, message.from_user.id)
    await _reply_listing(message, T.SAVED)


async def _reply_listing(message: Message, note: str = "") -> None:
    try:
        await _refresh(message.from_user.id)
    except SSHError as e:
        await message.answer(R.error_text(e, R.active_server(message.from_user.id)))
        return
    text, markup = _render(message.from_user.id)
    await message.answer(f"{note}\n\n{text}" if note else text, reply_markup=markup)


# ---------- goto / mkdir ----------

@router.callback_query(F.data == "fb:goto")
async def cb_goto(cb: CallbackQuery, state: FSMContext) -> None:
    client = R.client_for(cb.from_user.id)
    if client is None:
        await cb.answer(T.NO_SERVER, show_alert=True)
        return
    await state.set_state(FileState.goto)
    await cb.message.answer(T.FB_ASK_GOTO.format(cwd=R.esc(client.cwd)))
    await cb.answer()


@router.message(FileState.goto, F.text)
async def goto_value(message: Message, state: FSMContext) -> None:
    await state.clear()
    client = await R.require_client(message, message.from_user.id)
    if client is None:
        return
    raw = message.text.strip()
    if raw == "~":
        raw = client.cfg.default_path
    old = client.cwd
    client.cwd = SSHClient.join(client.cwd, raw)
    try:
        await _refresh(message.from_user.id)
    except SSHError as e:
        client.cwd = old
        await message.answer(R.error_text(e, client.cfg.name))
        return
    text, markup = _render(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "fb:mkdir")
async def cb_mkdir(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(FileState.mkdir)
    await cb.message.answer(T.FB_ASK_MKDIR)
    await cb.answer()


@router.message(FileState.mkdir, F.text)
async def mkdir_value(message: Message, state: FSMContext) -> None:
    name = message.text.strip()
    if not _valid_name(name):
        await message.answer(T.FB_BAD_NAME)
        return
    await state.clear()
    client = await R.require_client(message, message.from_user.id)
    if client is None:
        return
    try:
        await client.mkdir(SSHClient.join(client.cwd, name))
    except SSHError as e:
        await message.answer(R.error_text(e, client.cfg.name))
        return
    await _reply_listing(message, T.SAVED)


# ---------- current-directory actions ----------

@router.callback_query(F.data == "fb:dir")
async def cb_dir(cb: CallbackQuery) -> None:
    client = R.client_for(cb.from_user.id)
    if client is None:
        await cb.answer(T.NO_SERVER, show_alert=True)
        return
    await R.safe_edit(cb.message, T.FB_DIR_CARD.format(path=R.esc(client.cwd)), R.kb(
        [(T.BTN_FB_TAR, "fb:tar")], [(T.BTN_FB_RMDIR, "fb:rmdir")], [(T.BACK, "fb:ref")]))
    await cb.answer()


@router.callback_query(F.data == "fb:tar")
async def cb_tar(cb: CallbackQuery) -> None:
    client = R.client_for(cb.from_user.id)
    if client is None:
        await cb.answer(T.NO_SERVER, show_alert=True)
        return
    path = client.cwd
    base = posixpath.basename(path.rstrip("/")) or "root"
    remote = f"/tmp/sshbot-{int(time.time())}-{base}.tar.gz"
    await cb.answer()
    progress = await cb.message.answer(T.FB_TAR_WORK.format(path=R.esc(path)))
    parent, leaf = posixpath.split(path.rstrip("/")) if path != "/" else ("/", ".")
    cmd = (f"tar czf {shlex.quote(remote)} -C {shlex.quote(parent or '/')} {shlex.quote(leaf)} "
           f"2>&1 | tail -n 5; stat -c %s {shlex.quote(remote)}")
    try:
        try:
            res = await client.run(cmd, timeout=R.run_timeout(), track_cwd=False)
            size = int(res.output.strip().splitlines()[-1])
        except SSHError as e:
            await R.safe_edit(progress, R.error_text(e, client.cfg.name))
            return
        except (ValueError, IndexError):
            await R.safe_edit(progress, T.ERR_GENERIC.format(detail=R.esc(res.output[-1500:])))
            return
        limit = R.settings.get("max_send_mb", 50)
        if size > limit * 1024 * 1024:
            await R.safe_edit(progress, T.FB_TOO_BIG.format(size=R.human_size(size), limit=limit))
            return
        await progress.delete()
        await _send_remote(cb, client, remote, f"{base}.tar.gz")
    finally:
        try:
            await client.run(f"rm -f {shlex.quote(remote)}", timeout=30, track_cwd=False)
        except SSHError:
            pass


@router.callback_query(F.data == "fb:rmdir")
async def cb_rmdir(cb: CallbackQuery) -> None:
    client = R.client_for(cb.from_user.id)
    if client is None:
        await cb.answer(T.NO_SERVER, show_alert=True)
        return
    path = client.cwd.rstrip("/") or "/"
    if path in PROTECTED_DIRS or path == client.cfg.default_path.rstrip("/"):
        await cb.answer(T.FB_RMDIR_ROOT, show_alert=True)
        return
    await R.safe_edit(cb.message, T.FB_RMDIR_CONFIRM.format(path=R.esc(path)),
                      R.kb([(T.YES, "fb:rmdirok"), (T.NO, "fb:ref")]))
    await cb.answer()


@router.callback_query(F.data == "fb:rmdirok")
async def cb_rmdir_ok(cb: CallbackQuery) -> None:
    client = R.client_for(cb.from_user.id)
    if client is None:
        await cb.answer(T.NO_SERVER, show_alert=True)
        return
    path = client.cwd.rstrip("/") or "/"
    if path in PROTECTED_DIRS or path == client.cfg.default_path.rstrip("/"):
        await cb.answer(T.FB_RMDIR_ROOT, show_alert=True)
        return
    try:
        await client.remove(path)
    except SSHError as e:
        await cb.answer(R.short(str(e), 180), show_alert=True)
        return
    R.log.warning("RMDIR %s:%s by %s", client.cfg.name, path, cb.from_user.id)
    client.cwd = posixpath.dirname(path) or "/"
    await _show(cb, 0, T.FB_DELETED)


# ---------- upload ----------

@router.callback_query(F.data == "fb:upload")
async def cb_upload(cb: CallbackQuery, state: FSMContext) -> None:
    client = R.client_for(cb.from_user.id)
    if client is None:
        await cb.answer(T.NO_SERVER, show_alert=True)
        return
    await state.set_state(FileState.upload)
    await cb.message.answer(T.FB_UPLOAD_PROMPT.format(
        cwd=R.esc(client.cwd), limit=R.settings.get("max_upload_mb", 20)))
    await cb.answer()


def _incoming(message: Message) -> tuple[object, str, int] | None:
    """(telegram file object, file name, size) for any uploadable attachment."""
    if message.document:
        d = message.document
        return d, d.file_name or f"file_{d.file_unique_id}", d.file_size or 0
    if message.photo:
        p = message.photo[-1]
        return p, f"photo_{p.file_unique_id}.jpg", p.file_size or 0
    for attr, ext in (("video", "mp4"), ("audio", "mp3"), ("voice", "ogg")):
        obj = getattr(message, attr)
        if obj:
            name = getattr(obj, "file_name", None) or f"{attr}_{obj.file_unique_id}.{ext}"
            return obj, name, obj.file_size or 0
    return None


@router.message(F.document | F.photo | F.video | F.audio | F.voice)
async def on_upload(message: Message, state: FSMContext) -> None:
    if await state.get_state() == FileState.upload:
        await state.clear()
    client = await R.require_client(message, message.from_user.id)
    if client is None:
        return
    item = _incoming(message)
    if item is None:
        return
    obj, name, size = item
    name = posixpath.basename(name.replace("\\", "/")) or "upload.bin"
    limit = R.settings.get("max_upload_mb", 20)
    if size > limit * 1024 * 1024:
        await message.answer(T.FB_UPLOAD_TOO_BIG.format(limit=limit))
        return
    remote = SSHClient.join(client.cwd, name)
    progress = await message.answer(T.FB_UPLOADING.format(path=R.esc(remote)))
    fd, tmp = tempfile.mkstemp(prefix="sshbot-")
    os.close(fd)
    try:
        await message.bot.download(obj, destination=tmp)
        replaced = await client.exists(remote)
        await client.upload(tmp, remote)
        R.log.info("upload %s:%s by %s", client.cfg.name, remote, message.from_user.id)
        await R.safe_edit(progress, T.FB_UPLOADED.format(
            replaced=T.FB_REPLACED if replaced else "", path=R.esc(remote),
            size=R.human_size(os.path.getsize(tmp))))
    except SSHError as e:
        await R.safe_edit(progress, R.error_text(e, client.cfg.name))
    except TelegramBadRequest as e:   # e.g. "file is too big" on the cloud Bot API
        await R.safe_edit(progress, T.ERR_GENERIC.format(detail=R.esc(str(e))))
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
