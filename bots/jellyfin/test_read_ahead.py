#!/usr/bin/env python3
"""Decoded sound and pictures read ahead of the pumps, and a broken feed replaced while the rest of it plays.
Run directly: python3 test_read_ahead.py."""

import asyncio
import sys
from types import SimpleNamespace

import pipeline
import read_ahead
import stream_session
import track_switch
import transcode_feed
from pump_rig import VirtualTimeLoop
from slimbots import media
from slimbots.testing import run_module_tests
from test_pump_sync import CHUNK_SECONDS, FPS, FRAME_BYTES, INTERVAL, ONE_FRAME, Rig, numbered_frame, silence
from test_resume import Patched
from test_transcode_feed import Body, FakeStdin, GoesSilent, served

PICTURES = 10


class Source:
    """ffmpeg's pipe with all of `count` numbered pieces waiting, noting how many have been taken."""

    def __init__(self, count, payload):
        self.taken = 0
        self._count, self._payload = count, payload

    async def readexactly(self, size):
        if self.taken == self._count:
            raise asyncio.IncompleteReadError(b"", size)
        self.taken += 1
        return self._payload(self.taken - 1)


def number_of(piece):
    return int.from_bytes(piece[:4], "big")


def fake_process(stdout):
    async def communicate():
        return b"", b""

    return SimpleNamespace(stdout=stdout, returncode=0, communicate=communicate)


async def settle():
    for _ in range(500):
        await asyncio.sleep(0)


def launched_with(video, sound, **kwargs):
    audio = SimpleNamespace(stdout=sound, close=lambda: None)
    return pipeline.Pipeline(fake_process(video), audio, asyncio.ensure_future(asyncio.sleep(0)), "play", FRAME_BYTES, **kwargs)


def test_pictures_and_sound_are_read_ahead_by_a_bounded_amount_and_come_out_in_order():
    async def scenario():
        video, sound = Source(100, numbered_frame), Source(1000, silence)
        launched = launched_with(video, sound, picture_frames=PICTURES)
        heard = launched.read_sound_ahead()
        first = await launched.next_frame()
        await settle()
        chunks = round(read_ahead.SOUND_SECONDS / CHUNK_SECONDS)
        assert PICTURES + 1 <= video.taken <= PICTURES + 2, video.taken
        assert chunks + 1 <= sound.taken <= chunks + 2, sound.taken
        frames = [number_of(first)] + [number_of(await launched.next_frame()) for _ in range(99)]
        assert frames == list(range(100)), frames[:20]
        assert [number_of(await heard.stdout.readexactly(media.pcm_chunk_bytes())) for _ in range(1000)] == list(range(1000))
        for _ in range(2):  # the end stays the end however often it is asked for
            try:
                await launched.next_frame()
            except asyncio.IncompleteReadError:
                pass
            else:
                raise AssertionError("a picture after the end")
        await launched.close(lambda coro, **_: coro.close())

    asyncio.run(scenario())


def test_the_first_frame_check_after_pictures_were_read_ahead_takes_the_next_one_in_order():
    async def scenario():
        launched = launched_with(Source(100, numbered_frame), Source(1, silence), picture_frames=PICTURES)
        first = await launched.next_frame()
        await settle()
        assert await launched.ready()
        assert (number_of(first), number_of(launched.first_frame)) == (0, 1)
        await launched.stop_reading_ahead()

    asyncio.run(scenario())


def test_a_stopped_reader_holds_no_pictures():
    async def scenario():
        ahead = read_ahead.Ahead(Source(100, numbered_frame), FRAME_BYTES, PICTURES)
        await settle()
        await ahead.stop()
        assert ahead._pieces.qsize() == 1, ahead._pieces.qsize()

    asyncio.run(scenario())


def test_closing_stops_the_readers_so_the_pipe_is_free_to_be_read_out():
    async def scenario():
        launched = launched_with(asyncio.StreamReader(), asyncio.StreamReader(), picture_frames=PICTURES)
        launched.read_sound_ahead()
        reading = asyncio.ensure_future(launched.next_frame())
        await settle()
        reading.cancel()
        await asyncio.gather(reading, return_exceptions=True)
        reaped = []

        async def communicate():
            launched.process.stdout.feed_eof()
            reaped.append(await launched.process.stdout.read())  # fails while another read is waiting
            return b"", b""

        launched.process.communicate = communicate
        await launched.close(lambda coro, **_: coro.close())
        assert reaped == [b""]

    asyncio.run(scenario())


