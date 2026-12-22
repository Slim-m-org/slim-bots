#!/usr/bin/env python3
"""What the pumps do when the real ffmpeg pipeline dies or ends; a stand-in script plays ffmpeg. Run directly: python3 test_stream_end.py."""

import asyncio
import os
import stat
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

import jellyfin_core
import playback_progress
import quality
import session_registry
import pipeline
import stream_session
from pump_rig import PacedVoiceSession
from slimbots.testing import run_module_tests
from test_bot import jellyfin, movie_for_watch, setup_with_voice, asynced
from test_resume import Patched

WIDTH = HEIGHT = 16
FRAME_BYTES = pipeline.frame_byte_size(WIDTH, HEIGHT)
FRAMES = 5
SOUND_SECONDS = 4

STAND_IN = """#!/bin/sh
audio=/dev/null
for out; do case "$out" in pipe:0|pipe:1) ;; pipe:*) audio=/dev/fd/${out#pipe:};; esac; done
# An audio writer aimed at /dev/null never gets SIGPIPE, so teardown, which ends only this process, would orphan it.
[ "$audio" = /dev/null ] && audio=
# The head of Ubuntu 26.04 grows a pipe to 1 MiB, which would hold all of this sound at once; printf leaves it as ffmpeg does.
sound() { n=0; while [ $n -lt $((192 * SOUND_SECONDS)) ]; do printf %1000s ""; n=$((n + 1)); done > "$audio"; }
case "$STAND_IN_MODE" in
dead) exit 1;;
endless) if [ -n "$audio" ]; then cat /dev/zero > "$audio" & fi; exec cat /dev/zero;;
slowstart) sleep 0.6; if [ -n "$audio" ]; then cat /dev/zero > "$audio" & fi; exec cat /dev/zero;;
stall) head -c $((FRAME_BYTES * FRAMES)) /dev/zero; sleep 2; exit 0;;
lateaudio) if [ -n "$audio" ]; then (sleep 0.6; exec cat /dev/zero > "$audio") & fi; exec cat /dev/zero;;
tail) head -c $((FRAME_BYTES * FRAMES)) /dev/zero; [ -n "$audio" ] && sound; exit 0;;
soundonly) sound; exit 183;;
onepicture) head -c $FRAME_BYTES /dev/zero; exit 0;;
*)
  head -c $((FRAME_BYTES * FRAMES)) /dev/zero
  [ "$STAND_IN_MODE" = clean ] && exit 0
  exit 1;;
esac
"""


def closed_feed(_url, stdin, **_how):
    """The stand-in ffmpeg needs no input, and no Jellyfin answers here."""
    stdin.close()
    return asyncio.ensure_future(asyncio.sleep(0))


class Rig:
    """A real WatchSession whose ffmpeg is a shell stand-in in `mode`; `reports` collects what Jellyfin would be told."""

    def __init__(self, mode, runtime_seconds=7200):
        setup_with_voice()
        self.client = jellyfin.bot.client
        self.reports = []
        script = os.path.join(tempfile.mkdtemp(prefix="slimm-stand-in-"), "ffmpeg")
        with open(script, "w") as handle:
            handle.write(STAND_IN)
        os.chmod(script, os.stat(script).st_mode | stat.S_IXUSR)
        os.environ.update(STAND_IN_MODE=mode, FRAME_BYTES=str(FRAME_BYTES), FRAMES=str(FRAMES), SOUND_SECONDS=str(SOUND_SECONDS))
        self.saved = (pipeline.ffmpeg_binary, playback_progress.report_position, playback_progress.resolve_user_id, jellyfin_core.next_episode)
        self.saved_feed, pipeline.transcode_feed.start = pipeline.transcode_feed.start, closed_feed
        pipeline.ffmpeg_binary = lambda: script
        playback_progress.report_position = asynced(lambda item_id, seconds, *, finished=False, user_id=None: self.reports.append((round(seconds, 1), finished)))
        playback_progress.resolve_user_id = asynced(lambda: "u1")
        jellyfin_core.next_episode = asynced(lambda *a, **k: None)
        self.voice = PacedVoiceSession("c1")
        self.session = stream_session.WatchSession(jellyfin.bot, "c1", "c1", movie_for_watch(runtime_seconds=runtime_seconds), "u1", self.voice)
        self.session.quality = quality.Quality("tiny", WIDTH, HEIGHT, 100_000)
        session_registry.add(self.session)

    def close(self):
        pipeline.ffmpeg_binary, playback_progress.report_position, playback_progress.resolve_user_id, jellyfin_core.next_episode = self.saved
        pipeline.transcode_feed.start = self.saved_feed
        session_registry.clear()

    async def play_until_finished(self, timeout=5.0):
        await self.session._publish()
        await self.session._start_pipeline(0.0)
        deadline = time.monotonic() + timeout
        while not self.session.finished and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.1)

    def said(self):
        return [sent["content"] for sent in self.client.sent]


def run_rig(mode, runtime_seconds=7200):
    rig = Rig(mode, runtime_seconds)
    try:
        asyncio.run(rig.play_until_finished())
    finally:
        rig.close()
    return rig


def test_an_ffmpeg_that_exits_before_producing_anything_ends_the_session():
    rig = run_rig("dead")
    assert rig.session.finished, "session still up after ffmpeg exited"
    assert rig.voice.left
    assert not any(finished for _, finished in rig.reports), rig.reports
    assert not any("finished playing" in text for text in rig.said()), rig.said()


def test_a_transcode_that_dies_before_its_first_frame_is_launched_again_before_the_party_ends():
    rig = Rig("dead")
    real = rig.session._launch_pipeline
    launches = []

    async def counted(start_seconds, **how):
        launches.append(start_seconds)
        return await real(start_seconds, **how)

    rig.session._launch_pipeline = counted
    try:
        asyncio.run(rig.play_until_finished())
    finally:
        rig.close()
    assert len(launches) == 1 + stream_session.START_RETRIES, launches
    assert rig.session.finished


