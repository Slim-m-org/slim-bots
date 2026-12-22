#!/usr/bin/env python3
"""Seek, skip and quality changes against a fake Jellyfin that reuses a transcode by its output key; run directly: python3 test_seek.py."""

import asyncio
import urllib.parse

import controls
import jellyfin_core
import playback_progress
import quality
import session_registry
import pipeline
import stream_session
import track_switch
from slimbots.testing import FakeVoiceSession, run_module_tests
from slimbots.voice import VoiceError
from test_bot import jellyfin, movie_for_watch, setup_with_voice, asynced

TICKS = 10_000_000


class FakeProcess:
    def __init__(self):
        self.returncode = None
        self.stdin = None

    def kill(self):
        self.returncode = -9

    async def wait(self):
        return self.returncode

    async def communicate(self):
        return b"", b""


class FakeJellyfin:
    """Jellyfin names a progressive transcode by item, device and play session, never by start time, and serves an existing one as is."""

    def __init__(self):
        self.jobs = {}
        self.launches = []
        self.processes = []
        self.fail_launch_after = None

    def served_start_seconds(self, url):
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        key = (url.split("?")[0], query.get("DeviceId"), query.get("PlaySessionId"))
        return self.jobs.setdefault(key, int(query["StartTimeTicks"]) / TICKS)

    async def create_subprocess_exec(self, *args, **_kwargs):
        if self.fail_launch_after is not None and len(self.launches) >= self.fail_launch_after:
            raise stream_session.StreamError("ffmpeg is not on PATH")
        assert args[args.index("-i") + 1] == "pipe:0" and not any("Token" in str(arg) for arg in args), "the key must not be on the command line"
        process = FakeProcess()
        self.processes.append(process)
        return process

    def start_feed(self, url, _stdin, **_how):
        """The transcode request a launch makes; its address is what Jellyfin would have served."""
        self.launches.append(url)
        return asyncio.ensure_future(asyncio.sleep(0))


class FrameProcess(FakeProcess):
    """An ffmpeg whose frames come when the test says so: `show` hands over one."""

    def __init__(self, frame_bytes):
        super().__init__()
        self.stdout = asyncio.StreamReader(limit=frame_bytes * 4)
        self.frame_bytes = frame_bytes

    def show(self):
        self.stdout.feed_data(b"\0" * self.frame_bytes)


async def _idle(self, _fifo_path):
    await asyncio.Event().wait()


class Rig:
    def __init__(self, voice_session=None, item=None):
        setup_with_voice()
        self.jf = FakeJellyfin()
        self.originals = (
            pipeline.ffmpeg_binary, pipeline.asyncio.create_subprocess_exec,
            stream_session.WatchSession._pump_video, stream_session.WatchSession._pump_audio,
            playback_progress.report_position, playback_progress.resolve_user_id, jellyfin_core.next_episode,
            pipeline.transcode_feed.start,
        )
        pipeline.transcode_feed.start = self.jf.start_feed
        pipeline.ffmpeg_binary = lambda: "ffmpeg"
        pipeline.asyncio.create_subprocess_exec = self.jf.create_subprocess_exec
        stream_session.WatchSession._pump_video = _idle
        stream_session.WatchSession._pump_audio = _idle
        playback_progress.report_position = asynced(lambda *a, **k: None)
        playback_progress.resolve_user_id = asynced(lambda: "u1")
        jellyfin_core.next_episode = asynced(lambda *a, **k: None)
        self.voice = voice_session or FakeVoiceSession("c1")
        self.session = stream_session.WatchSession(jellyfin.bot, "c1", "c1", item or movie_for_watch(), "u1", self.voice)
        session_registry.add(self.session)

    def run(self, coro):
        return asyncio.run(coro)

    def served(self):
        return [self.jf.served_start_seconds(url) for url in self.jf.launches]

    def close(self):
        (pipeline.ffmpeg_binary, pipeline.asyncio.create_subprocess_exec,
         stream_session.WatchSession._pump_video, stream_session.WatchSession._pump_audio,
         playback_progress.report_position, playback_progress.resolve_user_id, jellyfin_core.next_episode,
         pipeline.transcode_feed.start) = self.originals
        session_registry.clear()

    async def start(self, at=0.0):
        await self.session._publish()
        await self.session._start_pipeline(at)

    async def press(self, action):
        if action in controls.SKIP_STEPS:
            self.session.request_skip(controls.SKIP_STEPS[action])
        async with self.session.control_lock:
            await controls.apply(self.session, action)


