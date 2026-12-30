"""bot.voice: joins a channel's LiveKit room and can publish a screen-share track pair; see docs/framework.md."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import uuid
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from .http import ApiError, is_forbidden, is_token_revoked, is_unexplained_refusal
from .lifecycle import log_failure
from .permissions import Permissions

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SECONDS = 15.0
LEAVE_ALL_TIMEOUT_SECONDS = 5.0


def _audio_encoding(rtc: Any, max_bitrate: int) -> Any:
    """A livekit `AudioEncoding` carrying `max_bitrate`.
    livekit re-exports `VideoEncoding` on `rtc` but not `AudioEncoding` (1.1.20); prefer the public name, fall back to the proto it lives in."""
    cls = getattr(rtc, "AudioEncoding", None)
    if cls is None:
        cls = importlib.import_module("livekit.rtc._proto.room_pb2").AudioEncoding
    return cls(max_bitrate=max_bitrate)


class VoiceError(Exception):
    """Raised when a channel has no voice configured, a join fails, or a session cannot publish."""


def load_rtc() -> Any:
    """A plain `importlib` load rather than a static import, so pyright never demands `livekit` be installed.
    Public so a streaming bot can build its own `VideoFrame`/`AudioFrame` against the same module a session uses."""
    try:
        return importlib.import_module("livekit.rtc")
    except ImportError as err:
        raise VoiceError("bot.voice needs the `livekit` package installed - pip install livekit") from err


def _heartbeat_refused_for_good(err: ApiError) -> bool:
    """A 501 (no voice configured) or a 4xx other than 429 will not change by retrying; a network error, 5xx, 429 or a proxy's bodiless 4xx might."""
    status = err.status
    if is_unexplained_refusal(err):
        return False
    return status == 501 or (status is not None and 400 <= status < 500 and status != 429)


