"""Copies a Jellyfin transcode into ffmpeg's stdin, so the API key rides in this process's request and never in ffmpeg's command line; see README.md."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import sys
import urllib.parse

import httpx

import jellyfin_core

CONNECT_SECONDS = 15
READ_SECONDS = 300  # a burn-in whose track has left Jellyfin's cache waits for it to be read out of the whole file again
STALL_SECONDS = 15  # how long ffmpeg may go without data once a transcode has begun; Jellyfin writes it in pieces of up to 5 s of film
AHEAD_BYTES = 48 * 1024 * 1024  # about 12 s of a 30 Mbps copy, so a hiccup between Jellyfin and here is not seen and a pause loads ahead
STOP_SECONDS = 10
SUPERSEDED_SECONDS = 30  # how long an unanswered request nobody wants is waited for, to stop its transcode once it exists

_superseded = set()  # holds the tasks, which asyncio would otherwise be free to collect


class ReadAhead:
    """A byte-capped queue between the download and ffmpeg: `put` waits while it is full, `get` gives None once it is closed and empty.
    `get` raises TimeoutError after STALL_SECONDS without data, except while `starting`, when the first-frame limit watches instead."""

    def __init__(self, limit, starting=lambda: False):
        self._starting = starting
        self._limit = limit
        self._chunks = collections.deque()
        self._held = 0
        self._closed = False
        self._changed = asyncio.Condition()
        self._quiet_until = None

    async def put(self, chunk):
        async with self._changed:
            await self._changed.wait_for(lambda: self._held < self._limit)
            self._chunks.append(chunk)
            self._held += len(chunk)
            self._quiet_until = asyncio.get_running_loop().time() + STALL_SECONDS
            self._changed.notify_all()

    async def get(self):
        async with self._changed:
            while True:
                try:
                    async with asyncio.timeout_at(self._quiet_until):
                        await self._changed.wait_for(lambda: self._chunks or self._closed)
                    break
                except TimeoutError:
                    if not self._starting():
                        raise
                    self._quiet_until = asyncio.get_running_loop().time() + STALL_SECONDS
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


async def _stop_when_answered(url, client, asked):
    """Jellyfin has no transcode to stop until it answers, and goes on to start one for a request whose connection was dropped."""
    try:
        with contextlib.suppress(Exception):
            async with asyncio.timeout(SUPERSEDED_SECONDS):
                await (await asked).aclose()
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        if "PlaySessionId" in query:
            await stop_encoding(query["PlaySessionId"])
    finally:
        await client.aclose()


class Turn:
    """One request's place at the gate, and `sent` once it is Jellyfin's to answer."""

    def __init__(self, gate=None):
        self._gate = gate
        self._held = False
        self.sent = asyncio.Event()
        self.awaiting_picture = False

    async def take(self):
        if self._gate is not None:
            await self._gate.acquire()
            self._held = True
        self.sent.set()

    def give_back(self):
        """Lets the next request go; a second call does nothing."""
        if self._held:
            self._held = False
            self._gate.release()


async def _ask(url, turn):
    """Sends the request once the gate lets it, which is when the one before it has been answered or given up on; cancelled while
    waiting it is never sent."""
    await turn.take()
    try:
        client = httpx.AsyncClient(
            transport=jellyfin_core.TRANSPORT, timeout=httpx.Timeout(READ_SECONDS, connect=CONNECT_SECONDS), follow_redirects=False,
        )
    except BaseException:
        turn.give_back()
        raise
    asked = asyncio.ensure_future(client.send(client.build_request("GET", url, headers=_headers()), stream=True))
    asked.add_done_callback(lambda _: turn.give_back())
    try:
        return client, await asyncio.shield(asked)
    except asyncio.CancelledError:
        reaper = asyncio.create_task(_stop_when_answered(url, client, asked), name="jellyfin-stop-superseded")
        _superseded.add(reaper)
        reaper.add_done_callback(_superseded.discard)
        raise
    except BaseException:
        await client.aclose()
        raise


async def _download(url, ahead, turn, on_broken, on_data):
    """Reads the body into `ahead`; a cut connection only closes it, so what was read ahead still plays.
    `on_broken` is called at once for a cut or a silence, while that is still playing, and `on_data` for all that arrives, also after a silence."""
    loop, quiet = asyncio.get_running_loop(), None
    try:
        client, response = await _ask(url, turn)
        async with contextlib.aclosing(client), contextlib.aclosing(response):
            if response.status_code != 200:
                print(f"jellyfin answered the transcode request with {response.status_code}", file=sys.stderr)
                return
            async for chunk in response.aiter_raw():
                if quiet is not None:
                    quiet.cancel()
                on_data()
                await ahead.put(chunk)  # a full buffer waits here, which is not Jellyfin being silent
                quiet = None if turn.awaiting_picture else loop.call_later(STALL_SECONDS, on_broken)
    except Exception as err:
        print(f"jellyfin transcode download ended: {type(err).__name__}: {err}", file=sys.stderr)
        on_broken()
    finally:
        if quiet is not None:
            quiet.cancel()
        await ahead.close()


async def _write(ahead, stdin):
    while (chunk := await ahead.get()) is not None:
        stdin.write(chunk)
        await stdin.drain()


async def feed(url, stdin, *, turn=None, on_broken=lambda: None, on_data=lambda: None):
    """Streams the transcode at `url` into `stdin`, reading ahead of it, and closes it when the body ends, fails or goes silent.
    ffmpeg reads either as the end of its input, so the session sees a dropped stream or a start that never produced a frame."""
    turn = turn or Turn()
    ahead = ReadAhead(AHEAD_BYTES, starting=lambda: turn.awaiting_picture)
    tasks = [
        asyncio.ensure_future(_download(url, ahead, turn, on_broken, on_data)),
        asyncio.ensure_future(_write(ahead, stdin)),
    ]
    try:
        await asyncio.gather(*tasks)
    except TimeoutError:
        print("jellyfin went silent in the middle of a transcode", file=sys.stderr)
    except Exception as err:
        print(f"jellyfin transcode feed ended: {type(err).__name__}: {err}", file=sys.stderr)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with contextlib.suppress(Exception):
            stdin.close()


def start(url, stdin, *, turn=None, on_broken=lambda: None, on_data=lambda: None):
    """The feed as a task; the session cancels it with the pipeline it belongs to."""
    return asyncio.create_task(feed(url, stdin, turn=turn, on_broken=on_broken, on_data=on_data), name="jellyfin-transcode-feed")


async def stop_encoding(play_session_id):
    """Best-effort: tells Jellyfin to end a transcode now. It keeps one nobody reads for another 10 seconds, so a few seeks
    in a row left as many 4K transcodes sharing one GPU, and every new one started slower than the last."""
    with contextlib.suppress(Exception):
        async with httpx.AsyncClient(transport=jellyfin_core.TRANSPORT, timeout=STOP_SECONDS, follow_redirects=False) as client:
            await client.delete(
                f"{jellyfin_core.JELLYFIN_URL}/Videos/ActiveEncodings", headers=_headers(),
                params={"deviceId": jellyfin_core.STREAM_DEVICE_ID, "playSessionId": play_session_id},
            )
