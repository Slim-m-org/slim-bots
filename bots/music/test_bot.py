#!/usr/bin/env python3
"""Track/URL tests plus command-layer tests against a fake voice room and a scripted ffmpeg; run: python3 test_bot.py."""

import asyncio
import shutil
import sys

import bot as music
import httpx
import music_cog
import music_core
import player
from slimbots import Store
from slimbots.models import Channel
from slimbots.permissions import Permissions
from slimbots.testing import FakeAsyncClient, FakeAudioSource, FakeVoice, FakeVoiceSession, run_module_tests, wire_bot
from slimbots.voice import VoiceError
from slimbots.web import ServiceUnreachable

REAL_BUILD_ARGS = player.build_ffmpeg_args
PUBLIC_URL = "https://93.184.216.34/stream.mp3"
USER = {"is_bot": False, "is_webhook": False, "role_ids": []}
MEMBERS = [
    {"id": "u1", "username": "nick", "display_name": "Nick", **USER},
    {"id": "u2", "username": "sam", "display_name": "Sam", **USER},
]
VOICE_CHANNELS = [
    Channel({"id": "v1", "name": "voice-room", "kind": "voice"}),
    Channel({"id": "v2", "name": "other-room", "kind": "voice"}),
]


class FakeRtc:
    """Just the `livekit.rtc` surface `publish_microphone` and the pump touch."""

    class TrackSource:
        SOURCE_MICROPHONE = "microphone"
        SOURCE_SCREENSHARE_AUDIO = "screenshare_audio"

    class AudioEncoding:
        def __init__(self, max_bitrate):
            self.max_bitrate = max_bitrate

    class TrackPublishOptions:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class AudioFrame:
        def __init__(self, data, sample_rate, num_channels, samples_per_channel):
            self.data = data

    class LocalAudioTrack:
        @staticmethod
        def create_audio_track(name, source):
            return {"name": name, "source": source}

    AudioSource = FakeAudioSource

    def __init__(self):
        self.AudioSource = self._audio_source

    @staticmethod
    def _audio_source(sample_rate, num_channels, queue_size_ms=1000):
        source = FakeAudioSource()
        source.queue_size_ms = queue_size_ms
        return source


class FakeLocalParticipant:
    def __init__(self):
        self.published = []

    async def publish_track(self, track, options):
        self.published.append((track, options))


class FakeRoom:
    def __init__(self):
        self.local_participant = FakeLocalParticipant()


class MusicVoiceSession(FakeVoiceSession):
    def __init__(self, channel_id, *, can_publish=True):
        super().__init__(channel_id, can_publish=can_publish)
        self.rtc = FakeRtc()
        self.room = FakeRoom()


class MusicVoice(FakeVoice):
    async def join(self, channel_id):
        if self.join_error is not None:
            raise self.join_error
        session = MusicVoiceSession(channel_id, can_publish=self.can_publish)
        self.sessions.append(session)
        return session


def stream_answer(request):
    """The public stream every test url reaches: audio, with `/moved` redirecting and the other paths named for what they serve."""
    path = request.url.path
    if path == "/moved":
        return httpx.Response(302, headers={"location": "https://93.184.216.35/final.mp3"})
    if path == "/to-the-lan":
        return httpx.Response(302, headers={"location": "http://10.0.0.5:8123/reboot"})
    if path == "/to-another-port":
        return httpx.Response(302, headers={"location": "http://10.0.0.5:2375/version"})
    if path == "/gone":
        return httpx.Response(404)
    if path == "/refused":
        raise httpx.ConnectError("refused")
    if path == "/list.m3u8" or path == "/typed":
        return httpx.Response(200, headers={"content-type": "application/vnd.apple.mpegurl"}, content=b"#EXTM3U\n")
    if path == "/sniffed":
        return httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=b"\n#EXTM3U\nhttp://10.0.0.5/seg.ts\n")
    return httpx.Response(200, headers={"content-type": "audio/mpeg"}, content=b"ID3" + b"\x00" * 600)


