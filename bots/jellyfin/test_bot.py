#!/usr/bin/env python3
"""Grouping/cursor tests, plus command-layer tests with jf_get monkeypatched; run directly: python3 test_bot.py."""

import asyncio
import os
import sqlite3

os.environ.setdefault("JELLYFIN_URL", "https://fake-jellyfin.invalid")
os.environ.setdefault("JELLYFIN_API_KEY", "fake-key")

import accounts
import answers
import bot as jellyfin
import jellyfin_core as core
import picker
import playback_progress
import pipeline
import stream_session
import session_registry
import track_prefs
import watch_cog
from slimbots import ApiError, Permissions, Store, media
from slimbots.models import Channel
from slimbots.testing import FakeAsyncClient, FakeAudioSource, FakeVideoSource, FakeVoice, FakeVoiceSession, human, run_module_tests, wire_bot
from slimbots.voice import VoiceError
from slimbots.web import ServiceUnreachable

def asynced(fn):
    """Wraps a sync fake as the coroutine function the real call became."""
    async def call(*args, **kwargs):
        return fn(*args, **kwargs)
    return call


MEMBERS = [human("u1", "nick", "Nick", role_ids=[])]


def episode(series_id, series_name, season, index, created="2024-01-01T00:00:00Z", eid=None):
    return {
        "Id": eid or f"ep-{series_id}-{season}-{index}", "Type": "Episode", "Name": f"Episode {index}",
        "SeriesId": series_id, "SeriesName": series_name, "SeasonName": season, "IndexNumber": index,
        "DateCreated": created, "_library_id": None,
    }


def movie(item_id, name, created="2024-01-01T00:00:00Z"):
    return {"Id": item_id, "Type": "Movie", "Name": name, "ProductionYear": 2020, "DateCreated": created, "_library_id": None}


def test_a_single_new_episode_posts_as_one_episode_card():
    posts = jellyfin.jellyfin_core.build_posts([episode("s1", "Show", "Season 1", 3)])
    assert len(posts) == 1
    assert "Episode 3" not in posts[0]["title"] or "New episode" in posts[0]["title"]


def test_multiple_new_episodes_group_by_series():
    items = [episode("s1", "Show", "Season 1", i) for i in (1, 2, 3)]
    posts = jellyfin.jellyfin_core.build_posts(items)
    assert len(posts) == 1
    assert "3 new episodes" in posts[0]["title"]


def test_movies_over_the_batch_threshold_collapse():
    items = [movie(f"m{i}", f"Movie {i}") for i in range(jellyfin.jellyfin_core.JELLYFIN_BATCH_THRESHOLD + 2)]
    posts = jellyfin.jellyfin_core.build_posts(items)
    assert len(posts) == 1
    assert "added" in posts[0]["title"]


def test_movies_under_the_batch_threshold_post_individually():
    items = [movie("m1", "Movie One"), movie("m2", "Movie Two")]
    posts = jellyfin.jellyfin_core.build_posts(items)
    assert len(posts) == 2


def test_cursor_only_moves_forward():
    conn = sqlite3.connect(":memory:")
    jellyfin.jellyfin_core.init_db(conn)
    jellyfin.jellyfin_core.advance_cursor(conn, "2024-06-01T00:00:00.0000000Z")
    jellyfin.jellyfin_core.advance_cursor(conn, "2024-01-01T00:00:00.0000000Z")
    assert jellyfin.jellyfin_core.get_cursor(conn) == "2024-06-01T00:00:00.0000000Z"


def test_already_posted_items_are_filtered_before_grouping():
    conn = sqlite3.connect(":memory:")
    jellyfin.jellyfin_core.init_db(conn)
    jellyfin.jellyfin_core.advance_cursor(conn, "2000-01-01T00:00:00.0000000Z")
    jellyfin.jellyfin_core.mark_posted(conn, ["m1"])
    fresh = jellyfin.jellyfin_core.unseen_items(conn, [movie("m1", "Old"), movie("m2", "New")])
    assert [item["Id"] for item in fresh] == ["m2"]


