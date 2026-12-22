"""Has Jellyfin read a caption track out of the film before any stream asks to burn it in; see README.md."""

from __future__ import annotations

import asyncio
import sys

import httpx

import jellyfin_core
import tracks

# The measured case took 85 s for 11.8 GB, so this covers a film of about 80 GB; Jellyfin itself gives up after 30 minutes.
PREPARE_SECONDS = 600
AGAIN_SECONDS = 120  # for a track that was ready moments ago, so it is mostly there already
RETRY_SECONDS = 5
# A proxy that stops waiting, or a Jellyfin restarting, says nothing about the track, so it is asked for again.
TRY_AGAIN = (502, 503, 504, 524)


def needs_preparation(stream):
    """Only an embedded text track is read out of the file first: external files are used as they are, pictures are overlaid from the film."""
    return bool(stream.get("IsTextSubtitleStream")) and not stream.get("IsExternal")


async def prepare(item_id, stream, seconds=None):
    """None once Jellyfin has the track ready, else why it does not. Jellyfin goes on reading even if this stops waiting."""
    headers = {"Authorization": jellyfin_core.jellyfin_auth_header(), "User-Agent": jellyfin_core.USER_AGENT}
    url = jellyfin_core.build_subtitle_url(item_id, stream)
    last, seconds = None, seconds or PREPARE_SECONDS
    try:
        async with asyncio.timeout(seconds):
            async with httpx.AsyncClient(transport=jellyfin_core.TRANSPORT, timeout=httpx.Timeout(None, connect=15), follow_redirects=False) as client:
                while True:
                    try:
                        async with client.stream("GET", url, headers=headers) as response:
                            if response.status_code == 200:
                                return None
                            problem = f"jellyfin answered {response.status_code}"
                        if response.status_code not in TRY_AGAIN:
                            return problem
                    except httpx.TransportError as err:
                        problem = f"{type(err).__name__}: {err}"
                    if last is None:
                        print(f"jellyfin subtitle request failed, asking again: {problem}", file=sys.stderr)
                    last = problem
                    await asyncio.sleep(RETRY_SECONDS)
    except TimeoutError:
        return f"not ready after {seconds} s" + (f", last: {last}" if last else "")
    except Exception as err:
        return f"{type(err).__name__}: {err}"


class CaptionPrep:
    """One party's preparations: at most one per title and track, all ended with the title or the party."""

    def __init__(self, session):
        self._session = session
        self._ready = set()
        self._again = set()
        self._tasks = {}
        self._awaited = set()
        self._failed = None

    def _stream(self, index):
        return next((s for s in tracks.streams(self._session.item, "Subtitle") if s.get("Index") == index), None)

    def _key(self):
        return self._session.item_id, self._session.subtitle_stream_index

    def _waits(self, index):
        stream = None if index is None else self._stream(index)
        return stream is not None and needs_preparation(stream) and (self._session.item_id, index) not in self._ready

    def held_back(self):
        """Whether the chosen track cannot be burned in yet."""
        return self._waits(self._session.subtitle_stream_index)

    def burned_index(self):
        """What a stream asked for now burns in: the choice, or until it is ready whatever ready track is on screen."""
        session = self._session
        if not self.held_back():
            return session.subtitle_stream_index
        shown = session.tracks_shown[1] if session.tracks_shown else None
        return None if self._waits(shown) else shown

    def forget_ready(self):
        """Has the chosen track read out again: Jellyfin may have dropped what it once read."""
        if self._key() in self._ready:
            self._ready.discard(self._key())
            self._again.add(self._key())

    async def read_again(self):
        """Reads the chosen track out again while the picture plays on; whether it worked shows at the next transcode."""
        stream = None if self._session.subtitle_stream_index is None else self._stream(self._session.subtitle_stream_index)
        if stream is not None and needs_preparation(stream):
            await prepare(self._session.item_id, stream, AGAIN_SECONDS)

    def go_back_to(self, index):
        """Makes `index` the chosen track again, for a change that could not be made."""
        self._session.subtitle_stream_index = index
        self._session.subtitle_label = None if index is None else tracks.label(self._stream(index))

    def request(self):
        """Starts preparing the chosen track unless it is ready or already on its way."""
        key = self._key()
        if not self.held_back() or key in self._tasks:
            return
        self._failed = None
        self._tasks[key] = self._session.bot.background(
            self._run(key, self._stream(key[1])), name=f"jellyfin-captions-{self._session.voice_channel_id}",
        )

    async def settles_within(self, seconds):
        """Waits briefly for the chosen track, so a cached one is used straight away; the caller then acts on the outcome itself."""
        key = self._key()
        task = self._tasks.get(key)
        if task is None:
            return
        self._awaited.add(key)
        try:
            await asyncio.wait({task}, timeout=seconds)
        finally:
            self._awaited.discard(key)

    async def _run(self, key, stream):
        session = self._session
        problem = await prepare(key[0], stream, AGAIN_SECONDS if key in self._again else None)
        self._tasks.pop(key, None)
        if problem is None:
            self._ready.add(key)
        else:
            print(f"jellyfin could not prepare {tracks.label(stream)!r} subtitles for {session.title!r}: {problem}", file=sys.stderr)
            if key == self._key():
                self._give_up(stream)
        if key not in self._awaited:
            await session.captions_settled(key[0])

    def _give_up(self, stream):
        session = self._session
        self._failed = session.item_id, tracks.label(stream)
        self.go_back_to(self.burned_index())

    def preparing(self):
        return self.held_back() and self._key() in self._tasks

    def failed_name(self):
        """The track of this title that could not be prepared, until another is chosen."""
        return self._failed[1] if self._failed and self._failed[0] == self._session.item_id else None

    def forget_failure(self):
        self._failed = None

    def label(self):
        """What to say about the captions, or None when there is nothing to say."""
        if self.preparing():
            return f"{self._session.subtitle_label} (loading)"
        if self.failed_name():
            return f"{self.failed_name()} could not be loaded"
        return self._session.subtitle_label

    def cancel(self):
        current = asyncio.current_task()
        for task in self._tasks.values():
            if task is not current:
                task.cancel()
        self._tasks.clear()
        self._failed = None
