#!/usr/bin/env python3
"""What the call's player lists for a title; run directly: python3 test_player_state.py."""

from types import SimpleNamespace

import controls
import player_state
import quality
import tracks
from slimbots.testing import run_module_tests


def sub(index, language, title=None, codec="subrip", **more):
    return {"Type": "Subtitle", "Index": index, "Language": language, "Title": title, "Codec": codec, **more}


def audio(index, language, title=None, **more):
    return {"Type": "Audio", "Index": index, "Language": language, "Title": title, **more}


# The tracks of a real 4K disc copy, in file order.
FILM = {"Id": "m1", "MediaStreams": [
    audio(1, "eng", "Dolby Digital Plus + Dolby Atmos", IsDefault=True),
    sub(2, "eng", "English [SRT]"), sub(3, "eng", None, "PGSSUB"), sub(4, "eng", "SDH", "PGSSUB", IsHearingImpaired=True),
    sub(5, "chi", "Simplified"), sub(6, "dut", None, "PGSSUB"), sub(7, "fre", None, "PGSSUB"), sub(8, "ger"), sub(9, "jpn"),
    sub(10, "spa", "Latin American", "PGSSUB"),
]}


def party(item, *, subtitle=None, heard=None, duration=7200.0):
    return SimpleNamespace(
        item=item, tracks_shown=(heard, subtitle), audio_stream_index=heard, subtitle_stream_index=subtitle,
        quality=quality.PRESETS["high"], duration_seconds=duration,
        captions=SimpleNamespace(failed_name=lambda: None, preparing=lambda: False),
    )


def choice(session, control_id):
    return next((c for c in player_state.player(session)["choices"] if c["control_id"] == control_id), None)


def test_every_caption_track_of_a_film_is_offered_by_a_name_a_person_would_use():
    captions = choice(party(FILM, subtitle=5), "jf-captions")
    assert [o["label"] for o in captions["options"]] == [
        "Off", "English", "English (picture)", "English (SDH)", "Chinese (Simplified)", "Dutch", "French", "German", "Japanese",
        "Spanish (Latin American)",
    ]
    assert captions["selected_id"] == "s5" and captions["options"][0]["id"] == "off"
    assert choice(party(FILM), "jf-captions")["selected_id"] == "off"


def test_tracks_that_would_read_alike_are_told_apart():
    item = {"MediaStreams": [sub(1, "eng"), sub(2, "eng"), sub(3, None), sub(4, None, "Signs"), sub(5, "eng", IsForced=True)]}
    labels = player_state.caption_labels(item)
    assert labels == ["English 1", "English 2", "Unknown", "Signs", "English (forced)"]
    item = {"MediaStreams": [audio(1, "eng", "Surround 5.1"), audio(2, "eng", "Commentary by the director"), audio(3, "jpn", "Stereo")]}
    assert player_state.audio_labels(item) == ["English", "English (commentary)", "Japanese"]
    item = {"MediaStreams": [audio(1, "eng", "Theatrical"), audio(2, "eng", "Isolated score")]}
    assert player_state.audio_labels(item) == ["English (Theatrical)", "English (Isolated score)"]


def test_audio_is_offered_only_when_there_is_something_to_choose():
    state = player_state.player(party(FILM))
    assert "jf-audio" in state["hidden_control_ids"] and choice(party(FILM), "jf-audio") is None
    dual = {"MediaStreams": [audio(1, "jpn", IsDefault=True), audio(2, "eng")]}
    assert choice(party(dual), "jf-audio")["selected_id"] == "a1", "with no choice made, the file's default is what plays"
    assert choice(party(dual, heard=2), "jf-audio")["selected_id"] == "a2"


def test_a_film_with_no_captions_hides_the_button_and_an_unknown_length_has_no_seek_bar():
    state = player_state.player(party({"MediaStreams": []}, duration=0))
    assert "jf-captions" in state["hidden_control_ids"] and "seek_control_id" not in state


def test_the_list_fits_the_servers_limits():
    many = {"MediaStreams": [sub(i, "eng", "x" * 200 + "\u202e") for i in range(90)]}
    options = choice(party(many, subtitle=80), "jf-captions")["options"]
    assert len(options) == 64 and all(len(o["label"]) <= 64 and "\u202e" not in o["label"] for o in options)
    assert "selected_id" not in choice(party(many, subtitle=80), "jf-captions"), "a selected track has to be one of those listed"


def test_a_picked_track_is_that_track_and_a_stale_menu_is_told_so():
    plan = tracks.plan_captions(FILM, "s8", preferred="eng", subtitle_index=None, audio_index=None)
    assert plan.track["Language"] == "ger" and plan.problem is None
    stale = tracks.plan_captions(FILM, "s99", preferred="eng", subtitle_index=None, audio_index=None)
    assert stale.problem == "this title has no such subtitle track."
    assert tracks.plan_captions(FILM, "a1", preferred="eng", subtitle_index=None, audio_index=None).problem
    assert tracks.plan_audio(FILM, "a1", preferred="eng", audio_index=None).track["Index"] == 1
    assert controls.option_control_handler


if __name__ == "__main__":
    run_module_tests(globals())