class VoiceSession:
    """One joined LiveKit room: heartbeats itself over REST, and can publish a screen-share track pair."""

    def __init__(
        self, bot: "Bot", channel_id: str, room: Any, can_publish: bool, rtc: Any,
        *, on_closed: Callable[["VoiceSession"], None] | None = None,
    ) -> None:
        self._bot = bot
        self.channel_id = channel_id
        self.room = room
        self.can_publish = can_publish
        self.rtc = rtc
        self.lost = False
        self._on_closed = on_closed
        self._heartbeat_task: asyncio.Task[Any] | None = None
        self._leave_task: asyncio.Task[None] | None = None
        self._disconnect_callbacks: list[Callable[[], Awaitable[Any]]] = []
        self._screen_share_sids: list[str] = []

    @property
    def ended(self) -> bool:
        """Whether this session was left or lost, or is being left right now."""
        return self.lost or self._leave_task is not None

    def start_heartbeat(self) -> None:
        """Runs the REST heartbeat as a `bot.background()` task; see `crates/slimm-server/src/voice/heartbeat.rs`."""
        if self._heartbeat_task is None:
            self._heartbeat_task = self._bot.background(
                self._heartbeat_loop(), name=f"voice-heartbeat-{self.channel_id}"
            )

    def watch_room(self) -> None:
        """Treats the LiveKit room dropping (a kick, a move, an SFU restart) as the end of this session."""
        self.room.on("disconnected", self._on_room_disconnected)

    def on_disconnect(self, callback: Callable[[], Awaitable[Any]]) -> None:
        """Runs `await callback()` once if the session ends without `leave()`; at once when it already has."""
        if self.lost:
            self._bot.background(self._run_callback(callback), name=f"voice-lost-{self.channel_id}")
        else:
            self._disconnect_callbacks.append(callback)

    def _on_room_disconnected(self, reason: Any = None) -> None:
        self._lose(f"the LiveKit room disconnected (reason {reason})")

    def _lose(self, reason: str) -> None:
        if self.ended:
            return
        self.lost = True
        log.warning("voice session in %s ended: %s", self.channel_id, reason)
        self._bot.background(self._end(), name=f"voice-lost-{self.channel_id}")

    async def _end(self) -> None:
        await self.leave()
        callbacks, self._disconnect_callbacks = self._disconnect_callbacks, []
        for callback in callbacks:
            await self._run_callback(callback)

    async def _run_callback(self, callback: Callable[[], Awaitable[Any]]) -> None:
        try:
            await callback()
        except Exception as err:
            if is_token_revoked(err):
                raise
            log_failure(log, err, "voice disconnect handler for %s failed", self.channel_id)

    async def _heartbeat_loop(self) -> None:
        assert self._bot.client is not None, "a voice session needs an open Bot connection"
        while True:
            try:
                await self._bot.client.voice_heartbeat(self.channel_id)
            except ApiError as err:
                if is_token_revoked(err):
                    raise
                if _heartbeat_refused_for_good(err):
                    self._lose(f"the server refused its heartbeat: {err}")
                    return
                log.warning("voice heartbeat for %s failed, trying again: %s", self.channel_id, err)
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)

    async def publish_screen_share(
        self, *, width: int, height: int, sample_rate: int = 48000, num_channels: int = 2,
        video_max_bitrate: int | None = None, video_max_framerate: float | None = None,
        audio_max_bitrate: int | None = None, simulcast: bool = False, audio_queue_ms: int | None = None,
        video_codec: str | None = None, video_encoder: str | None = None,
    ) -> tuple[Any, Any]:
        """Publishes a video+audio pair tagged SCREEN_SHARE/SCREEN_SHARE_AUDIO - what a person's own share also uses.
        A `None` ceiling, queue, codec or encoder keeps the library default; simulcast is off; audio is DTX off, RED on - see docs/framework.md."""
        if not self.can_publish:
            raise VoiceError("this token cannot publish - the bot needs SPEAK in this channel")
        rtc = self.rtc
        video_encoding = (
            rtc.VideoEncoding(max_bitrate=video_max_bitrate, max_framerate=video_max_framerate)
            if video_max_bitrate is not None or video_max_framerate is not None
            else None
        )
        audio_encoding = (
            _audio_encoding(rtc, audio_max_bitrate) if audio_max_bitrate is not None else None
        )
        codec_options: dict[str, Any] = {}
        if video_codec is not None:
            codec_options["video_codec"] = getattr(rtc.VideoCodec, video_codec.upper())
        if video_encoder is not None:
            # VideoEncoderBackend is proto-only on rtc (1.1.20); the message takes the enum by name.
            codec_options["video_encoder"] = f"ENCODER_BACKEND_{video_encoder.upper()}"
        video_source = rtc.VideoSource(width, height, is_screencast=True)
        video_track = rtc.LocalVideoTrack.create_video_track("screen", video_source)
        video_publication = await self.room.local_participant.publish_track(
            video_track,
            rtc.TrackPublishOptions(
                source=rtc.TrackSource.SOURCE_SCREENSHARE, video_encoding=video_encoding,
                degradation_preference=rtc.DegradationPreference.MAINTAIN_FRAMERATE_AND_RESOLUTION, simulcast=simulcast,
                **codec_options,
            ),
        )
        self._screen_share_sids = [sid for sid in [getattr(video_publication, "sid", None)] if sid]
        audio_source = (
            rtc.AudioSource(sample_rate, num_channels)
            if audio_queue_ms is None
            else rtc.AudioSource(sample_rate, num_channels, queue_size_ms=audio_queue_ms)
        )
        audio_track = rtc.LocalAudioTrack.create_audio_track("screen-audio", audio_source)
        try:
            audio_publication = await self.room.local_participant.publish_track(
                audio_track,
                rtc.TrackPublishOptions(
                    source=rtc.TrackSource.SOURCE_SCREENSHARE_AUDIO, audio_encoding=audio_encoding, dtx=False, red=True,
                ),
            )
        except BaseException:
            await self.unpublish_screen_share()
            raise
        self._screen_share_sids += [sid for sid in [getattr(audio_publication, "sid", None)] if sid]
        return video_source, audio_source

    async def unpublish_screen_share(self) -> None:
        """Takes down the pair `publish_screen_share` made, so a bot can republish at another size or ceiling; safe to call twice."""
        sids, self._screen_share_sids = self._screen_share_sids, []
        for sid in sids:
            await self.room.local_participant.unpublish_track(sid)

    async def leave(self) -> None:
        """Stops the heartbeat, disconnects from the room, and forgets the heartbeat server-side; safe to call twice."""
        if self._leave_task is None:
            self._leave_task = asyncio.create_task(self._teardown(), name=f"voice-leave-{self.channel_id}")
        await asyncio.shield(self._leave_task)

    async def _teardown(self) -> None:
        heartbeat, self._heartbeat_task = self._heartbeat_task, None
        if heartbeat is not None:
            heartbeat.cancel()
        try:
            await self.room.disconnect()
        except Exception as err:
            log.warning("could not disconnect from the voice room for %s: %s", self.channel_id, err)
        assert self._bot.client is not None, "a voice session needs an open Bot connection"
        try:
            await self._bot.client.forget_voice_heartbeat(self.channel_id)
        except Exception as err:
            log.warning("could not forget the voice heartbeat for %s: %s", self.channel_id, err)
        if self._on_closed is not None:
            self._on_closed(self)


