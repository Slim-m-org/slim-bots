#!/usr/bin/env python3
"""The now-playing panel and its buttons; run directly: python3 test_panel.py."""

import asyncio

import controls
import jellyfin_core
import panel
import quality
import session_registry
import stream_session
from slimbots.models import Channel
from slimbots.testing import FakeVoiceSession, run_module_tests
from test_bot import MEMBERS, jellyfin, movie_for_watch, process, setup_with_voice, asynced
from test_resume import Patched

SUBTITLE = {"Type": "Subtitle", "Index": 3, "Language": "eng", "DisplayTitle": "English"}


def episode_for_watch(item_id="e1", index=1):
    return {
        "Id": item_id, "Name": f"Pilot {index}", "Type": "Episode", "SeriesId": "s1", "RunTimeTicks": 1_800 * 10_000_000,
        "MediaStreams": [SUBTITLE],
    }


def client_in_call(members_in_call=("u1",)):
    client = setup_with_voice(
        member_channels={uid: "v1" for uid in members_in_call},
        voice_channels=[Channel({"id": "v1", "name": "voice-room", "kind": "voice"})],
    )
    return client


def started_session(client, item=None):
    """A live party with its panel posted, the pipeline calls replaced by recorders."""
    calls = []
    session = stream_session.WatchSession(
        jellyfin.bot, "c1", "v1", item or movie_for_watch(), "u1", FakeVoiceSession("v1"),
    )

    async def fake_pipeline(start_seconds):
        calls.append(start_seconds)
        session._seek_base = start_seconds
        session._segment_started_at = stream_session.time.monotonic()

    async def fake_teardown():
        return None

    session._start_pipeline = fake_pipeline
    session._teardown_pipeline = fake_teardown
    session.panel = panel.Panel(jellyfin.bot, "c1")
    asyncio.run(session._publish())
    asyncio.run(session.panel.post(session))
    session_registry.add(session)
    session.calls = calls
    return session


def press(client, session, custom_id, user_id="u1"):
    frame = {
        "type": "interaction.created", "interaction_id": f"i-{len(client.acks)}-{len(client.ephemerals)}", "channel_id": "c1",
        "message_id": session.panel.message_id, "custom_id": custom_id, "user_id": user_id,
        "user_display_name": user_id, "created_at": 1,
    }
    async def deliver():
        await jellyfin.bot._handle_frame(frame)
        await asyncio.gather(*list(jellyfin.bot._background_tasks))

    asyncio.run(deliver())


def labels(wire):
    return [b["label"] for row in wire for b in row["buttons"]]


def by_label(wire, label):
    return next(b for row in wire for b in row["buttons"] if b["label"] == label)


def test_the_panel_carries_every_control_for_a_movie():
    client = client_in_call()
    started_session(client)
    posted = client.sent[-1]
    assert labels(posted["components"]) == [
        "Pause", "-30s", "+30s", "Stop", "480p", "720p", "1080p", "Subtitles",
    ]
    assert [len(row["buttons"]) for row in posted["components"]] == [4, 4]
    assert by_label(posted["components"], "720p")["disabled"] is True
    session_registry.clear()


def test_the_panel_status_is_one_short_line():
    client = client_in_call()
    session = started_session(client)
    text = client.sent[-1]["content"]
    assert "\n" not in text
    assert text.startswith(f"{session.title} - ")
    assert text.endswith("720p")
    assert "#voice-room" not in text and "subtitles" not in text


def test_stopping_edits_the_one_panel_message_and_posts_nothing_else():
    client = client_in_call()
    session = started_session(client)
    sent_before = len(client.sent)
    use_control(client, session, "jf-stop")
    assert client.edited[-1]["content"] == f"{session.title} - ended"
    assert len(client.sent) == sent_before
    session_registry.clear()


def test_the_panel_offers_next_episode_for_an_episode_only():
    client = client_in_call()
    started_session(client, episode_for_watch())
    assert "Next episode" in labels(client.sent[-1]["components"])
    session_registry.clear()


def test_pause_button_pauses_and_redraws_the_panel_as_play():
    client = client_in_call()
    session = started_session(client)
    press(client, session, "jf:toggle")
    assert session.paused
    assert "paused 0:00" in client.edited[-1]["content"]
    assert "Play" in labels(client.component_edits[-1]["components"])
    assert client.acks
    session_registry.clear()


