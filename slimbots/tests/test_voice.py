"""`bot.voice`: joining, publishing a screen-share pair, and leaving - against a fake `livekit.rtc`, never a real one."""

from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace
from typing import Any

import pytest

from slimbots import Bot, VoiceError
from slimbots.http import ApiError
from slimbots.testing import FakeAsyncClient
from slimbots import voice as voice_module


class FakeLocalParticipant:
    def __init__(self) -> None:
        self.published: list[tuple[Any, Any]] = []
        self.unpublished: list[str] = []

    async def unpublish_track(self, track_sid: str) -> None:
        self.unpublished.append(track_sid)

    async def publish_track(self, track: Any, options: Any) -> Any:
        self.published.append((track, options))
        return SimpleNamespace(sid=f"pub-{len(self.published)}")


class FakeRoom:
    def __init__(self) -> None:
        self.local_participant = FakeLocalParticipant()
        self.connected_to: tuple[str, str] | None = None
        self.disconnected = False
        self.disconnect_error: Exception | None = None
        self._handlers: dict[str, list[Any]] = {}

    async def connect(self, url: str, token: str, options: Any = None) -> None:
        self.connected_to = (url, token)

    def on(self, event: str, callback: Any) -> Any:
        self._handlers.setdefault(event, []).append(callback)
        return callback

    def emit(self, event: str, *args: Any) -> None:
        for callback in list(self._handlers.get(event, [])):
            callback(*args)

    async def disconnect(self) -> None:
        """Like the real room: a failure raises, and a first disconnect emits `disconnected` too."""
        if self.disconnect_error is not None:
            raise self.disconnect_error
        was_connected, self.disconnected = not self.disconnected, True
        if was_connected:
            self.emit("disconnected", 1)


class FakeTrackSource:
    SOURCE_SCREENSHARE = "screenshare"
    SOURCE_SCREENSHARE_AUDIO = "screenshare_audio"


class FakeDegradationPreference:
    MAINTAIN_RESOLUTION = "maintain_resolution"
    MAINTAIN_FRAMERATE_AND_RESOLUTION = "maintain_framerate_and_resolution"


def fake_rtc_module(room: FakeRoom) -> SimpleNamespace:
    return SimpleNamespace(
        Room=lambda: room,
        RoomOptions=lambda auto_subscribe=True: SimpleNamespace(auto_subscribe=auto_subscribe),
        VideoSource=lambda width, height, is_screencast=False: SimpleNamespace(
            width=width, height=height, is_screencast=is_screencast,
        ),
        AudioSource=lambda sample_rate, num_channels, queue_size_ms=1000: SimpleNamespace(
            sample_rate=sample_rate, num_channels=num_channels, queue_size_ms=queue_size_ms,
        ),
        LocalVideoTrack=SimpleNamespace(create_video_track=lambda name, source: SimpleNamespace(name=name, source=source)),
        LocalAudioTrack=SimpleNamespace(create_audio_track=lambda name, source: SimpleNamespace(name=name, source=source)),
        VideoEncoding=lambda max_bitrate=None, max_framerate=None: SimpleNamespace(
            max_bitrate=max_bitrate, max_framerate=max_framerate,
        ),
        # No AudioEncoding on purpose: real livekit (1.1.20) re-exports VideoEncoding but not AudioEncoding.
        DegradationPreference=FakeDegradationPreference,
        TrackPublishOptions=lambda source=None, video_encoding=None, audio_encoding=None, degradation_preference=None, simulcast=None,
        video_codec=None, video_encoder=None, dtx=None, red=None: SimpleNamespace(
            source=source, video_encoding=video_encoding, audio_encoding=audio_encoding,
            degradation_preference=degradation_preference, simulcast=simulcast, video_codec=video_codec, video_encoder=video_encoder, dtx=dtx, red=red,
        ),
        VideoCodec=SimpleNamespace(VP8=0, H264=1, AV1=2, VP9=3),
        TrackSource=FakeTrackSource,
    )


def make_bot() -> tuple[Bot, FakeAsyncClient, FakeRoom]:
    bot = Bot(prefix="!")
    client = FakeAsyncClient()
    client.respond("POST", "/channels/c1/voice/token", {
        "url": "wss://fake.invalid", "room": "channel-c1", "token": "tok", "expires_at": 0, "can_publish": True,
    })
    client.respond("POST", "/channels/c1/voice/heartbeat", None)
    client.respond("DELETE", "/channels/c1/voice/heartbeat", None)
    bot.client = client
    room = FakeRoom()
    return bot, client, room