class Voice:
    """`bot.voice` - mints a token through slim-m and connects to a channel's LiveKit room; see docs/framework.md."""

    def __init__(self, bot: "Bot") -> None:
        self._bot = bot
        # user_id -> the voice channel their last join frame (or roster hit) put them in; see find_member().
        self._member_channel: dict[str, str] = {}
        self._sessions: set[VoiceSession] = set()
        self._joining: dict[str, asyncio.Lock] = {}

    def _note_joined(self, channel_id: str, user_id: str) -> None:
        self._member_channel[user_id] = channel_id

    def _note_left(self, channel_id: str, user_id: str) -> None:
        if self._member_channel.get(user_id) == channel_id:
            del self._member_channel[user_id]

    def forget_members(self) -> None:
        """Drops what join/leave frames taught us; a socket that was down missed some, so the next lookup asks the roster."""
        self._member_channel.clear()

    async def find_member(self, user_id: str) -> str | None:
        """The voice channel `user_id` is currently connected to, or None; see docs/framework.md."""
        cached = self._member_channel.get(user_id)
        if cached is not None:
            return cached
        return await self._find_member_via_roster(user_id)

    async def _find_member_via_roster(self, user_id: str) -> str | None:
        assert self._bot.space is not None and self._bot.client is not None, "find_member needs an open connection"
        voice_channel_ids = [c.id for c in self._bot.space.channels.values() if c.hosts_call]
        rosters = await asyncio.gather(
            *(self._bot.client.voice_roster(channel_id) for channel_id in voice_channel_ids),
            return_exceptions=True,
        )
        found_in = None
        for channel_id, roster in zip(voice_channel_ids, rosters):
            if isinstance(roster, BaseException):
                continue
            participants = roster.get("participants", [])
            if any(p.get("user_id") == user_id for p in participants):
                found_in = channel_id  # a real anomaly if more than one matches; last one wins, arbitrarily
        if found_in is not None:
            self._note_joined(found_in, user_id)
        return found_in

    def _session_in(self, channel_id: str) -> VoiceSession | None:
        return next((s for s in self._sessions if s.channel_id == channel_id and not s.ended), None)

    async def join(self, channel_id: str) -> VoiceSession:
        """Joins a channel's call; one the bot is already in gives back its session, as a second join would throw out the first."""
        async with self._joining.setdefault(channel_id, asyncio.Lock()):
            return self._session_in(channel_id) or await self._connect(channel_id)

    async def _connect(self, channel_id: str) -> VoiceSession:
        """Mints a join token via `POST .../voice/token`, connects over LiveKit, and starts the session's heartbeat."""
        assert self._bot.client is not None, "voice.join needs an open Bot connection"
        try:
            token = await self._bot.client.voice_token(channel_id)
        except ApiError as err:
            if is_forbidden(err):
                raise VoiceError("needs VIEW_CHANNEL and CONNECT in that channel") from err
            raise
        rtc = load_rtc()
        room = rtc.Room()
        try:
            await room.connect(token["url"], token["token"], options=rtc.RoomOptions(auto_subscribe=False))
        except Exception as err:
            raise VoiceError(f"could not join channel {channel_id}'s voice room: {err}") from err
        session = VoiceSession(
            self._bot, channel_id, room, bool(token.get("can_publish")), rtc, on_closed=self._sessions.discard,
        )
        self._sessions.add(session)
        session.watch_room()
        session.start_heartbeat()
        return session

    async def leave_all(self) -> None:
        """Leaves every open session, best effort within LEAVE_ALL_TIMEOUT_SECONDS, so a redeploy leaves no ghost on the call."""
        sessions = list(self._sessions)
        if not sessions:
            return
        timeout = LEAVE_ALL_TIMEOUT_SECONDS
        try:
            async with asyncio.timeout(timeout):
                await asyncio.gather(*(s.leave() for s in sessions), return_exceptions=True)
        except TimeoutError:
            log.warning("gave up leaving %d voice session(s) after %.0fs", len(self._sessions), timeout)


