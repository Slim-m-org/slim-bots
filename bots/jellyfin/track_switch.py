"""Changing the captions or the audio track without stopping the picture; see README.md."""

from __future__ import annotations

import asyncio
import contextlib
import sys

from pipeline import StreamError

LEAD_SECONDS = 2.5  # how far ahead the replacement starts: a 4K film takes 1.3 to 1.9 s to give its first frame
LATE_SECONDS = 1.0  # a replacement this far behind the room is started again instead of replaying what was just seen
ATTEMPTS = 3  # the first use of a caption track can take minutes while Jellyfin reads it out of the file; the next start is quick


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

    async def _run(self):
        session, launched = self._session, None
        try:
            for attempt in range(1, ATTEMPTS + 1):
                start = session.position_seconds + LEAD_SECONDS
                launched = await session._launch_pipeline(start)
                works = await launched.ready()
                if not works or attempt == ATTEMPTS or session.position_seconds - start < LATE_SECONDS:
                    break
                late, launched = launched, None
                await late.close(session.bot.background)
            while works and not session.paused and session.position_seconds < start:
                await asyncio.sleep(0.02)
            async with session.control_lock:
                if session.finished or session.ended_naturally:
                    return
                if works:
                    # Handed over only afterwards: a stop cancels this while the old transcode closes, and the new one must end too.
                    await session.adopt_pipeline(launched, start)
                    launched = None
                else:
                    # The ordinary start knows how to retry, and to play on without a track Jellyfin cannot burn in.
                    await session.seek(session.position_seconds)
            session.sync_changed(seeked=True)
        except (StreamError, OSError) as err:
            print(f"jellyfin could not change tracks for {session.title!r}: {err}", file=sys.stderr)
        finally:
            if self._task is asyncio.current_task():
                self._task = None
            if launched is not None:
                with contextlib.suppress(Exception):
                    await launched.close(session.bot.background)
