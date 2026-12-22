#!/usr/bin/env python3
"""A caption track Jellyfin has not read out of the film yet: what the call sees and what Jellyfin is asked; run directly: python3 test_caption_wait.py."""

import asyncio
import contextlib
import io
import subprocess
import sys
import time
import urllib.parse
from types import SimpleNamespace

import httpx

import caption_prep
import controls
import jellyfin_core
import loading_screen
import panel
import pipeline
import playback_progress
import player_state
import quality
import transcode_feed
from slimbots.testing import run_module_tests
from test_resume import Patched
from test_seek import FrameProcess, Rig

TICKS = 10_000_000


def text_track(index=2, language="eng", name="English", **more):
    return {
        "Type": "Subtitle", "Index": index, "Language": language, "DisplayTitle": name, "Codec": "subrip",
        "IsTextSubtitleStream": True, "IsExternal": False, **more,
    }


def film(*subtitles, item_id="m1"):
    return {
        "Id": item_id, "Name": "film", "Type": "Movie", "RunTimeTicks": 7_200 * TICKS,
        "MediaStreams": [{"Type": "Video", "Index": 0}, *(subtitles or (text_track(),))],
    }


class Stdin:
    def __init__(self, process):
        self.process = process

    def write(self, _chunk):
        self.process.show()

    async def drain(self):
        await asyncio.sleep(0)

    def close(self):
        if not self.process.stdout.at_eof():  # ffmpeg ends when its input does
            self.process.returncode = 1
            self.process.stdout.feed_eof()


class Ffmpeg(FrameProcess):
    """Shows one frame for each piece of transcode it is fed."""

    def __init__(self):
        super().__init__(pipeline.frame_byte_size(1280, 720))
        self.stdin = Stdin(self)

    def kill(self):
        super().kill()
        self.stdout.feed_eof()


class Forever(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"x"
        await asyncio.Event().wait()


class Silent(httpx.AsyncByteStream):
    """A transcode whose encoder is stuck: the answer stays open and no byte of it comes."""

    async def __aiter__(self):
        await asyncio.Event().wait()
        yield b""


class SlowJellyfin:
    """As Jellyfin 12.4: a burn-in of an unread text track waits for the extraction, which a dropped connection does not cancel,
    and its encoding exists, so can be stopped, only once the request is answered."""

    def __init__(self):
        self.extracted = None
        self.extraction_status = 200
        self.unread = set()
        self.hold_streams = None
        self.asked = []
        self.prepared = []
        self.open = set()
        self.most_open = 0
        self.unanswered = 0
        self.most_unanswered = 0
        self.stopped = []
        self.images = 0
        self.silent = lambda _query: False

    async def handler(self, request):
        query = dict(urllib.parse.parse_qsl(request.url.query.decode()))
        if request.method == "DELETE":
            self.stopped.append(query["playSessionId"])
            self.open.discard(query["playSessionId"])
            return httpx.Response(204)
        if "/Images/" in request.url.path:
            self.images += 1
            return httpx.Response(404)
        if "/Subtitles/" in request.url.path:
            self.prepared.append(request.url.path)
            await self.extracted.wait()
            status = self.extraction_status
            if isinstance(status, list):
                status = status.pop(0) if len(status) > 1 else status[0]
            if status is None:
                raise httpx.RemoteProtocolError("server disconnected", request=request)
            return httpx.Response(status, content=b"1\n")
        self.asked.append(query)
        self.unanswered += 1
        self.most_unanswered = max(self.most_unanswered, self.unanswered)
        try:
            if query.get("SubtitleStreamIndex") in self.unread:
                await self.extracted.wait()
            if self.hold_streams is not None:
                await self.hold_streams.wait()
        except asyncio.CancelledError:
            self._encode(query)
            raise
        finally:
            self.unanswered -= 1
        self._encode(query)
        return httpx.Response(200, stream=Silent() if self.silent(query) else Forever())

    def _encode(self, query):
        self.open.add(query["PlaySessionId"])
        self.most_open = max(self.most_open, len(self.open))

    def showing(self):
        """The subtitle index of every encoding that is running."""
        return [q.get("SubtitleStreamIndex") for q in self.asked if q["PlaySessionId"] in self.open]

    def starts(self):
        return [round(int(q["StartTimeTicks"]) / TICKS) for q in self.asked]


RTC = SimpleNamespace(
    VideoFrame=lambda width, height, _kind, data: (width, height, bytes(data[:1]), len(data)),
    AudioFrame=lambda *a: a, VideoBufferType=SimpleNamespace(I420=0),
)


def scenario(item=None, choice="eng", ready=False):
    def decorate(test):
        def wrapper():
            jellyfin = SlowJellyfin()
            streams = (item or film())["MediaStreams"]
            jellyfin.unread = {str(s["Index"]) for s in streams if s.get("IsTextSubtitleStream") and not s.get("IsExternal")}
            with Patched((jellyfin_core, "SUBTITLE_LANGUAGE", "eng")), Patched((jellyfin_core, "TRANSPORT", httpx.MockTransport(jellyfin.handler))):
                rig = Rig(item=item or film())
                real_feed = rig.originals[-1]

                async def launch(*_args, **_kwargs):
                    return Ffmpeg()

                pipeline.transcode_feed.start = real_feed
                pipeline.asyncio.create_subprocess_exec = launch
                rig.voice.rtc = RTC
                rig.screens = []
                show = rig.session._show
                rig.session._show = lambda frame: (rig.screens.append(frame), show(frame))
                rig.session.caption_choice = choice
                rig.session._pick_subtitle()

                async def run():
                    jellyfin.extracted = asyncio.Event()
                    if ready:
                        jellyfin.extracted.set()
                    try:
                        await test(rig, jellyfin)
                    finally:
                        await rig.session.stop(announce=False)
                        jellyfin.extracted.set()
                        if jellyfin.hold_streams is not None:
                            jellyfin.hold_streams.set()
                        await asyncio.sleep(0.05)
                try:
                    rig.run(run())
                finally:
                    rig.close()
        wrapper.__name__ = test.__name__
        return wrapper
    return decorate


async def until(condition, seconds=10.0):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.02)