def scripted_ffmpeg(track, source=None):
    """A stand-in decoder: `long` in the url never ends on its own, `echo` passes its stdin through, anything else emits 3 chunks and stops."""
    if "echo" in track.url:
        code = "import sys\nsys.stdout.buffer.write(sys.stdin.buffer.read())"
    elif "long" in track.url:
        code = f"import sys,time\nwhile True:\n    sys.stdout.buffer.write(b'\\x01'*{player.CHUNK_BYTES}); sys.stdout.flush(); time.sleep(0.01)"
    else:
        code = f"import sys\nsys.stdout.buffer.write(b'\\x01'*{player.CHUNK_BYTES * 3})"
    return [sys.executable, "-c", code]


def message(content, author="u1", msg_id="m1"):
    return {"id": msg_id, "author_id": author, "channel_id": "c1", "content": content}


def setup(*, member_channels=None, can_publish=True, join_error=None, jellyfin=False):
    music.bot.store = Store(":memory:")
    asyncio.run(music.bot.store.open())
    music.bot.channels = {"c1"}
    client = FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/members", MEMBERS)
    wire_bot(music.bot, client, me_id="bot-1")
    asyncio.run(music.bot.space.refresh_members())
    for channel in VOICE_CHANNELS:
        music.bot.space.channels[channel.id] = channel
    channels = {"u1": "v1"} if member_channels is None else member_channels
    for user_id in ("u1", "u2"):
        for channel in VOICE_CHANNELS:
            grant_in(client, user_id, channel.id, Permissions.VIEW_CHANNEL | Permissions.CONNECT | Permissions.SPEAK)
    music.bot.voice = MusicVoice(can_publish=can_publish, member_channels=channels, join_error=join_error)
    music_cog.active_sessions().clear()
    music_core.JELLYFIN_URL = "https://jf.example" if jellyfin else ""
    music_core.JELLYFIN_API_KEY = "key" if jellyfin else ""
    player.build_ffmpeg_args = scripted_ffmpeg
    music_core.TRANSPORT = httpx.MockTransport(stream_answer)
    return client


def grant_in(client, user_id, channel_id, bits):
    """What the server answers for `user_id`'s bits in `channel_id`."""
    body = {"user_id": user_id, "permissions": bits, "channel_id": channel_id}
    client.respond("GET", f"/members/{user_id}/permissions?channel_id={channel_id}", body)


def scenario(client, *steps):
    """Runs `steps` (each an awaitable factory, or a chat line) inside one loop so background tasks survive."""

    async def run():
        for step in steps:
            if isinstance(step, str):
                await music.bot.process_message(message(step))
            elif isinstance(step, tuple):
                await music.bot.process_message(message(step[1], author=step[0]))
            else:
                await step()
        for session in list(music_cog.active_sessions().values()):
            await session.stop(reason="test over")

    asyncio.run(run())