def with_rig(test):
    def wrapper():
        rig = Rig()
        try:
            test(rig)
        finally:
            rig.close()
    wrapper.__name__ = test.__name__
    return wrapper


@with_rig
def test_plus_thirty_restarts_the_stream_at_the_new_position(rig):
    async def scenario():
        await rig.start()
        await rig.press("fwd")
    rig.run(scenario())
    assert [round(s) for s in rig.served()] == [0, 30], "one ffmpeg per start reads both tracks"
    assert 30 <= rig.session.position_seconds < 40  # the clock runs on while a busy host gets to this line


@with_rig
def test_a_seek_drops_the_queued_audio_from_before_it(rig):
    async def scenario():
        await rig.start()
        source = rig.session._audio_source
        await rig.press("fwd")
        return source
    source = rig.run(scenario())
    assert rig.voice.published["audio_queue_ms"] == stream_session.AUDIO_QUEUE_MS
    assert source.clear_count >= 1, "old audio still queued would play over the new position"


@with_rig
def test_quality_change_resumes_the_stream_at_the_current_position(rig):
    async def scenario():
        await rig.start(600.0)
        await rig.press("q:low")
    rig.run(scenario())
    assert [round(s) for s in rig.served()] == [600, 600]
    assert rig.session.quality is quality.PRESETS["low"]


@with_rig
def test_subtitle_change_resumes_the_stream_at_the_current_position(rig):
    rig.session.item["MediaStreams"] = [{"Type": "Subtitle", "Index": 3, "Language": "eng", "DisplayTitle": "English"}]

    async def scenario():
        await rig.start(900.0)
        await rig.press("subs")
    rig.run(scenario())
    assert [round(s) for s in rig.served()] == [900, 900]
    assert "SubtitleStreamIndex=3" in rig.jf.launches[-1]


@with_rig
def test_two_rapid_plus_thirty_presses_add_sixty_in_one_seek(rig):
    async def scenario():
        await rig.start()
        await asyncio.gather(rig.press("fwd"), rig.press("fwd"))
    rig.run(scenario())
    assert [round(s) for s in rig.served()] == [0, 60]
    assert round(rig.session.position_seconds) == 60


@with_rig
def test_minus_thirty_never_goes_below_zero(rig):
    async def scenario():
        await rig.start(10.0)
        await rig.press("back")
    rig.run(scenario())
    assert round(rig.served()[-1]) == 0


@with_rig
def test_seek_while_paused_stays_paused_at_the_new_position(rig):
    async def scenario():
        await rig.start(100.0)
        rig.session.pause()
        await rig.press("fwd")
    rig.run(scenario())
    assert rig.session.paused
    assert abs(rig.session.position_seconds - 130.0) < 0.1


@with_rig
def test_quality_change_while_paused_stays_paused_at_the_same_position(rig):
    async def scenario():
        await rig.start(100.0)
        rig.session.pause()
        await rig.press("q:high")
    rig.run(scenario())
    assert rig.session.paused and abs(rig.session.position_seconds - 100.0) < 0.1
    assert round(rig.served()[-1]) == 100


@with_rig
def test_seek_beyond_the_end_stops_cleanly(rig):
    async def scenario():
        await rig.start(7190.0)
        await rig.press("fwd")
    rig.run(scenario())
    assert rig.session.finished and rig.voice.left
    assert len(rig.jf.launches) == 1
    assert all(p.returncode == -9 for p in rig.jf.processes)