async def playing(rig, jellyfin, at=600.0):
    await rig.session.start(at)
    await until(lambda: jellyfin.open)
    rig.session._frames_seen = True


def captions_state(session):
    choice = next(c for c in player_state.player(session)["choices"] if c["control_id"] == "jf-captions")
    return {o["id"]: o["label"] for o in choice["options"]}[choice["selected_id"]]


@scenario()
async def test_the_call_has_a_picture_while_jellyfin_reads_a_caption_track_out_of_the_film(rig, jellyfin):
    with real_pump(rig):
        await rig.session.start(600.0)
        await until(lambda: rig.screens, seconds=5)
    assert not jellyfin.extracted.is_set()


@scenario()
async def test_a_start_waits_behind_a_loading_screen_and_asks_for_one_stream_once_the_captions_are_ready(rig, jellyfin):
    await rig.session.start(600.0)
    await until(lambda: len(rig.screens) > 3)
    assert jellyfin.asked == [], "no stream request while Jellyfin reads the track out"
    assert len(jellyfin.prepared) == 1 and jellyfin.prepared[0].endswith("/Videos/m1/m1/Subtitles/2/Stream.srt")
    assert rig.screens[-1][:2] == (1280, 720) and rig.screens[-1][2] > b"\x10", "a picture, and not black"
    assert "loading captions" in panel.panel_text(rig.session) and captions_state(rig.session) == "English (loading)"
    assert rig.session.position_seconds == 600.0 and rig.session._audio_task is None, "nothing moves and nothing sounds"
    jellyfin.extracted.set()
    await until(lambda: jellyfin.showing() == ["2"])
    assert jellyfin.starts() == [600] and len(jellyfin.asked) == 1, "from its proper start, so nobody misses anything"
    screens = len(rig.screens)
    await asyncio.sleep(0.3)
    assert len(rig.screens) == screens and captions_state(rig.session) == "English"


@scenario()
async def test_ten_seeks_during_the_wait_give_one_request_at_the_last_place(rig, jellyfin):
    await rig.session.start(0.0)
    for n in range(1, 11):
        async with rig.session.control_lock:
            await rig.session.seek(n * 100)
    assert jellyfin.asked == []
    jellyfin.extracted.set()
    await until(lambda: jellyfin.open)
    assert jellyfin.starts() == [1000] and len(jellyfin.prepared) == 1