def test_join_mints_a_token_and_connects_to_the_room(monkeypatch: pytest.MonkeyPatch) -> None:
    bot, client, room = make_bot()
    monkeypatch.setattr(voice_module, "load_rtc", lambda: fake_rtc_module(room))

    async def run() -> None:
        session = await bot.voice.join("c1")
        assert room.connected_to == ("wss://fake.invalid", "tok")
        assert session.can_publish is True
        assert session._heartbeat_task is not None
        session._heartbeat_task.cancel()  # avoid an unawaited task at test end
        with pytest.raises(asyncio.CancelledError):
            await session._heartbeat_task

    asyncio.run(run())
    assert ("POST", "/channels/c1/voice/token", None, None) in client.calls


def test_publish_screen_share_tags_both_tracks_with_the_screen_share_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    bot, client, room = make_bot()
    monkeypatch.setattr(voice_module, "load_rtc", lambda: fake_rtc_module(room))

    async def run() -> None:
        session = await bot.voice.join("c1")
        video_source, audio_source = await session.publish_screen_share(width=1280, height=720)
        assert video_source.width == 1280
        assert audio_source.sample_rate == 48000
        sources = [options.source for _track, options in room.local_participant.published]
        assert sources == [FakeTrackSource.SOURCE_SCREENSHARE, FakeTrackSource.SOURCE_SCREENSHARE_AUDIO]
        video_options, audio_options = (options for _track, options in room.local_participant.published)
        assert video_options.video_encoding is None
        assert video_options.degradation_preference == FakeDegradationPreference.MAINTAIN_FRAMERATE_AND_RESOLUTION
        assert video_options.simulcast is False
        assert audio_options.dtx is False and audio_options.red is True
        session._heartbeat_task.cancel()

    asyncio.run(run())


def test_publish_screen_share_passes_an_explicit_simulcast_through(monkeypatch: pytest.MonkeyPatch) -> None:
    bot, client, room = make_bot()
    monkeypatch.setattr(voice_module, "load_rtc", lambda: fake_rtc_module(room))

    async def run() -> None:
        session = await bot.voice.join("c1")
        await session.publish_screen_share(width=1280, height=720, simulcast=True)
        video_options, _audio_options = (options for _track, options in room.local_participant.published)
        assert video_options.simulcast is True
        session._heartbeat_task.cancel()

    asyncio.run(run())


def test_publish_screen_share_sizes_the_audio_queue_only_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    bot, client, room = make_bot()
    monkeypatch.setattr(voice_module, "load_rtc", lambda: fake_rtc_module(room))

    async def run() -> None:
        session = await bot.voice.join("c1")
        _video, default_audio = await session.publish_screen_share(width=1280, height=720)
        _video, short_audio = await session.publish_screen_share(width=1280, height=720, audio_queue_ms=100)
        assert default_audio.queue_size_ms == 1000
        assert short_audio.queue_size_ms == 100
        session._heartbeat_task.cancel()

    asyncio.run(run())


def test_publish_screen_share_asks_for_a_codec_and_encoder_only_when_given(monkeypatch: pytest.MonkeyPatch) -> None:
    bot, client, room = make_bot()
    monkeypatch.setattr(voice_module, "load_rtc", lambda: fake_rtc_module(room))

    async def run() -> None:
        session = await bot.voice.join("c1")
        await session.publish_screen_share(width=1920, height=1080)
        await session.publish_screen_share(width=1920, height=1080, video_codec="h264", video_encoder="nvenc")
        default, _audio, chosen, _audio2 = (options for _track, options in room.local_participant.published)
        assert (default.video_codec, default.video_encoder) == (None, None)
        assert (chosen.video_codec, chosen.video_encoder) == (1, "ENCODER_BACKEND_NVENC")
        session._heartbeat_task.cancel()

    asyncio.run(run())


