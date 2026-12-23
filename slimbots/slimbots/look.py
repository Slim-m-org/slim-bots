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


async def _key(bot: Bot, kind: str) -> str:
    assert bot.client is not None, "a picture needs an open connection"
    me_id = bot.me_id or (await bot.client.me())["id"]
    return f"{bot.client.base}|{me_id}|{kind}"


def _remembered(conn: sqlite3.Connection | None, key: str) -> str | None:
    if conn is None:
        return None
    try:
        _uploaded.create(conn)
        return _uploaded.get(conn, key)
    except sqlite3.Error as err:
        log.warning("could not read which picture was last uploaded: %s", err)
        return None


def _remember(conn: sqlite3.Connection | None, key: str, digest: str) -> None:
    if conn is None:
        return
    try:
        _uploaded.create(conn)
        _uploaded.set(conn, key, digest)
    except sqlite3.Error as err:
        log.warning("could not remember the uploaded picture, so it goes up again next start: %s", err)


async def set_picture(bot: Bot, kind: str, source: PictureSource) -> bool:
    """Uploads `source` unless it is what this bot last uploaded here; returns whether it went up."""
    data = await read_picture(source)
    key = await _key(bot, kind)
    digest = hashlib.sha256(data).hexdigest()
    if _remembered(bot._cursor_conn, key) == digest:
        return False
    assert bot.client is not None
    await (bot.client.set_avatar(data) if kind == "avatar" else bot.client.set_banner(data))
    _remember(bot._cursor_conn, key, digest)
    return True


async def clear_picture(bot: Bot, kind: str) -> None:
    """Removes the picture and forgets it, so the same file can be set again."""
    key = await _key(bot, kind)
    assert bot.client is not None
    await (bot.client.clear_avatar() if kind == "avatar" else bot.client.clear_banner())
    _remember(bot._cursor_conn, key, "")