def test_a_cold_start_marks_the_newest_instant_posted_and_watches_from_there():
    core = jellyfin.jellyfin_core
    conn = sqlite3.connect(":memory:")
    core.init_db(conn)
    newest = {**movie("m9", "Newest"), "DateCreated": "2024-06-01T00:00:00.0000000Z"}
    saved = core.newest_item, core.items_since
    core.newest_item, core.items_since = asynced(lambda: newest), asynced(lambda cursor: [newest])
    try:
        plan = asyncio.run(core.bootstrap_plan())
    finally:
        core.newest_item, core.items_since = saved
    core.apply_bootstrap(conn, plan)
    assert core.get_cursor(conn) == "2024-06-01T00:00:00.0000000Z" and core.already_posted(conn, "m9")
    core.apply_bootstrap(conn, None)
    assert core.get_cursor(conn) == "2024-06-01T00:00:00.0000000Z"


def test_excluded_genre_is_dropped():
    jellyfin.jellyfin_core.JELLYFIN_EXCLUDE_GENRES.add("horror")
    try:
        item = {**movie("m1", "Scary"), "Genres": ["Horror"]}
        assert jellyfin.jellyfin_core.is_excluded(item)
        item2 = {**movie("m2", "Not Scary"), "Genres": ["Comedy"]}
        assert not jellyfin.jellyfin_core.is_excluded(item2)
    finally:
        jellyfin.jellyfin_core.JELLYFIN_EXCLUDE_GENRES.discard("horror")


def test_library_routes_fall_back_to_the_default_channel():
    jellyfin.jellyfin_core.JELLYFIN_LIBRARY_ROUTES["lib-1"] = "routed-channel"
    jellyfin.bot.channels = {"default-channel"}
    try:
        assert jellyfin.jellyfin_core.target_channel(jellyfin.bot, "lib-1") == "routed-channel"
        assert jellyfin.jellyfin_core.target_channel(jellyfin.bot, "lib-2") == "default-channel"
    finally:
        jellyfin.jellyfin_core.JELLYFIN_LIBRARY_ROUTES.pop("lib-1", None)


def message(content, msg_id="m1"):
    return {"id": msg_id, "author_id": "u1", "channel_id": "c1", "content": content}


def setup():
    playback_progress.JELLYFIN_USER_ID = playback_progress._checked_user_id = "jf-user"
    jellyfin.bot.store = Store(":memory:", migrate=jellyfin.jellyfin_core.init_db)
    asyncio.run(jellyfin.bot.store.open())
    jellyfin.bot.channels = {"c1"}
    jellyfin.jellyfin_core._command_cooldown._last.clear()
    client = FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/members", MEMBERS)
    client.edited = []

    async def record_edit(channel_id, message_id, content):
        client.edited.append({"channel_id": channel_id, "message_id": message_id, "content": content})

    client.edit_message = record_edit
    wire_bot(jellyfin.bot, client, me_id="bot-1")
    asyncio.run(jellyfin.bot.space.refresh_members())
    return client


def process(client, *messages):
    async def run():
        for msg in messages:
            await jellyfin.bot.process_message(msg)

    asyncio.run(run())


def _patch_search_items(items):
    original = jellyfin.jellyfin_core.search_items
    jellyfin.jellyfin_core.search_items = asynced(lambda query, limit, user_id=None: items)
    return original


def test_search_returns_matching_items():
    client = setup()
    original = _patch_search_items([movie("m1", "Inception")])
    try:
        process(client, message("!jellyfin search inception"))
    finally:
        jellyfin.jellyfin_core.search_items = original
    assert "Inception" in client.sent[-1]["content"]


def test_search_with_no_query_shows_help():
    client = setup()
    process(client, message("!jellyfin search"))
    assert "commands:" in client.sent[-1]["content"]


