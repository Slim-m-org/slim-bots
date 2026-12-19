"""Jellyfin server-side transcode -> ffmpeg decode -> LiveKit screen-share publish pipeline for `!watch`; see README.md."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
import uuid

from slimbots import media, style
from slimbots.media import PCM_CHANNELS as AUDIO_CHANNELS
from slimbots.media import PCM_CHUNK_MS as AUDIO_CHUNK_MS
from slimbots.media import PCM_SAMPLE_RATE as AUDIO_SAMPLE_RATE
from slimbots.media import format_hms, reap
from slimbots.voice import watch_empty

import dock_state
import jellyfin_core
import playback_progress
import track_prefs
import tracks
import transcode_feed
from direct_play import DirectPlayHost
from pump_sync import AudioPipe, MediaClock, StartLine, wait_for_frame
from quality import Quality, configured_default, playback_fps
from watch_sync import WatchSync

AUDIO_QUEUE_MS = 100  # what still plays after a seek or pause; livekit's 1000 ms default left audio a second off the picture
SKIP_DEBOUNCE_SECONDS = 0.4  # presses inside this window of the first one fold into a single restart of the transcode
START_RETRIES = 2  # fresh launches of a transcode that never produced a frame, before the stream counts as dropped
END_TOLERANCE_SECONDS = 15  # how far short of the runtime a clean ffmpeg exit may land and still count as the title ending
EXIT_WAIT_SECONDS = 5
DECODE_THREADS = 2  # ffmpeg's one-thread-per-core default held 291 MB at 1080p for the same CPU as two threads at 173 MB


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


class WatchSession:
    """One `!watch` playback: owns the ffmpeg pipeline, the LiveKit publish, and its own position/pause state."""

    def __init__(self, bot, text_channel_id, voice_channel_id, item, started_by_id, voice_session, *, audio_choice=None, caption_choice=None):
        self.bot = bot
        self.text_channel_id = text_channel_id
        self.voice_channel_id = voice_channel_id
        self.audio_choice = audio_choice
        self.caption_choice = caption_choice
        self._set_item(item)
        self.started_by_id = started_by_id
        self.voice_session = voice_session
        self.panel = None
        self.sync = None
        self.direct_host = DirectPlayHost(self)
        self.floor_lifted = False
        self.waiting_next = None
        self.jellyfin_user_id = None
        self._next_timer = None
        self.control_lock = asyncio.Lock()
        self.quality = configured_default()
        self.paused = False
        self.finished = False
        self.ended_naturally = False
        self._last_reported_at = time.monotonic()
        self._seek_base = 0.0
        self._pending_skip_target = None
        self._seeking_to = None
        self._frames_seen = False
        self._start_retries = 0
        self._segment_started_at = time.monotonic()
        self._video_source = None
        self._audio_source = None
        self._video_process = None
        self._audio_pipe = None
        self._video_task = None
        self._audio_task = None
        self._feed_task = None
        self._monitor_task = None
        self._start_line = StartLine()
        self._media_clock = MediaClock(None)
        self._wake_monitor = asyncio.Event()

    def _set_item(self, item):
        self.item = item
        self.item_id = item["Id"]
        self.title = item.get("Name") or "Unknown title"
        self.duration_seconds = (item.get("RunTimeTicks") or 0) / 10_000_000
        self.fps = playback_fps(item, jellyfin_core.JELLYFIN_STREAM_FPS)
        self.audio_stream_index = tracks.pick_audio(item, self.audio_choice)
        self._pick_subtitle()

    def _pick_subtitle(self):
        """Resolves the standing caption choice against this title, so the captions picked for one episode carry to the next."""
        track = tracks.pick_subtitle(
            self.item, self.caption_choice, preferred=jellyfin_core.SUBTITLE_LANGUAGE, audio_index=self.audio_stream_index,
        )
        self.subtitle_stream_index = None if track is None else track["Index"]
        self.subtitle_label = None if track is None else tracks.label(track)

    @property
    def position_seconds(self):
        if self.paused or self.finished:
            return self._seek_base
        return self._seek_base + (time.monotonic() - self._segment_started_at)

    def wake_monitor(self):
        """Called from an `on_voice_activity` handler to check the roster now instead of on the next poll tick."""
        self._wake_monitor.set()
        self.direct_host.wake()

    async def lift_floor(self):
        """Stops the encode and unpublishes while every viewer plays the title themselves; the position keeps running on the clock."""
        async with self.control_lock:
            if self.floor_lifted or self.finished:
                return
            self._seek_base = self.position_seconds
            self._segment_started_at = time.monotonic()
            await self._teardown_pipeline()
            await self.voice_session.unpublish_screen_share()
            self.floor_lifted = True

    async def restore_floor(self):
        """Publishes again and resumes the transcode at the room's position; stays lifted if any step fails, so the caller retries."""
        async with self.control_lock:
            if not self.floor_lifted or self.finished:
                return
            position = self.position_seconds
            await self.voice_session.unpublish_screen_share()
            await self._publish()
            self.floor_lifted = False
            try:
                await self._start_pipeline(position)
            except BaseException:
                self.floor_lifted = True
                await self.voice_session.unpublish_screen_share()
                raise

    async def _publish(self):
        width, height = self.quality.frame_size
        self._video_source, self._audio_source = await self.voice_session.publish_screen_share(
            width=width, height=height,
            sample_rate=AUDIO_SAMPLE_RATE, num_channels=AUDIO_CHANNELS,
            video_max_bitrate=self.quality.publish_bitrate,
            video_max_framerate=float(jellyfin_core.JELLYFIN_STREAM_FPS),
            audio_max_bitrate=jellyfin_core.JELLYFIN_STREAM_AUDIO_MAX_BITRATE, audio_queue_ms=AUDIO_QUEUE_MS,
            video_codec=jellyfin_core.JELLYFIN_STREAM_VIDEO_CODEC, video_encoder=jellyfin_core.JELLYFIN_STREAM_VIDEO_ENCODER,
        )

    async def start(self, start_seconds=0.0):
        await self._publish()
        await self._start_pipeline(start_seconds)
        self._monitor_task = self.bot.background(self._monitor_loop(), name=f"jellyfin-watch-monitor-{self.voice_channel_id}")
        self.sync = WatchSync(self)
        self.sync.start()
        self.direct_host.start()

    def _sync_changed(self, *, seeked=False):
        if self.sync is not None:
            self.sync.changed(seeked=seeked)

    async def _launch_pipeline(self, start_seconds):
        """Starts the ffmpeg on a fresh transcode without touching the running pipeline; raises if it cannot."""
        url = jellyfin_core.build_stream_url(
            self.item_id, start_seconds=start_seconds, audio_stream_index=self.audio_stream_index,
            subtitle_stream_index=self.subtitle_stream_index, max_width=self.quality.width,
            video_bitrate=self.quality.video_bitrate, play_session_id=uuid.uuid4().hex,
        )
        width, height = self.quality.frame_size
        read_fd, write_fd = os.pipe() if has_audio(self.item) else (None, None)
        try:
            args = build_args(width=width, height=height, fps=self.fps, audio_fd=write_fd)
            process = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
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
        return process, audio_pipe, transcode_feed.start(url, process.stdin)

    async def _start_pipeline(self, start_seconds):
        """Replaces the running pipeline only once the new one has launched, so a failed launch leaves playback alone."""
        if self.floor_lifted:
            await self._teardown_pipeline()
            self._seek_base = start_seconds
            self._segment_started_at = time.monotonic()
            return
        process, audio_pipe, feed_task = await self._launch_pipeline(start_seconds)
        await self._teardown_pipeline()
        self._video_process, self._audio_pipe, self._feed_task = process, audio_pipe, feed_task
        self._seek_base = start_seconds
        self._segment_started_at = time.monotonic()
        self._frames_seen = False
        self._start_line = StartLine()
        self._media_clock = MediaClock(self._audio_source, now=time.monotonic)
        self._video_task = asyncio.create_task(self._pump_video(self._video_process), name="jellyfin-video-pump")
        self._audio_task = asyncio.create_task(self._pump_audio(self._audio_pipe), name="jellyfin-audio-pump")

    async def _pump_video(self, process):
        """Reads fixed-size I420 frames and sends each once the sound has played up to it; pausing just stops reading the pipe,
        so ffmpeg blocks on its own full pipe buffer instead of needing a separate pause signal."""
        rtc = self.voice_session.rtc
        width, height = self.quality.frame_size
        frame_size = frame_byte_size(width, height)
        frame_interval = 1.0 / float(self.fps)
        clock, start_line = self._media_clock, self._start_line
        origin = self._seek_base
        frame_index = 0
        while True:
            if self.paused:
                await asyncio.sleep(0.1)
                continue
            try:
                chunk = await process.stdout.readexactly(frame_size)
            except asyncio.IncompleteReadError:
                start_line.video_gone()
                self.bot.background(self._video_ended(process), name=f"jellyfin-video-ended-{self.voice_channel_id}")
                return
            if frame_index == 0:
                await start_line.video_ready()
                clock.begin()
                self._segment_started_at = time.monotonic()
                self._frames_seen = True
                self._start_retries = 0
            due = frame_index * frame_interval
            frame_index += 1
            if await wait_for_frame(clock, due, stop=lambda: self.paused):
                frame = rtc.VideoFrame(width, height, rtc.VideoBufferType.I420, chunk)
                self._video_source.capture_frame(frame, timestamp_us=int(time.monotonic() * 1_000_000))
                self._seek_base, self._segment_started_at = origin + due, time.monotonic()

    async def _pump_audio(self, pipe):
        """Ends quietly when the audio pipe does: a title with no audio stream plays on in silence."""
        chunk_bytes = media.pcm_chunk_bytes()
        chunk_samples = media.pcm_chunk_samples()
        chunk_seconds = AUDIO_CHUNK_MS / 1000
        rtc = self.voice_session.rtc
        clock, start_line = self._media_clock, self._start_line
        started = False
        if pipe is None:
            start_line.audio_gone()
            clock.sound_ended()
            return
        while True:
            if self.paused:
                await asyncio.sleep(0.1)
                continue
            try:
                chunk = await pipe.stdout.readexactly(chunk_bytes)
            except asyncio.IncompleteReadError:
                start_line.audio_gone()
                clock.sound_ended()
                return
            if not started:
                await start_line.audio_ready()
                started = True
            frame = rtc.AudioFrame(chunk, AUDIO_SAMPLE_RATE, AUDIO_CHANNELS, chunk_samples)
            clock.push(chunk_seconds)
            await self._audio_source.capture_frame(frame)

    async def _video_ended(self, process):
        """The video pipe closing is the title ending only if ffmpeg exited cleanly near the runtime; anything else dropped."""
        if self.finished or process is not self._video_process:
            return
        if await self._exit_code(process) == 0 and self._near_the_end():
            await self._handle_finished()
            return
        if not self._frames_seen and self._start_retries < START_RETRIES:
            await self._retry_start(process)
            return
        if not self._frames_seen and self.subtitle_stream_index is not None:
            await self._play_without_subtitles(process)
            return
        await self._end_after_drop()

    async def _retry_start(self, failed):
        """A transcode that died before its first frame (Jellyfin refusing or cancelling it, as a burst of seeks does) is
        launched again from where it was meant to start; only a title that keeps failing ends the party."""
        async with self.control_lock:
            if self.finished or failed is not self._video_process:
                return
            self._start_retries += 1
            print(f"jellyfin stream for {self.title!r} died before its first frame, retrying", file=sys.stderr)
            try:
                await self._start_pipeline(self._seek_base)
            except (StreamError, OSError):
                await self._end_after_drop()

    async def _play_without_subtitles(self, failed):
        """Jellyfin refuses the whole transcode when it cannot burn a track in; the title goes on without it instead of ending."""
        async with self.control_lock:
            if self.finished or failed is not self._video_process:
                return
            label, self.subtitle_stream_index, self.subtitle_label = self.subtitle_label, None, None
            self._start_retries = 0
            print(f"jellyfin could not burn in {label!r} for {self.title!r}, playing without subtitles", file=sys.stderr)
            try:
                await self._start_pipeline(self._seek_base)
            except (StreamError, OSError):
                await self._end_after_drop()
                return
        with contextlib.suppress(Exception):
            await self.bot.client.send(
                self.text_channel_id, f"jellyfin could not show the {label} subtitles for **{self.title}**, so it is playing without them.",
            )
        await self.refresh_panel()

    async def _exit_code(self, process):
        try:
            return await asyncio.wait_for(process.wait(), timeout=EXIT_WAIT_SECONDS)
        except asyncio.TimeoutError:
            return None

    def _near_the_end(self):
        """A title with no runtime on record cannot be checked, so a clean exit alone counts."""
        return not self.duration_seconds or self.duration_seconds - self.position_seconds <= END_TOLERANCE_SECONDS

    async def _end_after_drop(self):
        """Reports the position it really reached, never `finished`, so a dropped stream neither wipes resume nor marks it watched."""
        print(f"jellyfin stream for {self.title!r} ended at {format_hms(self.position_seconds)} of {format_hms(self.duration_seconds)}", file=sys.stderr)
        await self.stop(reason="the stream dropped")

    async def _teardown_pipeline(self):
        for task in (self._video_task, self._audio_task):
            if task is not None:
                task.cancel()
        for task in (self._video_task, self._audio_task):
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if self._feed_task is not None:
            self._feed_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._feed_task
        if self._video_process is not None:
            await reap(self._video_process)
        if self._audio_pipe is not None:
            self._audio_pipe.close()
        if self._audio_source is not None:
            self._audio_source.clear_queue()
        self._video_task = self._audio_task = self._feed_task = None
        self._video_process = self._audio_pipe = None

    def pause(self):
        if self.paused or self.finished:
            return False
        self._seek_base = self.position_seconds
        self.paused = True
        self._sync_changed()
        return True

    def resume(self):
        if not self.paused:
            return False
        self.paused = False
        self._segment_started_at = time.monotonic()
        self._media_clock.resume()
        self._sync_changed()
        return True

    def request_skip(self, step):
        """Moves the pending skip target by `step` without waiting for the control lock, so a burst of presses folds into one seek."""
        base = next((t for t in (self._pending_skip_target, self._seeking_to) if t is not None), self.position_seconds)
        self._pending_skip_target = max(0.0, base + step)

    async def flush_skips(self):
        """Waits out the burst, then seeks once to where the queued skips add up to; a press whose skips an earlier press applied does nothing."""
        if self._pending_skip_target is None:
            return
        await asyncio.sleep(SKIP_DEBOUNCE_SECONDS)
        target, self._pending_skip_target = self._pending_skip_target, None
        if target is not None:
            await self.seek(target)

    async def seek(self, seconds):
        """Restarts the transcode at `seconds` clamped into the title; landing on the end finishes it."""
        self._pending_skip_target = None
        seconds = max(0.0, seconds)
        if self.duration_seconds and seconds >= self.duration_seconds:
            await self._handle_finished()
            return
        self._seeking_to = seconds
        try:
            await self._start_pipeline(seconds)
        finally:
            self._seeking_to = None
        self._sync_changed(seeked=True)

    async def set_quality(self, quality: Quality):
        """Republishes at the new size and ceilings, then resumes the transcode from the current position."""
        if self.floor_lifted:
            self.quality = quality
            return
        position = self.position_seconds
        previous = self.quality
        await self._teardown_pipeline()
        try:
            await self.voice_session.unpublish_screen_share()
            self.quality = quality
            await self._publish()
            await self._start_pipeline(position)
        except BaseException:
            await self._restore_quality(previous, position)
            raise

    async def _restore_quality(self, previous, position):
        """Best effort: a failed switch goes back to the old size rather than leaving the party silent."""
        self.quality = previous
        with contextlib.suppress(Exception):
            await self.voice_session.unpublish_screen_share()
            await self._publish()
            await self._start_pipeline(position)

    async def play_item(self, item, start_seconds=0.0):
        """Moves the party to another title on the same call, keeping the published share."""
        await self._report_progress(self.position_seconds, finished=self.ended_naturally)
        self._cancel_next_timer()
        await self._teardown_pipeline()
        self._set_item(item)
        self.waiting_next = None
        self.ended_naturally = False
        self.paused = False
        await self._start_pipeline(start_seconds)
        self._sync_changed()

    async def refresh_panel(self):
        if self.panel is not None:
            await self.panel.refresh(self)
        await dock_state.sync(self.bot)

    async def set_subtitle(self, stream_index, label, remember_for=None):
        position = self.position_seconds
        self.caption_choice = tracks.caption_choice_for(self.item, stream_index)
        if remember_for is not None and self.caption_choice is not None:
            await track_prefs.save(self.bot, remember_for, captions=self.caption_choice)
        changed = stream_index != self.subtitle_stream_index
        self.subtitle_stream_index = stream_index
        self.subtitle_label = label
        if changed:
            await self.seek(position)

    async def set_audio(self, stream_index, remember_for=None):
        """Plays another audio track from here; captions the bot chose for the old track are chosen again for the new one."""
        position = self.position_seconds
        self.audio_choice = tracks.audio_choice_for(self.item, stream_index)
        if remember_for is not None and self.audio_choice is not None:
            await track_prefs.save(self.bot, remember_for, audio=self.audio_choice)
        heard = tracks.playing_audio(self.item, self.audio_stream_index)
        before = None if heard is None else heard.get("Index"), self.subtitle_stream_index
        self.audio_stream_index = stream_index
        if self.caption_choice is None:
            self._pick_subtitle()
        if before != (stream_index, self.subtitle_stream_index):
            await self.seek(position)

    def _cancel_next_timer(self):
        timer, self._next_timer = self._next_timer, None
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()

    async def _upcoming_episode(self):
        """The next episode for the person who started this, or None (a movie, a finale, a Jellyfin hiccup)."""
        with contextlib.suppress(Exception):
            user_id = self.jellyfin_user_id or await playback_progress.resolve_user_id()
            return await jellyfin_core.next_episode(self.item, user_id)
        return None

    async def _hold_for_next(self, upcoming):
        """Keeps the call after an episode ends: plays the next one, or waits for a press before leaving."""
        await self._report_progress(self.duration_seconds, finished=True)
        if jellyfin_core.JELLYFIN_AUTOPLAY_NEXT:
            await self.play_item(upcoming)
            await self.refresh_panel()
            return
        self.waiting_next = upcoming
        self.paused = True
        self._seek_base = self.duration_seconds
        self._sync_changed()
        self._next_timer = self.bot.background(self._leave_after_wait(), name=f"jellyfin-next-{self.voice_channel_id}")
        await self.refresh_panel()
        with contextlib.suppress(Exception):
            await self.bot.client.send(
                self.text_channel_id, f"finished **{self.title}**. next up: **{upcoming.get('Name')}** - press Next episode on the panel.",
            )

    async def _leave_after_wait(self):
        await asyncio.sleep(jellyfin_core.JELLYFIN_NEXT_WAIT_SECONDS)
        if self.waiting_next is not None and not self.finished:
            await self._end_after_finish()

    async def _handle_finished(self):
        self.ended_naturally = True
        upcoming = await self._upcoming_episode()
        if upcoming is not None and not self.finished:
            await self._hold_for_next(upcoming)
            return
        await self._end_after_finish()

    async def _end_after_finish(self):
        self.finished = True
        text_channel_id, title = self.text_channel_id, self.title
        await self.stop(reason="finished", announce=False)
        with contextlib.suppress(Exception):
            await self.bot.client.send(text_channel_id, f"finished playing **{title}**.")

    async def _report_progress(self, seconds, *, finished=False):
        """Best-effort: a Jellyfin hiccup must never interrupt playback."""
        self._last_reported_at = time.monotonic()
        with contextlib.suppress(Exception):
            await playback_progress.report_position(self.item_id, seconds, finished=finished, user_id=self.jellyfin_user_id)

    async def stop(self, *, reason="stopped", announce=True):
        final_position = self.position_seconds
        self.finished = True
        monitor, self._monitor_task = self._monitor_task, None
        if monitor is not None and monitor is not asyncio.current_task():
            monitor.cancel()
        self._cancel_next_timer()
        await self._teardown_pipeline()
        await self._report_progress(final_position, finished=self.ended_naturally)
        await self.direct_host.stop()
        if self.sync is not None:
            await self.sync.end()
        await self.voice_session.leave()
        if self.panel is not None:
            await self.panel.close(self, reason)
        if announce and self.panel is None:
            with contextlib.suppress(Exception):
                await self.bot.client.send(self.text_channel_id, f"stopped **{self.title}** ({reason}).")
        await dock_state.sync(self.bot)

    async def _monitor_loop(self):
        async def report_if_due():
            if self.waiting_next is None and playback_progress.report_due(self._last_reported_at):
                await self._report_progress(self.position_seconds)

        await watch_empty(
            self.bot, self.voice_channel_id, self._wake_monitor, lambda: self.stop(reason="the call is empty"),
            is_done=lambda: self.finished, on_tick=report_if_due,
        )

    def now_playing_embed(self):
        embed = style.info(self.title)
        embed.add_field("position", format_hms(self.position_seconds), inline=True)
        if self.duration_seconds:
            embed.add_field("duration", format_hms(self.duration_seconds), inline=True)
        embed.add_field("state", "paused" if self.paused else "playing", inline=True)
        embed.add_field("quality", self.quality.describe(), inline=True)
        if self.subtitle_label:
            embed.add_field("subtitles", self.subtitle_label, inline=True)
        return embed