def test_a_transcode_that_recovers_on_the_second_launch_keeps_the_party_alive():
    rig = Rig("endless")
    real = rig.session._launch_pipeline
    launches = []

    async def flaky(start_seconds, **how):
        launches.append(start_seconds)
        os.environ["STAND_IN_MODE"] = "dead" if len(launches) == 1 else "endless"
        return await real(start_seconds, **how)

    rig.session._launch_pipeline = flaky

    async def scenario():
        await rig.session._publish()
        await rig.session._start_pipeline(120.0)
        await asyncio.sleep(1.0)
        alive = not rig.session.finished
        await rig.session._teardown_pipeline()
        return alive

    try:
        assert asyncio.run(scenario()), "one refused transcode ended the party"
    finally:
        rig.close()
    assert launches == [120.0, 120.0]


def play_with_refused_captions(works_without):
    """Turns captions on over a Jellyfin that refuses every burned-in subtitle, as 12.4 does for a file whose picture subtitles the library hides."""
    rig = Rig("endless")
    session = rig.session
    real = session._launch_pipeline
    launches = []

    async def refuses_captions(start_seconds, **how):
        captioned = session.subtitle_stream_index is not None
        launches.append((start_seconds, captioned))
        os.environ["STAND_IN_MODE"] = "endless" if works_without and not captioned else "dead"
        return await real(start_seconds, **how)

    async def scenario():
        await session._publish()
        session.subtitle_label = "English"
        session.subtitle_stream_index = 2
        await session._start_pipeline(75.0)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not session.finished and not session._frames_seen:
            await asyncio.sleep(0.05)
        alive = not session.finished
        await session._teardown_pipeline()
        return alive

    session._launch_pipeline = refuses_captions
    try:
        alive = asyncio.run(scenario())
    finally:
        rig.close()
    return rig, launches, alive


def test_captions_jellyfin_cannot_burn_in_are_dropped_and_the_title_keeps_playing():
    rig, launches, alive = play_with_refused_captions(works_without=True)
    assert alive, "captions that would not start ended the party"
    assert launches == [(75.0, True)] * (1 + stream_session.START_RETRIES) + [(75.0, False)], launches
    assert rig.session.subtitle_stream_index is None and rig.session.subtitle_label is None
    told = [text for text in rig.said() if "English" in text]
    assert len(told) == 1 and "without" in told[0], rig.said()


def test_a_title_that_fails_without_captions_too_still_ends():
    rig, launches, alive = play_with_refused_captions(works_without=False)
    assert not alive
    assert [captioned for _, captioned in launches].count(False) == 1 + stream_session.START_RETRIES, launches
    assert not any("without" in text for text in rig.said()), f"said it plays on when it never did: {rig.said()}"


def test_failed_starts_do_not_pin_the_default_executor():
    rigs = [Rig("dead"), Rig("dead")]

    async def scenario():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=2))
        for rig in rigs:
            await rig.play_until_finished(timeout=2.0)
        return await asyncio.wait_for(asyncio.to_thread(lambda: "ran"), timeout=2.0)

    try:
        assert asyncio.run(scenario()) == "ran"
    finally:
        rigs[0].close()


NO_WAITS = (stream_session, "RESTART_WAITS", (0, 0, 0))


class DroppedRig(Rig):
    """A party at `start` whose transcodes run in `modes` in turn, the last one for every launch after it; `launches` says where each began."""

    def __init__(self, *modes, start=120.0, runtime_seconds=7200):
        super().__init__(modes[0], runtime_seconds)
        self.modes = modes
        self.start = start
        self.launches = []
        self.urls = []
        self.first_chunk_seconds = []
        real = self.session._launch_pipeline
        # No sound stream, so a stand-in that goes silent does not hold its first picture for sound.
        self.session.item["MediaStreams"] = [{"Type": "Video", "RealFrameRate": 30}]

        async def launch(start_seconds, **how):
            os.environ["STAND_IN_MODE"] = self.next_mode()
            self.launches.append(start_seconds)
            return await real(start_seconds, **how)

        def feed(url, stdin, **how):
            self.urls.append(url)
            self.first_chunk_seconds.append(how["first_chunk_seconds"])
            return closed_feed(url, stdin, **how)

        self.session._launch_pipeline = launch
        pipeline.transcode_feed.start = feed

    def next_mode(self):
        return self.modes[min(len(self.launches), len(self.modes) - 1)]

    async def until(self, reached, timeout=8.0):
        deadline = time.monotonic() + timeout
        while not reached() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)

    def play(self, body, *patches):
        """Starts the party, runs `body(session)` and returns what it returns; whatever is still running is torn down."""
        async def scenario():
            await self.session._publish()
            await self.session._start_pipeline(self.start)
            try:
                return await body(self.session)
            finally:
                await self.session._teardown_pipeline()

        try:
            with Patched(NO_WAITS, *patches):
                return asyncio.run(scenario())
        finally:
            self.close()

    def play_out(self, *patches):
        """Plays until the party ends, or for as long as `until` waits."""
        async def body(session):
            await self.until(lambda: session.finished)
            await asyncio.sleep(0.1)

        self.play(body, *patches)


LAST_FRAME = (FRAMES - 1) / 30


def playing_again(rig):
    return lambda: rig.session.finished or (len(rig.launches) > 1 and rig.session.has_picture)


def test_a_transcode_that_dies_midstream_starts_again_from_the_last_picture_with_the_same_tracks():
    rig = DroppedRig("midstream", "endless")
    rig.session.audio_stream_index, rig.session.subtitle_stream_index = 1, 2

    async def body(session):
        await rig.until(playing_again(rig))
        await asyncio.sleep(0.3)
        return session.finished, session.position_seconds

    finished, position = rig.play(body)
    assert not finished, f"a dead transcode ended the party: {rig.said()}"
    assert len(rig.launches) == 2 and abs(rig.launches[1] - rig.start - LAST_FRAME) < 0.001, rig.launches
    assert 120.0 < position < 122.0, position
    assert all("AudioStreamIndex=1" in url and "SubtitleStreamIndex=2" in url for url in rig.urls), rig.urls


def test_a_clean_exit_far_from_the_end_is_a_dropped_stream_that_starts_again():
    rig = DroppedRig("clean", "endless")

    async def body(session):
        await rig.until(playing_again(rig))
        return session.finished

    assert not rig.play(body) and len(rig.launches) == 2, rig.launches
    assert not any(finished for _, finished in rig.reports), rig.reports