def test_search_is_cooldown_limited():
    client = setup()
    original = _patch_search_items([movie("m1", "Inception")])
    try:
        process(client, message("!jellyfin search inception", "m1"))
        process(client, message("!jellyfin search inception", "m2"))
    finally:
        jellyfin.jellyfin_core.search_items = original
    assert "try again" in client.sent[-1]["content"]


def test_recent_reports_a_summary():
    client = setup()
    original = jellyfin.jellyfin_core.items_since
    jellyfin.jellyfin_core.items_since = asynced(lambda cutoff: [movie("m1", "A"), movie("m2", "B")])
    try:
        process(client, message("!jellyfin recent 3"))
    finally:
        jellyfin.jellyfin_core.items_since = original
    assert "2 item(s)" in client.sent[-1]["content"]


def test_recent_rejects_an_out_of_range_day_count():
    client = setup()
    process(client, message("!jellyfin recent 999"))
    assert "at most" in client.ephemerals[-1]["content"]


def test_unrecognised_subcommand_shows_help():
    client = setup()
    process(client, message("!jellyfin nonsense"))
    assert "commands:" in client.sent[-1]["content"]


def test_another_bot_is_ignored_by_default():
    client = setup()
    client.respond(
        "GET", "/members",
        MEMBERS + [{"id": "bot-2", "username": "otherbot", "display_name": "OtherBot", "is_bot": True, "is_webhook": False, "role_ids": []}],
    )
    asyncio.run(jellyfin.bot.space.refresh_members())
    process(client, {"id": "m1", "author_id": "bot-2", "channel_id": "c1", "content": "!jellyfin help"})
    assert client.sent == []


def test_on_connect_registers_poll_loop_as_a_supervised_background_task():
    setup()
    jellyfin.bot._periodic_started.clear()
    original = jellyfin.jellyfin_core.bootstrap_plan
    jellyfin.jellyfin_core.bootstrap_plan = asynced(lambda: None)

    async def run():
        await jellyfin.bot._dispatch_event("on_connect")
        assert len(jellyfin.bot._background_tasks) == 1
        assert jellyfin.bot._periodic["jellyfin-poll"].fatal == (jellyfin.jellyfin_core.JellyfinAuthError,)
        task = next(iter(jellyfin.bot._background_tasks))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    try:
        asyncio.run(run())
    finally:
        jellyfin.jellyfin_core.bootstrap_plan = original


def test_upload_poster_returns_the_uploaded_attachments_id():
    client = setup()
    original = jellyfin.jellyfin_core.jf_get_bytes
    jellyfin.jellyfin_core.jf_get_bytes = asynced(lambda path: b"\x89PNGdata")
    client.respond("POST", "/attachments?filename=poster.jpg", {"id": "att-1", "content_type": "image/png"})
    try:
        attachment_id = asyncio.run(jellyfin.upload_poster("item-1"))
    finally:
        jellyfin.jellyfin_core.jf_get_bytes = original
    assert attachment_id == "att-1"


def sent_post(image_bytes):
    client = setup()
    original = jellyfin.jellyfin_core.jf_get_bytes
    jellyfin.jellyfin_core.jf_get_bytes = asynced(lambda path: image_bytes)
    client.respond("POST", "/attachments?filename=poster.jpg", {"id": "att-1", "content_type": "image/png"})
    entry = jellyfin.jellyfin_core.render_episode_post(
        {"Id": "e1", "SeasonName": "Season 1", "IndexNumber": 2, "Name": "Pilot", "DateCreated": "2026-01-01", "SeriesId": "s1"}, "Show"
    )
    try:
        asyncio.run(jellyfin.send_post(entry))
    finally:
        jellyfin.jellyfin_core.jf_get_bytes = original
    return client.sent[-1]


def test_a_post_with_a_poster_sends_its_title_and_poster_once():
    sent = sent_post(b"\x89PNGdata")
    assert sent["content"] == ""
    assert sent["attachment_ids"] == ["att-1"]
    assert [e["title"] for e in sent["embeds"]] == ['New episode: Show - Season 1 episode 2 "Pilot"']


