#!/usr/bin/env python3
"""A transcode Jellyfin never delivers a picture for, and the ends of a title that must not be held up; run directly: python3 test_first_frame.py."""

import asyncio
import contextlib
import sys
import time

import httpx

import caption_prep
import jellyfin_core
import loading_screen
import panel
import pipeline
import playback_progress
import quality
import transcode_feed
from slimbots.testing import run_module_tests
from test_caption_wait import Stdin, film, playing, real_pump, scenario, text_track, until
from test_resume import Patched

LIMIT = 0.6
PATIENT = 1.5


@contextlib.contextmanager
def limited(rig):
    with real_pump(rig), Patched((pipeline, "FIRST_FRAME_SECONDS", LIMIT)), Patched((pipeline, "SECOND_FRAME_SECONDS", PATIENT)):
        yield


def said(rig):
    return [sent["content"] for sent in rig.session.bot.client.sent]


def play_ids(jellyfin):
    return [q["PlaySessionId"] for q in jellyfin.asked]


async def gave_up(rig, jellyfin, within):
    started = time.monotonic()
    await until(lambda: rig.session.finished, seconds=within)
    await until(lambda: any("could not play" in text for text in said(rig)), seconds=2)
    await asyncio.sleep(0.1)
    return time.monotonic() - started


def assert_told(rig):
    assert said(rig)[-1] == "jellyfin could not play **film**, so the watch party has stopped.", said(rig)
    assert not any("ended" in text or "finished" in text for text in said(rig)), said(rig)


@scenario(choice="off", ready=True)
async def test_a_film_that_never_gives_a_picture_is_tried_twice_and_the_room_is_told(rig, jellyfin):
    jellyfin.silent = lambda _query: True
    reports = []

    async def report(_item_id, seconds, *, finished=False, **_how):
        reports.append((round(seconds), finished))

    rig.session.panel = panel.Panel(rig.session.bot, "c1")
    await rig.session.panel.post(rig.session)
    with limited(rig), Patched((playback_progress, "report_position", report)):
        await rig.session.start(600.0)
        took = await gave_up(rig, jellyfin, within=6)
    assert LIMIT + PATIENT <= took < LIMIT + PATIENT + 2, took
    assert jellyfin.starts() == [600, 600] and set(play_ids(jellyfin)) <= set(jellyfin.stopped), (jellyfin.starts(), jellyfin.stopped)
    assert reports[-1] == (600, False), reports
    assert rig.session.bot.client.edited[-1]["content"] == "film - jellyfin could not play it", rig.session.bot.client.edited
    assert not any("ended" in str(edit) for edit in rig.session.bot.client.edited)
    await rig.session.refresh_panel()
    assert panel.panel_text(rig.session) == "film - jellyfin could not play it"


@scenario(choice="off", ready=True)
async def test_one_stuck_start_is_followed_by_a_picture(rig, jellyfin):
    jellyfin.silent = lambda _query: len(jellyfin.asked) == 1
    with limited(rig):
        await rig.session.start(600.0)
        await until(lambda: rig.session.has_picture, seconds=5)
    assert jellyfin.starts() == [600, 600] and not rig.session.finished and rig.session._hangs == 0
    assert jellyfin.showing() == [None] and said(rig) == []


@scenario(ready=True)
async def test_captions_that_hang_both_tries_are_left_out_of_a_third(rig, jellyfin):
    jellyfin.silent = lambda query: "SubtitleStreamIndex" in query
    with limited(rig):
        await rig.session.start(600.0)
        await until(lambda: rig.session.has_picture, seconds=5)
        await until(lambda: said(rig), seconds=2)
    assert jellyfin.showing() == [None] and len(jellyfin.asked) == 3 and not rig.session.finished
    assert "so it is playing without them" in said(rig)[-1], said(rig)


@scenario(ready=True)
async def test_a_stuck_film_is_given_up_after_a_last_try_without_captions_never_shown(rig, jellyfin):
    jellyfin.silent = lambda _query: True
    with limited(rig):
        await rig.session.start(600.0)
        await gave_up(rig, jellyfin, within=8)
    assert [q.get("SubtitleStreamIndex") for q in jellyfin.asked] == ["2", "2", None]
    assert_told(rig)


@scenario(choice="off", ready=True)
async def test_a_decoder_that_outlives_its_input_is_killed(rig, jellyfin):
    jellyfin.silent = lambda _query: True
    with limited(rig), Patched((Stdin, "close", lambda _self: None)):
        await rig.session.start(600.0)
        await gave_up(rig, jellyfin, within=6)
    assert_told(rig)