@scenario(ready=True)
async def test_ten_quick_seeks_at_a_slow_jellyfin_give_two_requests_and_one_unanswered(rig, jellyfin):
    await playing(rig, jellyfin)
    jellyfin.hold_streams = asyncio.Event()
    for n in range(1, 11):
        async with rig.session.control_lock:
            await rig.session.seek(1000 + n)
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    assert len(jellyfin.asked) == 2 and jellyfin.most_unanswered == 1, "the playing one, then the one Jellyfin has not answered"
    jellyfin.hold_streams.set()
    await until(lambda: jellyfin.starts()[-1] == 1010 and len(jellyfin.open) == 1)
    assert jellyfin.starts() == [600, 1001, 1010], "the eight in between never reach Jellyfin"
    assert jellyfin.asked[1]["PlaySessionId"] in jellyfin.stopped, "the superseded one is stopped once Jellyfin has it"
    assert jellyfin.most_open <= 2


@scenario(ready=True)
async def test_ten_presses_of_forward_are_one_request(rig, jellyfin):
    await playing(rig, jellyfin)
    await asyncio.gather(*(rig.press("fwd") for _ in range(10)))
    await asyncio.sleep(0.1)
    assert len(jellyfin.asked) == 2 and 895 <= jellyfin.starts()[-1] <= 905


@scenario()
async def test_captions_off_during_the_wait_starts_the_film_at_once_and_nothing_switches_later(rig, jellyfin):
    await rig.session.start(600.0)
    async with rig.session.control_lock:
        await controls.show_subtitle(rig.session, None)
    await until(lambda: jellyfin.open)
    jellyfin.extracted.set()
    await asyncio.sleep(0.3)
    assert jellyfin.showing() == [None] and len(jellyfin.asked) == 1 and jellyfin.starts() == [600]


@scenario(item=film(text_track(), text_track(3, "spa", "Spanish", IsExternal=True)))
async def test_a_ready_track_chosen_during_the_wait_starts_the_film_at_once(rig, jellyfin):
    await rig.session.start(600.0)
    async with rig.session.control_lock:
        await controls.show_subtitle(rig.session, rig.session.item["MediaStreams"][2])
    await until(lambda: jellyfin.showing() == ["3"], seconds=3)
    assert len(jellyfin.asked) == 1 and len(jellyfin.prepared) == 1


@scenario(choice="off")
async def test_captions_turned_on_mid_film_leave_the_picture_playing_until_they_are_ready(rig, jellyfin):
    await playing(rig, jellyfin)
    async with rig.session.control_lock:
        await controls.show_subtitle(rig.session, rig.session.item["MediaStreams"][1])
    assert jellyfin.showing() == [None] and len(jellyfin.asked) == 1 and not rig.session.holding
    assert captions_state(rig.session) == "English (loading)" and "English (loading)" in panel.panel_text(rig.session)
    async with rig.session.control_lock:
        await rig.session.seek(900)
    await until(lambda: jellyfin.starts()[-1] == 900 and jellyfin.showing() == [None])
    rig.session._frames_seen = True
    jellyfin.extracted.set()
    await until(lambda: jellyfin.showing() == ["2"])
    assert 900 < jellyfin.starts()[-1] < 915 and len(jellyfin.asked) == 3 and len(jellyfin.prepared) == 1
    assert captions_state(rig.session) == "English"


@scenario(choice="off")
async def test_captions_turned_off_again_before_they_are_ready_never_switch_on(rig, jellyfin):
    await playing(rig, jellyfin)
    english = rig.session.item["MediaStreams"][1]
    for track in (english, None, english, None):
        async with rig.session.control_lock:
            await controls.show_subtitle(rig.session, track)
    jellyfin.extracted.set()
    await asyncio.sleep(0.5)
    assert jellyfin.showing() == [None] and len(jellyfin.asked) == 1
    assert len(jellyfin.prepared) == 1, "one preparation per film and track"


async def fails_and_plays_without(rig, jellyfin):
    await rig.session.start(600.0)
    await until(lambda: rig.screens or jellyfin.prepared)
    jellyfin.extracted.set()
    await until(lambda: jellyfin.open)
    assert jellyfin.showing() == [None] and jellyfin.starts() == [600]
    assert "English could not be loaded" in panel.panel_text(rig.session)
    assert captions_state(rig.session) == "Off, English could not be loaded"


