"""The icon.png shipped beside a bot's program, uploaded only where nobody else chose a picture; see docs/framework.md."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import sqlite3
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import look
from .http import ApiError

if TYPE_CHECKING:
    from .bot import Bot

ICON_NAME = "icon.png"
# How long on_ready gets to set a picture of its own before the icon goes ahead.
READY_SECONDS = 30.0
ICON_TRIES = 3
RETRY_SECONDS = 1.0
# _PENDING: an upload was started and may be tried again. _KEPT: the icon keeps out for good.
_PENDING, _KEPT = "pending", "kept"

log = logging.getLogger(__name__)


def icon_beside_program() -> Path | None:
    """The icon.png next to the script that was started, or None for an interactive or in-line program."""
    script = getattr(sys.modules.get("__main__"), "__file__", None)
    if not script or not os.path.isfile(script):
        return None
    icon = Path(script).resolve().parent / ICON_NAME
    return icon if icon.is_file() else None


async def apply_icon(bot: Bot) -> None:
    """Runs `upload_icon` once on_ready is through, or has had long enough; a failure is only logged."""
    if icon_beside_program() is None or bot.connector or bot.setting("SLIMM_BOT_AVATAR"):
        return
    try:
        await asyncio.wait_for(bot._ready_dispatched.wait(), READY_SECONDS)
    except asyncio.TimeoutError:
        pass
    await look._attempt(upload_icon(bot), "avatar", ICON_NAME)


async def upload_icon(bot: Bot) -> None:
    """Puts icon.png on an account with no picture, or replaces the bot's own upload of an older one."""
    icon = icon_beside_program()
    if icon is None:
        return
    data = await look.read_picture(icon)
    digest = hashlib.sha256(data).hexdigest()
    account = await look._account(bot)
    key, last_key = f"{account}|icon", f"{account}|avatar"
    async with bot._picture_locks["avatar"]:
        path = look._state_path(bot._cursor_conn)
        if not path:
            return
        wanted, stamp = await _wanted(bot, path, key, last_key, digest)
        if not wanted:
            return
        reply = await _send(bot, path, account, data, digest, stamp)
        if reply is None:
            return
        saved = await look._remember(bot, last_key, digest)
        uploaded = reply.get("avatar_updated_at") if isinstance(reply, dict) else None
        try:
            await look._in_thread(look._store, path, key, _KEPT if uploaded is None else f"{digest} {uploaded}")
        except sqlite3.Error as err:
            if saved:
                log.warning("set the avatar, but could not save that: %s. A newer icon.png will not replace it", err)


async def _wanted(bot: Bot, path: str, key: str, last_key: str, digest: str) -> tuple[bool, str | None]:
    """Whether the icon may go up, and the stamp of the bot's own older upload (None for a first one)."""
    assert bot.client is not None
    # Read without the fallbacks of `_remembered`: an unreadable state must not look like a new account.
    record = await look._in_thread(look._load, path, (key,))
    sent = await look._in_thread(look._load, path, (last_key, f"{bot.client.base}|{last_key}"))
    ours, _, stamp = (record[1] if record else _PENDING).partition(" ")
    last = bot._pictures.get(last_key, sent[1] if sent else None)
    if ours == _KEPT:
        return False, None
    if ours == _PENDING:
        return last is None, None
    return ours != digest and last == ours, stamp


async def _still_free(bot: Bot, path: str, key: str, stamp: str | None) -> bool:
    """Whether the account shows no picture, or still the bot's own upload; somebody else's keeps the icon out."""
    assert bot.client is not None
    me = await bot.client.me()
    if "avatar_updated_at" not in me:
        return False
    shown = me["avatar_updated_at"]
    if (shown is not None) if stamp is None else (str(shown) != stamp):
        await look._in_thread(look._store, path, key, _KEPT)
        return False
    if stamp is None:
        # Written before the upload, so state that cannot be written means no upload at all.
        await look._in_thread(look._store, path, key, _PENDING)
    return True


async def _send(bot: Bot, path: str, account: str, data: bytes, digest: str, stamp: str | None) -> Any:
    """The server's reply to the upload, or None where it was not sent or was refused."""
    assert bot.client is not None
    for tries_left in reversed(range(ICON_TRIES)):
        # Asked before every try: somebody may have set or removed a picture since the last one.
        if not await _still_free(bot, path, f"{account}|icon", stamp):
            return None
        try:
            # The client's own retries would not read the picture again, so there are none.
            reply = await bot.client.call(
                "POST", "/me/avatar", raw_body=data,
                headers={"content-type": "application/octet-stream"}, retries=0,
            )
            return {} if reply is None else reply
        except ApiError as err:
            if err.status is not None and err.status != 429 and err.status < 500:
                await _refused(path, f"{account}|icon-refused", digest, err)
                return None
            if not tries_left:
                raise
            await asyncio.sleep(max(err.retry_after or 0, RETRY_SECONDS))
    return None


async def _refused(path: str, key: str, digest: str, err: ApiError) -> None:
    """Warns once for each icon the server refuses; later starts still try it, quietly."""
    known = await look._in_thread(look._load, path, (key,))
    said = known is not None and known[1] == digest
    log.log(logging.DEBUG if said else logging.WARNING, "could not set the avatar from %s: %s", ICON_NAME, err)
    if not said:
        await look._in_thread(look._store, path, key, digest)
