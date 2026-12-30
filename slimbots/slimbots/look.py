"""A bot's own picture and banner: reading, checking and uploading only what changed; see docs/framework.md."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import sqlite3
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Coroutine, TypeVar, Union

from .exceptions import SlimBotsError
from .tables import KeyValueTable

if TYPE_CHECKING:
    from .bot import Bot

MAX_PICTURE_BYTES = 2 * 1024 * 1024
SETTINGS = (("avatar", "SLIMM_BOT_AVATAR"), ("banner", "SLIMM_BOT_BANNER"))
# The picture a bot ships beside its program, and the setting value that keeps it off the account.
ICON_NAME = "icon.png"
ICON_OFF = "off"
# A first upload was started, or somebody else's choice was seen, so the icon keeps out for good.
_PENDING, _KEPT = "pending", "kept"
# The limit on each startup upload.
UPLOAD_SECONDS = 30.0
# How long a locked state file is waited for, off the loop.
STATE_SECONDS = 1.0
_T = TypeVar("_T")
PictureSource = Union[bytes, str, "os.PathLike[str]"]

log = logging.getLogger(__name__)
_uploaded = KeyValueTable("slimbots_pictures")


class PictureError(SlimBotsError):
    """A picture that cannot be used: unreadable, too large, the wrong type, or refused by the server."""


async def _in_thread(work: Callable[..., _T], *args: Any) -> _T:
    """`work` off the loop, on a daemon thread so that a stuck file or lock never holds up shutdown."""
    loop = asyncio.get_running_loop()
    done: asyncio.Future[_T] = loop.create_future()

    def settle(setter: Callable[[Any], None], value: Any) -> None:
        if not done.done():
            setter(value)

    def run() -> None:
        try:
            outcome: tuple[Callable[[Any], None], Any] = (done.set_result, work(*args))
        except BaseException as err:
            outcome = (done.set_exception, err)
        try:
            loop.call_soon_threadsafe(settle, *outcome)
        except RuntimeError:
            pass  # the loop closed first, so nobody is waiting

    threading.Thread(target=run, daemon=True).start()
    return await done


def _read(path: str | os.PathLike[str]) -> bytes:
    with open(path, "rb") as file:
        return file.read(MAX_PICTURE_BYTES + 1)


async def read_picture(source: PictureSource) -> bytes:
    """The bytes of `source` (bytes, or a file's path), refused here when the server would refuse their size or type."""
    if isinstance(source, (bytes, bytearray)):
        data = bytes(source)
    else:
        try:
            data = await _in_thread(_read, source)
        except OSError as err:
            raise PictureError(f"cannot read the picture {os.fspath(source)!r}: {err.strerror or err}") from err
    if len(data) > MAX_PICTURE_BYTES:
        raise PictureError("the picture is larger than the 2 MiB limit")
    if not _is_picture(data):
        raise PictureError("the picture is not a PNG, JPEG, GIF or WebP file")
    return data


def _is_picture(data: bytes) -> bool:
    if data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")):
        return True
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


async def _account(bot: Bot) -> str:
    assert bot.client is not None, "a picture needs an open connection"
    return bot.me_id or (await bot.client.me())["id"]


def _state_path(conn: sqlite3.Connection | None) -> str | None:
    """The file behind the bot's own connection, which a thread may not borrow; asking takes no lock."""
    if conn is None:
        return None
    return conn.execute("PRAGMA database_list").fetchone()[2] or None


def _load(path: str, keys: tuple[str, ...]) -> tuple[str, str] | None:
    """The first of `keys` that is stored, with its value."""
    conn = sqlite3.connect(path, isolation_level=None, timeout=STATE_SECONDS)
    try:
        _uploaded.create(conn)
        for key in keys:
            value = _uploaded.get(conn, key)
            if value is not None:
                return key, value
        return None
    finally:
        conn.close()


def _store(path: str, key: str, value: str) -> None:
    conn = sqlite3.connect(path, isolation_level=None, timeout=STATE_SECONDS)
    try:
        _uploaded.create(conn)
        _uploaded.set(conn, key, value)
    finally:
        conn.close()


async def _remember(bot: Bot, key: str, value: str) -> None:
    bot._pictures[key] = value
    try:
        path = _state_path(bot._cursor_conn)
        if path:
            await _in_thread(_store, path, key, value)
    except sqlite3.Error as err:
        log.warning(
            "could not save which picture was uploaded: %s. This process will not send it again, the next start will", err
        )


async def _remembered(bot: Bot, key: str) -> str | None:
    if key in bot._pictures:
        return bot._pictures[key]
    assert bot.client is not None
    # Kept under the server's address at first, so an entry from then is carried over.
    old = f"{bot.client.base}|{key}"
    try:
        path = _state_path(bot._cursor_conn)
        found = await _in_thread(_load, path, (key, old)) if path else None
    except sqlite3.Error as err:
        log.warning("could not read which picture was last uploaded: %s", err)
        return None
    if found is None:
        return None
    if found[0] == old:
        await _remember(bot, key, found[1])
    return found[1]


async def set_picture(bot: Bot, kind: str, source: PictureSource) -> bool:
    """Uploads `source` unless it is what this bot last uploaded; returns whether it went up."""
    data = await read_picture(source)
    key = f"{await _account(bot)}|{kind}"
    digest = hashlib.sha256(data).hexdigest()
    # One change of a kind at a time, so what is remembered is what the server got last.
    async with bot._picture_locks[kind]:
        if await _remembered(bot, key) == digest:
            return False
        refused = bot._refused_pictures.get(key)
        if refused is not None and refused[0] == digest:
            raise PictureError(refused[1])
        assert bot.client is not None
        try:
            await (bot.client.set_avatar(data) if kind == "avatar" else bot.client.set_banner(data))
        except PictureError as err:
            # Never written down: a proxy's limit or an older server may accept the same file next start.
            bot._refused_pictures[key] = (digest, str(err))
            raise
        await _remember(bot, key, digest)
    return True


async def clear_picture(bot: Bot, kind: str) -> None:
    """Removes the picture and forgets it, so the same file can be set again."""
    key = f"{await _account(bot)}|{kind}"
    assert bot.client is not None
    async with bot._picture_locks[kind]:
        await (bot.client.clear_avatar() if kind == "avatar" else bot.client.clear_banner())
        bot._refused_pictures.pop(key, None)
        await _remember(bot, key, "")


def icon_beside_program() -> Path | None:
    """The icon.png next to the script that was started, or None for an interactive or in-line program."""
    script = getattr(sys.modules.get("__main__"), "__file__", None)
    if not script or not os.path.isfile(script):
        return None
    icon = Path(script).resolve().parent / ICON_NAME
    return icon if icon.is_file() else None


async def upload_icon(bot: Bot) -> None:
    """Puts icon.png on an account with no picture, or replaces the bot's own upload; see docs/framework.md."""
    icon = icon_beside_program()
    if icon is None or bot.connector:
        return
    data = await read_picture(icon)
    digest = hashlib.sha256(data).hexdigest()
    account = await _account(bot)
    key, last_key = f"{account}|icon", f"{account}|avatar"
    assert bot.client is not None
    async with bot._picture_locks["avatar"]:
        path = _state_path(bot._cursor_conn)
        if not path:
            return
        # Read without the fallbacks of `_remembered`: an unreadable state must not look like a new account.
        record = await _in_thread(_load, path, (key,))
        sent = await _in_thread(_load, path, (last_key, f"{bot.client.base}|{last_key}"))
        ours, _, stamp = (record[1] if record else _PENDING).partition(" ")
        first = ours == _PENDING
        last = bot._pictures.get(last_key, sent[1] if sent else None)
        if ours == _KEPT or (first and last is not None) or (not first and (ours == digest or last != ours)):
            return
        me = await bot.client.me()
        if "avatar_updated_at" not in me:
            return
        shown = me["avatar_updated_at"]
        if (shown is not None) if first else (str(shown) != stamp):
            await _in_thread(_store, path, key, _KEPT)
            return
        if first:
            # Written before the upload, so state that cannot be written means no upload at all.
            await _in_thread(_store, path, key, _PENDING)
        reply = await bot.client.set_avatar(data)
        await _remember(bot, last_key, digest)
        uploaded = reply.get("avatar_updated_at") if isinstance(reply, dict) else None
        await _in_thread(_store, path, key, _KEPT if uploaded is None else f"{digest} {uploaded}")


async def _attempt(work: Coroutine[Any, Any, Any], kind: str, source: str) -> None:
    try:
        await asyncio.wait_for(work, UPLOAD_SECONDS)
    except asyncio.TimeoutError:
        log.warning("could not set the %s from %s: no answer within %g seconds", kind, source, UPLOAD_SECONDS)
    except Exception as err:
        log.warning("could not set the %s from %s: %s", kind, source, str(err) or type(err).__name__)


async def apply_configured(bot: Bot) -> None:
    """Uploads the files the settings name, else the shipped icon; one attempt each, and a failure is only logged."""
    for kind, name in SETTINGS:
        path = bot.setting(name)
        if kind == "avatar" and not path:
            await _attempt(upload_icon(bot), kind, ICON_NAME)
        elif path and not (kind == "avatar" and path.strip().lower() == ICON_OFF):
            await _attempt(set_picture(bot, kind, path), kind, name)