def test_skip_buttons_seek_thirty_seconds_and_never_below_zero():
    client = client_in_call()
    session = started_session(client)
    press(client, session, "jf:fwd")
    press(client, session, "jf:back")
    press(client, session, "jf:back")
    assert [round(c) for c in session.calls] == [30, 0, 0]
    session_registry.clear()


def test_quality_button_switches_the_preset():
    client = client_in_call()
    session = started_session(client)
    press(client, session, "jf:q:low")
    assert session.quality.name == "low"
    assert by_label(client.component_edits[-1]["components"], "480p")["disabled"] is True
    assert session.voice_session.unpublish_count == 1
    session_registry.clear()


def test_subtitle_button_turns_a_track_on_then_off():
    client = client_in_call()
    item = movie_for_watch()
    item["MediaStreams"] = [SUBTITLE]
    session = started_session(client, item)
    press(client, session, "jf:subs")
    assert session.subtitle_stream_index == 3
    assert by_label(client.component_edits[-1]["components"], "Subtitles")["style"] == "primary"
    press(client, session, "jf:subs")
    assert session.subtitle_stream_index is None
    assert by_label(client.component_edits[-1]["components"], "Subtitles")["style"] == "secondary"
    session_registry.clear()


def test_subtitle_button_without_tracks_answers_privately():
    client = client_in_call()
    session = started_session(client)
    press(client, session, "jf:subs")
    assert client.ephemerals[-1]["content"] == "this title has no subtitle tracks."
    assert session.subtitle_stream_index is None
    session_registry.clear()


def test_stop_button_ends_the_party_and_disables_every_button():
    client = client_in_call()
    session = started_session(client)
    press(client, session, "jf:stop")
    assert session.finished
    last = client.component_edits[-1]["components"]
    assert all(b.get("disabled") for row in last for b in row["buttons"])
    assert "ended" in client.edited[-1]["content"]
    session_registry.clear()


def test_next_episode_button_moves_the_party_to_the_next_episode():
    client = client_in_call()
    session = started_session(client, episode_for_watch())
    with Patched((jellyfin_core, "next_episode", asynced(lambda item, user_id=None: episode_for_watch("e2", 2)))):
        press(client, session, "jf:next")
        assert session.title == "Pilot 2" and session.item_id == "e2"
    session_registry.clear()


def test_next_episode_on_a_finale_says_so_in_the_channel():
    client = client_in_call()
    session = started_session(client, episode_for_watch())
    with Patched((jellyfin_core, "next_episode", asynced(lambda item, user_id=None: None))):
        press(client, session, "jf:next")
    assert client.sent[-1]["content"] == "that was the last episode."
    assert session.item_id == "e1"
    session_registry.clear()


def test_a_member_outside_the_call_is_refused_privately_and_nothing_changes():
    client = client_in_call(("u1",))
    session = started_session(client)
    press(client, session, "jf:toggle", user_id="u9")
    assert not session.paused
    assert client.ephemerals[-1]["content"] == "join #voice-room to use these controls."
    assert not client.acks
    session_registry.clear()


def test_a_member_in_a_different_call_is_refused_too():
    client = client_in_call(("u1",))
    jellyfin.bot.voice.member_channels["u2"] = "v2"
    session = started_session(client)
    press(client, session, "jf:stop", user_id="u2")
    assert not session.finished
    assert "join #voice-room" in client.ephemerals[-1]["content"]
    session_registry.clear()


def test_pressing_an_old_panel_after_the_party_ended_answers_privately():
    client = client_in_call()
    session = started_session(client)
    asyncio.run(session.stop())
    press(client, session, "jf:toggle")
    assert "has ended" in client.ephemerals[-1]["content"]
    session_registry.clear()


def test_the_text_pause_command_redraws_the_panel():
    client = client_in_call()
    session = started_session(client)
    from test_bot import message
    process(client, message("!pause"))
    assert "Play" in labels(client.component_edits[-1]["components"])
    session_registry.clear()