@with_rig
def test_a_seek_to_within_a_second_of_the_end_is_the_end(rig):
    async def scenario():
        await rig.start(100.0)
        await rig.session.seek(7199.5)
    rig.run(scenario())
    assert rig.session.finished and rig.session.ended_naturally
    assert len(rig.jf.launches) == 1


@with_rig
def test_a_failed_seek_keeps_the_old_stream_playing(rig):
    async def scenario():
        await rig.start(100.0)
        rig.jf.fail_launch_after = 1
        try:
            await rig.press("fwd")
        except stream_session.StreamError:
            return True
        return False
    assert rig.run(scenario())
    assert all(p.returncode is None for p in rig.jf.processes)
    assert not rig.session.finished and not rig.session.paused


@with_rig
def test_a_failed_quality_change_restores_the_old_quality_and_stream(rig):
    voice = rig.voice
    real_publish = voice.publish_screen_share
    calls = []

    async def flaky_publish(**kwargs):
        calls.append(kwargs["width"])
        if len(calls) == 2:
            raise VoiceError("this token cannot publish")
        return await real_publish(**kwargs)

    voice.publish_screen_share = flaky_publish

    async def scenario():
        await rig.start(100.0)
        original = rig.session.quality
        try:
            await rig.press("q:low")
        except VoiceError:
            pass
        return original
    original = rig.run(scenario())
    assert rig.session.quality is original
    assert calls == [original.width, 854, original.width]
    assert round(rig.served()[-1]) == 100 and rig.jf.processes[-1].returncode is None
    assert not rig.session.finished


@with_rig
def test_a_burst_of_skips_makes_one_seek_to_the_final_target(rig):
    async def scenario():
        await rig.start()
        presses = [asyncio.ensure_future(rig.press("fwd"))]
        await asyncio.sleep(0)
        presses += [asyncio.ensure_future(rig.press("fwd")) for _ in range(5)]
        await asyncio.gather(*presses)
    rig.run(scenario())
    assert round(rig.session.position_seconds) == 180
    assert len(rig.jf.launches) == 2, f"six presses cost {len(rig.jf.launches) - 1} restarts"


@with_rig
def test_ten_presses_spread_over_two_seconds_are_still_one_seek(rig):
    async def scenario():
        await rig.start()
        presses = []
        for _ in range(10):
            presses.append(asyncio.ensure_future(rig.press("fwd")))
            await asyncio.sleep(0.2)
        await asyncio.gather(*presses)
    rig.run(scenario())
    assert round(rig.session.position_seconds) in (300, 302), "the film plays on until the seek"
    assert len(rig.jf.launches) == 2, f"ten presses cost {len(rig.jf.launches) - 1} restarts"


@with_rig
def test_every_replaced_transcode_is_ended_at_jellyfin(rig):
    ended = []

    async def stop_encoding(play_session_id):
        ended.append(play_session_id)

    async def scenario():
        saved, pipeline.transcode_feed.stop_encoding = pipeline.transcode_feed.stop_encoding, stop_encoding
        try:
            await rig.start()
            await rig.press("fwd")
            await rig.press("fwd")
            await asyncio.sleep(0)
        finally:
            pipeline.transcode_feed.stop_encoding = saved
    rig.run(scenario())
    started = [dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query)) for url in rig.jf.launches]
    assert ended == [q["PlaySessionId"] for q in started[:-1]], "only the one playing may go on"
    assert {q["DeviceId"] for q in started} == {jellyfin_core.STREAM_DEVICE_ID}


def track_rig():
    """A party that is showing a picture, over ffmpegs whose frames the test hands out."""
    rig = Rig()
    rig.session.item["MediaStreams"] = [
        {"Type": "Audio", "Index": 1, "Language": "eng"}, {"Type": "Subtitle", "Index": 3, "Language": "eng", "DisplayTitle": "English"},
    ]
    width, height = rig.session.quality.frame_size
    frame_bytes = pipeline.frame_byte_size(width, height)

    async def create(*_args, **_kwargs):
        process = FrameProcess(frame_bytes)
        rig.jf.processes.append(process)
        return process

    pipeline.asyncio.create_subprocess_exec = create
    return rig


