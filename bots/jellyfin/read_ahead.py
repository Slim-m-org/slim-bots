"""Decoded sound or pictures read ahead of their pump, so ffmpeg standing still for a moment is neither heard nor seen; see README.md."""

from __future__ import annotations

import asyncio

SOUND_SECONDS = 2.0  # 0.4 MB of PCM; more than the pictures, so sound is never what stops ffmpeg from decoding ahead
PICTURE_SECONDS = 1.0  # pictures stay raw, 3 MB each at 1080p, so this is the 75 to 95 MB of it


class Ahead:
    """Reads up to `count` pieces of `size` bytes from `reader` before they are asked for, and answers `readexactly` like it."""

    def __init__(self, reader, size, count):
        self._reader = reader
        self._size = size
        self._pieces = asyncio.Queue(count)
        self._task = asyncio.create_task(self._fill(), name="jellyfin-read-ahead")

    async def _fill(self):
        try:
            while True:
                await self._pieces.put(await self._reader.readexactly(self._size))
        except (asyncio.IncompleteReadError, OSError):
            await self._pieces.put(None)

    async def readexactly(self, size):
        """The next piece, always of the size given at the start; raises IncompleteReadError from the end on."""
        piece = await self._pieces.get()
        if piece is None:
            self._pieces.put_nowait(None)
            raise asyncio.IncompleteReadError(b"", size)
        return piece

    async def stop(self):
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        while not self._pieces.empty():  # a cancelled task sits in a cycle, which would hold these until a collection
            self._pieces.get_nowait()
        self._pieces.put_nowait(None)
