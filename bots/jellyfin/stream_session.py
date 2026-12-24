"""Jellyfin server-side transcode -> ffmpeg decode -> LiveKit screen-share publish pipeline for `!watch`; see README.md."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import sys
import time

from slimbots import media, style
from slimbots.media import PCM_CHANNELS as AUDIO_CHANNELS
from slimbots.media import PCM_CHUNK_MS as AUDIO_CHUNK_MS
from slimbots.media import PCM_SAMPLE_RATE as AUDIO_SAMPLE_RATE
from slimbots.media import format_hms
from slimbots.voice import watch_empty

import caption_prep
import dock_state
import jellyfin_core
import loading_screen
import pipeline
import playback_progress
import track_prefs
import track_switch
import tracks
from direct_play import DirectPlayHost
from pipeline import StreamError
from pump_sync import MediaClock, StartLine, wait_for_frame
from quality import Quality, configured_default, playback_fps
from watch_sync import WatchSync

AUDIO_QUEUE_MS = 300  # a cushion against a slow ffmpeg read; the picture follows the sound played, so it costs sync nothing, only a late pause; livekit's 1000 ms left audio a second off
UNDERRUN_REPORT_SECONDS = 30  # at most one underrun line per this long, however often a slow transcode runs the queue dry
SKIP_DEBOUNCE_SECONDS = 0.4  # a seek goes out once no press has come for this long, so a burst is one restart of the transcode
SEEK_END_SLACK_SECONDS = 1.0  # a target this close to the end would start a transcode too short to produce a frame, so it is the end
START_RETRIES = 2  # fresh launches of a transcode that never produced a frame, before the stream counts as dropped
RESTART_WAITS = (0, 2, 5, 10, 15)  # seconds before each restart of a transcode that died mid-film; long enough in all for Jellyfin itself to restart
STEADY_SECONDS = 60  # playing this long without a break makes all the restarts available again
END_TOLERANCE_SECONDS = 15  # how far short of the runtime a clean ffmpeg exit may land and still count as the title ending
EMPTY_RESTARTS = 2  # restarts in a row that end cleanly with nothing past the last picture, before that is the end: one could be Jellyfin cut off right after a picture
EXIT_WAIT_SECONDS = 5
SOUND_DRAIN_SECONDS = 4  # how long the sound read ahead gets to play out after the last picture
PAUSED_START_HOLD_CHUNKS = 150  # sound read ahead and kept for a seek made while paused: ffmpeg shows no first picture while its sound pipe stays full
STILL_SECONDS = 0.5  # how often a paused picture is sent again, so whoever joins during the pause sees it and the encoder stays awake


class WatchSession:
    """One `!watch` playback: owns the ffmpeg pipeline, the LiveKit publish, and its own position/pause state."""

    def __init__(self, bot, text_channel_id, voice_channel_id, item, started_by_id, voice_session, *, audio_choice=None, caption_choice=None):
        self.bot = bot
        self.text_channel_id = text_channel_id
        self.voice_channel_id = voice_channel_id
        self.audio_choice = audio_choice
        self.caption_choice = caption_choice
        self.captions = caption_prep.CaptionPrep(self)
        self.request_gate = asyncio.Semaphore(1)  # one unanswered stream request at Jellyfin at a time
        self.holding = False
        self._hold = None  # stands for the hold in force, so a start that was overtaken can tell
        self._screen_task = None
        self.artwork = {}
        self.film_on_screen = False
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
        self.audio_underruns = 0
        self._underruns_unreported = 0
        self._underrun_reported_at = None
        self._after_resume = False
        self._recent_chunks = collections.deque(maxlen=AUDIO_QUEUE_MS // AUDIO_CHUNK_MS + 2)
        self._held = collections.deque()
        self.finished = False
        self.ended_naturally = False
        self._last_reported_at = time.monotonic()
        self._seek_base = 0.0
        self._pending_skip_target = None
        self._skip_presses = 0
        self._seeking_to = None
        self._frames_seen = False
        self._dropped = False
        self._segment_started_at = time.monotonic()
        self._video_source = None
        self._audio_source = None
        self._pipeline = None
        self._switch = track_switch.TrackSwitch(self)
        self._video_task = None
        self._audio_task = None
        self._feed_watch = None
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
        self.tracks_shown = None
        self.film_on_screen = False  # what is left of the last title is not this one's picture
        self._start_retries = self._restarts = self._empty_restarts = self._hangs = 0  # each title gets all of its own
        self.unplayable = False
        self._working_captions = set()  # all captions that gave a picture of this title, and None: no captions work wherever it played
        self._recovering = False  # from a drop until the next picture, whatever is launched in between
        self._captions_given_up = None  # the label of captions left out, until a picture proves the title plays without them

    def _pick_subtitle(self):
        """Resolves the standing caption choice against this title, so the captions picked for one episode carry to the next."""
        track = tracks.pick_subtitle(
            self.item, self.caption_choice, preferred=jellyfin_core.SUBTITLE_LANGUAGE, audio_index=self.audio_stream_index,
        )
        self.subtitle_stream_index = None if track is None else track["Index"]
        self.subtitle_label = None if track is None else tracks.label(track)

    @property
    def position_seconds(self):
        if self.paused or self.finished or self._dropped or self.holding:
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
            await self._end_hold()  # everyone plays the title themselves, so nothing is left to wait for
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
        self.film_on_screen = False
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
        await self._begin_title(start_seconds)
        self._monitor_task = self.bot.background(self._monitor_loop(), name=f"jellyfin-watch-monitor-{self.voice_channel_id}")
        self.sync = WatchSync(self)
        self.sync.start()
        self.direct_host.start()

    def sync_changed(self, *, seeked=False):
        if self.sync is not None:
            self.sync.changed(seeked=seeked)

    @property
    def has_picture(self):
        """Whether a transcode is running and has shown a frame."""
        return self._pipeline is not None and self._frames_seen and not self._dropped

    async def _launch_pipeline(self, start_seconds, *, restarted=False, patient=False):
        """Starts a fresh transcode without touching the running one; raises if it cannot."""
        return await pipeline.launch(
            self, start_seconds, subtitle_index=self.captions.burned_index(), audio_index=self.audio_stream_index,
            restarted=restarted, patient=patient,
        )

    @property
    def _captions_work(self):
        """Whether this title gave a picture with the captions chosen now, or at all if none are: a start that fails then means Jellyfin is away.
        The audio does not count, since captions are read out of the file and burned in the same under every audio track."""
        return self.captions.burned_index() in self._working_captions

    def _heard(self, audio_index):
        """The index of the audio that `audio_index` plays: None is Jellyfin's own pick, which a member can also choose by name."""
        playing = tracks.playing_audio(self.item, audio_index)
        return audio_index if playing is None else playing.get("Index")

    async def _start_pipeline(self, start_seconds):
        """Replaces the running pipeline only once the new one has launched, so a failed launch leaves playback alone."""
        if self.floor_lifted or self.holding:
            await self._teardown_pipeline()
            self._seek_base = start_seconds
            self._segment_started_at = time.monotonic()
            return
        launched = await self._launch_pipeline(
            start_seconds, restarted=self._recovering and self._captions_work, patient=self._hangs == 1,
        )
        if self.finished:
            # An emptied call stops the party without the control lock, so it can end while a transcode launches or the old one closes.
            await launched.close(self.bot.background)
            return
        await self.adopt_pipeline(launched, start_seconds)

    async def adopt_pipeline(self, launched, start_seconds):
        """Plays `launched`, which starts at `start_seconds`, in place of whatever is running."""
        await self._teardown_pipeline()
        if self.finished:
            await launched.close(self.bot.background)
            return
        self._pipeline = launched
        launched.start = launched.reached = start_seconds
        self.tracks_shown = self.audio_stream_index, launched.subtitle_index
        self._seek_base = start_seconds
        self._segment_started_at = time.monotonic()
        self._frames_seen = False
        self._start_line = StartLine()
        self._media_clock = MediaClock(self._audio_source, now=time.monotonic)
        self._video_task = asyncio.create_task(self._pump_video(launched), name="jellyfin-video-pump")
        self._audio_task = asyncio.create_task(self._pump_audio(launched.read_sound_ahead()), name="jellyfin-audio-pump")
        self._feed_watch = self.bot.background(self._watch_feed(launched), name=f"jellyfin-feed-watch-{self.voice_channel_id}")

    async def _watch_feed(self, launched):
        await launched.broken.wait()
        await self._switch.repair(launched)

    def watch_again(self, launched):
        self._feed_watch = self.bot.background(self._watch_feed(launched), name=f"jellyfin-feed-watch-{self.voice_channel_id}")

    def may_restart(self):
        return self._restarts < len(RESTART_WAITS)

    def count_repair(self, start_seconds):
        """A replaced feed uses up a restart like a dropped one, so one that keeps breaking ends the party."""
        self._restarts += 1
        print(f"jellyfin feed for {self.title!r} broke, replaced at {format_hms(start_seconds)}, restart {self._restarts} of {len(RESTART_WAITS)}", file=sys.stderr)

    async def _begin_title(self, start_seconds):
        """Starts a title, behind a loading screen and with no stream asked for while its captions are not ready."""
        if self.finished:
            return  # stopped while the last title's position was being saved
        # The title is held at its starting place from here, so whatever comes during the wait reads this one and not the last.
        hold = self._hold = object()
        self.holding = True
        self._seek_base = start_seconds
        self.captions.request()
        await self.captions.settles_within(loading_screen.PATIENCE_SECONDS)
        if self._overtaken(hold):
            return
        if not self.captions.held_back() or self.floor_lifted:
            await self._end_hold()
            await self._start_pipeline(self._seek_base)
            return
        self._screen_task = self.bot.background(
            loading_screen.show(self, "Loading captions"), name=f"jellyfin-loading-{self.voice_channel_id}",
        )

    def _overtaken(self, hold):
        """Whether the title was stopped, moved on from, or started since `hold` began."""
        return self._hold is not hold

    async def _end_hold(self):
        if self.holding:
            self._segment_started_at = time.monotonic()
        self.holding, self._hold = False, None
        task, self._screen_task = self._screen_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _apply_tracks(self):
        """Brings the picture in line with the tracks chosen, as far as the captions are ready. Call with the control lock held."""
        self.captions.request()
        await self.captions.settles_within(loading_screen.PATIENCE_SECONDS)
        if self.holding:
            if not self.captions.held_back():
                await self._end_hold()
                try:
                    await self._start_pipeline(self._seek_base)
                except (StreamError, OSError):
                    await self._end_after_drop()
                    return
        elif self.tracks_shown and (self._heard(self.tracks_shown[0]), self.tracks_shown[1]) == (
            self._heard(self.audio_stream_index), self.captions.burned_index(),
        ):
            self._switch.cancel()  # already on screen, or the picture plays on as it is until the captions are ready
        else:
            await self._switch.begin(self.position_seconds)
        self.sync_changed()

    async def captions_settled(self, item_id):
        """A track is ready, or could not be: nothing happens if the party has moved on meanwhile."""
        async with self.control_lock:
            if self.finished or item_id != self.item_id:
                return
            try:
                if not self.ended_naturally and (self.holding or not self.floor_lifted):
                    await self._apply_tracks()
            except (StreamError, OSError):
                await self._end_after_drop()
                return
        self.sync_changed()
        await self.refresh_panel()

    async def _await_first_frame(self, launched):
        """Waits for a transcode's first frame, with the loading screen up once that takes long enough to notice."""
        patience = loading_screen.FILM_PATIENCE_SECONDS if self.film_on_screen else loading_screen.PATIENCE_SECONDS
        waiting = asyncio.ensure_future(launched.ready())
        screen = None
        try:
            done, _ = await asyncio.wait({waiting}, timeout=patience)
            while not done and self.paused and self.film_on_screen:  # a paused still is what the room asked to look at
                done, _ = await asyncio.wait({waiting}, timeout=0.2)
            if not done:
                screen = asyncio.ensure_future(loading_screen.show(self, "Taking longer than usual" if self._hangs else "Loading"))
                await waiting
        finally:
            for task in (waiting, screen):
                if task is not None:
                    task.cancel()
            await asyncio.gather(*(t for t in (waiting, screen) if t is not None), return_exceptions=True)

    def _show(self, frame):
        self._video_source.capture_frame(frame, timestamp_us=int(time.monotonic() * 1_000_000))

    async def _hold_still(self, launched, frame):
        """Keeps `frame` on screen through a pause. A seek made while paused has no frame yet, so the new place is read and shown."""
        if frame is None:
            if launched.first_frame is None and not await launched.ready():
                return None
            width, height = self.quality.frame_size
            frame = self.voice_session.rtc.VideoFrame(width, height, self.voice_session.rtc.VideoBufferType.I420, launched.first_frame)
        self._show(frame)
        self.film_on_screen = True
        until = time.monotonic() + STILL_SECONDS
        while self.paused and time.monotonic() < until:
            await asyncio.sleep(0.1)
        return frame

    async def _pump_video(self, launched):
        """Reads fixed-size I420 frames and sends each once the sound has played up to it; pausing just stops reading the pipe,
        so ffmpeg blocks on its own full pipe buffer instead of needing a separate pause signal."""
        rtc = self.voice_session.rtc
        width, height = self.quality.frame_size
        frame_interval = 1.0 / float(self.fps)
        clock, start_line = self._media_clock, self._start_line
        origin = self._seek_base
        frame_index = 0
        shown = None
        if launched.first_frame is None:
            await self._await_first_frame(launched)
        while True:
            try:
                if self.paused:
                    shown = await self._hold_still(launched, shown)
                    if shown is not None:
                        continue
                chunk = await launched.next_frame()
            except asyncio.IncompleteReadError:
                start_line.video_gone()
                self.bot.background(self._video_ended(launched), name=f"jellyfin-video-ended-{self.voice_channel_id}")
                return
            if frame_index == 0:
                await start_line.video_ready()
                clock.begin()
                self._segment_started_at = time.monotonic()
                self._frames_seen = True
                self._working_captions |= {None, self.tracks_shown[1]}
                self._recovering = False
                self._start_retries = self._hangs = 0
                self._tell_captions_given_up()
            due = frame_index * frame_interval
            frame_index += 1
            if await wait_for_frame(clock, due, stop=lambda: self.paused):
                shown = rtc.VideoFrame(width, height, rtc.VideoBufferType.I420, chunk)
                self._show(shown)
                self.film_on_screen = True
                launched.reached = self._seek_base = origin + due
                self._segment_started_at = time.monotonic()
                if due >= STEADY_SECONDS:
                    self._restarts = 0

    def _note_underrun(self):
        """An empty sound queue when the next chunk arrives means the read ran dry: counted, and summed on stderr at most every UNDERRUN_REPORT_SECONDS."""
        if getattr(self._audio_source, "queued_duration", 1.0) > 0:
            return
        self.audio_underruns += 1
        self._underruns_unreported += 1
        now = time.monotonic()
        if self._underrun_reported_at is None or now - self._underrun_reported_at >= UNDERRUN_REPORT_SECONDS:
            self._report_unreported_underruns()
            self._underrun_reported_at = now

    def _report_unreported_underruns(self):
        if self._underruns_unreported:
            print(f"jellyfin audio for {self.title!r} ran dry {self._underruns_unreported} time(s) since the last report", file=sys.stderr)
            self._underruns_unreported = 0

    def _take_back_queued_sound(self):
        """A pause stops the sound where the picture froze: what is still queued is cleared, un-counted and kept to play again on resume."""
        source = self._audio_source
        if source is None or not self._recent_chunks:
            return
        chunks = min(round(source.queued_duration * 1000 / AUDIO_CHUNK_MS), len(self._recent_chunks))
        source.clear_queue()
        if chunks:
            self._media_clock.forget(chunks * AUDIO_CHUNK_MS / 1000)
            self._held.extendleft(reversed(list(self._recent_chunks)[-chunks:]))
            for _ in range(chunks):
                self._recent_chunks.pop()

    async def _pump_audio(self, pipe):
        """Ends quietly when the audio pipe does: a title with no audio stream plays on in silence."""
        chunk_bytes = media.pcm_chunk_bytes()
        chunk_samples = media.pcm_chunk_samples()
        chunk_seconds = AUDIO_CHUNK_MS / 1000
        rtc = self.voice_session.rtc
        clock, start_line = self._media_clock, self._start_line
        started = False
        held = self._held = collections.deque()
        self._recent_chunks.clear()
        self._after_resume = False
        if pipe is None:
            start_line.audio_gone()
            clock.sound_ended()
            return
        while True:
            if self.paused and (started or len(held) >= PAUSED_START_HOLD_CHUNKS):
                await asyncio.sleep(0.1)
                continue
            from_held = bool(held) and not self.paused
            try:
                if held and not self.paused:
                    chunk = held.popleft()
                elif self.paused:
                    chunk = await asyncio.wait_for(pipe.stdout.readexactly(chunk_bytes), timeout=0.1)
                else:
                    chunk = await pipe.stdout.readexactly(chunk_bytes)
            except asyncio.TimeoutError:
                continue
            except asyncio.IncompleteReadError:
                self._recent_chunks.clear()
                start_line.audio_gone()
                clock.sound_ended()
                return
            if self.paused:
                held.append(chunk)
                continue
            if not started:
                await start_line.audio_ready()
                started = True
            elif not from_held and self._after_resume:
                self._after_resume = False
            elif not from_held:
                self._note_underrun()
            frame = rtc.AudioFrame(chunk, AUDIO_SAMPLE_RATE, AUDIO_CHANNELS, chunk_samples)
            clock.push(chunk_seconds)
            self._recent_chunks.append(chunk)
            await self._audio_source.capture_frame(frame)

    def _is_over(self, launched):
        """Whether there is nothing left to bring back for `launched`: another transcode replaced it, or the title or the party ended.
        An ended episode keeps its last transcode for the still picture while the call waits for Next episode."""
        return self.finished or self.ended_naturally or launched is not self._pipeline

    async def _video_ended(self, ended):
        """The video pipe closing is the title ending only near its runtime; anything else is a transcode that dropped."""
        exit_code = await self._exit_code(ended.process)
        if self._audio_task is not None and not self._is_over(ended):
            await asyncio.wait({self._audio_task}, timeout=SOUND_DRAIN_SECONDS)  # it may outlast the picture, and counts for the end
        if self._is_over(ended):
            return
        nothing_new = exit_code == 0 and ended.restarted and ended.reached - ended.start < 1.5 / float(self.fps)
        self._empty_restarts = self._empty_restarts + 1 if nothing_new else 0
        if self._empty_restarts >= EMPTY_RESTARTS or self._played_out(exit_code, ended):
            await self._handle_finished(locked=False)
            return
        self._seek_base, self._dropped = ended.reached, True
        self._recovering = self._recovering or self._frames_seen
        if ended.hung:
            await self._after_hang(ended)
        else:
            await self._after_drop(ended)

    async def _after_drop(self, ended):
        """Retries, then restarts, then goes without the captions, then gives up."""
        if not self._recovering and self._start_retries < START_RETRIES:
            await self._retry_start(ended)
            return
        # Captions that worked get the restarts first: Jellyfin is likely away, unless sound did come, which is a place past the last picture.
        away = self._captions_work and not self._media_clock.pushed
        self._recovering = self._recovering or away
        spent = self._restarts >= len(RESTART_WAITS)
        # Jellyfin can start to refuse captions that worked, so the last launch before the end is one without them.
        give_up_captions = spent if self._recovering else not self._captions_work
        if self.captions.burned_index() is not None and give_up_captions:
            await self._play_without_subtitles(ended)
        elif self._recovering:
            await self._restart_dropped(ended)
        else:
            await self._end_after_drop()

    async def _after_hang(self, hung):
        """One patient try rather than the whole ladder; captions that never gave a picture may be what hangs it, so a last one goes without."""
        await hung.stopped()  # before the next request, or Jellyfin encodes both
        async with self.control_lock:
            if self._is_over(hung):
                return
            self._hangs += 1
            never_shown = self.captions.burned_index() is not None and not self._captions_work
            try:
                if self._hangs == 1:
                    await self._teardown_pipeline()
                    if hung.subtitle_index is None:  # nothing to read out, and captions still on their way must not hold the picture back
                        await self._start_pipeline(self._seek_base)
                    else:
                        self.captions.forget_ready()
                        await self._begin_title(self._seek_base)
                elif self._hangs == 2 and never_shown:
                    self._leave_out_subtitles()
                    await self._start_pipeline(self._seek_base)
                else:
                    await self._end_unplayable()
                    return
            except (StreamError, OSError):
                await self._end_after_drop()
                return
        self.sync_changed(seeked=True)
        await self.refresh_panel()

    async def _end_unplayable(self):
        """Ends a party Jellyfin gives no picture for, and says so; the position is kept, as for any other drop."""
        title = self.title
        print(f"jellyfin could not play {title!r} at {format_hms(self.position_seconds)}", file=sys.stderr)
        self.unplayable = True
        await self.stop(reason="jellyfin could not play it", announce=False)
        await self._say(f"jellyfin could not play **{title}**, so the watch party has stopped.")

    async def _restart_dropped(self, dropped):
        """Goes on from the last picture shown with the tracks chosen; one that keeps dying ends the party.
        The wait is outside the control lock, so a seek, a stop or a track change made meanwhile wins."""
        if self._restarts < len(RESTART_WAITS):
            await asyncio.sleep(RESTART_WAITS[self._restarts])
        async with self.control_lock:
            if self._is_over(dropped):
                return
            if self._restarts >= len(RESTART_WAITS):
                await self._end_after_drop()
                return
            self._restarts += 1
            self._switch.cancel()
            print(f"jellyfin stream for {self.title!r} dropped at {format_hms(dropped.reached)}, restart {self._restarts} of {len(RESTART_WAITS)}", file=sys.stderr)
            try:
                await self._start_pipeline(dropped.reached)
            except (StreamError, OSError):
                await self._end_after_drop()
                return
        self.sync_changed(seeked=True)

    async def _retry_start(self, failed):
        """A transcode that died before its first frame (Jellyfin refusing or cancelling it, as a burst of seeks does) is
        launched again from where it was meant to start; only a title that keeps failing ends the party."""
        async with self.control_lock:
            if self._is_over(failed):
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
            if self._is_over(failed):
                return
            self._leave_out_subtitles()
            try:
                await self._start_pipeline(self._seek_base)
            except (StreamError, OSError):
                await self._end_after_drop()
                return
        self.sync_changed(seeked=True)
        await self.refresh_panel()

    def _leave_out_subtitles(self):
        label = self._captions_given_up = self.subtitle_label
        self.subtitle_stream_index = self.subtitle_label = None
        self._start_retries = 0
        print(f"jellyfin could not burn in {label!r} for {self.title!r}, trying without subtitles", file=sys.stderr)

    async def go_back_to_tracks_shown(self):
        """For a track change Jellyfin gave no picture for: the old picture is still playing, so its tracks are the choice again."""
        self.audio_stream_index = self.tracks_shown[0]
        self.captions.go_back_to(self.tracks_shown[1])
        self.sync_changed()
        await self.refresh_panel()
        await self._say(f"jellyfin could not switch tracks for **{self.title}**, so it keeps playing as it was.")

    def _tell_captions_given_up(self):
        """Says so at the first picture, so a Jellyfin that is gone is not blamed on the captions; captions picked since then make it untrue."""
        label, self._captions_given_up = self._captions_given_up, None
        if label is None or self.subtitle_stream_index is not None:
            return
        self._working_captions = {None}  # what was refused may be every track, as after a library scan that moved them
        text = f"jellyfin could not show the {label} subtitles for **{self.title}**, so it is playing without them."
        self.bot.background(self._say(text), name=f"jellyfin-captions-given-up-{self.voice_channel_id}")

    async def _say(self, text):
        """A note in the text channel; one that cannot be sent is not worth stopping the picture for."""
        with contextlib.suppress(Exception):
            await self.bot.client.send(self.text_channel_id, text)

    async def _exit_code(self, process):
        try:
            return await asyncio.wait_for(process.wait(), timeout=EXIT_WAIT_SECONDS)
        except asyncio.TimeoutError:
            return None

    def _played_out(self, exit_code, ended):
        """Whether picture or sound got to the end, since sound may outlast the picture. A title with no runtime on record cannot be
        checked, so a clean exit alone counts; a crash is the end only where no frame is left."""
        if not self.duration_seconds:
            return exit_code == 0
        sound = self._media_clock.pushed
        if exit_code == 0 or (sound and not self._frames_seen):  # ffmpeg also fails when there was sound and not one picture
            return self.duration_seconds - max(ended.reached, ended.start + sound) <= END_TOLERANCE_SECONDS
        return self.duration_seconds - ended.reached <= SEEK_END_SLACK_SECONDS

    async def _end_after_drop(self):
        """Reports the position it really reached, never `finished`, so a dropped stream neither wipes resume nor marks it watched."""
        print(f"jellyfin stream for {self.title!r} ended at {format_hms(self.position_seconds)} of {format_hms(self.duration_seconds)} ({self.audio_underruns} audio underruns)", file=sys.stderr)
        await self.stop(reason="the stream dropped")

    async def _teardown_pipeline(self):
        self._switch.cancel()
        watch, self._feed_watch = self._feed_watch, None
        if watch is not None and watch is not asyncio.current_task():  # a repair hands over from inside it
            watch.cancel()
        for task in (self._video_task, self._audio_task):
            if task is not None:
                task.cancel()
        for task in (self._video_task, self._audio_task):
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        ended, self._pipeline = self._pipeline, None
        self._dropped = False
        if ended is not None:
            await ended.close(self.bot.background)
        if self._audio_source is not None:
            self._audio_source.clear_queue()
        self._video_task = self._audio_task = None

    def pause(self):
        if self.paused or self.finished:
            return False
        self._seek_base = self.position_seconds
        self.paused = True
        self._take_back_queued_sound()
        self.sync_changed()
        return True

    def resume(self):
        if not self.paused:
            return False
        self.paused = False
        self._after_resume = True
        self._segment_started_at = time.monotonic()
        self._media_clock.resume()
        self.sync_changed()
        return True

    def request_skip(self, step):
        """Moves the pending skip target by `step` without waiting for the control lock, so a burst of presses folds into one seek."""
        base = next((t for t in (self._pending_skip_target, self._seeking_to) if t is not None), self.position_seconds)
        self.request_seek(base + step)

    def request_seek(self, seconds):
        """Moves the pending target to `seconds`; `flush_skips` goes there once the presses stop."""
        self._pending_skip_target = max(0.0, seconds)
        self._skip_presses += 1

    async def flush_skips(self):
        """Waits until the presses stop, then seeks once to where they led; a press that an earlier one already applied does nothing."""
        if self._pending_skip_target is None:
            return
        seen = None
        while seen != self._skip_presses:
            seen = self._skip_presses
            await asyncio.sleep(SKIP_DEBOUNCE_SECONDS)
        target, self._pending_skip_target = self._pending_skip_target, None
        if target is not None:
            await self.seek(target)

    async def seek(self, seconds):
        """Restarts the transcode at `seconds` clamped into the title; landing on the end finishes it, and leaving the end goes on with it."""
        self._pending_skip_target = None
        self._hangs = 0  # a new place gets its own tries
        seconds = max(0.0, seconds)
        if self.duration_seconds and seconds >= self.duration_seconds - SEEK_END_SLACK_SECONDS:
            await self._handle_finished()
            return
        self._seeking_to = seconds
        try:
            await self._start_pipeline(seconds)
        finally:
            self._seeking_to = None
        if self.finished:
            return  # the end came while this launched, and stop() has yet to report whether the title was watched
        self._cancel_next_timer()
        self.waiting_next, self.ended_naturally = None, False
        self.sync_changed(seeked=True)

    async def set_quality(self, quality: Quality):
        """Republishes at the new size and ceilings, then resumes the transcode from the current position."""
        if self.floor_lifted:
            self.quality = quality
            return
        position = self.position_seconds
        previous = self.quality
        self._hangs = 0
        await self._teardown_pipeline()
        try:
            await self.voice_session.unpublish_screen_share()
            self.quality = quality
            await self._publish()
            await self._start_pipeline(position)
            self.sync_changed()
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
        self.captions.cancel()
        await self._end_hold()
        await self._teardown_pipeline()
        self._set_item(item)
        self.waiting_next = None
        self.ended_naturally = False
        self.paused = False
        await self._begin_title(start_seconds)
        self.sync_changed()

    async def refresh_panel(self):
        if self.panel is not None:
            await self.panel.refresh(self)
        await dock_state.sync(self.bot)

    async def set_subtitle(self, stream_index, label, remember_for=None):
        self.caption_choice = tracks.caption_choice_for(self.item, stream_index)
        if remember_for is not None and self.caption_choice is not None:
            await track_prefs.save(self.bot, remember_for, captions=self.caption_choice)
        changed = stream_index != self.subtitle_stream_index
        self.captions.forget_failure()
        self.subtitle_stream_index = stream_index
        self.subtitle_label = label
        if changed:
            await self._apply_tracks()

    async def set_audio(self, stream_index, remember_for=None):
        """Plays another audio track from here; captions the bot chose for the old track are chosen again for the new one."""
        self.audio_choice = tracks.audio_choice_for(self.item, stream_index)
        if remember_for is not None and self.audio_choice is not None:
            await track_prefs.save(self.bot, remember_for, audio=self.audio_choice)
        before = self._heard(self.audio_stream_index), self.subtitle_stream_index
        self.audio_stream_index = stream_index
        if self.caption_choice is None:
            self._pick_subtitle()
        if before != (stream_index, self.subtitle_stream_index):
            await self._apply_tracks()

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

    async def _hold_for_next(self, upcoming, locked):
        """Keeps the call after an episode ends: plays the next one, or waits for a press before leaving. A seek back made meanwhile wins."""
        await self._report_progress(self.duration_seconds, finished=True)
        while self._seeking_to is not None:  # whether the seek leaves the end is known only once it has launched
            await asyncio.sleep(0.02)
        if self.finished or not self.ended_naturally:
            return
        if jellyfin_core.JELLYFIN_AUTOPLAY_NEXT:
            await self._autoplay(upcoming, locked)
            return
        self.waiting_next = upcoming
        self.paused = True
        self._seek_base = self.duration_seconds
        self.sync_changed()
        self._next_timer = self.bot.background(self._leave_after_wait(), name=f"jellyfin-next-{self.voice_channel_id}")
        await self.refresh_panel()
        with contextlib.suppress(Exception):
            await self.bot.client.send(
                self.text_channel_id, f"finished **{self.title}**. next up: **{upcoming.get('Name')}** - press Next episode on the panel.",
            )

    async def _autoplay(self, upcoming, locked):
        """Plays the next episode under the control lock, which `locked` says the caller already has; a press that got it first wins."""
        ended = self.item_id
        async with contextlib.nullcontext() if locked else self.control_lock:
            if self.finished or not self.ended_naturally or self.item_id != ended:
                return
            await self.play_item(upcoming)
        await self.refresh_panel()

    async def _leave_after_wait(self):
        await asyncio.sleep(jellyfin_core.JELLYFIN_NEXT_WAIT_SECONDS)
        if self.waiting_next is not None and not self.finished:
            await self._end_after_finish()

    async def _handle_finished(self, *, locked=True):
        await self._end_hold()  # an ended title waits for nothing, and a seek back must not land in a hold nobody releases
        self.ended_naturally = True
        upcoming = await self._upcoming_episode()
        if not self.ended_naturally:
            return  # someone went back into the title, or on to another, during the lookup
        if upcoming is not None and not self.finished:
            await self._hold_for_next(upcoming, locked)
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
        self._report_unreported_underruns()
        monitor, self._monitor_task = self._monitor_task, None
        if monitor is not None and monitor is not asyncio.current_task():
            monitor.cancel()
        self._cancel_next_timer()
        self.captions.cancel()
        for task in self.artwork.values():
            task.cancel()
        await self._end_hold()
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
        embed.add_field("state", "paused" if self.paused else "loading" if self.holding else "playing", inline=True)
        embed.add_field("quality", self.quality.describe(), inline=True)
        if self.captions.label():
            embed.add_field("subtitles", self.captions.label(), inline=True)
        return embed
