"""`FakeAsyncClient`, for testing a `Bot` end to end with no network; see docs/framework.md."""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .authors import AuthorFilter
from .http import AsyncClient, ResponseTooLarge
from .mentions import as_stored
from .server_reading import mentions_read
from .space import Space
from .voice import VoiceError


class FakeAsyncClient(AsyncClient):
    """Duck-types `AsyncClient`; unstubbed calls raise loud instead of hanging - see docs/framework.md."""

    _MESSAGE_ROUTE = re.compile(r"^/channels/[^/]+/messages(/polls)?$")
    _EPHEMERAL_ROUTE = re.compile(r"^/channels/[^/]+/ephemeral-messages$")
    _COMPONENTS_ROUTE = re.compile(r"^/channels/[^/]+/messages/[^/]+/components$")
    _ACK_ROUTE = re.compile(r"^/channels/[^/]+/interactions/[^/]+/ack$")

    def __init__(
        self, me_id: str = "bot-1", base: str = "https://fake.invalid",
        token: str = "slimbot_fake", user_agent: str = "fake/1.0",
    ) -> None:
        super().__init__(base, token, user_agent)
        self.calls: list[tuple[str, str, Any, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.ephemerals: list[dict[str, Any]] = []
        self.component_edits: list[dict[str, Any]] = []
        self.acks: list[str] = []
        self._responses: dict[tuple[str, str], Any] = {}
        self._response_headers: dict[tuple[str, str], dict[str, str]] = {}
        self._next_seq = 1
        self.respond("GET", "/me", {"id": me_id})
        self.respond("GET", "/channels", [])
        self.respond("GET", "/members", [])
        self.respond("GET", "/roles", [])
        self.respond("PUT", "/bots/commands", None)
        self.respond("PUT", "/bots/ui", None)

    async def download(self, path: str, *, max_bytes: int = 10 * 1024 * 1024) -> bytes:  # type: ignore[override]
        """Answers from a `respond("GET", path, b"...")` stub; an `ApiError` stub raises, like a failed download."""
        self.calls.append(("GET", path, None, None))
        body = self._queued(self._responses[("GET", path)]) if ("GET", path) in self._responses else None
        if body is None:
            raise KeyError(f"FakeAsyncClient: no download queued for GET {path} - call .respond() first")
        if len(body) > max_bytes:
            raise ResponseTooLarge(max_bytes)
        return body

    def respond(self, method: str, path: str, response: Any) -> None:
        """Queues `response` (or, if callable, its return value) for every future `method path` call."""
        self._responses[(method, path)] = response

    def respond_headers(self, method: str, path: str, headers: dict[str, str]) -> None:
        """Response headers handed to `on_headers` on every future `method path` call."""
        self._response_headers[(method, path)] = headers

    async def call(  # type: ignore[override]
        self, method: str, path: str, body: Any = None, *, params: Any = None, headers: Any = None,
        on_headers: Any = None, **_kwargs: Any,
    ) -> Any:
        self.calls.append((method, path, body, params))
        if on_headers is not None and (method, path) in self._response_headers:
            on_headers(self._response_headers[(method, path)])
        seq = self._record_send(method, path, body)
        self._record_ephemeral(method, path, body)
        if self._record_component_call(method, path, body):
            return self._component_response(method, body)
        key = self._response_key(method, path, params)
        if key in self._responses:
            return self._queued(self._responses[key])
        if seq is not None:
            return {"id": (body or {}).get("id"), "seq": seq, **self._poll_of(body or {})}
        found, default = self._default_response(method, path, body)
        if found:
            return default
        raise KeyError(f"FakeAsyncClient: no response queued for {method} {path} - call .respond() first")

    def _response_key(self, method: str, path: str, params: Any) -> tuple[str, str]:
        """A stub for `path?query` (keys in sorted order) wins over one for the bare `path`."""
        if params:
            query = "&".join(f"{k}={v}" for k, v in sorted(params.items()) if v is not None)
            if (method, f"{path}?{query}") in self._responses:
                return method, f"{path}?{query}"
        return method, path

    def _record_send(self, method: str, path: str, body: Any) -> int | None:
        """Numbers and records a message send; None for any other call."""
        if method != "POST" or self._MESSAGE_ROUTE.match(path) is None:
            return None
        seq = self._next_seq
        self._next_seq += 1
        self.sent.append({"channel_id": path.split("/")[2], "seq": seq, **(body or {})})
        return seq

    @staticmethod
    def _poll_of(body: dict[str, Any]) -> dict[str, Any]:
        """The `poll` part of the stored message, for a poll."""
        if "question" not in body:
            return {}
        options = [{"position": at, "label": label, "votes": 0} for at, label in enumerate(body["options"])]
        same = {key: body.get(key) for key in ("question", "close_at", "multiple", "ranked")}
        return {"poll": {**same, "options": options, "total_votes": 0, "closed": False}}

    def _record_ephemeral(self, method: str, path: str, body: Any) -> None:
        if method == "POST" and self._EPHEMERAL_ROUTE.match(path) is not None:
            self.ephemerals.append({"channel_id": path.split("/")[2], **(body or {})})

    def _record_component_call(self, method: str, path: str, body: Any) -> bool:
        """Records a button edit or ack; True when `path` was one of those two routes."""
        if method == "PUT" and self._COMPONENTS_ROUTE.match(path) is not None:
            _, _, channel_id, _, message_id, _ = path.split("/")
            self.component_edits.append({"channel_id": channel_id, "message_id": message_id, **(body or {})})
            return True
        if method == "POST" and self._ACK_ROUTE.match(path) is not None:
            self.acks.append(path.split("/")[4])
            return True
        return False

    @staticmethod
    def _component_response(method: str, body: Any) -> Any:
        return {"components": (body or {}).get("components", [])} if method == "PUT" else None

    @staticmethod
    def _queued(response: Any) -> Any:
        if isinstance(response, BaseException):
            raise response
        return response() if callable(response) else response

    def _default_response(self, method: str, path: str, body: Any) -> tuple[bool, Any]:
        """What the real server answers to a route no test queued: `(True, response)`, or `(False, None)` if unknown."""
        if method == "POST" and self._EPHEMERAL_ROUTE.match(path) is not None:
            return True, {"id": f"ephemeral-{len(self.ephemerals)}", "channel_id": path.split("/")[2], **(body or {})}
        if method in ("PUT", "DELETE") and "/roles/" in path:
            return True, None
        if path.startswith("/members/") and path.endswith("/timeout"):
            if method == "DELETE":
                return True, None
            if method == "PUT":
                until = int((time.time() + (body or {})["duration_seconds"]) * 1000)
                return True, {"user_id": path.split("/")[2], "until": until}
        if path.startswith("/messages/") and (method, path.rsplit("/", 1)[1]) in (("POST", "end"), ("DELETE", "reactions")):
            return True, None
        if method == "POST" and path.startswith("/connectors/me/runs/"):
            return True, None
        if method == "DELETE" and path.startswith("/channels/") and "/messages/" in path:
            return True, None
        if path.startswith("/channels/") and "/watch-session" in path and method != "GET":
            return True, None
        return False, None

    async def aclose(self) -> None:
        """Closes the real httpx client `AsyncClient.__init__` opened underneath, even though `call` never uses it."""
        await super().aclose()


class FakeVoiceSession:
    """A fake `VoiceSession`: records what a bot published and whether it left, no LiveKit or network involved."""

    def __init__(self, channel_id: str, *, can_publish: bool = True) -> None:
        self.channel_id = channel_id
        self.can_publish = can_publish
        self.rtc: Any = None
        self.heartbeat_started = False
        self.published: dict[str, Any] | None = None
        self.publish_count = 0
        self.unpublish_count = 0
        self.left = False
        self.lost = False
        self._disconnect_callbacks: list[Callable[[], Awaitable[Any]]] = []

    def start_heartbeat(self) -> None:
        self.heartbeat_started = True

    def on_disconnect(self, callback: Callable[[], Awaitable[Any]]) -> None:
        self._disconnect_callbacks.append(callback)

    async def simulate_disconnect(self) -> None:
        """What a real session does when the room drops: marks it lost and runs the `on_disconnect` callbacks."""
        self.lost = True
        for callback in self._disconnect_callbacks:
            await callback()

    async def publish_screen_share(
        self, *, width: int, height: int, sample_rate: int = 48000, num_channels: int = 2,
        video_max_bitrate: int | None = None, video_max_framerate: float | None = None,
        audio_max_bitrate: int | None = None, simulcast: bool = False, audio_queue_ms: int | None = None,
        video_codec: str | None = None, video_encoder: str | None = None,
    ) -> tuple[Any, Any]:
        if not self.can_publish:
            raise VoiceError("this token cannot publish - the bot needs SPEAK in this channel")
        self.publish_count += 1
        self.published = {
            "width": width, "height": height, "sample_rate": sample_rate, "num_channels": num_channels,
            "video_max_bitrate": video_max_bitrate, "video_max_framerate": video_max_framerate,
            "audio_max_bitrate": audio_max_bitrate, "simulcast": simulcast, "audio_queue_ms": audio_queue_ms,
            "video_codec": video_codec, "video_encoder": video_encoder,
        }
        return FakeVideoSource(), FakeAudioSource()

    async def unpublish_screen_share(self) -> None:
        if self.published is not None:
            self.unpublish_count += 1
            self.published = None

    async def leave(self) -> None:
        self.left = True


class FakeVideoSource:
    """Stands in for a real `VideoSource`: `capture_frame` (sync, like the real one) just counts frames."""

    def __init__(self) -> None:
        self.frame_count = 0

    def capture_frame(self, *_args: Any, **_kwargs: Any) -> None:
        self.frame_count += 1


class FakeAudioSource:
    """Stands in for a real `AudioSource`: `capture_frame` (async, like the real one) counts frames, `clear_queue` counts clears."""

    queued_duration = 0.0  # it plays everything the moment it is given, so nothing ever waits in its queue

    def __init__(self) -> None:
        self.frame_count = 0
        self.clear_count = 0

    async def capture_frame(self, *_args: Any, **_kwargs: Any) -> None:
        self.frame_count += 1

    def clear_queue(self) -> None:
        self.clear_count += 1


class FakeVoice:
    """A fake `bot.voice`: `join()` hands back a `FakeVoiceSession` instead of a real LiveKit room."""

    def __init__(
        self, *, can_publish: bool = True, member_channels: dict[str, str] | None = None,
        join_error: VoiceError | None = None,
    ) -> None:
        self.can_publish = can_publish
        self.sessions: list[FakeVoiceSession] = []
        self.member_channels = dict(member_channels or {})
        self.join_error = join_error

    async def join(self, channel_id: str) -> FakeVoiceSession:
        if self.join_error is not None:
            raise self.join_error
        session = FakeVoiceSession(channel_id, can_publish=self.can_publish)
        self.sessions.append(session)
        return session

    async def find_member(self, user_id: str) -> str | None:
        """The channel id `member_channels` says `user_id` is in, or None - set it directly in a test."""
        return self.member_channels.get(user_id)

    def forget_members(self) -> None:
        """Does nothing: a test sets `member_channels` itself, and a reconnect has no frames to have missed."""

    async def leave_all(self) -> None:
        for session in self.sessions:
            if not session.left:
                await session.leave()


def human(user_id: str, username: str | None = None, display_name: str | None = None, **extra: Any) -> dict[str, Any]:
    """The user dict a `GET /users/{id}` or `GET /members` answers with for a plain person."""
    username = username or user_id
    return {
        "id": user_id, "username": username, "display_name": display_name or username.title(),
        "is_bot": False, "is_webhook": False, **extra,
    }


def wire_bot(bot: Any, client: FakeAsyncClient, *, me_id: str | None = None, db_name: str | None = None) -> None:
    """Points `bot` at `client` with a fresh Space and AuthorFilter, and (with `db_name`) an unopened temp-dir store path."""
    bot.client = client
    bot.space = Space(client)
    bot.authors = AuthorFilter(client, space=bot.space)
    if me_id is not None:
        bot.me_id = me_id
    if db_name is not None:
        bot.store = None
        bot.data_path = os.path.join(tempfile.mkdtemp(), db_name)


async def feed_frame(bot: Any, frame: dict[str, Any]) -> None:
    """Hands `frame` to `bot` as the gateway loop does, then waits for the handler tasks that frame started."""
    before = set(bot._background_tasks)
    await bot._handle_frame(frame)
    await asyncio.gather(*(bot._background_tasks - before), return_exceptions=True)


def handle_frame(bot: Any, frame: dict[str, Any]) -> None:
    """Drives one gateway frame through `bot` to completion."""
    asyncio.run(feed_frame(bot, frame))


def run_module_tests(namespace: dict[str, Any]) -> None:
    """The `__main__` runner for a test script: runs every `test_*` callable in `namespace` and prints the tally."""
    tests: list[Callable[[], Any]] = [v for k, v in list(namespace.items()) if k.startswith("test_") and callable(v)]
    for test in tests:
        test()
        print(f"PASS: {test.__name__}")
    print(f"all {len(tests)} tests passed")


def mentions_in(content: str) -> set[str]:
    """The names slim-m would read as mentions in `content`, on a released server or the next; a role keeps its brackets."""
    return {mention[1:] for _, mention in mentions_read(as_stored(content))}
