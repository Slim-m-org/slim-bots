#!/usr/bin/env python3
"""A member's audio and subtitle choice is remembered and applied to their next stream; run directly: python3 test_track_prefs.py."""

import asyncio
import contextlib

import jellyfin_core
import session_registry
import stream_session
import track_prefs
import tracks
from slimbots.testing import human, run_module_tests
from test_bot import asynced, jellyfin, message, movie_for_watch, process
from test_resume import Patched, voice_client
from test_tracks import audio, item_with, sub

TWO_LANGUAGES = (audio(1, "eng", "English", IsDefault=True), audio(2, "jpn", "Japanese"), sub(3, "eng", "English"), sub(4, "spa", "Spanish"))


def title(*streams):
    return {**movie_for_watch(), "MediaStreams": list(streams)}


def second_member_in_the_call():
    client = voice_client()
    jellyfin.bot.voice.member_channels = {"u1": "v1", "u2": "v1"}
    client.respond("GET", "/users/u2", human("u2", "sam", "Sam"))


def stored(user="u1"):
    return asyncio.run(track_prefs.load(jellyfin.bot, user))


async def started(self, start_seconds=0.0):
    return None


async def no_seek(self, seconds):
    self._seek_base = seconds


def watch_title(item):
    found = (
        (jellyfin_core, "watch_search", asynced(lambda query, limit, user_id=None: [item])),
        (jellyfin_core, "fetch_item_for_playback", asynced(lambda item_id, user_id=None: item)),
        (stream_session.WatchSession, "start", started),
        (stream_session.WatchSession, "seek", no_seek),
    )
    return Patched(*found)


@contextlib.contextmanager
def party(item, author="u1", message_id="w1"):
    """Starts `!watch` as `author` and yields the live party; the patches and the registry clear on exit."""
    with watch_title(item):
        asyncio.run(jellyfin.bot.process_message({**message("!watch inception", message_id), "author_id": author}))
        (session,) = session_registry.live_sessions().values()
        yield session


def test_a_member_with_nothing_stored_has_no_choice_and_a_partial_write_keeps_the_rest():
    voice_client()
    assert stored() == (None, None)
    asyncio.run(track_prefs.save(jellyfin.bot, "u1", audio="jpn"))
    asyncio.run(track_prefs.save(jellyfin.bot, "u1", captions="eng"))
    assert stored() == ("jpn", "eng")
    asyncio.run(track_prefs.save(jellyfin.bot, "u1", captions=tracks.OFF))
    assert stored() == ("jpn", tracks.OFF)
    assert stored("u2") == (None, None), "another member's choice is separate"


def test_a_stored_language_the_title_has_is_kept_and_one_it_lacks_is_dropped():
    assert track_prefs.usable(item_with(*TWO_LANGUAGES), "jpn", "spa") == ("jpn", "spa")
    assert track_prefs.usable(item_with(*TWO_LANGUAGES), "ger", "fre") == (None, None)
    assert track_prefs.usable(item_with(audio(1, "eng")), "jpn", tracks.OFF) == (None, tracks.OFF), "off needs no track"
    assert track_prefs.usable(item_with(), None, None) == (None, None)


def test_a_stream_starts_with_the_remembered_audio_and_subtitle_language():
    voice_client()
    asyncio.run(track_prefs.save(jellyfin.bot, "u1", audio="jpn", captions="spa"))
    with party(title(*TWO_LANGUAGES)) as session:
        assert session.audio_stream_index == 2 and session.subtitle_stream_index == 4


def test_a_remembered_language_the_title_lacks_falls_back_to_the_media_default():
    voice_client()
    asyncio.run(track_prefs.save(jellyfin.bot, "u1", audio="ger", captions="fre"))
    with party(title(*TWO_LANGUAGES)) as session:
        assert session.audio_stream_index is None and session.subtitle_stream_index is None
        assert session.audio_choice is None and session.caption_choice is None


def test_remembered_subtitles_off_starts_without_subtitles_even_for_foreign_audio():
    voice_client()
    jellyfin_core.SUBTITLE_LANGUAGE = "eng"
    item = title(audio(1, "jpn", IsDefault=True), sub(2, "eng", "English"))
    try:
        with party(item) as session:
            assert session.subtitle_stream_index == 2, "without a stored choice the preferred language is burned in"
        asyncio.run(track_prefs.save(jellyfin.bot, "u1", captions=tracks.OFF))
        with party(item, message_id="w2") as session:
            assert session.subtitle_stream_index is None
    finally:
        jellyfin_core.SUBTITLE_LANGUAGE = None


def test_another_member_starting_the_stream_does_not_get_my_choice():
    second_member_in_the_call()
    asyncio.run(track_prefs.save(jellyfin.bot, "u1", audio="jpn"))
    with party(title(*TWO_LANGUAGES), author="u2") as session:
        assert session.audio_stream_index is None


def test_an_explicit_audio_and_subs_choice_is_applied_and_then_remembered():
    voice_client()
    with party(title(*TWO_LANGUAGES)) as session:
        process(jellyfin.bot.client, message("!audio japanese", "a1"), message("!subs spanish", "a2"))
        assert (session.audio_stream_index, session.subtitle_stream_index) == (2, 4)
    assert stored() == ("jpn", "spa")
    with party(title(*TWO_LANGUAGES), message_id="w2") as session:
        assert session.audio_stream_index == 2


def test_subs_off_is_remembered_as_off_and_a_later_explicit_choice_wins():
    voice_client()
    with party(title(*TWO_LANGUAGES)) as session:
        process(jellyfin.bot.client, message("!subs off", "s1"))
        assert stored() == (None, tracks.OFF)
        process(jellyfin.bot.client, message("!subs english", "s2"))
        assert session.subtitle_stream_index == 3 and stored() == (None, "eng")


def test_a_manager_changing_the_track_remembers_it_for_the_manager_not_the_starter():
    second_member_in_the_call()
    with party(title(*TWO_LANGUAGES)) as session:
        session.started_by_id = "u2"
        process(jellyfin.bot.client, {**message("!audio japanese", "g1"), "author_id": "u2"})
        assert session.audio_stream_index == 2
    assert stored("u2") == ("jpn", None) and stored("u1") == (None, None)


if __name__ == "__main__":
    run_module_tests(globals())