def test_a_post_without_a_poster_is_plain_text_only():
    sent = sent_post(None)
    assert sent["content"] == 'New episode: Show - Season 1 episode 2 "Pilot"'
    assert "embeds" not in sent
    assert "attachment_ids" not in sent


def test_upload_poster_returns_none_when_jellyfin_has_no_image():
    client = setup()
    original = jellyfin.jellyfin_core.jf_get_bytes
    jellyfin.jellyfin_core.jf_get_bytes = asynced(lambda path: None)
    try:
        attachment_id = asyncio.run(jellyfin.upload_poster("item-1"))
    finally:
        jellyfin.jellyfin_core.jf_get_bytes = original
    assert attachment_id is None
    assert not any(method == "POST" and path.startswith("/attachments") for method, path, _, _ in client.calls)


def setup_with_voice(*, can_publish=True, member_channels=None, voice_channels=None, join_error=None):
    client = setup()
    if member_channels is None:
        member_channels = {"u1": "c1"}
    jellyfin.bot.voice = FakeVoice(can_publish=can_publish, member_channels=member_channels, join_error=join_error)
    for user_id in (f"u{n}" for n in range(1, 10)):
        for channel_id in ("c1", "v1", "v2", "v3"):
            grant_in(client, user_id, channel_id, Permissions.VIEW_CHANNEL | Permissions.CONNECT | Permissions.SPEAK)
    for channel in voice_channels or []:
        jellyfin.bot.space.channels[channel.id] = channel
    session_registry.clear()
    picker.CHOOSER._picks.clear()
    return client


def grant_in(client, user_id, channel_id, bits):
    """What the server answers for `user_id`'s bits in `channel_id`."""
    body = {"user_id": user_id, "permissions": bits, "channel_id": channel_id}
    client.respond("GET", f"/members/{user_id}/permissions?channel_id={channel_id}", body)


def setup_with_manager():
    client = setup_with_voice()
    client.respond(
        "GET", "/roles", [{"id": "role-mgr", "name": "Manager", "permissions": Permissions.MANAGE_CHANNELS, "is_everyone": False}],
    )
    client.respond(
        "GET", "/members",
        MEMBERS + [human("u2", "mgr", "Mgr", role_ids=["role-mgr"])],
    )
    asyncio.run(jellyfin.bot.space.refresh_roles())
    asyncio.run(jellyfin.bot.space.refresh_members())
    return client


def movie_for_watch(item_id="m1", name="Inception", runtime_seconds=7200):
    return {"Id": item_id, "Name": name, "Type": "Movie", "RunTimeTicks": int(runtime_seconds * 10_000_000), "MediaStreams": []}


async def _fake_start(self, start_seconds=0.0):
    self._video_source = FakeVideoSource()
    self._audio_source = FakeAudioSource()


async def _fake_start_pipeline(self, start_seconds):
    self._seek_base = start_seconds
    self._segment_started_at = stream_session.time.monotonic()


def test_start_publishes_the_configured_bitrate_and_framerate_ceilings():
    setup_with_voice()
    voice_session = FakeVoiceSession("c1")
    session = stream_session.WatchSession(jellyfin.bot, "c1", "c1", movie_for_watch(), "u1", voice_session)
    original_start_pipeline = stream_session.WatchSession._start_pipeline
    stream_session.WatchSession._start_pipeline = _fake_start_pipeline

    async def run():
        await session.start()
        session._monitor_task.cancel()
        try:
            await session._monitor_task
        except asyncio.CancelledError:
            pass

    try:
        asyncio.run(run())
    finally:
        stream_session.WatchSession._start_pipeline = original_start_pipeline
    assert voice_session.published["video_max_bitrate"] == jellyfin.jellyfin_core.JELLYFIN_STREAM_WEBRTC_MAX_BITRATE
    assert voice_session.published["video_max_framerate"] == float(jellyfin.jellyfin_core.JELLYFIN_STREAM_FPS)
    assert voice_session.published["audio_max_bitrate"] == jellyfin.jellyfin_core.JELLYFIN_STREAM_AUDIO_MAX_BITRATE