async def speak_refusal(ctx: Any, channel_id: str, *, label: str) -> str | None:
    """The reply refusing to speak into `channel_id` for `ctx`'s author, or None when they hold SPEAK there themselves."""
    if await ctx.author_can(Permissions.SPEAK, channel_id):
        return None
    return f"you cannot speak in {label}, so I will not speak there for you - that needs Speak."


async def join_to_speak(voice: Any, channel_id: str, *, label: str, to: str) -> Any:
    """Joins `channel_id` and checks the bot may speak there; raises `VoiceError` whose text is the reply to send.
    `label` names the channel for people, `to` finishes "I need SPEAK to ..."."""
    try:
        session = await voice.join(channel_id)
    except VoiceError as err:
        raise VoiceError(f"can't join {label}: {err}") from err
    if not session.can_publish:
        await _leave_quietly(session)
        raise VoiceError(f"I can join {label} but can't speak there - I need SPEAK to {to}.")
    return session


async def start_or_leave(session: Any, start: Awaitable[Any], *, doing: str, expected: tuple[type[BaseException], ...] = ()) -> None:
    """Awaits `start`; on failure leaves the call and raises `VoiceError("could not start <doing>: ...")` for a reply.
    A revoked token is re-raised as is, and an error outside `expected` and `VoiceError` is logged first."""
    try:
        await start
    except Exception as err:
        await _leave_quietly(session)
        if is_token_revoked(err):
            raise
        if not isinstance(err, (*expected, VoiceError)):
            log_failure(log, err, "unexpected failure starting %s", doing)
        raise VoiceError(f"could not start {doing}: {err}") from err


async def _leave_quietly(session: Any) -> None:
    """Leaves, logging a failure instead of raising it, so the error that sent us here is the one that surfaces."""
    try:
        await session.leave()
    except Exception as err:
        log_failure(log, err, "could not leave the voice session for %s", getattr(session, "channel_id", "?"))


