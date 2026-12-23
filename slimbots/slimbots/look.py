"""A bot's own picture and banner: reading, checking and uploading only what changed; see docs/framework.md."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import sqlite3
from typing import TYPE_CHECKING, Union

from .exceptions import SlimBotsError
from .tables import KeyValueTable

if TYPE_CHECKING:
    from .bot import Bot

MAX_PICTURE_BYTES = 2 * 1024 * 1024
SETTINGS = (("avatar", "SLIMM_BOT_AVATAR"), ("banner", "SLIMM_BOT_BANNER"))
# The limit on each picture named in the settings.
UPLOAD_SECONDS = 30.0
_REFUSED = "refused "
PictureSource = Union[bytes, str, "os.PathLike[str]"]

log = logging.getLogger(__name__)
_uploaded = KeyValueTable("slimbots_pictures")


class PictureError(SlimBotsError):
    """A picture that cannot be used: unreadable, too large, the wrong type, or refused by the server."""


def _read(path: str | os.PathLike[str]) -> bytes:
    with open(path, "rb") as file:
        return file.read(MAX_PICTURE_BYTES + 1)


async def read_picture(source: PictureSource) -> bytes:
    """The bytes of `source` (bytes, or a file's path), refused here when the server would refuse their size or type."""
    if isinstance(source, (bytes, bytearray)):
        data = bytes(source)
    else:
        try:
            data = await asyncio.to_thread(_read, source)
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


def _read_key(conn: sqlite3.Connection | None, key: str) -> str | None:
    if conn is None:
        return None
    try:
        _uploaded.create(conn)
        return _uploaded.get(conn, key)
    except sqlite3.Error as err:
        log.warning("could not read which picture was last uploaded: %s", err)
        return None


def _remember(bot: Bot, key: str, value: str) -> None:
    bot._pictures[key] = value
    conn = bot._cursor_conn
    if conn is None:
        return
    try:
        _uploaded.create(conn)
        _uploaded.set(conn, key, value)
    except sqlite3.Error as err:
        log.warning(
            "could not save which picture was uploaded: %s. This process will not send it again, the next start will", err
        )


def _remembered(bot: Bot, account: str, kind: str) -> str | None:
    key = f"{account}|{kind}"
    if key in bot._pictures:
        return bot._pictures[key]
    value = _read_key(bot._cursor_conn, key)
    if value is None and bot.client is not None:
        # Kept under the server's address at first, so an entry from then is carried over.
        value = _read_key(bot._cursor_conn, f"{bot.client.base}|{key}")
        if value is not None:
            _remember(bot, key, value)
    return value


async def set_picture(bot: Bot, kind: str, source: PictureSource) -> bool:
    """Uploads `source` unless it is what this bot last uploaded; returns whether it went up."""
    data = await read_picture(source)
    account = await _account(bot)
    digest = hashlib.sha256(data).hexdigest()
    last = _remembered(bot, account, kind)
    if last == digest:
        return False
    if last is not None and last.startswith(f"{_REFUSED}{digest} "):
        raise PictureError(last.split(" ", 2)[2])
    assert bot.client is not None
    try:
        await (bot.client.set_avatar(data) if kind == "avatar" else bot.client.set_banner(data))
    except PictureError as err:
        _remember(bot, f"{account}|{kind}", f"{_REFUSED}{digest} {err}")
        raise
    _remember(bot, f"{account}|{kind}", digest)
    return True


async def clear_picture(bot: Bot, kind: str) -> None:
    """Removes the picture and forgets it, so the same file can be set again."""
    account = await _account(bot)
    assert bot.client is not None
    await (bot.client.clear_avatar() if kind == "avatar" else bot.client.clear_banner())
    _remember(bot, f"{account}|{kind}", "")


async def apply_configured(bot: Bot) -> None:
    """Uploads the files the settings name, one attempt each; a failure is logged and nothing else."""
    for kind, name in SETTINGS:
        path = bot.setting(name)
        if not path:
            continue
        try:
            await asyncio.wait_for(set_picture(bot, kind, path), UPLOAD_SECONDS)
        except asyncio.TimeoutError:
            log.warning("could not set the %s from %s: no answer within %g seconds", kind, name, UPLOAD_SECONDS)
        except Exception as err:
            log.warning("could not set the %s from %s: %s", kind, name, str(err) or type(err).__name__)