def test_parse_hms_and_format_hms_round_trip():
    assert media.parse_hms("1:02:03") == 3723
    assert media.parse_hms("2:03") == 123
    assert media.parse_hms("45") == 45
    assert media.format_hms(3723) == "1:02:03"
    assert media.format_hms(123) == "2:03"


def test_parse_hms_rejects_garbage():
    try:
        media.parse_hms("not-a-time")
        raised = False
    except ValueError:
        raised = True
    assert raised


def test_frame_byte_size_is_the_i420_layout():
    assert pipeline.frame_byte_size(1280, 720) == 1280 * 720 * 3 // 2


def test_build_stream_url_carries_seek_and_subtitle_params():
    jellyfin.jellyfin_core.JELLYFIN_URL = "https://fake-jellyfin.invalid"
    url = jellyfin.jellyfin_core.build_stream_url("item-1", start_seconds=90, subtitle_stream_index=2)
    assert "StartTimeTicks=900000000" in url
    assert "SubtitleStreamIndex=2" in url
    assert "SubtitleMethod=Encode" in url


def test_build_stream_url_asks_jellyfin_for_stereo_audio():
    jellyfin.jellyfin_core.JELLYFIN_URL = "https://fake-jellyfin.invalid"
    url = jellyfin.jellyfin_core.build_stream_url("item-1")
    assert "AudioChannels=2" in url
    assert "AudioBitrate=256000" in url


def test_build_stream_url_never_lets_jellyfin_copy_the_video():
    """A copied picture starts at the keyframe before the seek while the sound starts on it: 0.25 to 5.3 s apart on three real films."""
    jellyfin.jellyfin_core.JELLYFIN_URL = "https://fake-jellyfin.invalid"
    assert "AllowVideoStreamCopy=false" in jellyfin.jellyfin_core.build_stream_url("item-1", start_seconds=90)


def test_find_subtitle_stream_matches_language_or_display_title():
    item = {"MediaStreams": [
        {"Type": "Subtitle", "Index": 3, "Language": "eng", "DisplayTitle": "English"},
        {"Type": "Subtitle", "Index": 4, "Language": "fre", "DisplayTitle": "French"},
        {"Type": "Audio", "Index": 1},
    ]}
    assert jellyfin.jellyfin_core.find_subtitle_stream(item, "english")["Index"] == 3
    assert jellyfin.jellyfin_core.find_subtitle_stream(item, "fre")["Index"] == 4
    assert jellyfin.jellyfin_core.find_subtitle_stream(item, "spanish") is None


def test_watch_requires_the_invoker_to_be_in_any_voice_call():
    client = setup_with_voice(member_channels={})
    original_start = stream_session.WatchSession.start
    stream_session.WatchSession.start = _fake_start
    try:
        process(client, message("!watch inception"))
    finally:
        stream_session.WatchSession.start = original_start
    assert client.ephemerals[-1]["content"] == "join a voice channel first, then run `!watch` again."
    assert not session_registry.live_sessions()


def test_watch_passes_a_multi_word_title_whole_to_the_search():
    client = setup_with_voice(
        member_channels={"u1": "v1"}, voice_channels=[Channel({"id": "v1", "name": "voice-room", "kind": "voice"})],
    )
    queries = []
    original_search = jellyfin.jellyfin_core.watch_search
    jellyfin.jellyfin_core.watch_search = asynced(lambda query, limit, user_id=None: queries.append(query) or [])
    try:
        process(client, message("!watch two words"))
    finally:
        jellyfin.jellyfin_core.watch_search = original_search
    assert queries == ["two words"]