def _stub_proto_audio_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real livekit resolves AudioEncoding from its proto module; CI has no livekit, so stand in for that import."""
    proto = SimpleNamespace(AudioEncoding=lambda max_bitrate=None: SimpleNamespace(max_bitrate=max_bitrate))
    monkeypatch.setattr(voice_module.importlib, "import_module", lambda name: proto)


def test_publish_screen_share_sets_explicit_ceilings_when_given(monkeypatch: pytest.MonkeyPatch) -> None:
    bot, client, room = make_bot()
    monkeypatch.setattr(voice_module, "load_rtc", lambda: fake_rtc_module(room))
    _stub_proto_audio_encoding(monkeypatch)

    async def run() -> None:
        session = await bot.voice.join("c1")
        await session.publish_screen_share(
            width=1280, height=720, video_max_bitrate=8_000_000, video_max_framerate=30.0, audio_max_bitrate=128_000,
        )
        video_options, audio_options = (options for _track, options in room.local_participant.published)
        assert video_options.video_encoding.max_bitrate == 8_000_000
        assert video_options.video_encoding.max_framerate == 30.0
        assert audio_options.audio_encoding.max_bitrate == 128_000
        session._heartbeat_task.cancel()

    asyncio.run(run())


def test_publish_screen_share_refuses_a_listen_only_token(monkeypatch: pytest.MonkeyPatch) -> None:
    bot, client, room = make_bot()
    client.respond("POST", "/channels/c1/voice/token", {
        "url": "wss://fake.invalid", "room": "channel-c1", "token": "tok", "expires_at": 0, "can_publish": False,
    })
    monkeypatch.setattr(voice_module, "load_rtc", lambda: fake_rtc_module(room))

    async def run() -> None:
        session = await bot.voice.join("c1")
        with pytest.raises(VoiceError):
            await session.publish_screen_share(width=1280, height=720)
        session._heartbeat_task.cancel()

    asyncio.run(run())


def test_leave_disconnects_and_forgets_the_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    bot, client, room = make_bot()
    monkeypatch.setattr(voice_module, "load_rtc", lambda: fake_rtc_module(room))

    async def run() -> None:
        session = await bot.voice.join("c1")
        await session.leave()
        assert room.disconnected
        assert session._heartbeat_task is None

    asyncio.run(run())
    assert ("DELETE", "/channels/c1/voice/heartbeat", None, None) in client.calls


def test_leave_logs_when_the_heartbeat_cannot_be_forgotten(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    bot, client, room = make_bot()
    client.respond("DELETE", "/channels/c1/voice/heartbeat", ApiError(500, "boom"))
    monkeypatch.setattr(voice_module, "load_rtc", lambda: fake_rtc_module(room))

    async def run() -> None:
        session = await bot.voice.join("c1")
        await session.leave()

    with caplog.at_level("WARNING", logger="slimbots.voice"):
        asyncio.run(run())
    assert room.disconnected
    assert "could not forget the voice heartbeat for c1" in caplog.text


def test_load_rtc_raises_a_clear_voice_error_when_livekit_is_missing() -> None:
    original = importlib.import_module

    def fake_import(name: str) -> Any:
        if name == "livekit.rtc":
            raise ImportError("no module named livekit")
        return original(name)

    importlib.import_module = fake_import  # type: ignore[assignment]
    try:
        with pytest.raises(VoiceError):
            voice_module.load_rtc()
    finally:
        importlib.import_module = original  # type: ignore[assignment]


def test_audio_encoding_falls_back_to_the_proto_when_rtc_lacks_the_public_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Real livekit 1.1.20: VideoEncoding is on rtc, AudioEncoding only in the proto. The old code did rtc.AudioEncoding directly and broke !watch.
    rtc = SimpleNamespace()
    _stub_proto_audio_encoding(monkeypatch)
    enc = voice_module._audio_encoding(rtc, 128_000)
    assert enc.max_bitrate == 128_000


def test_audio_encoding_prefers_the_public_name_when_present() -> None:
    rtc = SimpleNamespace(AudioEncoding=lambda max_bitrate=None: SimpleNamespace(max_bitrate=max_bitrate))
    enc = voice_module._audio_encoding(rtc, 96_000)
    assert enc.max_bitrate == 96_000


def test_unpublish_screen_share_takes_down_both_tracks_once(monkeypatch: pytest.MonkeyPatch) -> None:
    bot, client, room = make_bot()
    monkeypatch.setattr(voice_module, "load_rtc", lambda: fake_rtc_module(room))

    async def run() -> None:
        session = await bot.voice.join("c1")
        await session.publish_screen_share(width=1280, height=720)
        await session.unpublish_screen_share()
        await session.unpublish_screen_share()
        assert room.local_participant.unpublished == ["pub-1", "pub-2"]
        session._heartbeat_task.cancel()

    asyncio.run(run())


def test_a_failed_audio_publish_takes_the_video_track_back_down(monkeypatch: pytest.MonkeyPatch) -> None:
    bot, client, room = make_bot()
    calls = {"n": 0}
    original = room.local_participant.publish_track

    async def refuse_the_second(track: Any, options: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("audio publish refused")
        return await original(track, options)

    room.local_participant.publish_track = refuse_the_second  # type: ignore[method-assign]
    monkeypatch.setattr(voice_module, "load_rtc", lambda: fake_rtc_module(room))

    async def run() -> None:
        session = await bot.voice.join("c1")
        with pytest.raises(RuntimeError):
            await session.publish_screen_share(width=1280, height=720)
        assert room.local_participant.unpublished == ["pub-1"]
        await session.unpublish_screen_share()
        assert room.local_participant.unpublished == ["pub-1"]
        session._heartbeat_task.cancel()

    asyncio.run(run())
