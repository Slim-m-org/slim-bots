"""Changing to another transcode without stopping the picture: for new tracks, or a feed that broke; see README.md."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from slimbots.media import format_hms

from pipeline import StreamError

LEAD_SECONDS = 2.5  # how far ahead the replacement starts: a 4K film takes 1.3 to 1.9 s to give its first frame
LATE_SECONDS = 1.0  # a replacement this far behind the room is started again instead of replaying what was just seen
ATTEMPTS = 3  # the first use of a caption track can take minutes while Jellyfin reads it out of the file; the next start is quick

log = logging.getLogger("jellyfin")


class TrackSwitch:
    """Starts the new tracks a little ahead while the old picture plays on, and changes over when the room gets there."""

    def __init__(self, session):
        self._session = session
        self._task = None

    def cancel(self):
        """Drops a change that has not happened yet; a no-op from inside the change itself."""
        task = self._task
        if task is not None and task is not asyncio.current_task():
            self._task = None
            task.cancel()

    async def begin(self, position):
        """Call with the control lock held, after the session's track choice has changed."""
        session = self._session
        self.cancel()
        left = session.duration_seconds - position
        if session.paused or not session.has_picture or (session.duration_seconds and left < LEAD_SECONDS * 2):
            await session.seek(position)
            return
        self._task = session.bot.background(self._run(), name=f"jellyfin-track-switch-{session.voice_channel_id}")

    async def repair(self, broken):
        """Replaces the transcode `broken`, whose feed has stopped, while what was read of it plays on.
        One that cannot be replaced in time is left to run out and restart as any dropped one does, and one that was only silent and goes on is kept."""
        session = self._session
        while not session.finished and not session.ended_naturally and session.has_picture:
            if not session.paused and self._task is None:
                break
            await asyncio.sleep(0.1)
        if not broken.broken.is_set():
            session.watch_again(broken)
            return
        left = session.duration_seconds - session.position_seconds
        if session.finished or session.ended_naturally or not session.has_picture or (session.duration_seconds and left < LEAD_SECONDS * 2):
            return
        if not session.may_restart():
            return
        # A task of its own, so a teardown cancels it once: a second cancel would cut short the closing of the replacement.
        self._task = session.bot.background(self._run(broken=broken), name=f"jellyfin-feed-repair-{session.voice_channel_id}")

    async def _run(self, broken=None):
        session, launched = self._session, None
        try:
            launched, start, works = await self._candidate()
            while works and not session.paused and (broken is None or broken.broken.is_set()) and session.has_picture and session.position_seconds < start:
                await asyncio.sleep(0.02)
            async with session.control_lock:
                if session.finished or session.ended_naturally:
                    return
                if broken is not None:
                    if not session.has_picture:
                        return
                    if session.paused or not broken.broken.is_set():
                        session.watch_again(broken)  # a paused room waits until it plays again, and a feed that goes on is kept
                        return
                    if not works:
                        return
                    session.count_repair(start)
                elif launched.hung:
                    await session.go_back_to_tracks_shown()
                    return
                if works:
                    # Handed over only afterwards: a stop cancels this while the old transcode closes, and the new one must end too.
                    await session.adopt_pipeline(launched, start)
                    launched = None
                else:
                    # The ordinary start knows how to retry, and to play on without a track Jellyfin cannot burn in.
                    await session.seek(session.position_seconds)
            session.sync_changed(seeked=broken is None)
        except (StreamError, OSError) as err:
            log.warning("jellyfin could not change tracks: %s", err)
        finally:
            if self._task is asyncio.current_task():
                self._task = None
            if launched is not None:
                with contextlib.suppress(Exception):
                    await launched.close(session.bot.background)

    async def _candidate(self):
        """A transcode with the new tracks, where it starts, and whether it gave a picture; one that gave none in time gets a patient second."""
        session, launched = self._session, None
        missed, lead, used = False, LEAD_SECONDS, 0
        try:
            while True:
                start, asked_at = session.position_seconds + lead, time.monotonic()
                launched = await session._launch_pipeline(start, patient=missed)
                works = await launched.ready()
                if launched.hung:
                    await launched.stopped()  # before the next one, so Jellyfin has the film and one candidate at most
                    if missed:
                        break
                    missed, hung, launched = True, launched, None
                    await hung.close(session.bot.background)
                    await session.captions.read_again()
                    continue
                used += 1
                if not works or used == ATTEMPTS or session.position_seconds - start < LATE_SECONDS:
                    break
                if missed:
                    lead = time.monotonic() - asked_at + LEAD_SECONDS  # a slow server is given that long a head start
                late, launched = launched, None
                await late.close(session.bot.background)
        except BaseException:
            if launched is not None:
                with contextlib.suppress(Exception):
                    await launched.close(session.bot.background)
            raise
        return launched, start, works