def test_watch_streams_into_the_invokers_own_voice_channel_not_the_text_channel():
    """The command is typed in the text channel c1; the invoker is actually in the voice channel v1 - the bug this fixes."""
    client = setup_with_voice(
        member_channels={"u1": "v1"}, voice_channels=[Channel({"id": "v1", "name": "voice-room", "kind": "voice"})],
    )
    original_search = jellyfin.jellyfin_core.watch_search
    original_fetch = jellyfin.jellyfin_core.fetch_item_for_playback
    jellyfin.jellyfin_core.watch_search = asynced(lambda query, limit, user_id=None: [movie_for_watch()])
    jellyfin.jellyfin_core.fetch_item_for_playback = asynced(lambda item_id, user_id=None: movie_for_watch())
    original_start = stream_session.WatchSession.start
    stream_session.WatchSession.start = _fake_start
    try:
        process(client, message("!watch inception"))
    finally:
        jellyfin.jellyfin_core.watch_search = original_search
        jellyfin.jellyfin_core.fetch_item_for_playback = original_fetch
        stream_session.WatchSession.start = original_start
    assert client.sent[-1]["content"] == "Inception - 2:00:00 - 720p"
    session = session_registry.session_for_channel("v1")
    assert session is not None and session.title == "Inception"
    assert session.text_channel_id == "c1"
    assert session.voice_channel_id == "v1"
    assert jellyfin.bot.voice.sessions[-1].channel_id == "v1"
    session_registry.clear()


def test_watch_refuses_when_the_bot_lacks_speak_in_the_invokers_channel():
    client = setup_with_voice(
        can_publish=False, member_channels={"u1": "v1"},
        voice_channels=[Channel({"id": "v1", "name": "voice-room", "kind": "voice"})],
    )
    original_search = jellyfin.jellyfin_core.watch_search
    original_fetch = jellyfin.jellyfin_core.fetch_item_for_playback
    jellyfin.jellyfin_core.watch_search = asynced(lambda query, limit, user_id=None: [movie_for_watch()])
    jellyfin.jellyfin_core.fetch_item_for_playback = asynced(lambda item_id, user_id=None: movie_for_watch())
    try:
        process(client, message("!watch inception"))
    finally:
        jellyfin.jellyfin_core.watch_search = original_search
        jellyfin.jellyfin_core.fetch_item_for_playback = original_fetch
    assert "need SPEAK" in client.ephemerals[-1]["content"]
    assert "#voice-room" in client.ephemerals[-1]["content"]
    assert not session_registry.live_sessions()


def test_watch_names_the_missing_permission_when_the_bot_cannot_connect():
    client = setup_with_voice(
        member_channels={"u1": "v1"}, voice_channels=[Channel({"id": "v1", "name": "voice-room", "kind": "voice"})],
        join_error=VoiceError("needs VIEW_CHANNEL and CONNECT in that channel"),
    )
    original_search = jellyfin.jellyfin_core.watch_search
    original_fetch = jellyfin.jellyfin_core.fetch_item_for_playback
    jellyfin.jellyfin_core.watch_search = asynced(lambda query, limit, user_id=None: [movie_for_watch()])
    jellyfin.jellyfin_core.fetch_item_for_playback = asynced(lambda item_id, user_id=None: movie_for_watch())
    try:
        process(client, message("!watch inception"))
    finally:
        jellyfin.jellyfin_core.watch_search = original_search
        jellyfin.jellyfin_core.fetch_item_for_playback = original_fetch
    assert "CONNECT" in client.ephemerals[-1]["content"]
    assert "#voice-room" in client.ephemerals[-1]["content"]
    assert not session_registry.live_sessions()


def test_watch_refuses_a_second_stream_while_one_is_active():
    client = setup_with_voice()
    session_registry.add(stream_session.WatchSession(jellyfin.bot, "c1", "c1", movie_for_watch(), "u1", None))
    try:
        process(client, message("!watch inception"))
        assert "already watching" in client.ephemerals[-1]["content"]
    finally:
        session_registry.clear()