async def seek_after_playing(rig, jellyfin, silent, to=3_000.0):
    await rig.session.start(100.0)
    await until(lambda: rig.session.has_picture)
    jellyfin.silent = silent
    async with rig.session.control_lock:
        await rig.session.seek(to)


@scenario(ready=True)
async def test_a_seek_into_a_hang_tries_the_new_place_twice_and_keeps_the_captions(rig, jellyfin):
    with limited(rig):
        await seek_after_playing(rig, jellyfin, lambda _query: True)
        took = await gave_up(rig, jellyfin, within=6)
    assert took < LIMIT + PATIENT + 2, took
    assert jellyfin.starts() == [100, 3_000, 3_000] and [q.get("SubtitleStreamIndex") for q in jellyfin.asked] == ["2"] * 3
    assert set(play_ids(jellyfin)) <= set(jellyfin.stopped)
    assert_told(rig)


@scenario(choice="off", ready=True)
async def test_one_stuck_seek_recovers(rig, jellyfin):
    with limited(rig):
        await seek_after_playing(rig, jellyfin, lambda _query: len(jellyfin.asked) == 2)
        await until(lambda: rig.session.has_picture, seconds=5)
    assert jellyfin.starts() == [100, 3_000, 3_000] and not rig.session.finished and said(rig) == []


@scenario(choice="off", ready=True)
async def test_time_spent_paused_does_not_count(rig, jellyfin):
    with limited(rig):
        await rig.session.start(100.0)
        await until(lambda: rig.session.has_picture)
        rig.session.pause()
        jellyfin.silent = lambda _query: True
        async with rig.session.control_lock:
            await rig.session.seek(3_000.0)
        await asyncio.sleep(3 * LIMIT)
        assert jellyfin.starts() == [100, 3_000] and not rig.session.finished
        rig.session.resume()
        await gave_up(rig, jellyfin, within=6)
    assert jellyfin.starts() == [100, 3_000, 3_000]


@scenario(choice="off", ready=True)
async def test_a_request_that_is_never_answered_does_not_hold_up_the_next_try(rig, jellyfin):
    jellyfin.hold_streams = asyncio.Event()
    with limited(rig):
        await rig.session.start(600.0)
        took = await gave_up(rig, jellyfin, within=6)
    assert took < LIMIT + PATIENT + 2 and jellyfin.starts() == [600, 600], (took, jellyfin.starts())
    assert set(play_ids(jellyfin)) <= set(jellyfin.stopped), jellyfin.stopped
    assert_told(rig)


@scenario()
async def test_reading_the_captions_out_is_not_counted(rig, jellyfin):
    with limited(rig):
        await rig.session.start(600.0)
        await asyncio.sleep(3 * LIMIT)
        assert jellyfin.asked == [] and not rig.session.finished
        jellyfin.extracted.set()
        await until(lambda: rig.session.has_picture, seconds=5)
    assert jellyfin.showing() == ["2"]


@scenario(choice="off", ready=True)
async def test_a_change_jellyfin_gives_no_picture_for_leaves_the_old_one_playing(rig, jellyfin):
    with limited(rig):
        await rig.session.start(100.0)
        await until(lambda: rig.session.has_picture)
        old = rig.session._pipeline
        jellyfin.silent = lambda query: "SubtitleStreamIndex" in query
        async with rig.session.control_lock:
            await rig.session.set_subtitle(2, "English")
        await until(lambda: said(rig), seconds=10)
    assert said(rig) == ["jellyfin could not switch tracks for **film**, so it keeps playing as it was."]
    assert rig.session._pipeline is old and rig.session.has_picture and not rig.session.finished
    assert rig.session.subtitle_stream_index is None and rig.session.subtitle_label is None
    assert [q.get("SubtitleStreamIndex") for q in jellyfin.asked] == [None, "2", "2"]
    assert jellyfin.most_open == 2 and jellyfin.showing() == [None], (jellyfin.most_open, jellyfin.showing())
    assert len(jellyfin.prepared) == 2, "the captions were not read out again before the second try"


def answering_late(jellyfin, seconds, captioned_only=False):
    """Every stream is healthy and only slow to be answered."""
    real = jellyfin.handler

    async def handler(request):
        if request.method == "GET" and request.url.path.endswith("/stream"):
            if not captioned_only or b"SubtitleStreamIndex" in request.url.query:
                await asyncio.sleep(seconds)
        return await real(request)

    return Patched((jellyfin_core, "TRANSPORT", httpx.MockTransport(handler)))