def broke_after(handler, *, seconds=30.0, hold_drain=False, awaiting_picture=False):
    """Feeds what `handler` answers for `seconds` of virtual time; returns when `on_broken` was called, if it was."""

    async def scenario():
        loop, calls = asyncio.get_running_loop(), []
        began = loop.time()
        turn = transcode_feed.Turn()
        turn.awaiting_picture = awaiting_picture
        stdin = FakeStdin(hold_drain=hold_drain, keep=False)
        task = transcode_feed.start("https://fake-jellyfin.invalid/v", stdin, turn=turn, on_broken=lambda: calls.append(loop.time() - began))
        await asyncio.sleep(seconds)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return calls

    loop = VirtualTimeLoop()
    try:
        with served(handler):
            return loop.run_until_complete(scenario())
    finally:
        loop.close()


def answering(stream):
    import httpx

    return lambda _request: httpx.Response(200, stream=stream)


def test_a_cut_connection_is_reported_at_once_even_while_what_arrived_still_waits_for_ffmpeg():
    import httpx

    class Cut(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"x" * 100
            raise httpx.ReadError("cut")

    calls = broke_after(answering(Cut()), hold_drain=True)
    assert len(calls) == 1 and calls[0] < 1, calls


def test_a_silence_is_reported_after_the_stall_limit_though_nothing_has_run_out():
    calls = broke_after(answering(GoesSilent(b"x" * 100, b"y" * 100)), hold_drain=True)
    assert len(calls) == 1 and abs(calls[0] - transcode_feed.STALL_SECONDS) < 1, calls


def test_a_whole_body_is_not_reported_nor_is_a_slow_start():
    assert broke_after(answering(Body(b"x" * 100, b"y" * 100))) == []
    assert broke_after(answering(GoesSilent(b"x" * 100)), awaiting_picture=True) == []


class BrokenRig(Rig):
    """A party whose first transcode's feed breaks at `breaks_at`, with its pictures running out at `runs_out`.
    A replacement gives its pictures and sound from where it was asked to start, unless `replacement` is False."""

    def __init__(self, *, breaks_at=3.0, runs_out=12.0, replacement=True):
        super().__init__()
        self.breaks_at, self.runs_out, self.replacement = breaks_at, runs_out, replacement
        self.launches = []

    async def _launch(self, start_seconds, **_how):
        self.launches.append(start_seconds)
        video, sound = asyncio.StreamReader(), asyncio.StreamReader()
        launched = pipeline.Pipeline(
            fake_process(video), SimpleNamespace(stdout=sound, close=lambda: None), asyncio.ensure_future(asyncio.sleep(0)),
            "play", FRAME_BYTES,
        )
        if len(self.launches) > 1 and not self.replacement:
            video.feed_eof()
            return launched
        seconds = self.runs_out if len(self.launches) == 1 else 30.0
        first_frame, first_chunk = round(start_seconds * FPS), round(start_seconds / CHUNK_SECONDS)
        for number in range(round(seconds * FPS)):
            video.feed_data(numbered_frame(first_frame + number))
        for number in range(round(seconds / CHUNK_SECONDS)):
            sound.feed_data(silence(first_chunk + number))
        if len(self.launches) == 1:
            asyncio.get_running_loop().call_later(self.breaks_at, launched.broken.set)
        return launched

    def watch(self, seconds, *, during=lambda session: None):
        """The frames shown as (seconds after the start, number), and the sound played as (start, end) spans."""
        session = self.session

        async def play():
            await session._publish()
            await session._start_pipeline(0.0)
            loop = asyncio.get_running_loop()
            began = loop.time()
            during(session)
            await asyncio.sleep(seconds)
            sent = [(when - began, number) for when, number in session._video_source.sent]
            spans = [(a - began, b - began) for a, b, _ in session._audio_source._played]
            await session._teardown_pipeline()
            return sent, spans

        async def ignore(*_a, **_k):
            return None

        saved, stream_session.time = stream_session.time, SimpleNamespace(monotonic=self.loop.time)
        switched, track_switch.time = track_switch.time, SimpleNamespace(monotonic=self.loop.time)
        try:
            with Patched((transcode_feed, "stop_encoding", ignore)):
                return self.loop.run_until_complete(play())
        finally:
            stream_session.time, track_switch.time = saved, switched
            self.loop.close()


def longest_silence(spans):
    return max((b[0] - a[1] for a, b in zip(spans, spans[1:])), default=0.0)


def test_a_broken_feed_is_replaced_while_it_still_plays_with_no_gap_and_no_frame_lost_or_repeated():
    rig = BrokenRig()
    sent, spans = rig.watch(20)
    assert len(rig.launches) == 2 and abs(rig.launches[1] - (3.0 + track_switch.LEAD_SECONDS)) < 0.2, rig.launches
    numbers = [number for _, number in sent]
    assert all(0 <= later - earlier <= 2 for earlier, later in zip(numbers, numbers[1:])), "frames jumped at the handover"
    assert numbers[-1] > 19 * FPS, numbers[-1]
    assert longest_silence(spans) <= 0.05, longest_silence(spans)
    assert max(b - a for (a, _), (b, _) in zip(sent, sent[1:])) <= 3 * INTERVAL
    assert abs(sent[-1][0] - sent[-1][1] * INTERVAL) <= 0.1 + ONE_FRAME, "the picture drifted"
    assert rig.session._restarts == 1


def test_a_replacement_that_gives_no_picture_leaves_the_old_one_playing():
    rig = BrokenRig(replacement=False)
    sent, _ = rig.watch(10)
    assert len(rig.launches) == 2 and sent[-1][1] > 9 * FPS, (rig.launches, sent[-1])
    assert rig.session._restarts == 0


def test_a_paused_room_has_its_broken_feed_replaced_only_once_it_plays_again():
    rig = BrokenRig(breaks_at=3.0)
    launched = []

    def pause(session):
        loop = asyncio.get_running_loop()
        loop.call_later(2.0, session.pause)
        loop.call_later(8.0, lambda: launched.append(len(rig.launches)))
        loop.call_later(8.0, session.resume)

    sent, _ = rig.watch(16, during=pause)
    assert launched == [1] and len(rig.launches) == 2, (launched, rig.launches)
    numbers = [number for _, number in sent]
    assert all(0 <= later - earlier <= 2 for earlier, later in zip(numbers, numbers[1:])), "the pause lost its place"


def test_a_feed_that_breaks_with_no_restarts_left_is_not_replaced():
    rig = BrokenRig()
    rig.watch(8, during=lambda session: setattr(session, "_restarts", len(stream_session.RESTART_WAITS)))
    assert rig.launches == [0.0], rig.launches


def test_a_replacement_overtaken_by_the_restart_is_closed_to_the_end():
    rig, closed = BrokenRig(breaks_at=3.0, runs_out=5.0), []
    rig.session.duration_seconds = 3600
    launch = rig.session._launch_pipeline

    async def slow_to_close(start_seconds, **how):
        number = len(rig.launches)
        await asyncio.sleep(0.05)
        launched = await launch(start_seconds, **how)

        async def communicate():
            await asyncio.sleep(0.1)
            closed.append(number)
            return b"", b""

        async def wait():
            return 0

        launched.process.communicate, launched.process.wait = communicate, wait
        if number == 0:
            launched.process.stdout.feed_eof()
            launched.audio_pipe.stdout.feed_eof()
        if number == 1:
            launched.ready = lambda: asyncio.sleep(60)
        return launched

    rig.session._launch_pipeline = slow_to_close
    sent, _ = rig.watch(12)
    assert len(rig.launches) == 3 and sent[-1][1] > 11 * FPS, (rig.launches, sent[-1])
    assert sorted(closed) == [0, 1, 2], closed


def test_a_feed_that_goes_on_after_a_silence_is_kept_and_uses_no_restart():
    rig = BrokenRig(breaks_at=3.0, runs_out=30.0)
    seen = []

    def goes_on(session):
        first = session._pipeline
        loop = asyncio.get_running_loop()
        loop.call_later(4.0, first.broken.clear)
        loop.call_later(8.0, lambda: seen.append((session._pipeline is first, session._restarts)))
        loop.call_later(9.0, first.broken.set)
        loop.call_later(15.0, lambda: seen.append((session._pipeline is first, session._restarts)))

    sent, spans = rig.watch(16, during=goes_on)
    assert seen == [(True, 0), (False, 1)], seen  # and a second silence is noticed again
    assert longest_silence(spans) <= 0.05 and sent[-1][1] > 15 * FPS, (longest_silence(spans), sent[-1])


def test_a_silence_that_ends_is_taken_back():
    import httpx

    class Wakes(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"x" * 100
            await asyncio.sleep(20)
            yield b"y" * 100
            await asyncio.sleep(1000)

    async def scenario():
        broken = asyncio.Event()
        stdin = FakeStdin(hold_drain=True, keep=False)
        task = transcode_feed.start("https://fake-jellyfin.invalid/v", stdin, on_broken=broken.set, on_data=broken.clear)
        states = []
        for _ in range(3):
            await asyncio.sleep(12)
            states.append(broken.is_set())
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return states

    loop = VirtualTimeLoop()
    try:
        with served(answering(Wakes())):
            assert loop.run_until_complete(scenario()) == [False, False, True]
    finally:
        loop.close()


if __name__ == "__main__":
    run_module_tests(globals())