@scenario()
async def test_a_track_jellyfin_cannot_read_is_left_out_and_the_state_says_so(rig, jellyfin):
    jellyfin.extraction_status = 500
    await fails_and_plays_without(rig, jellyfin)


@scenario()
async def test_a_track_not_ready_in_time_is_left_out_and_the_state_says_so(rig, jellyfin):
    with Patched((caption_prep, "PREPARE_SECONDS", 1.5)):
        await rig.session.start(600.0)
        await until(lambda: jellyfin.open)
    assert jellyfin.showing() == [None] and "English could not be loaded" in panel.panel_text(rig.session)


@scenario(ready=True)
async def test_a_track_already_read_starts_the_film_with_captions_and_no_loading_screen(rig, jellyfin):
    await rig.session.start(600.0)
    await until(lambda: jellyfin.open)
    assert jellyfin.showing() == ["2"] and len(jellyfin.asked) == 1 and rig.screens == [] and not rig.session.holding


@scenario(item=film(text_track(IsExternal=True)))
async def test_an_external_caption_file_is_not_waited_for(rig, jellyfin):
    await rig.session.start(0.0)
    await until(lambda: jellyfin.open)
    assert jellyfin.showing() == ["2"] and jellyfin.prepared == []


@scenario(item=film(text_track(Codec="PGSSUB", IsTextSubtitleStream=False)))
async def test_picture_captions_are_not_waited_for(rig, jellyfin):
    await rig.session.start(0.0)
    await until(lambda: jellyfin.open)
    assert jellyfin.showing() == ["2"] and jellyfin.prepared == []


@scenario()
async def test_stopping_during_the_wait_ends_the_screen_and_the_preparation(rig, jellyfin):
    await rig.session.start(0.0)
    await until(lambda: rig.screens)
    tasks = [rig.session._screen_task, *rig.session.captions._tasks.values()]
    await rig.session.stop(announce=False)
    await asyncio.sleep(0.05)
    assert all(t.done() for t in tasks)
    jellyfin.extracted.set()
    await asyncio.sleep(0.2)
    assert jellyfin.asked == []


@scenario()
async def test_the_next_film_during_the_wait_is_not_touched_by_the_last_ones_captions(rig, jellyfin):
    await rig.session.start(0.0)
    first = list(rig.session.captions._tasks.values())
    async with rig.session.control_lock:
        await rig.session.play_item(film({"Type": "Audio", "Index": 1, "Language": "eng"}, item_id="m2"))
    await asyncio.sleep(0.05)
    assert all(t.done() for t in first)
    jellyfin.extracted.set()
    await asyncio.sleep(0.3)
    assert len(jellyfin.asked) == 1 and jellyfin.showing() == [None] and not rig.session.holding


@scenario()
async def test_a_seek_to_the_end_and_back_during_the_wait_does_not_strand_the_party(rig, jellyfin):
    jellyfin_core.next_episode = lambda *_a, **_k: asyncio.sleep(0, {"Id": "e2", "Name": "next"})
    await rig.session.start(600.0)
    async with rig.session.control_lock:
        await rig.session.seek(7_200.0)
    async with rig.session.control_lock:
        await rig.session.seek(900.0)
    rig.session._frames_seen = True
    jellyfin.extracted.set()
    await until(lambda: jellyfin.showing() == ["2"])
    assert not rig.session.holding


@scenario()
async def test_a_pause_during_the_wait_is_kept_when_the_film_arrives(rig, jellyfin):
    await rig.session.start(600.0)
    rig.session.pause()
    jellyfin.extracted.set()
    await until(lambda: jellyfin.open)
    await asyncio.sleep(0.2)
    assert rig.session.paused and rig.session.position_seconds == 600.0 and jellyfin.starts() == [600]


@contextlib.contextmanager
def real_pump(rig):
    """Both pumps, since a picture waits a few seconds for sound that an idled one never says is missing."""
    with Patched((type(rig.session), "_pump_video", rig.originals[2])), Patched((type(rig.session), "_pump_audio", rig.originals[3])):
        yield


def is_screen(frame):
    return frame[2] > b"\x10"