def test_a_transcode_that_keeps_dying_ends_the_party_unwatched_where_it_got_to():
    rig = DroppedRig("midstream")
    rig.play_out()
    assert rig.session.finished and rig.voice.left, "the party went on restarting"
    assert len(rig.launches) == 4, rig.launches
    assert any("dropped" in text for text in rig.said()) and not any("finished playing" in text for text in rig.said()), rig.said()
    assert rig.reports[-1] == (round(rig.start + 4 * LAST_FRAME, 1), False), rig.reports


def test_the_waits_between_restarts_grow_and_cover_a_jellyfin_that_is_itself_restarting():
    waits = stream_session.RESTART_WAITS
    assert waits[0] == 0 and list(waits) == sorted(waits) and 20 <= sum(waits) <= 60


def test_steady_playback_earns_the_restarts_back():
    rig = DroppedRig("midstream")

    async def body(session):
        await rig.until(lambda: session.finished or len(rig.launches) > 8)
        return session.finished

    assert not rig.play(body, (stream_session, "STEADY_SECONDS", LAST_FRAME)), rig.launches


def captions_in(rig):
    return ["SubtitleStreamIndex=2" in url for url in rig.urls]


def test_captions_that_were_showing_are_not_given_up_when_a_restart_gets_no_picture():
    rig = DroppedRig("midstream", "dead")
    rig.session.subtitle_stream_index, rig.session.subtitle_label = 2, "English"
    rig.play_out()
    assert rig.session.finished and captions_in(rig) == [True] * 4 + [False], rig.urls
    assert len(rig.said()) == 1 and "dropped" in rig.said()[0], f"a Jellyfin that is gone is not about the captions: {rig.said()}"


def play_captions_refused_after(act):
    """Captions 2 play until `act(session)`; from then on Jellyfin refuses every launch with them and plays one without."""
    rig = DroppedRig("endless")
    session = rig.session
    session.subtitle_stream_index, session.subtitle_label = 2, "English"
    rig.next_mode = lambda: "dead" if rig.launches and session.subtitle_stream_index is not None else "endless"

    async def body(_session):
        await rig.until(lambda: session.has_picture)
        async with session.control_lock:
            await act(session)
        await rig.until(lambda: session.finished or session.has_picture)
        await asyncio.sleep(0.1)
        return session.has_picture and not session.finished

    return rig, rig.play(body)


def test_captions_that_were_showing_are_given_up_when_only_they_are_refused_after_a_seek():
    rig, playing = play_captions_refused_after(lambda session: session.seek(600.0))
    assert playing, f"refused captions ended the party: {rig.said()}"
    assert captions_in(rig) == [True] * (len(rig.urls) - 1) + [False] and len(rig.urls) == 2 + stream_session.START_RETRIES + 3 + 1, rig.urls
    assert rig.launches[1:] == [600.0] * (len(rig.launches) - 1), rig.launches
    assert len(rig.said()) == 1 and "could not show the English subtitles" in rig.said()[0], rig.said()


def test_giving_up_captions_tells_the_apps_where_the_picture_goes_on():
    stated = []

    async def seek_and_listen(session):
        session.sync_changed = lambda *, seeked=False: stated.append((seeked, session.subtitle_stream_index))
        await session.seek(600.0)

    _, playing = play_captions_refused_after(seek_and_listen)
    assert playing and [captions for _, captions in stated].count(None) == 1 and stated[-1] == (True, None), stated


def test_captions_that_were_showing_are_given_up_when_only_they_are_refused_after_a_quality_change():
    rig, playing = play_captions_refused_after(lambda session: session.set_quality(quality.Quality("small", WIDTH, HEIGHT, 90_000)))
    assert playing and rig.session.subtitle_stream_index is None, rig.said()
    assert len(rig.said()) == 1 and "could not show the English subtitles" in rig.said()[0], rig.said()


def test_captions_picked_again_before_the_last_launch_shows_a_picture_are_not_called_impossible():
    rig = DroppedRig("midstream")
    session = rig.session
    session.subtitle_stream_index, session.subtitle_label = 2, "English"
    rig.next_mode = lambda: "midstream" if not rig.launches else "endless" if len(rig.launches) >= 5 else "dead"

    async def body(_session):
        real = session.refresh_panel

        async def pick_again():
            session.refresh_panel = real
            async with session.control_lock:
                await session.set_subtitle(2, "English")

        session.refresh_panel = pick_again
        await rig.until(lambda: session.finished or (len(rig.launches) > 5 and session.has_picture))
        await asyncio.sleep(0.1)
        return session.finished

    assert not rig.play(body) and captions_in(rig)[-2:] == [False, True], rig.urls
    assert rig.said() == [], rig.said()


def test_a_note_about_captions_that_cannot_be_sent_does_not_stop_the_bot():
    failures = []

    async def seek_without_a_channel(session):
        async def refused(*_args, **_kwargs):
            raise RuntimeError("no such channel")

        session.bot.client.send = refused
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: failures.append(context))
        real = session.bot.background

        def watched(coro, **how):
            task = real(coro, **how)
            task.add_done_callback(lambda done: None if done.cancelled() or done.exception() is None else failures.append(done.exception()))
            return task

        session.bot.background = watched
        await session.seek(600.0)

    try:
        _, playing = play_captions_refused_after(seek_without_a_channel)
    finally:
        vars(jellyfin.bot).pop("background", None)
    assert playing and not failures, failures


def test_the_last_launch_without_captions_does_not_wait_minutes_for_a_silent_jellyfin():
    rig = DroppedRig("midstream", "dead")
    rig.session.subtitle_stream_index, rig.session.subtitle_label = 2, "English"
    rig.play_out()
    assert not captions_in(rig)[-1] and rig.first_chunk_seconds[-1] == pipeline.QUICK_FIRST_CHUNK_SECONDS, rig.first_chunk_seconds


def first_data_limits_after(act, *modes):
    """How long each launch may wait for its first data when `act(session)` runs in a stall that nobody has noticed yet, with captions 2 showing."""
    rig = DroppedRig("stall", *modes)
    rig.session.subtitle_stream_index, rig.session.subtitle_label = 2, "English"

    async def body(session):
        await rig.until(lambda: session.has_picture)
        async with session.control_lock:
            assert not session._dropped, "the stall was noticed before the change"
            await act(session)
        await rig.until(lambda: session.finished or session.has_picture)

    rig.play(body)
    return rig.first_chunk_seconds