async def captions_on(rig, at=900.0):
    await rig.start(at)
    rig.session._frames_seen = True
    await rig.press("subs")
    await asyncio.sleep(0.05)


def test_the_picture_plays_on_while_captions_load_and_changes_over_when_they_are_ready():
    rig = track_rig()

    async def scenario():
        await captions_on(rig)
        old, new = rig.jf.processes
        assert old.returncode is None and rig.session._pipeline.process is old, "the old picture stopped before the new one had a frame"
        assert rig.session.tracks_shown == (None, None)
        new.show()
        await asyncio.sleep(1.0)
        assert rig.session._pipeline.process is old, "changed over before the room got to where the new stream starts"
        await asyncio.sleep(track_switch.LEAD_SECONDS)
        assert rig.session._pipeline.process is new and old.returncode == -9
        assert rig.session.tracks_shown == (None, 3)
        assert rig.session._pipeline.first_frame is not None, "the frame that proved it works must still be shown"
    try:
        rig.run(scenario())
    finally:
        rig.close()
    assert [int(s) for s in rig.served()] == [900, 902]


def test_captions_that_took_too_long_to_load_start_again_where_the_room_now_is():
    rig = track_rig()

    async def scenario():
        await captions_on(rig)
        rig.session._seek_base += 60
        rig.jf.processes[1].show()
        await asyncio.sleep(0.1)
        rig.jf.processes[2].show()
        await asyncio.sleep(track_switch.LEAD_SECONDS + 0.2)
        assert rig.session._pipeline.process is rig.jf.processes[2] and rig.jf.processes[1].returncode == -9
    try:
        rig.run(scenario())
    finally:
        rig.close()
    assert [int(s) for s in rig.served()] == [900, 902, 962]


def test_a_seek_while_captions_load_wins_and_leaves_one_stream():
    rig = track_rig()

    async def scenario():
        await captions_on(rig)
        await rig.session.seek(30.0)
        await asyncio.sleep(0.1)
        assert [p.returncode for p in rig.jf.processes] == [-9, -9, None]
        assert rig.session._pipeline.process is rig.jf.processes[2]
    try:
        rig.run(scenario())
    finally:
        rig.close()
    assert "SubtitleStreamIndex=3" in rig.jf.launches[-1]


def test_a_stream_that_dies_while_captions_load_restarts_with_them_and_leaves_one_stream():
    rig = track_rig()

    async def scenario():
        await captions_on(rig)
        rig.jf.processes[0].returncode = 1
        await rig.session._video_ended(rig.session._pipeline)
        await asyncio.sleep(track_switch.LEAD_SECONDS + 0.2)
        assert rig.session._pipeline.process is rig.jf.processes[2] and [p.returncode for p in rig.jf.processes] == [1, -9, None]
        assert not rig.session._pipeline.restarted, "captions never seen here may be what Jellyfin refuses, so they can still be given up"
    try:
        rig.run(scenario())
    finally:
        rig.close()
    assert rig.served()[-1] == 900.0 and "SubtitleStreamIndex=3" in rig.jf.launches[-1]


@with_rig
def test_the_seek_bar_goes_to_the_place_it_names(rig):
    async def scenario():
        await rig.start()
        rig.session.request_seek(3_600_500 / 1000)
        await rig.press("seek:3600500")
    rig.run(scenario())
    assert rig.served()[-1] == 3600.5


def test_a_new_stream_never_shares_a_transcode_with_the_previous_one():
    first = jellyfin_core.build_stream_url("m1", start_seconds=0, play_session_id="a")
    second = jellyfin_core.build_stream_url("m1", start_seconds=30, play_session_id="b")
    fake = FakeJellyfin()
    assert fake.served_start_seconds(first) == 0 and fake.served_start_seconds(second) == 30


if __name__ == "__main__":
    run_module_tests(globals())