async def publish_microphone(
    session: Any, *, max_bitrate: int, name: str = "music", sample_rate: int = 48000, num_channels: int = 2,
    audio_queue_ms: int | None = None,
) -> Any:
    """Publishes a speaking-participant audio track (not a screen-share tile) and returns its `AudioSource`.
    `audio_queue_ms` shortens the source's buffer (livekit's default is a second) so pause and skip are heard sooner; DTX is off and RED on."""
    if not session.can_publish:
        raise VoiceError("this token cannot publish - the bot needs SPEAK in this channel")
    rtc = session.rtc
    source = (
        rtc.AudioSource(sample_rate, num_channels)
        if audio_queue_ms is None
        else rtc.AudioSource(sample_rate, num_channels, queue_size_ms=audio_queue_ms)
    )
    track = rtc.LocalAudioTrack.create_audio_track(name, source)
    options = rtc.TrackPublishOptions(
        source=rtc.TrackSource.SOURCE_MICROPHONE, audio_encoding=_audio_encoding(rtc, max_bitrate), dtx=False, red=True,
    )
    await session.room.local_participant.publish_track(track, options)
    return source


ROSTER_REFUSALS_BEFORE_GIVING_UP = 3


async def _roster_or_none(bot: "Bot", channel_id: str) -> tuple[list[dict[str, Any]] | None, bool]:
    """The roster's participants, or None when the read failed; the flag is true when the server itself refused it (403/404 with its error body)."""
    assert bot.client is not None
    try:
        roster = await bot.client.voice_roster(channel_id)
    except ApiError as err:
        if is_token_revoked(err):
            raise
        log.warning("voice roster for %s failed, polling again: %s", channel_id, err)
        refused = err.status in (403, 404) and not is_unexplained_refusal(err)
        return None, refused
    return roster.get("participants", []), False


def _seen_in_room(bot: "Bot", channel_id: str) -> set[str]:
    """The accounts the bot's own connection to the call sees. The roster leaves out people who appear offline, so this is for counting only."""
    session = bot.voice._session_in(channel_id) if isinstance(bot.voice, Voice) else None
    identities = getattr(session.room, "remote_participants", {}) if session is not None else {}
    return {identity for identity in identities if _is_account(identity)}


def _is_account(identity: str) -> bool:
    """False for the server's own helpers in a room, whose identities carry a prefix."""
    try:
        uuid.UUID(identity)
    except ValueError:
        return False
    return True


async def _has_people(bot: "Bot", channel_id: str, participants: list[dict[str, Any]]) -> bool:
    user_ids = {p["user_id"] for p in participants if p.get("user_id")} | _seen_in_room(bot, channel_id)
    user_ids.discard(bot.me_id or "")
    for user_id in user_ids:
        if bot.authors is None or not await bot.authors.is_automated(user_id):
            return True
    return False


async def _run_tick(on_tick: Callable[[], Awaitable[Any]] | None, channel_id: str) -> None:
    if on_tick is None:
        return
    try:
        await on_tick()
    except Exception as err:
        if is_token_revoked(err):
            raise
        log_failure(log, err, "voice watch tick for %s failed", channel_id)


async def watch_empty(
    bot: "Bot", channel_id: str, wake: asyncio.Event, on_empty: Callable[[], Awaitable[Any]], *, poll: float = 20.0,
    is_done: Callable[[], bool] = lambda: False, on_tick: Callable[[], Awaitable[Any]] | None = None,
) -> None:
    """Polls the roster every `poll` seconds, or at once on `wake`, and awaits `on_empty` when only bots are left; `on_tick` runs first each cycle.
    A failed read or tick is logged and polled again; three 403/404s in a row carrying the server's error end the session via `on_empty`."""
    assert bot.client is not None, "watch_empty needs an open Bot connection"
    refusals = 0
    while True:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(wake.wait(), timeout=poll)
        wake.clear()
        if is_done():
            return
        await _run_tick(on_tick, channel_id)
        participants, refused = await _roster_or_none(bot, channel_id)
        refusals = refusals + 1 if refused else 0
        if participants is None:
            if refusals >= ROSTER_REFUSALS_BEFORE_GIVING_UP:
                await on_empty()
                return
            continue
        if not await _has_people(bot, channel_id, participants):
            await on_empty()
            return