def test_pause_then_resume_updates_state():
    client = setup_with_voice()
    session = stream_session.WatchSession(jellyfin.bot, "c1", "c1", movie_for_watch(), "u1", FakeVoiceSession("c1"))
    session_registry.add(session)
    try:
        process(client, message("!pause"))
        assert session.paused
        process(client, message("!np"))
        assert client.ephemerals[-1].get("embeds")
        process(client, message("!resume"))
        assert not session.paused
    finally:
        session_registry.clear()


def test_pause_refuses_a_non_starter_non_manager():
    client = setup_with_voice()
    session = stream_session.WatchSession(jellyfin.bot, "c1", "c1", movie_for_watch(), "someone-else", FakeVoiceSession("c1"))
    session_registry.add(session)
    try:
        process(client, message("!pause"))
        assert "only the person who started this" in client.ephemerals[-1]["content"]
        assert not session.paused
    finally:
        session_registry.clear()


def test_stop_allows_a_channel_manager_to_stop_someone_elses_stream():
    client = setup_with_manager()
    session = stream_session.WatchSession(jellyfin.bot, "c1", "c1", movie_for_watch(), "u1", FakeVoiceSession("c1"))
    session_registry.add(session)
    try:
        process(client, {"id": "m2", "author_id": "u2", "channel_id": "c1", "content": "!stop"})
        assert session.finished
    finally:
        session_registry.clear()


def test_np_reports_nothing_playing_when_idle():
    client = setup_with_voice()
    process(client, message("!np"))
    assert "nothing is playing" in client.ephemerals[-1]["content"]


def test_seek_and_subs_update_the_session():
    client = setup_with_voice()
    session = stream_session.WatchSession(jellyfin.bot, "c1", "c1", movie_for_watch(runtime_seconds=3600), "u1", FakeVoiceSession("c1"))
    session.item["MediaStreams"] = [{"Type": "Subtitle", "Index": 3, "Language": "eng", "DisplayTitle": "English"}]
    session_registry.add(session)

    async def fake_seek(self, seconds):
        if self.duration_seconds:
            seconds = min(seconds, self.duration_seconds)
        self._seek_base = max(0.0, seconds)
        self._segment_started_at = stream_session.time.monotonic()

    original_seek = stream_session.WatchSession.seek
    stream_session.WatchSession.seek = fake_seek
    try:
        process(client, message("!seek 10:00"))
        assert abs(session.position_seconds - 600) < 1
        process(client, message("!subs english"))
        assert session.subtitle_label == "English"
        process(client, message("!subs off"))
        assert session.subtitle_label is None
    finally:
        stream_session.WatchSession.seek = original_seek
        session_registry.clear()


def _deleted(client):
    return [path for method, path, _body, _params in client.calls if method == "DELETE" and "/messages/" in path]


def test_playback_commands_answer_privately_and_clear_the_command():
    client = setup_with_voice()
    session = stream_session.WatchSession(jellyfin.bot, "c1", "c1", movie_for_watch(runtime_seconds=3600), "u1", FakeVoiceSession("c1"))
    session.item["MediaStreams"] = [{"Type": "Subtitle", "Index": 3, "Language": "eng", "DisplayTitle": "English"}]
    session_registry.add(session)

    async def fake_seek(self, seconds):
        self._seek_base = seconds
        self._segment_started_at = stream_session.time.monotonic()

    async def fake_set_subtitle(self, index, label, remember_for=None):
        self.subtitle_label = label

    original_seek, original_subs = stream_session.WatchSession.seek, stream_session.WatchSession.set_subtitle
    stream_session.WatchSession.seek, stream_session.WatchSession.set_subtitle = fake_seek, fake_set_subtitle
    try:
        expected = {
            "!pause": "paused.", "!resume": "resumed.", "!seek 10:00": "seeked to 10:00.",
            "!subs english": "subtitles set to English.", "!subs off": "subtitles off.",
        }
        for n, (command, answer) in enumerate(expected.items()):
            public_before = len(client.sent)
            process(client, message(command, f"cmd{n}"))
            assert client.ephemerals[-1]["content"] == answer, command
            assert len(client.sent) == public_before, f"{command} posted a public line"
            assert _deleted(client)[-1] == f"/channels/c1/messages/cmd{n}", command
    finally:
        stream_session.WatchSession.seek, stream_session.WatchSession.set_subtitle = original_seek, original_subs
        session_registry.clear()