def use_control(client, session, control_id, *, user_id="u1", channel_id="v1", option_id=None):
    frame = {
        "type": "interaction.created", "kind": "call_control", "interaction_id": f"c-{len(client.acks)}-{len(client.ephemerals)}",
        "channel_id": channel_id, "custom_id": control_id, "user_id": user_id, "user_display_name": user_id, "created_at": 1,
    }
    if option_id is not None:
        frame["option_id"] = option_id

    async def deliver():
        await jellyfin.bot._handle_frame(frame)
        await asyncio.gather(*list(jellyfin.bot._background_tasks))

    asyncio.run(deliver())


def test_the_call_dock_registers_play_pause_skips_stop_choices_for_quality_captions_and_audio():
    asyncio.run(jellyfin.bot.update_call_control("jf-playpause", icon="pause", label="Pause"))
    entries = [entry.to_wire() for entry, _ in jellyfin.bot._ui.controls.values()]
    assert [(e["id"], e["icon"]) for e in entries] == [
        ("jf-playpause", "pause"), ("jf-back", "skip_previous"), ("jf-forward", "skip_next"), ("jf-stop", "stop"),
        ("jf-quality", "settings"), ("jf-captions", "captions"), ("jf-audio", "volume"),
    ]
    assert entries[4]["options"] == [
        {"id": "low", "label": "Low 480p"}, {"id": "medium", "label": "Medium 720p"}, {"id": "high", "label": "High 1080p"},
    ]


def test_the_seek_bar_is_heard_but_never_listed_as_a_button():
    client = client_in_call()
    session = started_session(client)
    assert "jf-seek" not in {e["id"] for e in jellyfin.bot._ui.body()["call_controls"]}
    use_control(client, session, "jf-seek", option_id="90000")
    assert round(session.position_seconds) == 90
    use_control(client, session, "jf-seek", option_id="soon")
    assert client.ephemerals[-1]["content"] == "that position does not exist."


def test_the_dock_quality_choice_switches_the_preset():
    client = client_in_call()
    session = started_session(client)
    use_control(client, session, "jf-quality", option_id="low")
    assert session.quality.name == "low"
    use_control(client, session, "jf-quality")
    assert client.ephemerals[-1]["content"] == "pick a quality from the list."
    assert session.quality.name == "low"
    session_registry.clear()


def test_dock_play_pause_and_skips_share_the_panel_handlers():
    client = client_in_call()
    session = started_session(client)
    use_control(client, session, "jf-playpause")
    assert session.paused and "Play" in labels(client.component_edits[-1]["components"])
    use_control(client, session, "jf-forward")
    assert round(session.calls[-1]) == 30 and session.paused
    use_control(client, session, "jf-playpause")
    use_control(client, session, "jf-forward")
    assert round(session.calls[-1]) == 60 and not session.paused
    session_registry.clear()


def test_dock_stop_ends_the_party_and_disables_the_panel():
    client = client_in_call()
    session = started_session(client)
    use_control(client, session, "jf-stop")
    assert session.finished
    assert all(b.get("disabled") for row in client.component_edits[-1]["components"] for b in row["buttons"])
    session_registry.clear()


def test_dock_control_from_outside_the_call_is_refused_privately():
    client = client_in_call()
    session = started_session(client)
    use_control(client, session, "jf-stop", user_id="u9")
    assert not session.finished
    assert "join #voice-room" in client.ephemerals[-1]["content"]
    session_registry.clear()


def test_dock_control_with_nothing_playing_answers_privately():
    client = client_in_call()
    session_registry.clear()
    use_control(client, None, "jf-playpause")
    assert client.ephemerals[-1]["content"] == "nothing is playing in your call."


def test_next_episode_lookup_skips_the_current_item():
    seen = {}

    async def fake_get(path, params=None):
        seen["path"], seen["params"] = path, params
        return {"Items": [{"Id": "e1"}, {"Id": "e2"}]}

    with Patched((jellyfin_core, "jf_get", fake_get)):
        upcoming = asyncio.run(jellyfin_core.next_episode(episode_for_watch(), "jf-user"))
    assert upcoming["Id"] == "e2"
    assert seen["path"] == "/Shows/s1/Episodes" and seen["params"]["startItemId"] == "e1" and seen["params"]["userId"] == "jf-user"
    assert asyncio.run(jellyfin_core.next_episode(movie_for_watch())) is None


if __name__ == "__main__":
    run_module_tests(globals())