SHORT_WAIT = pipeline.QUICK_FIRST_CHUNK_SECONDS


def test_a_seek_in_a_stall_nobody_noticed_does_not_wait_minutes_for_a_silent_jellyfin():
    limits = first_data_limits_after(lambda session: session.seek(600.0), "dead")
    assert len(limits) > 1 + stream_session.START_RETRIES and limits == [None] + [SHORT_WAIT] * (len(limits) - 1), limits


def test_a_quality_change_in_a_stall_nobody_noticed_does_not_wait_minutes_for_a_silent_jellyfin():
    limits = first_data_limits_after(lambda session: session.set_quality(quality.Quality("small", WIDTH, HEIGHT, 90_000)), "endless")
    assert limits == [None, SHORT_WAIT], limits


def test_the_next_title_starts_with_all_its_restarts_and_retries():
    for counter, then in (("_restarts", ("midstream", "endless")), ("_start_retries", ("dead", "endless"))):
        rig = DroppedRig("endless", *then)

        async def body(session):
            await rig.until(lambda: session.has_picture)
            setattr(session, counter, 99)
            async with session.control_lock:
                await session.play_item({**session.item, "Id": "e2", "Name": "Episode 2"})
            await rig.until(lambda: session.finished or (len(rig.launches) > 2 and session.has_picture))
            return session.finished

        assert not rig.play(body), f"{counter} used up by one title ended the next one: {rig.said()}"


def test_captions_that_were_never_shown_still_get_the_long_wait_after_a_seek():
    async def seek_with_new_captions(session):
        session.subtitle_stream_index = 4
        await session.seek(600.0)

    assert first_data_limits_after(seek_with_new_captions, "endless") == [None, None]


def test_captions_that_played_in_one_title_get_the_long_wait_again_in_the_next():
    async def next_title(session):
        session.caption_choice = "eng"
        english = {"Type": "Subtitle", "Index": 2, "Language": "eng"}
        await session.play_item({**session.item, "Id": "e2", "Name": "Episode 2", "MediaStreams": [*session.item["MediaStreams"], english]})
        assert session.subtitle_stream_index == 2, "the next title did not start with the same captions"

    assert first_data_limits_after(next_title, "endless") == [None, None]


def test_a_seek_that_ends_after_one_picture_is_not_counted_as_a_restart_that_found_nothing():
    rig = DroppedRig("endless", "onepicture")

    async def body(session):
        await rig.until(lambda: session.has_picture)
        async with session.control_lock:
            await session.seek(600.0)
        await rig.until(lambda: session.finished)

    rig.play(body)
    assert len(rig.launches) == 2 + stream_session.EMPTY_RESTARTS, rig.launches


def test_a_stall_is_time_the_room_did_not_see_so_it_neither_skips_ahead_nor_finishes_the_film():
    rig = DroppedRig("stall", "endless", start=0.0, runtime_seconds=stream_session.END_TOLERANCE_SECONDS + 1.0)

    async def body(session):
        await rig.until(playing_again(rig))
        return session.finished

    assert not rig.play(body), f"a stall near the end finished the film: {rig.said()}"
    assert abs(rig.launches[1] - LAST_FRAME) < 0.001, rig.launches


def test_a_film_that_was_restarted_still_finishes_at_its_real_end():
    rig = DroppedRig("midstream", "clean", start=0.0, runtime_seconds=stream_session.END_TOLERANCE_SECONDS + 1.5 * LAST_FRAME)
    rig.play_out()
    assert len(rig.launches) == 2 and any("finished playing" in text for text in rig.said()), (rig.launches, rig.said())


def play_a_sound_tail(mode, start):
    """A title of SOUND_SECONDS whose picture stops after FRAMES. The end is judged up to 1 s of sound early, which the pipes still hold."""
    rig = DroppedRig(mode, start=start, runtime_seconds=start + SOUND_SECONDS)
    rig.session.item["MediaStreams"].append({"Type": "Audio", "Index": 1})
    rig.play_out((stream_session, "END_TOLERANCE_SECONDS", 1.5))
    return rig


def test_a_title_whose_sound_outlasts_its_picture_ends_once_when_the_sound_does():
    rig = play_a_sound_tail("tail", start=0.0)
    assert rig.launches == [0.0], f"the end of the sound was played again: {rig.launches}"
    assert any("finished playing" in text for text in rig.said()) and rig.reports[-1][1], (rig.said(), rig.reports)


def test_a_seek_past_the_last_picture_plays_the_sound_that_is_left_and_ends():
    rig = play_a_sound_tail("soundonly", start=60.0)
    assert rig.launches == [60.0] and any("finished playing" in text for text in rig.said()), (rig.launches, rig.said())


def test_a_title_shorter_than_its_listed_runtime_ends_after_two_restarts_find_nothing_more():
    rig = DroppedRig("clean", "onepicture")
    rig.play_out((stream_session, "RESTART_WAITS", (0,) * 5))
    assert len(rig.launches) == 3 and any("finished playing" in text for text in rig.said()), (rig.launches, rig.said())


def test_one_restart_cut_off_after_a_picture_is_not_the_end_of_the_film():
    rig = DroppedRig("midstream", "onepicture", "endless")

    async def body(session):
        await rig.until(lambda: session.finished or (len(rig.launches) > 2 and session.has_picture))
        return session.finished

    assert not rig.play(body), rig.said()


def test_a_crash_on_the_very_last_pictures_is_the_end_of_the_film():
    rig = DroppedRig("midstream", start=60.0, runtime_seconds=60.5)
    rig.play_out()
    assert rig.launches == [60.0] and any("finished playing" in text for text in rig.said()), (rig.launches, rig.said())


def test_a_seek_while_a_restart_waits_wins_and_only_one_transcode_runs():
    rig = DroppedRig("midstream", "endless")

    async def body(session):
        await rig.until(lambda: session._dropped)
        async with session.control_lock:
            await session.seek(600.0)
        await asyncio.sleep(0.7)
        return session.finished

    assert not rig.play(body, (stream_session, "RESTART_WAITS", (0.4,)))
    assert rig.launches == [120.0, 600.0], rig.launches