@scenario(choice="off", ready=True)
async def test_a_change_that_is_only_slow_is_made_on_the_second_try(rig, jellyfin):
    with limited(rig):
        await rig.session.start(100.0)
        await until(lambda: rig.session.has_picture)
        with answering_late(jellyfin, 1.5 * LIMIT, captioned_only=True):
            async with rig.session.control_lock:
                await rig.session.set_subtitle(2, "English")
            await until(lambda: rig.session.tracks_shown[1] == 2 and rig.session.has_picture, seconds=10)
    assert said(rig) == [] and jellyfin.showing() == ["2"] and jellyfin.most_open <= 2


@contextlib.contextmanager
def headings():
    seen, real = [], loading_screen.show

    async def show(session, heading):
        seen.append(heading)
        await real(session, heading)

    with Patched((loading_screen, "show", show)):
        yield seen


async def slow_start_plays_with(rig, jellyfin, captions):
    with limited(rig), headings() as seen, answering_late(jellyfin, 1.2), \
            Patched((loading_screen, "PATIENCE_SECONDS", 0.2)), \
            Patched((pipeline, "SECOND_FRAME_SECONDS", 6.0)):  # far above the 1.2 s, so a busy machine cannot miss it
        await rig.session.start(5_400.0)
        await until(lambda: rig.session.has_picture or rig.session.finished, seconds=12)
    assert rig.session.has_picture and jellyfin.showing() == [captions] and said(rig) == [], (jellyfin.showing(), said(rig))
    assert seen[0] == "Loading" and seen[-1] == "Taking longer than usual", seen


@scenario(choice="off", ready=True)
async def test_a_start_that_is_only_slow_plays_on_the_second_try(rig, jellyfin):
    await slow_start_plays_with(rig, jellyfin, None)


@scenario(ready=True)
async def test_a_slow_start_keeps_the_text_captions_and_reads_them_out_again(rig, jellyfin):
    await slow_start_plays_with(rig, jellyfin, "2")
    assert len(jellyfin.prepared) == 2, jellyfin.prepared


@scenario(ready=True, item=film(text_track(Codec="PGSSUB", IsTextSubtitleStream=False)))
async def test_a_slow_start_keeps_the_picture_captions(rig, jellyfin):
    await slow_start_plays_with(rig, jellyfin, "2")
    assert jellyfin.prepared == []


def open_at_each_start(jellyfin, stopping_takes=0.3):
    """How many encodes Jellyfin had running as each stream was asked for, with a stop that takes a while to arrive."""
    real, seen = jellyfin.handler, []

    async def handler(request):
        if request.method == "DELETE":
            await asyncio.sleep(stopping_takes)
        elif request.url.path.endswith("/stream"):
            seen.append(len(jellyfin.open))
        return await real(request)

    return seen, Patched((jellyfin_core, "TRANSPORT", httpx.MockTransport(handler)))


@scenario(choice="off", ready=True)
async def test_a_stuck_encode_is_stopped_before_the_next_is_asked_for(rig, jellyfin):
    jellyfin.silent = lambda _query: True
    seen, traced = open_at_each_start(jellyfin)
    with limited(rig), traced:
        await rig.session.start(600.0)
        await gave_up(rig, jellyfin, within=8)
    assert seen == [0, 0], seen


@scenario(choice="off", ready=True)
async def test_a_stuck_candidate_is_stopped_before_the_next_is_asked_for(rig, jellyfin):
    seen, traced = open_at_each_start(jellyfin)
    with limited(rig), traced:
        await rig.session.start(100.0)
        await until(lambda: rig.session.has_picture)
        jellyfin.silent = lambda query: "SubtitleStreamIndex" in query
        async with rig.session.control_lock:
            await rig.session.set_subtitle(2, "English")
        await until(lambda: said(rig), seconds=10)
    assert seen == [0, 1, 1], seen


@scenario(choice="off", ready=True)
async def test_a_client_that_cannot_be_made_gives_the_slot_back(rig, jellyfin):
    real, failed = httpx.AsyncClient, []

    def client(*args, **kwargs):
        if not failed and getattr(kwargs.get("timeout"), "read", None) == transcode_feed.READ_SECONDS:
            failed.append(True)
            raise OSError(24, "Too many open files")
        return real(*args, **kwargs)

    with limited(rig), Patched((transcode_feed.httpx, "AsyncClient", client)):
        await rig.session.start(600.0)
        await until(lambda: rig.session.has_picture, seconds=5)
    assert failed and not rig.session.finished