@scenario(choice="off", ready=True)
async def test_a_slow_start_gets_a_loading_screen_after_a_second_and_a_seek_over_the_film_after_four(rig, jellyfin):
    jellyfin.hold_streams = asyncio.Event()
    with real_pump(rig):
        await rig.session.start(0.0)
        await asyncio.sleep(0.7)
        assert rig.screens == []
        await until(lambda: rig.screens, seconds=1.5)
        jellyfin.hold_streams.set()
        await until(lambda: not is_screen(rig.screens[-1]))
        await asyncio.sleep(0.3)
        jellyfin.hold_streams = asyncio.Event()
        rig.screens.clear()
        async with rig.session.control_lock:
            await rig.session.seek(900)
        await asyncio.sleep(2.5)
        assert rig.screens == [], "an ordinary seek keeps the last film frame up"
        await until(lambda: len(rig.screens) > 3, seconds=3)
        jellyfin.hold_streams.set()
        await until(lambda: not is_screen(rig.screens[-1]))
        shown = len(rig.screens)
        await asyncio.sleep(0.3)
        assert len(rig.screens) == shown, "gone once the film is there"


@scenario(choice="off", ready=True)
async def test_a_paused_still_is_never_replaced_by_the_loading_screen(rig, jellyfin):
    with real_pump(rig), Patched((loading_screen, "FILM_PATIENCE_SECONDS", 0.3)):
        await rig.session.start(0.0)
        await until(lambda: rig.screens)
        rig.session.pause()
        await asyncio.sleep(0.3)
        jellyfin.hold_streams = asyncio.Event()
        rig.screens.clear()
        async with rig.session.control_lock:
            await rig.session.seek(900)
        await asyncio.sleep(1.5)
        assert not any(is_screen(f) for f in rig.screens)
        jellyfin.hold_streams.set()
        await until(lambda: rig.screens)


@scenario(choice="off", ready=True)
async def test_artwork_is_asked_for_once_a_title_and_its_absence_logged_once(rig, jellyfin):
    log = io.StringIO()
    with contextlib.redirect_stderr(log):
        for _ in range(3):
            shown = len(rig.screens)
            await rig.session._publish()
            screen = asyncio.ensure_future(loading_screen.show(rig.session, "Loading"))
            await until(lambda: len(rig.screens) > shown + 2)
            screen.cancel()
    assert jellyfin.images == 2, "the backdrop, then the poster, once between them"
    assert log.getvalue().count("\n") == 1 and "no artwork for 'film'" in log.getvalue(), log.getvalue()


class Undrawable:
    def __init__(self, *_args):
        raise ValueError("cannot draw")


@scenario()
async def test_a_screen_that_cannot_be_drawn_costs_the_picture_and_not_the_bot(rig, jellyfin):
    with Patched((loading_screen, "Screen", Undrawable)):
        await rig.session.start(600.0)
        await asyncio.sleep(0.3)
        assert rig.session.bot._fatal_error is None and rig.session.holding
        jellyfin.extracted.set()
        await until(lambda: jellyfin.showing() == ["2"])