class EpisodeRig(DroppedRig):
    """A party on an episode that has a next one, with autoplay off, so the call stays and waits for a press at the end."""

    def __init__(self, *modes):
        super().__init__(*modes)
        jellyfin_core.next_episode = asynced(lambda *a, **k: {"Id": "e2", "Name": "Episode 2"})

    def rests_after_the_end(self, act, *patches):
        """Runs `act(session)`, which ends the episode, waits longer than a restart would and checks that nothing came back."""
        async def body(session):
            await act(session)
            assert session.waiting_next is not None and session.position_seconds == session.duration_seconds
            launches = len(self.launches)
            await self.until(lambda: len(self.launches) > launches, timeout=2.5)
            session._cancel_next_timer()
            return session.waiting_next is not None, session.position_seconds, len(self.launches) - launches

        rested = self.play(body, *patches)
        assert rested == (True, 7200.0, 0), f"the finished episode came back: {rested}"
        assert len(self.said()) == 1 and "next up" in self.said()[0], self.said()


async def seek_to_the_end(session):
    async with session.control_lock:
        await session.seek(session.duration_seconds)


def test_an_episode_that_ended_while_a_restart_waited_does_not_come_back():
    rig = EpisodeRig("midstream", "endless")

    async def act(session):
        await rig.until(lambda: session._dropped)
        await seek_to_the_end(session)

    rig.rests_after_the_end(act, (stream_session, "RESTART_WAITS", (0.4,)))


def test_an_episode_that_ended_in_a_stall_nobody_noticed_does_not_come_back():
    rig = EpisodeRig("stall", "endless")

    async def act(session):
        await rig.until(lambda: session.position_seconds > rig.start + 2 * LAST_FRAME)
        assert not session._dropped, "the stall was noticed before the end"
        await seek_to_the_end(session)

    rig.rests_after_the_end(act)


def ends_under_the_lock_before_a_retry(captions, retries_used):
    """A start that failed waits for the control lock to try again; whoever holds the lock ends the episode first."""
    rig = EpisodeRig("dead", "endless")

    async def act(session):
        session._start_retries = retries_used
        if captions:
            session.subtitle_stream_index, session.subtitle_label = 2, "English"
        async with session.control_lock:
            await rig.until(lambda: session._dropped)
            await session.seek(session.duration_seconds)

    rig.rests_after_the_end(act)


def test_an_episode_that_ended_before_a_failed_start_was_tried_again_does_not_come_back():
    ends_under_the_lock_before_a_retry(captions=False, retries_used=0)


def test_an_episode_that_ended_before_its_captions_were_given_up_does_not_come_back():
    ends_under_the_lock_before_a_retry(captions=True, retries_used=stream_session.START_RETRIES)


def test_an_episode_that_ended_before_a_track_change_was_ready_does_not_come_back():
    rig = EpisodeRig("endless")

    async def act(session):
        await rig.until(lambda: session.has_picture)
        async with session.control_lock:
            await session.set_audio(3)
        await rig.until(lambda: len(rig.launches) > 1)
        await seek_to_the_end(session)
        first = session._pipeline
        await asyncio.sleep(0.5)
        assert session._pipeline is first, "the track change took over after the end"

    rig.rests_after_the_end(act)


def test_a_seek_back_into_an_ended_episode_goes_on_with_it_and_survives_a_drop():
    rig = EpisodeRig("endless", "midstream", "endless")

    async def body(session):
        await rig.until(lambda: session.has_picture)
        await seek_to_the_end(session)
        async with session.control_lock:
            await session.seek(600.0)
            session.resume()
        await rig.until(lambda: len(rig.launches) > 2 and session.has_picture)
        await asyncio.sleep(0.5)
        return session.finished, session.waiting_next, session.ended_naturally

    with Patched((jellyfin_core, "JELLYFIN_NEXT_WAIT_SECONDS", 0.4)):
        assert rig.play(body) == (False, None, False), rig.said()
    assert len(rig.launches) == 3 and abs(rig.launches[2] - 600.0 - LAST_FRAME) < 0.001, rig.launches


def test_a_seek_back_wins_over_an_end_that_is_still_being_worked_out():
    for title, slow in ((EpisodeRig, "next_episode"), (EpisodeRig, "report_position"), (DroppedRig, "next_episode")):
        rig = title("endless")
        module = jellyfin_core if slow == "next_episode" else playback_progress
        real = getattr(module, slow)

        async def late(*args, **how):
            await asyncio.sleep(0.4)
            return await real(*args, **how)

        async def body(session):
            await rig.until(lambda: session.has_picture)
            setattr(module, slow, late)
            ending = asyncio.ensure_future(session._handle_finished())
            await asyncio.sleep(0.1)
            await session.seek(600.0)
            await ending
            return session.finished, session.waiting_next, session.paused

        assert rig.play(body) == (False, None, False), (title.__name__, slow, rig.said())


def test_a_seek_back_wins_when_the_next_episode_is_found_while_it_launches():
    for autoplay in (False, True):
        rig = EpisodeRig("endless")
        found = asyncio.Event()

        async def next_episode(*_args, **_how):
            await found.wait()
            return {"Id": "e2", "Name": "Episode 2"}

        async def body(session):
            await rig.until(lambda: session.has_picture)
            launch = session._launch_pipeline

            async def launch_while_it_is_found(start_seconds, **how):
                found.set()
                await asyncio.sleep(0.2)
                return await launch(start_seconds, **how)

            session._launch_pipeline = launch_while_it_is_found
            jellyfin_core.next_episode = next_episode
            ending = asyncio.ensure_future(session._handle_finished())
            await asyncio.sleep(0.05)
            async with session.control_lock:
                await session.seek(600.0)
            await ending
            return session.title, session.finished, session.waiting_next, session.paused

        played = rig.play(body, (jellyfin_core, "JELLYFIN_AUTOPLAY_NEXT", autoplay))
        assert played == ("Inception", False, None, False) and rig.launches == [120.0, 600.0], (autoplay, played, rig.launches)
        assert not rig.said(), (autoplay, rig.said())


def test_an_episode_still_ends_when_the_seek_back_into_it_cannot_start():
    rig = EpisodeRig("endless")

    async def body(session):
        await rig.until(lambda: session.has_picture)

        async def refused(_start_seconds, **_how):
            await asyncio.sleep(0.2)
            raise pipeline.StreamError("no ffmpeg")

        session._launch_pipeline = refused
        seeking = asyncio.ensure_future(session.seek(600.0))
        await asyncio.sleep(0.05)
        await session._handle_finished()
        session._cancel_next_timer()
        assert isinstance((await asyncio.gather(seeking, return_exceptions=True))[0], pipeline.StreamError)
        return session.waiting_next is not None, session.paused

    assert rig.play(body) == (True, True), rig.said()