def test_a_refused_command_answers_privately_and_stays():
    client = setup_with_voice()
    session = stream_session.WatchSession(jellyfin.bot, "c1", "c1", movie_for_watch(), "someone-else", FakeVoiceSession("c1"))
    session_registry.add(session)
    try:
        process(client, message("!pause"))
        assert "only the person who started this" in client.ephemerals[-1]["content"]
        assert client.sent == []
        assert _deleted(client) == []
    finally:
        session_registry.clear()


def test_an_answer_to_a_deleted_command_is_not_posted_in_the_channel():
    client = setup_with_voice()
    client.respond("POST", "/channels/c1/ephemeral-messages", ApiError(404, {"error": "message not found"}))
    for command in ("!np", "!jellyfin account", "!jellyfin unlink", "!jellyfin link cancel"):
        process(client, message(command))
    assert client.sent == [], client.sent


def test_a_member_whose_account_is_deleted_is_forgotten():
    setup()
    store = jellyfin.bot.store
    asyncio.run(store.run(accounts.set_link, "u1", "jf-1", "nick", True))
    asyncio.run(store.run(track_prefs.remember, "u1", audio="eng"))
    handler = jellyfin.bot._listeners["on_member_deleted"][0]
    asyncio.run(handler({"user_id": "u1"}))
    assert asyncio.run(store.run(accounts.get_link, "u1")) is None
    assert asyncio.run(store.run(track_prefs.get, "u1")) == (None, None)


def test_jellyfin_being_down_is_said_to_whoever_asked():
    async def down(*_args, **_kwargs):
        raise ServiceUnreachable("jellyfin did not answer")

    saved = core.watch_search, core.search_items, core.items_since
    core.watch_search, core.search_items, core.items_since = down, down, down
    try:
        for command in ("!watch dune", "!jellyfin search dune", "!jellyfin recent"):
            client = setup_with_voice()
            core._command_cooldown._last.clear()
            process(client, message(command))
            said = [m["content"] for m in client.sent + client.ephemerals]
            assert said and "unavailable" in said[-1], (command, said)
    finally:
        core.watch_search, core.search_items, core.items_since = saved


def test_an_answer_the_server_refuses_to_keep_private_is_not_said_in_the_channel():
    client = setup_with_voice()
    client.respond("POST", "/channels/c1/ephemeral-messages", ApiError(403, {"error": "forbidden"}))
    process(client, message("!np"))
    assert [m["content"] for m in client.sent] == [answers.NOT_PRIVATE]


def test_two_channels_with_no_default_stop_the_start_unless_every_library_has_its_own():
    saved = jellyfin.bot.channels, core.JELLYFIN_LIBRARY_IDS, core.JELLYFIN_LIBRARY_ROUTES
    try:
        jellyfin.bot.channels = {"c1"}
        assert core.channel_problem(jellyfin.bot) is None
        jellyfin.bot.channels = {"c1", "c2"}
        assert "names 2" in core.channel_problem(jellyfin.bot)
        core.JELLYFIN_LIBRARY_IDS, core.JELLYFIN_LIBRARY_ROUTES = ["films", "shows"], {"films": "c1"}
        assert "names 2" in core.channel_problem(jellyfin.bot)
        core.JELLYFIN_LIBRARY_ROUTES = {"films": "c1", "shows": "c2"}
        assert core.channel_problem(jellyfin.bot) is None
    finally:
        jellyfin.bot.channels, core.JELLYFIN_LIBRARY_IDS, core.JELLYFIN_LIBRARY_ROUTES = saved


if __name__ == "__main__":
    run_module_tests(globals())