async def until(predicate, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "timed out waiting for the condition"
        await asyncio.sleep(0.01)


def replies(client):
    return [m["content"] for m in client.sent]


def test_stream_url_detection_and_naming():
    assert music_core.is_stream_url("https://radio.example/live.mp3")
    assert not music_core.is_stream_url("file:///etc/passwd")
    assert not music_core.is_stream_url("ftp://host/x.mp3")
    assert not music_core.is_stream_url("daft punk around the world")
    assert music_core.track_from_url("https://radio.example/a%20song.mp3").title == "a song.mp3"
    assert music_core.track_from_url("https://radio.example/").title == "radio.example"


def open_stream(url):
    return asyncio.run(music_core.open_stream(url))


def refusal(url):
    try:
        open_stream(url)
    except music_core.StreamRefused as err:
        return str(err)
    raise AssertionError(f"{url} was not refused")


def test_private_addresses_are_refused_but_the_jellyfin_host_is_not():
    setup(jellyfin=True)
    assert "private" in refusal("http://127.0.0.1/x.mp3")
    assert "private" in refusal("http://10.0.0.5:8096/x.mp3")
    assert "private" in refusal("http://169.254.169.254/latest")
    assert open_stream(PUBLIC_URL).url == PUBLIC_URL
    original = music_core.JELLYFIN_URL
    music_core.JELLYFIN_URL = "http://10.0.0.5:8096"
    try:
        assert open_stream("http://10.0.0.5:8096/Audio/1/stream").url == "http://10.0.0.5:8096/Audio/1/stream"
    finally:
        music_core.JELLYFIN_URL = original


def test_only_the_configured_jellyfin_origin_is_exempt_not_its_whole_host():
    setup(jellyfin=True)
    music_core.JELLYFIN_URL = "http://10.0.0.5:8096"
    assert open_stream("http://10.0.0.5:8096/Audio/1/stream").url == "http://10.0.0.5:8096/Audio/1/stream"
    assert "private" in refusal("http://10.0.0.5:2375/version")
    assert "private" in refusal("https://10.0.0.5:8096/Audio/1/stream")
    assert "could not open" in refusal("http://10.0.0.5:8096/to-another-port")
    assert "private" in refusal("https://93.184.216.34/to-another-port")


def test_a_redirect_into_the_lan_is_refused_before_ffmpeg_is_handed_the_url():
    setup()
    assert "private" in refusal("https://93.184.216.34/to-the-lan")


def test_a_redirect_is_followed_here_and_ffmpeg_gets_the_address_that_answered():
    setup()
    track = open_stream("https://93.184.216.34/moved")
    assert track.url == "https://93.184.216.35/final.mp3" and track.title == "moved" and track.is_direct


def test_playlists_and_manifests_are_refused_however_they_announce_themselves():
    setup()
    for path in ("list.m3u8", "typed", "sniffed"):
        assert "playlist" in refusal(f"https://93.184.216.34/{path}")


def test_a_stream_that_does_not_answer_is_refused_with_a_reason():
    setup()
    assert refusal("https://93.184.216.34/gone") == "that stream answered HTTP 404."
    assert refusal("https://93.184.216.34/refused") == "could not open that stream."


def test_play_with_nothing_after_it_resumes_or_says_how_to_use_it():
    client = setup(jellyfin=True)
    scenario(client, "~play")
    assert "give a song" in replies(client)[-1] and not music.bot.voice.sessions

    client = setup()
    async def started():
        await until(lambda: any(session.current for session in music_cog.active_sessions().values()))

    scenario(client, "~play https://93.184.216.34/long.mp3", started, "~pause", "~play")
    assert "resumed." in replies(client), replies(client)


def test_jellyfin_being_down_is_said_to_whoever_asked():
    client = setup(jellyfin=True)

    async def down(*_args, **_kwargs):
        raise ServiceUnreachable("jellyfin did not answer")

    saved, music_core.search_tracks = music_core.search_tracks, down
    try:
        scenario(client, "~play some song")
    finally:
        music_core.search_tracks = saved
    assert replies(client)[-1] == "jellyfin is unavailable right now."


def test_a_call_that_is_slow_to_join_does_not_hold_up_another():
    client = setup(member_channels={"u1": "v1", "u2": "v2"})

    async def body():
        held = asyncio.Event()
        real = music.bot.voice.join

        async def join(channel_id):
            if channel_id == "v1":
                await held.wait()
            return await real(channel_id)

        music.bot.voice.join = join
        slow = asyncio.create_task(music.bot.process_message(message(f"~play {PUBLIC_URL}")))
        await asyncio.wait_for(music.bot.process_message(message(f"~play {PUBLIC_URL}", author="u2", msg_id="m2")), 5)
        assert "v2" in music_cog.active_sessions() and not slow.done()
        held.set()
        await slow

    scenario(client, body)


def test_play_replies_with_the_refusal_and_never_joins_the_call():
    client = setup()
    scenario(client, "~play https://93.184.216.34/to-the-lan")
    assert "private network" in replies(client)[-1]
    assert not music.bot.voice.sessions


def test_a_jellyfin_track_is_marked_as_one_and_a_direct_url_is_not():
    setup(jellyfin=True)
    track = music_core.track_from_item({"Id": "a1", "Name": "Song", "AlbumArtist": "Band", "RunTimeTicks": 1_800_000_000})
    assert track.title == "Band - Song" and track.duration_seconds == 180
    assert "/Audio/a1/stream" in track.url and "Static=true" in track.url
    assert track.jellyfin and not track.is_direct and "key" not in repr(track)
    assert music_core.track_from_url(PUBLIC_URL).is_direct


def test_a_direct_url_reaches_ffmpeg_on_stdin_and_ffmpeg_may_open_nothing_else():
    shutil.which = lambda name: "/usr/bin/ffmpeg"
    args = REAL_BUILD_ARGS(music_core.Track("t", PUBLIC_URL))
    assert args[args.index("-protocol_whitelist") + 1] == "pipe" and args[args.index("-i") + 1] == "pipe:0"
    assert PUBLIC_URL not in args and args[-1] == "pipe:1"
    assert not {"-headers", "-reconnect", "-max_redirects"} & set(args)


def test_a_jellyfin_track_is_read_from_the_loopback_relay_over_plain_http_only():
    shutil.which = lambda name: "/usr/bin/ffmpeg"
    args = REAL_BUILD_ARGS(music_core.Track("t", "https://jf.example/Audio/1/stream", jellyfin=True), "http://127.0.0.1:5000/nonce")
    assert args[args.index("-protocol_whitelist") + 1] == "http,tcp" and args[args.index("-i") + 1] == "http://127.0.0.1:5000/nonce"
    assert "-headers" not in args and "https://jf.example/Audio/1/stream" not in args
    assert args[args.index("-reconnect") + 1] == "1" and args[-1] == "pipe:1"


def test_play_requires_the_invoker_to_be_in_a_call():
    client = setup(member_channels={})
    scenario(client, f"~play {PUBLIC_URL}")
    assert replies(client)[-1] == "join a voice channel first, then run `play` again."
    assert not music.bot.voice.sessions


def test_play_a_name_without_a_music_library_asks_for_a_url():
    client = setup()
    scenario(client, "~play daft punk")
    assert "direct `http(s)` stream url" in replies(client)[-1]
    assert not music.bot.voice.sessions


def test_play_refuses_a_private_url():
    client = setup()
    scenario(client, "~play http://127.0.0.1:8096/x.mp3")
    assert "private network" in replies(client)[-1]
    assert not music.bot.voice.sessions


def test_play_searches_jellyfin_with_the_whole_multiword_query():
    client = setup(jellyfin=True)
    seen = []
    original = music_core.search_tracks
    async def fake_search(query, limit=5):
        seen.append(query)
        return [{"Id": "a1", "Name": "Around the World", "AlbumArtist": "Daft Punk"}]

    music_core.search_tracks = fake_search
    try:
        scenario(client, "~play daft punk around the world")
    finally:
        music_core.search_tracks = original
    assert seen == ["daft punk around the world"]
    assert replies(client)[0] == "playing **Daft Punk - Around the World** in #voice-room."


def test_a_start_failure_that_is_not_a_player_error_still_leaves_the_call_and_replies():
    client = setup()
    original = FakeLocalParticipant.publish_track

    async def timed_out(self, track, options):
        raise RuntimeError("engine: publish track timed out")

    FakeLocalParticipant.publish_track = timed_out
    try:
        scenario(client, f"~play {PUBLIC_URL}")
    finally:
        FakeLocalParticipant.publish_track = original
    voices = music.bot.voice.sessions
    assert voices and all(v.left for v in voices), "bot is still in the call"
    assert any("could not start playing" in text for text in replies(client))
    assert music_cog.active_sessions() == {}


def test_play_plays_into_the_invokers_call_as_a_microphone_track_and_leaves_when_done():
    client = setup()

    async def finished():
        await until(lambda: music.bot.voice.sessions[0].left)

    scenario(client, f"~play {PUBLIC_URL}", finished)
    voice_session = music.bot.voice.sessions[0]
    assert voice_session.channel_id == "v1"
    assert replies(client)[0] == "playing **stream.mp3** in #voice-room."
    track, options = voice_session.room.local_participant.published[0]
    assert track["name"] == "music" and options.source == "microphone"
    assert options.audio_encoding.max_bitrate == player.AUDIO_MAX_BITRATE
    assert track["source"].frame_count == 3
    assert track["source"].queue_size_ms == player.AUDIO_QUEUE_MS
    assert track["source"].clear_count == 0, "a track that ends on its own plays out its tail"
    assert "queue finished, leaving the call." in replies(client)
    assert music_cog.active_sessions() == {}


def test_a_direct_streams_bytes_reach_the_decoder_on_its_stdin():
    client = setup()

    async def finished():
        await until(lambda: music.bot.voice.sessions[0].left)

    scenario(client, "~play https://93.184.216.34/echo.mp3", finished)
    source = music.bot.voice.sessions[0].room.local_participant.published[0][0]["source"]
    assert source.frame_count == 1, "the 603 bytes served should arrive as one padded chunk"


def test_a_second_play_queues_and_a_skip_keeps_the_queue():
    client = setup()

    async def playing_long():
        await until(lambda: music_cog.active_sessions()["v1"].current is not None)

    async def on_second():
        await until(lambda: "now playing **stream.mp3**." in replies(client))

    scenario(
        client, "~play https://93.184.216.34/long.mp3", playing_long, f"~play {PUBLIC_URL}", "~queue", "~skip", on_second,
    )
    said = replies(client)
    assert "queued **stream.mp3** (#1 up next)." in said
    assert "now: **long.mp3**\n1. stream.mp3" in said
    assert "skipped **long.mp3**." in said
    assert "now playing **stream.mp3**." in said


def test_a_skip_drops_the_audio_still_queued_for_the_old_track():
    client = setup()
    held = []

    async def playing_long():
        await until(lambda: music_cog.active_sessions()["v1"].current is not None)
        held.append(music_cog.active_sessions()["v1"])
        await until(lambda: held[0]._source.frame_count > 0)

    async def old_audio_dropped():
        await until(lambda: held[0]._source.clear_count >= 1)

    scenario(client, "~play https://93.184.216.34/long.mp3", playing_long, f"~play {PUBLIC_URL}", "~skip", old_audio_dropped)


def test_each_voice_channel_gets_its_own_queue():
    client = setup(member_channels={"u1": "v1", "u2": "v2"})

    async def both_playing():
        await until(lambda: len(music_cog.active_sessions()) == 2)

    scenario(
        client, "~play https://93.184.216.34/long.mp3", ("u2", "~play https://93.184.216.34/long2.mp3"), both_playing,
    )
    assert sorted(s.channel_id for s in music.bot.voice.sessions) == ["v1", "v2"]
    assert len(music.bot.voice.sessions) == 2


def test_stop_clears_the_queue_and_leaves():
    client = setup()

    async def playing():
        await until(lambda: music_cog.active_sessions()["v1"].current is not None)

    scenario(client, "~play https://93.184.216.34/long.mp3", playing, f"~play {PUBLIC_URL}", "~stop")
    assert music.bot.voice.sessions[0].left
    assert music_cog.active_sessions() == {}
    assert "music stopped (stopped by Nick)." in replies(client)


def test_stop_while_paused_still_leaves():
    client = setup()

    async def paused_with_output_queued():
        await until(lambda: music_cog.active_sessions()["v1"].current is not None)
        await music.bot.process_message(message("~pause"))
        await asyncio.sleep(0.5)

    async def stop_within_a_deadline():
        await asyncio.wait_for(music.bot.process_message(message("~stop")), timeout=5)

    scenario(client, "~play https://93.184.216.34/long.mp3", paused_with_output_queued, stop_within_a_deadline)
    assert music.bot.voice.sessions[0].left
    assert "music stopped (stopped by Nick)." in replies(client)


def test_controls_answer_only_for_someone_in_the_playing_call():
    client = setup(member_channels={"u1": "v1", "u2": "v2"})

    async def playing():
        await until(lambda: music_cog.active_sessions()["v1"].current is not None)

    scenario(client, "~play https://93.184.216.34/long.mp3", playing, ("u2", "~skip"), ("u2", "~stop"))
    assert replies(client).count("nothing is playing in your call.") == 2
    assert "music stopped (test over)." in replies(client)
    assert [s.channel_id for s in music.bot.voice.sessions] == ["v1"]


def test_pause_and_resume_report_state_and_np_shows_the_track():
    client = setup()

    async def playing():
        await until(lambda: music_cog.active_sessions()["v1"].current is not None)

    scenario(client, "~play https://93.184.216.34/long.mp3", playing, "~pause", "~pause", "~resume", "~resume", "~np")
    said = replies(client)
    assert said.count("paused.") == 1 and said.count("already paused.") == 1
    assert said.count("resumed.") == 1 and said.count("already playing.") == 1
    embeds = [m["embeds"][0] for m in client.sent if m.get("embeds")]
    assert [e["title"] for e in embeds] == ["long.mp3"]


def test_an_empty_call_makes_the_bot_leave():
    client = setup()
    client.respond("GET", "/channels/v1/voice/roster", {"participants": [{"user_id": "bot-1"}]})

    async def playing_then_empty():
        await until(lambda: music_cog.active_sessions()["v1"].current is not None)
        music_cog.active_sessions()["v1"].wake_monitor()
        await until(lambda: "music stopped (the call is empty)." in replies(client))

    scenario(client, "~play https://93.184.216.34/long.mp3", playing_then_empty)
    assert music.bot.voice.sessions[0].left
    assert "music stopped (the call is empty)." in replies(client)
    assert music_cog.active_sessions() == {}


def test_losing_the_call_stops_the_player_instead_of_playing_into_a_dead_room():
    client = setup()

    async def playing():
        await until(lambda: music_cog.active_sessions()["v1"].current is not None)

    async def dropped():
        await music.bot.voice.sessions[0].simulate_disconnect()

    scenario(client, "~play https://93.184.216.34/long.mp3", playing, dropped)
    assert "music stopped (disconnected from the call)." in replies(client)
    assert music.bot.voice.sessions[0].left
    assert music_cog.active_sessions() == {}


def test_play_refuses_when_the_bot_cannot_speak():
    client = setup(can_publish=False)
    scenario(client, f"~play {PUBLIC_URL}")
    assert "can't speak there" in replies(client)[-1]
    assert music.bot.voice.sessions[0].left
    assert music_cog.active_sessions() == {}


def test_play_names_the_missing_permission_when_the_bot_cannot_connect():
    client = setup(join_error=VoiceError("needs VIEW_CHANNEL and CONNECT in that channel"))
    scenario(client, f"~play {PUBLIC_URL}")
    assert replies(client)[-1] == "can't join #voice-room: needs VIEW_CHANNEL and CONNECT in that channel"


def test_a_full_queue_is_refused():
    client = setup()
    original = music_core.MAX_QUEUE_LENGTH
    music_core.MAX_QUEUE_LENGTH = 1

    async def playing():
        await until(lambda: music_cog.active_sessions()["v1"].current is not None)

    try:
        scenario(client, "~play https://93.184.216.34/long.mp3", playing, f"~play {PUBLIC_URL}", f"~play {PUBLIC_URL}")
    finally:
        music_core.MAX_QUEUE_LENGTH = original
    assert "the queue is full (1 tracks)." in replies(client)


def test_config_needs_both_jellyfin_settings_or_neither():
    setup()
    assert music_core.check_config() is None
    music_core.JELLYFIN_URL = "https://jf.example"
    assert "both" in music_core.check_config()
    music_core.JELLYFIN_API_KEY = "key"
    assert music_core.check_config() is None
    music_core.JELLYFIN_URL = "http://jf.example"
    assert "plaintext" in music_core.check_config()
    music_core.JELLYFIN_URL = "http://192.168.1.2:8096"
    assert "JELLYFIN_ALLOW_HTTP=1" in music_core.check_config()
    music_core.JELLYFIN_ALLOW_HTTP = True
    assert music_core.check_config() is None
    music_core.JELLYFIN_ALLOW_HTTP = False


if __name__ == "__main__":
    run_module_tests(globals())
