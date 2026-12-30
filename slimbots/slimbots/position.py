"""Where a bot has read to in each channel, saved from a thread so that a busy disk never holds the bot up; see docs/framework.md."""

from __future__ import annotations

import asyncio
import logging
import sqlite3

from . import cursor
from .look import _in_thread, _state_path

# Seconds a noted seq waits to be saved together with its neighbours.
SAVE_SECONDS = 0.1
# Seconds before a failed save is tried again, doubled each time up to the second one.
RETRY_SECONDS = 1.0
MAX_RETRY_SECONDS = 60.0
# Seconds a save waits on a lock another connection to the same file holds.
BUSY_SECONDS = 1.0

log = logging.getLogger(__name__)


class Position:
    """The newest seq handled in each channel. Reading and noting never touch the disk; `save` does, in a thread."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._path = _state_path(conn)
        self._seqs = cursor.load(conn)
        self._unsaved: dict[str, int] = {}
        self._saving = asyncio.Lock()
        self._saver: asyncio.Task[None] | None = None

    def get(self, channel_id: str) -> int | None:
        """The seq to go on from, saved or not yet; None for a channel this bot has never read."""
        return self._seqs.get(channel_id)

    def note(self, channel_id: str, seq: int) -> None:
        """Remembers `seq` now and has it saved shortly after; never moves a channel backwards."""
        if seq <= self._seqs.get(channel_id, -1):
            return
        self._seqs[channel_id] = self._unsaved[channel_id] = seq
        if self._saver is None or self._saver.done():
            self._saver = asyncio.create_task(self._save_soon(), name="save-position")

    async def _save_soon(self) -> None:
        """Saves until nothing is left to save; the wait grows while the file is locked or the disk is full."""
        failures = 0
        while self._unsaved:
            await asyncio.sleep(min(RETRY_SECONDS * 2 ** (failures - 1), MAX_RETRY_SECONDS) if failures else SAVE_SECONDS)
            problem = await self.save()
            if problem is None:
                if failures:
                    log.info("saved the place in the channels again after %d tries", failures + 1)
                failures = 0
                continue
            failures += 1
            if failures == 1:
                log.warning("could not save the place in the channels (%s); trying again until it works", problem)

    async def save(self) -> sqlite3.Error | None:
        """Saves everything noted in one transaction; returns what stopped it, and then it all stays noted."""
        async with self._saving:
            seqs = dict(self._unsaved)
            if not seqs:
                return None
            try:
                if self._path is None:
                    cursor.save(self._conn, seqs)
                else:
                    await _in_thread(_save_file, self._path, seqs)
            except sqlite3.Error as err:
                return err
            for channel_id, seq in seqs.items():
                if self._unsaved.get(channel_id) == seq:
                    del self._unsaved[channel_id]
            return None

    async def close(self) -> None:
        """One last try to save; what cannot be saved now is read again at the next start."""
        async with self._saving:
            if self._saver is not None:
                self._saver.cancel()
        problem = await self.save()
        if problem is not None:
            log.warning("could not save the place in the channels before stopping: %s", problem)
        self._conn.close()


def _save_file(path: str, seqs: dict[str, int]) -> None:
    conn = sqlite3.connect(path, isolation_level=None, timeout=BUSY_SECONDS)
    try:
        cursor.save(conn, seqs)
    finally:
        conn.close()
