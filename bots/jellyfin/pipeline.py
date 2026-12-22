"""One running transcode for `!watch`: Jellyfin's stream, the ffmpeg that decodes it, and how both are started and ended; see README.md."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import uuid

from slimbots import media
from slimbots.media import PCM_CHANNELS as AUDIO_CHANNELS
from slimbots.media import PCM_SAMPLE_RATE as AUDIO_SAMPLE_RATE
from slimbots.media import reap

import jellyfin_core
import transcode_feed
from pump_sync import AudioPipe

DECODE_THREADS = 2  # ffmpeg's one-thread-per-core default held 291 MB at 1080p for the same CPU as two threads at 173 MB
FIRST_FRAME_SECONDS = 20  # a first frame takes 1 to 3 s; one this late is a transcode Jellyfin will never deliver
LIMIT_TICK_SECONDS = 0.1


class StreamError(media.MediaError):
    """Raised when the ffmpeg pipeline cannot be started - a missing binary, most often."""


def ffmpeg_binary():
    return media.ffmpeg_binary(StreamError)


def build_args(*, width, height, fps, audio_fd=None):
    """One ffmpeg for both tracks: letterboxed WxH I420 on stdout, and s16le PCM on `audio_fd` when the title has audio.
    Two processes read and demuxed the same transcode twice over HTTPS, for one extra process's memory and nothing else."""
    # The transcode arrives on stdin (transcode_feed.py), so the API key is never in this command line.
    filters = f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,fps={fps}"
    args = [
        ffmpeg_binary(), "-hide_banner", "-loglevel", "error", "-filter_threads", "1", "-threads", str(DECODE_THREADS),
        "-i", "pipe:0", "-map", "0:v:0", "-an", "-vf", filters, "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1",
    ]
    if audio_fd is not None:
        args += [
            "-map", "0:a:0", "-vn", "-ac", str(AUDIO_CHANNELS), "-ar", str(AUDIO_SAMPLE_RATE), "-f", "s16le", f"pipe:{audio_fd}",
        ]
    return args


def has_audio(item):
    """False only when Jellyfin lists the title's streams and none is audio; ffmpeg fails outright on a missing mapped stream."""
    streams = item.get("MediaStreams")
    return not streams or any(s.get("Type") == "Audio" for s in streams)


def frame_byte_size(width, height):
    """I420: a full-resolution Y plane plus two quarter-resolution chroma planes."""
    return width * height + 2 * ((width + 1) // 2) * ((height + 1) // 2)


class Pipeline:
    """A launched transcode. `first_frame` is the one frame `ready` read to learn that it works, for the pump to show first,
    `start` the place in the title it begins at, `reached` that of the last frame shown, and `restarted` says it replaces a dead one that was playing with these captions."""

    def __init__(
        self, process, audio_pipe, feed_task, play_session_id, frame_bytes, *, subtitle_index=None, restarted=False, turn=None,
        paused=lambda: False,
    ):
        self.process = process
        self.audio_pipe = audio_pipe
        self.first_frame = None
        self.start = self.reached = 0.0
        self.restarted = restarted
        self.hung = False
        self._turn = turn
        self._paused = paused
        self.subtitle_index = subtitle_index
        self._feed_task = feed_task
        self._play_session_id = play_session_id
        self._frame_bytes = frame_bytes

    async def ready(self):
        """Waits for the first frame; False when the transcode ended without one, or gave none in time, which sets `hung` and ends it."""
        reading = asyncio.ensure_future(self.process.stdout.readexactly(self._frame_bytes))
        try:
            if not await self._in_time(reading):
                self._abandon()
                return False
            self.first_frame = reading.result()
        except asyncio.IncompleteReadError:
            return False
        finally:
            reading.cancel()  # the pipe takes one reader at a time, so this one has to be gone before the next
            await asyncio.gather(reading, return_exceptions=True)
        return True

    async def _in_time(self, reading):
        """Counts only the time Jellyfin has had the request and the room has not been paused."""
        loop, waited = asyncio.get_running_loop(), 0.0
        while not reading.done():
            since = loop.time()
            await asyncio.wait({reading}, timeout=LIMIT_TICK_SECONDS)
            if (self._turn is None or self._turn.sent.is_set()) and not self._paused():
                waited += loop.time() - since
                if waited >= FIRST_FRAME_SECONDS and not reading.done():
                    return False
        return True

    def _abandon(self):
        print(f"jellyfin gave no picture within {FIRST_FRAME_SECONDS} s", file=sys.stderr)
        self.hung = True
        if self._turn is not None:
            self._turn.give_back()  # it has had its time, so the next request does not wait for an answer to this one too
        self._feed_task.cancel()
        with contextlib.suppress(ProcessLookupError):
            self.process.kill()

    async def next_frame(self):
        """The next frame's bytes; raises IncompleteReadError at the end."""
        if self.first_frame is not None:
            frame, self.first_frame = self.first_frame, None
            return frame
        return await self.process.stdout.readexactly(self._frame_bytes)

    async def close(self, background):
        """Ends it here and at Jellyfin; `background` runs the request to Jellyfin, so a slow answer holds nothing up."""
        self._feed_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._feed_task
        await reap(self.process)
        if self.audio_pipe is not None:
            self.audio_pipe.close()
        background(transcode_feed.stop_encoding(self._play_session_id), name="jellyfin-stop-encoding")


async def launch(session, start_seconds, *, subtitle_index, audio_index, restarted=False):
    """Starts a transcode of what `session` plays at `start_seconds`; raises if ffmpeg cannot start."""
    play_session_id = uuid.uuid4().hex
    url = jellyfin_core.build_stream_url(
        session.item_id, start_seconds=start_seconds, audio_stream_index=audio_index, subtitle_stream_index=subtitle_index,
        max_width=session.quality.width, video_bitrate=session.quality.video_bitrate, play_session_id=play_session_id,
    )
    width, height = session.quality.frame_size
    read_fd, write_fd = os.pipe() if has_audio(session.item) else (None, None)
    try:
        process = await asyncio.create_subprocess_exec(
            *build_args(width=width, height=height, fps=session.fps, audio_fd=write_fd),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            pass_fds=() if write_fd is None else (write_fd,),
        )
    except BaseException:
        if read_fd is not None:
            os.close(read_fd)
        raise
    finally:
        if write_fd is not None:
            os.close(write_fd)
    audio_pipe = None if read_fd is None else await AudioPipe.open(read_fd)
    turn = transcode_feed.Turn(session.request_gate)
    feed_task = transcode_feed.start(url, process.stdin, turn=turn)
    return Pipeline(
        process, audio_pipe, feed_task, play_session_id, frame_byte_size(width, height), subtitle_index=subtitle_index, restarted=restarted,
        turn=turn, paused=lambda: session.paused,
    )