def test_a_party_that_empties_during_a_seek_back_does_not_wait_for_the_next_episode():
    rig = EpisodeRig("endless")

    async def body(session):
        await rig.until(lambda: session.has_picture)
        launch = session._launch_pipeline

        async def slow(start_seconds, **how):
            await asyncio.sleep(0.2)
            return await launch(start_seconds, **how)

        session._launch_pipeline = slow
        seeking = asyncio.ensure_future(session.seek(600.0))
        await asyncio.sleep(0.05)
        ending = asyncio.ensure_future(session._handle_finished())
        await asyncio.sleep(0.05)
        await session.stop(reason="the call is empty")
        await asyncio.gather(seeking, ending)
        return session.waiting_next, session._next_timer, session._pipeline

    assert rig.play(body) == (None, None, None), rig.said()
    assert not any("next up" in text for text in rig.said()), rig.said()


def test_a_film_that_ends_while_a_seek_launches_still_counts_as_watched():
    rig = DroppedRig("endless")

    async def body(session):
        await rig.until(lambda: session.has_picture)
        close, launch = session._pipeline.close, session._launch_pipeline

        async def slow_launch(start_seconds, **how):
            launched = await launch(start_seconds, **how)
            await asyncio.sleep(0.2)
            return launched

        async def slow_close(background):
            await close(background)
            await asyncio.sleep(0.4)

        session._pipeline.close, session._launch_pipeline = slow_close, slow_launch
        seeking = asyncio.ensure_future(session.seek(600.0))
        await rig.until(lambda: len(rig.launches) > 1)
        await session._handle_finished()
        assert seeking.done(), "the seek was not over before the end was reported"
        return session.finished, session._pipeline

    assert rig.play(body) == (True, None), rig.said()
    assert rig.reports and rig.reports[-1][1], f"the film was reported as not watched: {rig.reports}"


class OutageRig(DroppedRig):
    """A party with audio 1 and captions 2, in `first` mode until `away` is called; Jellyfin then refuses every launch until its time is up."""

    WAITS = (stream_session, "RESTART_WAITS", (0, 0.3, 0.4, 0.5))

    def __init__(self, first):
        super().__init__(first)
        self.back_at = time.monotonic() + 3600
        self.session.audio_stream_index, self.session.subtitle_stream_index, self.session.subtitle_label = 1, 2, "English"
        self.session.caption_choice = "eng"
        self.session.item["MediaStreams"].append({"Type": "Subtitle", "Index": 2, "Language": "eng"})

    def next_mode(self):
        if not self.launches:
            return self.modes[0]
        return "endless" if time.monotonic() >= self.back_at else "dead"

    def plays_on_after(self, act):
        """Whether the party has a picture again after `act(session)` during an outage of 0.6 seconds."""
        async def body(session):
            await self.until(lambda: session.has_picture)
            if self.modes[0] == "midstream":
                await self.until(lambda: session._dropped and len(self.launches) > 1)
            self.back_at = time.monotonic() + 0.6
            async with session.control_lock:
                await act(session)
            await self.until(lambda: session.finished or (time.monotonic() > self.back_at and session.has_picture))
            return session.has_picture and not session.finished

        return self.play(body, self.WAITS)


def assert_captions_kept(rig):
    assert (rig.session.subtitle_stream_index, rig.session.subtitle_label) == (2, "English"), rig.said()
    assert all("SubtitleStreamIndex=2" in url for url in rig.urls) and not rig.said(), (rig.urls, rig.said())


def test_a_seek_while_jellyfin_is_away_waits_for_it_and_keeps_the_captions():
    rig = OutageRig("midstream")
    assert rig.plays_on_after(lambda session: session.seek(600.0)), rig.said()
    assert rig.launches[-1] == 600.0 and len(rig.launches) <= 7, rig.launches
    assert_captions_kept(rig)


def test_a_seek_made_before_anyone_saw_jellyfin_go_away_waits_for_it_too():
    rig = OutageRig("endless")
    assert rig.plays_on_after(lambda session: session.seek(600.0)), rig.said()
    assert set(rig.launches) == {120.0, 600.0}, rig.launches
    assert_captions_kept(rig)


def test_a_quality_change_while_jellyfin_is_away_waits_for_it_and_keeps_the_captions():
    rig = OutageRig("midstream")
    assert rig.plays_on_after(lambda session: session.set_quality(quality.Quality("small", WIDTH, HEIGHT, 90_000))), rig.said()
    assert_captions_kept(rig)


def test_an_audio_track_picked_while_jellyfin_is_away_plays_once_it_is_back():
    rig = OutageRig("midstream")
    assert rig.plays_on_after(lambda session: session.set_audio(3)), rig.said()
    assert "AudioStreamIndex=3" in rig.urls[-1] and not rig.said(), (rig.urls, rig.said())


def test_picking_the_audio_that_already_plays_does_not_cost_the_captions_when_jellyfin_goes_away():
    rig = OutageRig("endless")
    rig.session.audio_stream_index = None
    rig.session.item["MediaStreams"].append({"Type": "Audio", "Index": 1, "IsDefault": True, "Language": "jpn"})

    async def pick_then_seek(session):
        await session.set_audio(1)
        assert len(rig.launches) == 1, "the track that already plays was started again"
        await session.seek(600.0)

    assert rig.plays_on_after(pick_then_seek), rig.said()
    assert_captions_kept(rig)


async def captions_off(session):
    await session.set_subtitle(None, None)


async def another_audio(session):
    await session.set_audio(3)


async def new_captions(session):
    await session.set_subtitle(4, "French")


def then_seek(pick):
    async def act(session):
        await pick(session)
        await session.seek(600.0)

    return act