class HeaderThenNothing(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"h"
        await asyncio.Event().wait()


@scenario(choice="off", ready=True)
async def test_a_few_bytes_and_then_nothing_is_a_hang_too(rig, jellyfin):
    real = jellyfin.handler
    write = Stdin.write

    async def handler(request):
        answer = await real(request)
        return httpx.Response(200, stream=HeaderThenNothing()) if request.url.path.endswith("/stream") else answer

    def decode(stdin, chunk):
        if chunk != b"h":  # a container header makes no picture
            write(stdin, chunk)

    with limited(rig), Patched((jellyfin_core, "TRANSPORT", httpx.MockTransport(handler))), Patched((Stdin, "write", decode)), \
            Patched((transcode_feed, "STALL_SECONDS", 0.2)):
        await rig.session.start(600.0)
        took = await gave_up(rig, jellyfin, within=8)
    assert LIMIT + PATIENT <= took and jellyfin.starts() == [600, 600], (took, jellyfin.starts())
    assert_told(rig)


@scenario(choice="off", ready=True)
async def test_silence_after_a_picture_is_still_a_drop(rig, jellyfin):
    with limited(rig), Patched((transcode_feed, "STALL_SECONDS", 0.3)):
        await rig.session.start(600.0)
        await until(lambda: len(jellyfin.asked) == 2, seconds=5)


async def second_try_then(rig, jellyfin, act):
    """`act` during the second try of a place gives whatever it asks for two tries of its own."""
    jellyfin.silent = lambda _query: len(jellyfin.asked) <= 3
    with limited(rig):
        await rig.session.start(600.0)
        await until(lambda: len(jellyfin.asked) == 2, seconds=5)
        async with rig.session.control_lock:
            await act(rig.session)
        await until(lambda: rig.session.has_picture or rig.session.finished, seconds=8)
    assert rig.session.has_picture and len(jellyfin.asked) == 4, (len(jellyfin.asked), said(rig))


@scenario(choice="off", ready=True)
async def test_a_seek_during_the_second_try_gets_both_tries_again(rig, jellyfin):
    await second_try_then(rig, jellyfin, lambda session: session.seek(900.0))


@scenario(choice="off", ready=True)
async def test_a_quality_change_during_the_second_try_gets_both_tries_again(rig, jellyfin):
    await second_try_then(rig, jellyfin, lambda session: session.set_quality(quality.PRESETS["low"]))


@scenario(choice="off", ready=True)
async def test_a_hang_that_a_seek_has_overtaken_is_not_counted(rig, jellyfin):
    jellyfin.silent = lambda _query: True
    real = jellyfin.handler

    async def handler(request):
        if request.method == "DELETE":
            await asyncio.sleep(0.5)
        return await real(request)

    with limited(rig), Patched((jellyfin_core, "TRANSPORT", httpx.MockTransport(handler))):
        await rig.session.start(600.0)
        hung = rig.session._pipeline
        await until(lambda: hung.hung, seconds=3)
        await asyncio.sleep(0.2)  # the pump has seen the end, and the stop it waits for is on its way
        async with rig.session.control_lock:
            await rig.session.seek(900.0)
        await asyncio.sleep(0.6)
        assert rig.session._hangs == 0 and not rig.session.finished


@scenario(choice="off")
async def test_a_seek_during_a_read_out_is_not_held_back_by_it_after_a_miss(rig, jellyfin):
    with limited(rig):
        await rig.session.start(100.0)
        await until(lambda: rig.session.has_picture)
        async with rig.session.control_lock:
            await rig.session.set_subtitle(2, "English")
        jellyfin.silent = lambda _query: len(jellyfin.asked) == 2
        async with rig.session.control_lock:
            await rig.session.seek(3_000.0)
        await until(lambda: rig.session.has_picture and len(jellyfin.asked) == 3, seconds=5)
        assert not jellyfin.extracted.is_set() and jellyfin.showing() == [None], jellyfin.showing()
    assert jellyfin.starts() == [100, 3_000, 3_000] and not rig.session.holding


@scenario()
async def test_a_first_read_out_keeps_its_long_wait(rig, jellyfin):
    with limited(rig), Patched((caption_prep, "AGAIN_SECONDS", 0.3)):
        await rig.session.start(600.0)
        await asyncio.sleep(1.0)
        jellyfin.extracted.set()
        await until(lambda: rig.session.has_picture, seconds=5)
    assert jellyfin.showing() == ["2"] and said(rig) == []


@scenario(ready=True)
async def test_a_second_read_out_is_given_less_time(rig, jellyfin):
    jellyfin.silent = lambda _query: len(jellyfin.asked) == 1
    with limited(rig), Patched((caption_prep, "AGAIN_SECONDS", 0.5)):
        await rig.session.start(600.0)
        await until(lambda: jellyfin.asked)
        jellyfin.extracted.clear()
        await until(lambda: rig.session.has_picture, seconds=6)
    assert jellyfin.showing() == [None] and len(jellyfin.prepared) == 2


@scenario(choice="off", ready=True)
async def test_a_second_read_out_at_a_change_is_given_less_time(rig, jellyfin):
    with limited(rig), Patched((caption_prep, "AGAIN_SECONDS", 0.5)):
        await rig.session.start(100.0)
        await until(lambda: rig.session.has_picture)
        jellyfin.silent = lambda query: "SubtitleStreamIndex" in query
        async with rig.session.control_lock:
            await rig.session.set_subtitle(2, "English")
        await until(lambda: len(jellyfin.asked) == 2)
        jellyfin.extracted.clear()
        await until(lambda: said(rig), seconds=8)
    assert len(jellyfin.asked) == 3 and rig.session.has_picture


@scenario(choice="off", ready=True)
async def test_a_stop_that_is_never_answered_holds_the_next_try_only_for_its_limit(rig, jellyfin):
    real = jellyfin.handler

    async def handler(request):
        if request.method == "DELETE":
            await asyncio.Event().wait()
        return await real(request)

    jellyfin.silent = lambda _query: len(jellyfin.asked) == 1
    with limited(rig), Patched((jellyfin_core, "TRANSPORT", httpx.MockTransport(handler))), \
            Patched((transcode_feed, "STOP_SECONDS", 0.4)):
        await rig.session.start(600.0)
        await until(lambda: rig.session.has_picture, seconds=5)


async def limits_of_launches(rig, act):
    seen, real = [], rig.session._launch_pipeline

    async def launch(*args, **kwargs):
        launched = await real(*args, **kwargs)
        seen.append(launched._limit)
        return launched

    rig.session._launch_pipeline = launch
    with limited(rig):
        await act(rig.session)
    return seen


@scenario(ready=True)
async def test_captions_never_shown_get_the_patient_try_after_a_seek_and_in_the_next_title(rig, jellyfin):
    jellyfin.silent = lambda _query: True

    async def act(session):
        await session.start(600.0)
        await until(lambda: len(jellyfin.asked) == 2, seconds=5)
        async with session.control_lock:
            await session.seek(900.0)
        await until(lambda: len(jellyfin.asked) == 4, seconds=8)
        async with session.control_lock:
            await session.play_item(film(item_id="m2"))
        await until(lambda: len(jellyfin.asked) == 6, seconds=8)

    assert await limits_of_launches(rig, act) == [LIMIT, PATIENT] * 3
    assert [q.get("SubtitleStreamIndex") for q in jellyfin.asked] == ["2"] * 6


@scenario()
async def test_a_stop_within_the_quiet_second_starts_nothing(rig, jellyfin):
    starting = asyncio.ensure_future(rig.session.start(600.0))
    await asyncio.sleep(0.3)
    await rig.session.stop(announce=False)
    await starting
    assert rig.session._screen_task is None and jellyfin.asked == [] and not rig.session.holding


@scenario(choice="off", ready=True)
async def test_a_stop_while_the_last_position_is_saved_starts_nothing_for_the_next_film(rig, jellyfin):
    jellyfin.extracted.clear()
    saving, saved = asyncio.Event(), asyncio.Event()

    async def report(item_id, *_args, **_how):
        if item_id == "m1" and not saving.is_set():
            saving.set()
            await saved.wait()

    await playing(rig, jellyfin)
    rig.session.caption_choice = "eng"
    with Patched((playback_progress, "report_position", report)):
        moving = asyncio.ensure_future(rig.session.play_item(film(item_id="m2")))
        await saving.wait()
        await rig.session.stop(announce=False)
        saved.set()
        await moving
    assert rig.session.captions._tasks == {} and jellyfin.prepared == []


@scenario(choice="off", ready=True)
async def test_a_seek_to_the_end_under_the_lock_moves_on_to_the_next_episode(rig, jellyfin):
    jellyfin_core.next_episode = lambda *_a, **_k: asyncio.sleep(0, film(item_id="e2"))
    await playing(rig, jellyfin)
    with Patched((jellyfin_core, "JELLYFIN_AUTOPLAY_NEXT", True)):
        async with asyncio.timeout(5):
            async with rig.session.control_lock:
                await rig.session.seek(7_200.0)
    assert rig.session.item_id == "e2" and not rig.session.ended_naturally


if __name__ == "__main__":
    sys.exit(run_module_tests(globals()))
