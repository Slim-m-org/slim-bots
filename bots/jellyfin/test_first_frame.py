#!/usr/bin/env python3
"""A transcode Jellyfin never delivers a picture for, and the ends of a title that must not be held up; run directly: python3 test_first_frame.py."""

import asyncio
import contextlib
import sys
import time

import jellyfin_core
import panel
import pipeline
import playback_progress
from slimbots.testing import run_module_tests
from test_caption_wait import Stdin, film, playing, real_pump, scenario, until
from test_resume import Patched

LIMIT = 0.6


@contextlib.contextmanager
def limited(rig):
    with real_pump(rig), Patched((pipeline, "FIRST_FRAME_SECONDS", LIMIT)):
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
    assert 2 * LIMIT <= took < 2 * LIMIT + 2, took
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
async def test_captions_that_hang_the_start_are_left_out(rig, jellyfin):
    jellyfin.silent = lambda query: "SubtitleStreamIndex" in query
    with limited(rig):
        await rig.session.start(600.0)
        await until(lambda: rig.session.has_picture, seconds=5)
        await until(lambda: said(rig), seconds=2)
    assert jellyfin.showing() == [None] and len(jellyfin.asked) == 2 and not rig.session.finished
    assert "so it is playing without them" in said(rig)[-1], said(rig)


@scenario(ready=True)
async def test_a_stuck_film_with_captions_is_given_up_after_one_try_without_them(rig, jellyfin):
    jellyfin.silent = lambda _query: True
    with limited(rig):
        await rig.session.start(600.0)
        await gave_up(rig, jellyfin, within=6)
    assert [q.get("SubtitleStreamIndex") for q in jellyfin.asked] == ["2", None]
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
    assert took < 2 * LIMIT + 2, took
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
    assert took < 2 * LIMIT + 2 and jellyfin.starts() == [600, 600], (took, jellyfin.starts())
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
async def test_captions_that_hang_a_change_mid_film_end_with_the_film_playing_without_them(rig, jellyfin):
    with limited(rig):
        await rig.session.start(100.0)
        await until(lambda: rig.session.has_picture)
        jellyfin.silent = lambda query: "SubtitleStreamIndex" in query
        async with rig.session.control_lock:
            await rig.session.set_subtitle(2, "English")
        await until(lambda: said(rig), seconds=10)
        await until(lambda: rig.session.has_picture, seconds=5)
    assert jellyfin.showing() == [None] and not rig.session.finished and rig.session.subtitle_stream_index is None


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
