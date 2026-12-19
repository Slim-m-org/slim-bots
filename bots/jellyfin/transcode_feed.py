"""Copies a Jellyfin transcode into ffmpeg's stdin, so the API key rides in this process's request and never in ffmpeg's command line; see README.md."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import sys

import httpx

import jellyfin_core

CONNECT_SECONDS = 15
READ_SECONDS = 300  # the first use of a caption track waits for Jellyfin to read it out of the whole file
AHEAD_BYTES = 48 * 1024 * 1024  # about 12 s of a 30 Mbps copy, so a hiccup between Jellyfin and here is not seen and a pause loads ahead
STOP_SECONDS = 10


class ReadAhead:
    """A byte-capped queue between the download and ffmpeg: `put` waits while it is full, `get` gives None once it is closed and empty."""

    def __init__(self, limit):
        self._limit = limit
        self._chunks = collections.deque()
        self._held = 0
        self._closed = False
        self._changed = asyncio.Condition()

    async def put(self, chunk):
        async with self._changed:
            await self._changed.wait_for(lambda: self._held < self._limit)
            self._chunks.append(chunk)
            self._held += len(chunk)
            self._changed.notify_all()

    async def get(self):
        async with self._changed:
            await self._changed.wait_for(lambda: self._chunks or self._closed)
            if not self._chunks:
                return None
            chunk = self._chunks.popleft()
            self._held -= len(chunk)
            self._changed.notify_all()
            return chunk

    async def close(self):
        async with self._changed:
            self._closed = True
            self._changed.notify_all()


def _headers():
    return {"Authorization": jellyfin_core.jellyfin_auth_header(), "User-Agent": jellyfin_core.USER_AGENT, "Accept-Encoding": "identity"}


async def _download(url, ahead):
    timeout = httpx.Timeout(READ_SECONDS, connect=CONNECT_SECONDS)
    try:
        async with (
            httpx.AsyncClient(transport=jellyfin_core.TRANSPORT, timeout=timeout, follow_redirects=False) as client,
            client.stream("GET", url, headers=_headers()) as response,
        ):
            if response.status_code != 200:
                print(f"jellyfin answered the transcode request with {response.status_code}", file=sys.stderr)
                return
            async for chunk in response.aiter_raw():
                await ahead.put(chunk)
    finally:
        await ahead.close()


async def _write(ahead, stdin):
    while (chunk := await ahead.get()) is not None:
        stdin.write(chunk)
        await stdin.drain()


async def feed(url, stdin):
    """Streams the transcode at `url` into `stdin`, reading ahead of it, and closes it when the body ends or the request fails.
    ffmpeg reads either as the end of its input, so the session sees a dropped stream or a start that never produced a frame."""
    ahead = ReadAhead(AHEAD_BYTES)
    tasks = [asyncio.ensure_future(_download(url, ahead)), asyncio.ensure_future(_write(ahead, stdin))]
    try:
        await asyncio.gather(*tasks)
    except Exception as err:
        print(f"jellyfin transcode feed ended: {type(err).__name__}: {err}", file=sys.stderr)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with contextlib.suppress(Exception):
            stdin.close()


def start(url, stdin):
    """The feed as a task; the session cancels it with the pipeline it belongs to."""
    return asyncio.create_task(feed(url, stdin), name="jellyfin-transcode-feed")


async def stop_encoding(play_session_id):
    """Best-effort: tells Jellyfin to end a transcode now. It keeps one nobody reads for another 10 seconds, so a few seeks
    in a row left as many 4K transcodes sharing one GPU, and every new one started slower than the last."""
    with contextlib.suppress(Exception):
        async with httpx.AsyncClient(transport=jellyfin_core.TRANSPORT, timeout=STOP_SECONDS, follow_redirects=False) as client:
            await client.delete(
                f"{jellyfin_core.JELLYFIN_URL}/Videos/ActiveEncodings", headers=_headers(),
                params={"deviceId": jellyfin_core.STREAM_DEVICE_ID, "playSessionId": play_session_id},
            )