def test_the_bot_runs_without_pillow():
    code = (
        "import sys, asyncio; sys.modules['PIL'] = None; import bot, loading_screen; "
        "assert loading_screen.Image is None; asyncio.run(loading_screen.show(None, 'Loading'))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


async def moving_on(rig, jellyfin):
    """A party well into one film, moving to a next whose captions are not ready: returns inside the quiet second."""
    rig.session.caption_choice = "off"
    rig.session._pick_subtitle()
    await rig.session.start(5_000.0)
    await until(lambda: jellyfin.open)
    rig.session.caption_choice = "eng"

    async def move():
        async with rig.session.control_lock:
            await rig.session.play_item(film(item_id="m2"))

    moving = asyncio.ensure_future(move())
    await asyncio.sleep(0.3)
    return moving


@scenario()
async def test_a_stop_just_after_the_next_film_is_picked_saves_its_own_start_and_draws_nothing(rig, jellyfin):
    reports = []

    async def report(item_id, seconds, **_how):
        reports.append((item_id, round(seconds)))

    with Patched((playback_progress, "report_position", report)):
        moving = await moving_on(rig, jellyfin)
        await rig.session.stop(announce=False)
        await moving
        await asyncio.sleep(1.5)
    assert reports[-1] == ("m2", 0), reports
    assert rig.screens == [] and rig.session._screen_task is None


@scenario()
async def test_a_skip_just_after_the_next_film_is_picked_counts_from_its_start(rig, jellyfin):
    moving = await moving_on(rig, jellyfin)
    rig.session.request_skip(30)
    assert rig.session._pending_skip_target == 30.0 and rig.session.position_seconds == 0.0
    await moving


@scenario()
async def test_the_next_episode_waits_for_a_press_in_progress_and_a_seek_back_wins(rig, jellyfin):
    jellyfin_core.next_episode = lambda *_a, **_k: asyncio.sleep(0, film(item_id="e2"))
    jellyfin.extracted.set()
    await rig.session.start(100.0)
    await until(lambda: jellyfin.open)
    with Patched((jellyfin_core, "JELLYFIN_AUTOPLAY_NEXT", True)):
        async with rig.session.control_lock:
            ending = asyncio.ensure_future(rig.session._handle_finished(locked=False))
            await asyncio.sleep(0.2)
            assert rig.session.item_id == "m1", "nothing moves under a press that is being handled"
            await rig.session.seek(300.0)
        await ending
    assert rig.session.item_id == "m1" and not rig.session.ended_naturally


@scenario()
async def test_a_gateway_timeout_or_a_dropped_connection_is_asked_again(rig, jellyfin):
    jellyfin.extraction_status = [524, None, 502, 503, 504, 200]
    jellyfin.extracted.set()
    with Patched((caption_prep, "RETRY_SECONDS", 0.05)):
        await rig.session.start(600.0)
        await until(lambda: jellyfin.showing() == ["2"])
    assert len(jellyfin.prepared) == 6 and len(jellyfin.asked) == 1


@scenario()
async def test_asking_again_ends_with_the_time_bound_and_a_real_failure_is_not_asked_again(rig, jellyfin):
    jellyfin.extraction_status = 503
    jellyfin.extracted.set()
    with Patched((caption_prep, "RETRY_SECONDS", 0.05)), Patched((caption_prep, "PREPARE_SECONDS", 0.5)):
        await rig.session.start(600.0)
        await until(lambda: jellyfin.showing() == [None])
    assert len(jellyfin.prepared) > 3 and "could not be loaded" in panel.panel_text(rig.session)
    asked, jellyfin.extraction_status = len(jellyfin.prepared), 500
    with Patched((caption_prep, "RETRY_SECONDS", 0.05)):
        async with rig.session.control_lock:
            await controls.show_subtitle(rig.session, rig.session.item["MediaStreams"][1])
        await asyncio.sleep(0.3)
    assert len(jellyfin.prepared) == asked + 1


@scenario()
async def test_direct_play_ends_the_wait(rig, jellyfin):
    await rig.session.start(600.0)
    await until(lambda: rig.screens)
    await rig.session.lift_floor()
    drawn = len(rig.screens)
    await asyncio.sleep(0.5)
    assert not rig.session.holding and len(rig.screens) == drawn and rig.session.position_seconds > 600.4
    jellyfin.extracted.set()
    await asyncio.sleep(0.3)
    assert jellyfin.asked == []
    await rig.session.restore_floor()
    await until(lambda: jellyfin.showing() == ["2"])


@scenario()
async def test_news_about_a_film_the_party_has_left_is_ignored(rig, jellyfin):
    await rig.session.start(600.0)
    applied = []

    async def apply():
        applied.append(rig.session.item_id)

    rig.session._apply_tracks = apply
    await rig.session.captions_settled("m0")
    assert applied == []


@scenario()
async def test_the_call_is_told_nothing_is_playing_during_the_wait(rig, jellyfin):
    await rig.session.start(600.0)
    assert rig.session.sync._sample() == ("c1", False, 600_000)


@scenario()
async def test_the_end_of_the_title_during_the_wait_takes_the_screen_down(rig, jellyfin):
    jellyfin_core.next_episode = lambda *_a, **_k: asyncio.sleep(0, {"Id": "e2", "Name": "next"})
    await rig.session.start(600.0)
    await until(lambda: rig.screens)
    async with rig.session.control_lock:
        await rig.session.seek(7_200.0)
    drawn = len(rig.screens)
    await asyncio.sleep(0.4)
    assert rig.session.waiting_next and not rig.session.holding and len(rig.screens) == drawn
    assert "loading captions" not in panel.panel_text(rig.session)


@scenario()
async def test_a_quality_change_during_the_wait_redraws_the_screen_at_the_new_size(rig, jellyfin):
    await rig.session.start(600.0)
    await until(lambda: rig.screens)
    async with rig.session.control_lock:
        await rig.session.set_quality(quality.PRESETS["low"])
    size = quality.PRESETS["low"].frame_size
    await until(lambda: rig.screens[-1][:2] == size, seconds=2)
    assert rig.screens[-1][3] == pipeline.frame_byte_size(*size), "the picture itself, not only the size it is labelled with"


@scenario(choice="off", ready=True)
async def test_a_request_jellyfin_never_answers_holds_the_next_one_only_for_the_limit(rig, jellyfin):
    with Patched((transcode_feed, "SUPERSEDED_SECONDS", 0.5)):
        await playing(rig, jellyfin)
        jellyfin.hold_streams = asyncio.Event()
        for place in (1_000, 2_000):
            async with rig.session.control_lock:
                await rig.session.seek(place)
            await asyncio.sleep(0.1)
        assert jellyfin.starts() == [600, 1_000]
        await until(lambda: jellyfin.starts() == [600, 1_000, 2_000], seconds=2)


@scenario(choice="off", ready=True)
async def test_waiting_behind_an_earlier_request_does_not_use_up_a_seeks_time(rig, jellyfin):
    real, slow = jellyfin.handler, []

    async def handler(request):
        if slow and request.method == "GET" and request.url.path.endswith("/stream"):
            await asyncio.sleep(1.2)
        return await real(request)

    with real_pump(rig), Patched((jellyfin_core, "TRANSPORT", httpx.MockTransport(handler))), \
            Patched((pipeline, "FIRST_FRAME_SECONDS", 2.0)):
        await rig.session.start(100.0)
        await until(lambda: rig.session.has_picture)
        slow.append(True)
        started = time.monotonic()
        for place in (1_000, 2_000):
            async with rig.session.control_lock:
                await rig.session.seek(place)
            await asyncio.sleep(0.1)
        await until(lambda: rig.session.has_picture, seconds=8)
        assert time.monotonic() - started > 2.0, "the second request did wait longer than its allowance in all"
        assert jellyfin.starts() == [100, 1_000, 2_000] and rig.session._restarts == rig.session._start_retries == 0
        slow.clear()


def test_the_screen_is_the_size_asked_for_and_moves_whatever_the_title():
    for width, height in ((854, 480), (1280, 720), (1920, 1080)):
        for title in ("film", "A very long title " * 12, "\u5343\u3068\u5343\u5c0b\u306e\u795e\u96a0\u3057", "\U000e0000"):
            screen = loading_screen.Screen(width, height, title, "Loading captions")
            first, later = screen.frame(0.0), screen.frame(1.0)
            assert len(first) == len(later) == pipeline.frame_byte_size(width, height) and first != later


def inked_rows(screen, width, height):
    """The top and bottom row of each thing drawn, from the brightness plane."""
    luma = screen.frame(0.0)[: width * height]
    lit = [y for y in range(height) if max(luma[y * width : (y + 1) * width]) > 60]
    starts = [y for y in lit if y - 1 not in lit]
    return [(top, next(y for y in lit if y >= top and y + 1 not in lit)) for top in starts]


def test_the_screen_is_centred_with_the_same_gaps_for_one_title_line_two_or_none():
    gaps = set()
    for title, lines in (("Stalker", 1), ("A very long title " * 4, 2), ("", 0)):
        parts = inked_rows(loading_screen.Screen(1280, 720, title, "Loading captions"), 1280, 720)
        assert len(parts) == lines + 3, "title lines, heading, bar, time"
        assert abs(parts[0][0] - (720 - parts[-1][1])) <= 24, f"{lines} lines: {parts}"
        heading, bar, clock = parts[-3:]
        gaps.add((bar[0] - heading[0], clock[0] - bar[0]))
    assert all(abs(a - c) <= 2 and abs(b - d) <= 2 for a, b in gaps for c, d in gaps), gaps


if __name__ == "__main__":
    run_module_tests(globals())
