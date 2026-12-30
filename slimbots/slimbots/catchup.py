"""Async equivalents of cursor.bootstrap/sync, for a Bot's AsyncClient; see docs/framework.md."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any

from . import cursor
from .http import ApiError

if TYPE_CHECKING:
    from .http import AsyncClient


async def bootstrap(client: AsyncClient, conn: sqlite3.Connection, channel_id: str, table: str = "cursors") -> None:
    if cursor.get(conn, channel_id, table) is None:
        await jump_to_latest(client, conn, channel_id, table)


async def jump_to_latest(client: AsyncClient, conn: sqlite3.Connection, channel_id: str, table: str = "cursors") -> None:
    """Moves the cursor to the channel's newest message, for a backlog the server says is too long to replay."""
    cursor.set(conn, channel_id, await newest_seq(client, channel_id), table)


MAX_SYNC_SCOPES = 200
# Past every seq a channel can have, so the answer to it is the channel's newest seq and no messages.
PAST_THE_NEWEST = 2**53 - 1


async def newest_seqs(client: AsyncClient, channel_ids: list[str]) -> dict[str, int]:
    """The newest seq of up to 200 channels per request. A channel is left out when the bot cannot view it, and all are
    when the server is older than this answer or one id is malformed; ask for those one by one."""
    try:
        scopes = await sync(client, [{"channel_id": channel_id, "after_seq": PAST_THE_NEWEST} for channel_id in channel_ids])
    except ApiError as err:
        if err.status != 400:
            raise
        return {}
    return {scope["channel_id"]: scope["latest_seq"] for scope in scopes if isinstance(scope.get("latest_seq"), int)}


async def newest_seq(client: AsyncClient, channel_id: str) -> int:
    """The seq of one channel's newest message, 0 when it has none."""
    latest = await client.call("GET", f"/channels/{channel_id}/messages?limit=1")
    return latest[0]["seq"] if latest else 0


async def sync(client: AsyncClient, scopes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """POST /sync in requests of at most MAX_SYNC_SCOPES scopes, the server's cap, and the answers joined in order."""
    answered: list[dict[str, Any]] = []
    for start in range(0, len(scopes), MAX_SYNC_SCOPES):
        response = await client.call("POST", "/sync", {"scopes": scopes[start:start + MAX_SYNC_SCOPES]})
        answered.extend(response["scopes"])
    return answered