def test_a_track_change_made_before_anyone_saw_jellyfin_go_away_does_not_end_the_party():
    for pick, audio, captions in ((captions_off, 1, (None,)), (another_audio, 3, (2,)), (new_captions, 1, (4, None))):
        for act in (pick, then_seek(pick)):
            rig = OutageRig("endless")
            assert rig.plays_on_after(act), (pick.__name__, rig.launches, rig.said())
            assert rig.session.audio_stream_index == audio and rig.session.subtitle_stream_index in captions, (pick.__name__, rig.said())
            assert pick is new_captions or not rig.said(), (pick.__name__, rig.said())


def test_starts_without_captions_do_not_wait_minutes_once_the_title_has_played():
    rig = DroppedRig("endless")
    rig.session.subtitle_stream_index = 2

    async def body(session):
        await rig.until(lambda: session.has_picture)
        session.pause()
        await captions_off(session)

    rig.play(body)
    assert rig.first_chunk_seconds == [None, pipeline.QUICK_FIRST_CHUNK_SECONDS], rig.first_chunk_seconds


def test_captions_shown_earlier_in_the_title_are_kept_when_jellyfin_goes_away_after_they_come_back():
    rig = OutageRig("endless")
    rig.next_mode = lambda: "endless" if len(rig.launches) < 2 or time.monotonic() >= rig.back_at else "dead"

    async def body(session):
        await rig.until(lambda: session.has_picture)
        session.pause()  # so a track change is an ordinary start, not one that runs beside the old picture
        await captions_off(session)
        session.resume()
        await rig.until(lambda: session.has_picture)
        rig.back_at = time.monotonic() + 0.6
        async with session.control_lock:
            await then_seek(lambda _session: session.set_subtitle(2, "English"))(session)
        await rig.until(lambda: session.finished or (time.monotonic() > rig.back_at and session.has_picture))
        return session.has_picture and not session.finished

    assert rig.play(body, rig.WAITS), rig.said()
    assert (rig.session.subtitle_stream_index, rig.session.subtitle_label) == (2, "English") and not rig.said(), rig.said()
    assert captions_in(rig)[:2] == [True, False] and all(captions_in(rig)[2:]), rig.urls
    assert rig.first_chunk_seconds == [None] + [SHORT_WAIT] * (len(rig.urls) - 1), rig.first_chunk_seconds


def test_captions_that_were_given_up_do_not_use_up_the_restarts_when_picked_again():
    rig = DroppedRig("endless")
    rig.session.subtitle_stream_index, rig.session.subtitle_label = 2, "English"
    rig.next_mode = lambda: "dead" if rig.launches and rig.session.subtitle_stream_index is not None else "endless"

    async def body(session):
        def plays_without():
            return session.finished or (session.has_picture and session.subtitle_stream_index is None)

        await rig.until(lambda: session.has_picture)
        async with session.control_lock:
            await session.seek(600.0)
        await rig.until(plays_without)
        session._restarts = 0  # as after a minute of steady playback
        before = len(rig.urls)
        session.pause()
        async with session.control_lock:
            await session.set_subtitle(2, "English")
            session.resume()
        await rig.until(plays_without)
        return session.finished, captions_in(rig)[before:]

    assert rig.play(body) == (False, [True] * (1 + stream_session.START_RETRIES) + [False]), rig.said()


def test_a_track_change_over_a_jellyfin_that_never_comes_back_still_ends_the_party():
    for pick, last_ones_without in ((captions_off, 0), (another_audio, 1)):
        rig = OutageRig("endless")

        async def body(session):
            await rig.until(lambda: session.has_picture)
            async with session.control_lock:
                await then_seek(pick)(session)
            await rig.until(lambda: session.finished and rig.said())
            return session.finished

        assert rig.play(body, rig.WAITS), f"{pick.__name__}: the party went on restarting"
        assert rig.launches.count(600.0) == 1 + stream_session.START_RETRIES + len(rig.WAITS[2]) + last_ones_without, (pick.__name__, rig.launches)
        assert any("dropped" in text for text in rig.said()) and rig.reports[-1] == (600.0, False), (rig.said(), rig.reports)


def test_seeks_while_jellyfin_stays_away_do_not_add_restarts():
    rig = OutageRig("midstream")

    async def body(session):
        for place in (600.0, 700.0, 800.0):
            await rig.until(lambda: session._dropped)
            async with session.control_lock:
                await session.seek(place)
        await rig.until(lambda: session.finished and rig.said())
        return session.finished

    assert rig.play(body, rig.WAITS), "the party went on restarting"
    assert len(rig.launches) <= 1 + 3 + len(rig.WAITS[2]) + 1 and captions_in(rig).count(False) <= 1, rig.launches
    assert not any("without" in text for text in rig.said()) and not rig.reports[-1][1], (rig.said(), rig.reports)


def test_new_captions_jellyfin_refuses_are_given_up_once_the_restarts_are_spent():
    rig = OutageRig("midstream")
    rig.next_mode = lambda: "midstream" if not rig.launches else "dead" if len(rig.launches) == 1 or rig.session.subtitle_stream_index == 4 else "endless"

    async def body(session):
        await rig.until(lambda: session._dropped and len(rig.launches) > 1)
        async with session.control_lock:
            await session.set_subtitle(4, "French")
        await rig.until(lambda: session.finished or session.has_picture)
        return session.finished

    assert not rig.play(body, rig.WAITS), rig.said()
    assert rig.session.subtitle_stream_index is None and any("French" in text for text in rig.said()), rig.said()


def test_the_place_holds_still_while_a_restart_waits():
    rig = DroppedRig("midstream", "endless")

    async def body(session):
        await rig.until(lambda: session._dropped)
        await asyncio.sleep(0.5)
        return session.position_seconds

    assert abs(rig.play(body, (stream_session, "RESTART_WAITS", (5,))) - rig.start - LAST_FRAME) < 0.001


def test_a_stream_that_dies_while_paused_comes_back_paused_on_the_same_picture():
    rig = DroppedRig("stall", "endless")

    async def body(session):
        await asyncio.sleep(0.6)
        session.pause()
        await rig.until(lambda: len(rig.launches) > 1)
        before = session._video_source.frame_count
        await asyncio.sleep(0.6)
        return session.paused, session.position_seconds, session._video_source.frame_count - before

    paused, position, stills = rig.play(body)
    assert paused and abs(position - rig.start - LAST_FRAME) < 0.001 and 1 <= stills <= 3, (paused, position, stills)


