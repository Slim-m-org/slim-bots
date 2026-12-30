"""The icon.png shipped beside a bot's program, uploaded only where nobody else chose a picture; see docs/framework.md."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import sqlite3
import sys
from pathlib import Path
from typing import TYPE_CHECKING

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
    assert bot.client is not None
    async with bot._picture_locks["avatar"]:
        path = look._state_path(bot._cursor_conn)
        if not path:
            return
        # Read without the fallbacks of `_remembered`: an unreadable state must not look like a new account.
        record = await look._in_thread(look._load, path, (key,))
        sent = await look._in_thread(look._load, path, (last_key, f"{bot.client.base}|{last_key}"))
        ours, _, stamp = (record[1] if record else _PENDING).partition(" ")
        first = ours == _PENDING
        last = bot._pictures.get(last_key, sent[1] if sent else None)
        if ours == _KEPT or (first and last is not None) or (not first and (ours == digest or last != ours)):
            return
        for attempt in range(1, ICON_TRIES + 1):
            # Read before every try: somebody may have set or removed a picture since the last one.
            me = await bot.client.me()
            if "avatar_updated_at" not in me:
                return
            shown = me["avatar_updated_at"]
            if (shown is not None) if first else (str(shown) != stamp):
                await look._in_thread(look._store, path, key, _KEPT)
                return
            if first:
                # Written before the upload, so state that cannot be written means no upload at all.
                await look._in_thread(look._store, path, key, _PENDING)
            try:
                # The client's own retries would not read the picture again, so there are none.
                reply = await bot.client.call(
                    "POST", "/me/avatar", raw_body=data,
                    headers={"content-type": "application/octet-stream"}, retries=0,
                )
                break
            except ApiError as err:
                passing = err.status is None or err.status == 429 or err.status >= 500
                if not passing:
                    await _refused(path, f"{account}|icon-refused", digest, err)
                    return
                if attempt == ICON_TRIES:
                    raise
                await asyncio.sleep(max(err.retry_after or 0, RETRY_SECONDS))
        saved = await look._remember(bot, last_key, digest)
        uploaded = reply.get("avatar_updated_at") if isinstance(reply, dict) else None
        try:
            await look._in_thread(look._store, path, key, _KEPT if uploaded is None else f"{digest} {uploaded}")
        except sqlite3.Error as err:
            if saved:
                log.warning("set the avatar, but could not save that: %s. A newer icon.png will not replace it", err)


async def _refused(path: str, key: str, digest: str, err: ApiError) -> None:
    """Warns once for each icon the server refuses; later starts still try it, quietly."""
    known = await look._in_thread(look._load, path, (key,))
    said = known is not None and known[1] == digest
    log.log(logging.DEBUG if said else logging.WARNING, "could not set the avatar from %s: %s", ICON_NAME, err)
    if not said:
        await look._in_thread(look._store, path, key, digest)