def test_a_stop_while_a_restart_waits_is_final():
    rig = DroppedRig("midstream", "endless")

    async def body(session):
        await rig.until(lambda: session._dropped)
        async with session.control_lock:
            await session.stop()
        await asyncio.sleep(0.6)

    rig.play(body, (stream_session, "RESTART_WAITS", (0.4,)))
    assert len(rig.launches) == 1 and rig.reports[-1] == (round(rig.start + LAST_FRAME, 1), False), (rig.launches, rig.reports)


def test_a_party_that_empties_while_a_restart_launches_leaves_no_transcode_running():
    rig = DroppedRig("midstream", "endless")
    launched = []

    async def body(session):
        real = session._launch_pipeline

        async def slow(start_seconds, **how):
            launched.append(await real(start_seconds, **how))
            await asyncio.sleep(0.2)
            return launched[-1]

        session._launch_pipeline = slow
        await rig.until(lambda: launched)
        await session.stop(reason="the call is empty")
        await rig.until(lambda: launched[0].process.returncode is not None, timeout=2.0)
        return session._pipeline, launched[0].process.returncode

    running, code = rig.play(body)
    assert running is None and code is not None, "the restart outlived the party"


def test_a_party_that_empties_while_the_old_transcode_closes_leaves_no_transcode_running():
    async def seek(rig, session):
        async with session.control_lock:
            await session.seek(600.0)

    async def track_change(rig, session):
        async with session.control_lock:
            await session.set_audio(3)
        await rig.until(lambda: session.voice_session.left)

    async def restart(rig, session):
        await rig.until(lambda: session.voice_session.left)

    for act, first in ((seek, "endless"), (track_change, "endless"), (restart, "stall")):
        rig = DroppedRig(first, "endless")
        launched = []

        async def body(session):
            await rig.until(lambda: session.has_picture)
            launch, close = session._launch_pipeline, session._pipeline.close

            async def kept(start_seconds, **how):
                launched.append(await launch(start_seconds, **how))
                return launched[-1]

            async def emptied_meanwhile(background):
                stopping = asyncio.ensure_future(session.stop(reason="the call is empty"))
                await rig.until(lambda: session.voice_session.left)
                await close(background)
                await stopping

            session._launch_pipeline, session._pipeline.close = kept, emptied_meanwhile
            await act(rig, session)
            await rig.until(lambda: launched[0].process.returncode is not None, timeout=2.0)
            return session.voice_session.left, session._pipeline, launched[0].process.returncode is not None

        left, running, ended = rig.play(body)
        assert left and running is None and ended, f"{act.__name__}: the new transcode outlived the party"


def test_a_clean_exit_at_the_end_of_the_title_still_finishes_it():
    rig = run_rig("clean", runtime_seconds=3)
    assert any(finished for _, finished in rig.reports), rig.reports
    assert any("finished playing" in text for text in rig.said()), rig.said()


def test_a_title_with_no_audio_stream_keeps_playing_its_video():
    rig = Rig("endless")
    rig.session.item["MediaStreams"] = [{"Type": "Video", "RealFrameRate": 30}]

    async def scenario():
        await rig.session._publish()
        await rig.session._start_pipeline(0.0)
        await asyncio.sleep(0.5)
        alive = not rig.session.finished
        frames = rig.session._video_source.frame_count
        await rig.session._teardown_pipeline()
        return alive, frames

    try:
        alive, frames = asyncio.run(scenario())
        assert alive and frames > 0, (alive, frames)
    finally:
        rig.close()


def test_one_ffmpeg_reads_the_transcode_for_both_tracks():
    saved, pipeline.ffmpeg_binary = pipeline.ffmpeg_binary, lambda: "ffmpeg"
    try:
        args = pipeline.build_args(width=16, height=16, fps=30, audio_fd=7)
        video_only = pipeline.build_args(width=16, height=16, fps=30)
    finally:
        pipeline.ffmpeg_binary = saved
    assert args.count("-i") == 1 and args[args.index("-i") + 1] == "pipe:0", "the transcode comes in on stdin, not by address"
    assert args[-1] == "pipe:7" and "pipe:1" in args
    assert "pipe:7" not in video_only


def test_a_seek_and_a_stop_reap_an_ffmpeg_that_still_has_output_queued():
    rig = Rig("endless")

    async def scenario():
        await rig.session._publish()
        await rig.session._start_pipeline(0.0)
        await asyncio.sleep(0.5)
        old = (rig.session._pipeline.process,)
        await asyncio.wait_for(rig.session.seek(60.0), timeout=5)
        await asyncio.sleep(0.5)
        await asyncio.wait_for(rig.session.stop(), timeout=5)
        return old

    try:
        old = asyncio.run(scenario())
        assert all(process.returncode is not None for process in old), "a seek left the old ffmpeg running"
        assert rig.voice.left, "stop never got as far as leaving the call"
    finally:
        rig.close()


def capture_times(mode, seconds=1.5):
    """When the first video frame and audio chunk went out, and how many frames went out in the first 300 ms."""
    rig = Rig(mode)
    video, audio = [], []

    async def scenario():
        await rig.session._publish()
        real_video, real_audio = rig.session._video_source, rig.session._audio_source
        rig.session._video_source.capture_frame = lambda *a, **k: (video.append(time.monotonic()), real_video.frame_count)
        original_audio = real_audio.capture_frame

        async def timed_audio(*a, **k):
            audio.append(time.monotonic())
            await original_audio(*a, **k)

        real_audio.capture_frame = timed_audio
        await rig.session._start_pipeline(0.0)
        await asyncio.sleep(seconds)
        await rig.session._teardown_pipeline()

    try:
        asyncio.run(scenario())
    finally:
        rig.close()
    burst = sum(1 for t in video if t - video[0] < 0.3)
    return video[0], audio[0], burst


def test_a_slow_transcode_start_does_not_fast_forward_the_first_frames():
    _, _, burst = capture_times("slowstart")
    assert burst <= 0.3 * jellyfin_core.JELLYFIN_STREAM_FPS + 2, f"{burst} frames in the first 300 ms"


def test_picture_waits_for_sound_that_arrives_later():
    first_video, first_audio, _ = capture_times("lateaudio")
    assert abs(first_video - first_audio) < 0.1, f"picture started {first_audio - first_video:.2f}s before the sound"


if __name__ == "__main__":
    run_module_tests(globals())
