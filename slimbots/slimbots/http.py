"""The async REST side of `Bot`, on httpx rather than `Client`'s urllib; see docs/framework.md for why."""

from __future__ import annotations

import asyncio
import logging
import math
import time
import urllib.parse
import uuid
from typing import Any, Awaitable, Callable, Iterable, Mapping

import httpx

from .client import base_url_problem, socket_url
from .components import Rows
from .components import to_wire as components_to_wire
from .look import PictureError, PictureSource, read_picture
from .mentions import cut_message, limit_message
from .models import Attachment, DmConversation, Message
from .text import clip

DEFAULT_TIMEOUT = 15.0
MAX_RETRY_AFTER = 15.0
DEFAULT_DOWNLOAD_BYTES = 10 * 1024 * 1024
MAX_POLL_QUESTION = 300
MAX_POLL_OPTION = 100
log = logging.getLogger(__name__)

MAX_ERROR_CHARS = 200
WEB_PAGE = "a web page instead of an answer, so not from slim-m itself"

# The fixed words of slim-m's routes; any other part of a path is an id or something a member typed.
ROUTE_WORDS = frozenset((
    "ack", "attachments", "avatar", "banner", "canvas", "channels", "commands", "components", "ephemeral-messages", "heartbeat",
    "interactions", "me", "members", "messages", "ops", "permissions", "pin", "pins", "polls", "reactions", "roles", "roster",
    "rosters", "runs", "sync", "thread", "tick", "timeout", "token", "ui", "voice", "vote", "end", "watch-session", "ws-ticket",
))


class ApiError(Exception):
    """An HTTP error response (`status` set), or a network failure (`status` None); `retry_after` is the wait a 429 asked for."""

    def __init__(self, status: int | None, body: Any = None, *, retry_after: float | None = None) -> None:
        self.status = status
        self.body = body
        self.retry_after = retry_after
        super().__init__(f"HTTP {status}: {self._in_one_line()}" if status else f"network error: {body}")

    @property
    def reason(self) -> str | None:
        """The server's short `error` string, when the body is the usual `{"error": ...}` shape."""
        return self.body.get("error") if isinstance(self.body, dict) else None

    @property
    def missing(self) -> list[str]:
        """The permissions the server says this bot lacks, such as `["KICK_MEMBERS"]`; empty when it names none."""
        named = self.body.get("missing") if isinstance(self.body, dict) else None
        return [str(name) for name in named] if isinstance(named, list) else []

    def _in_one_line(self) -> str:
        """The server's own sentence and the permissions it misses; a proxy's web page is named, never quoted."""
        if self.reason:
            return f"{self.reason} (missing: {', '.join(self.missing)})" if self.missing else str(self.reason)
        text = " ".join(str(self.body).split())
        if text[:MAX_ERROR_CHARS].lower().startswith(("<!doctype", "<html", "<?xml", "<head")) or "<html" in text[:MAX_ERROR_CHARS].lower():
            return WEB_PAGE
        return text[:MAX_ERROR_CHARS]


class ResponseTooLarge(ApiError):
    """A download that would pass the caller's `max_bytes`; `status` is None because no HTTP error came back."""

    def __init__(self, limit: int) -> None:
        super().__init__(None, f"the response is larger than {limit} bytes")
        self.limit = limit


def is_token_revoked(err: BaseException) -> bool:
    return isinstance(err, ApiError) and err.status == 401


def is_forbidden(err: BaseException) -> bool:
    return isinstance(err, ApiError) and err.status == 403


def is_not_found(err: BaseException) -> bool:
    """The server itself says it is gone; a proxy's bare 404 while the server restarts says nothing about that."""
    return isinstance(err, ApiError) and err.status == 404 and err.reason is not None


def is_rate_limited(err: BaseException) -> bool:
    return isinstance(err, ApiError) and err.status == 429


RETRYABLE_STATUSES = frozenset({500, 502, 503, 504})


def is_unexplained_refusal(err: BaseException) -> bool:
    """A 4xx that carries no slim-m `{"error"}` body, such as a reverse proxy's plain 404 while the server restarts; the server did not say it."""
    return isinstance(err, ApiError) and err.status is not None and 400 <= err.status < 500 and err.reason is None


def is_retryable(err: BaseException) -> bool:
    """A 429 is worth retrying only when it names a wait; one without is a quota that waiting does not lift.
    A 501 or 507 is the server's final answer, so only 500, 502, 503, 504, a network error and a proxy's bodiless 404 retry."""
    if not isinstance(err, ApiError):
        return False
    if err.status == 429:
        return err.retry_after is not None
    if err.status == 404:
        return is_unexplained_refusal(err)
    return err.status is None or err.status in RETRYABLE_STATUSES


def is_refusal(err: BaseException) -> bool:
    """The server itself said no, so sending the same again cannot help; a 429, an outage, a proxy's bare 4xx or a revoked token is not that."""
    if not isinstance(err, ApiError) or is_rate_limited(err) or is_token_revoked(err):
        return False
    return err.status is not None and 400 <= err.status < 500 and err.reason is not None


def _is_channel_refusal(err: BaseException) -> bool:
    """The server's own 403 or 404: the bot may not write there now, or the channel is gone."""
    return is_forbidden(err) and is_refusal(err) or is_not_found(err)


def delivery_id(key: str) -> str:
    """The message id for the post `key` names: sending it again after a doubtful outcome cannot post it twice."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))


def _retry_after(response: httpx.Response, detail: Any) -> float | None:
    """The seconds a response asks the caller to wait, from `Retry-After` or the body's `retry_after_seconds`."""
    asked: list[Any] = [response.headers.get("retry-after"), detail.get("retry_after_seconds") if isinstance(detail, dict) else None]
    for raw in asked:
        try:
            seconds = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    return None


def _error_from_response(response: httpx.Response) -> ApiError:
    try:
        detail = response.json()
    except ValueError:
        detail = response.text
    return ApiError(response.status_code, detail, retry_after=_retry_after(response, detail))


def route_of(path: str) -> str:
    """`path` as a log may show it: `/messages/*/reactions/*`, with no id, no typed word and no query."""
    first, *rest = path.partition("?")[0].strip("/").split("/")
    return "/" + "/".join([first, *(part if part in ROUTE_WORDS else "*" for part in rest)])


def _seg(value: str) -> str:
    """One path segment, so text a member typed cannot add a slash, a dot segment or a query to the request.
    A lone `.` or `..` is left unescaped by `quote` and collapsed by httpx, so it is refused as a 404, which no id or emoji ever is."""
    text = str(value)
    if text in (".", ".."):
        raise ApiError(404, {"error": "not found"})
    return urllib.parse.quote(text, safe="")


def _backoff(attempt: int, base_delay: float, max_delay: float) -> float:
    return min(base_delay * (2**attempt), max_delay)


def _wait_before_retry(
    err: ApiError, attempt: int, base_delay: float, max_delay: float, max_retry_after: float, only_unprocessed: bool,
) -> float | None:
    """Seconds to wait before retrying `err`, or None when retrying cannot help or the server asked for too long a wait.
    `only_unprocessed` allows just the 429 that names a wait, which the server answers before acting."""
    if err.status == 429:
        asked = err.retry_after
        return asked if asked is not None and asked <= max_retry_after else None
    if only_unprocessed or not is_retryable(err):
        return None
    return _backoff(attempt, base_delay, max_delay)


def _rich(attachment_ids: list[str] | None, embeds: list[dict[str, Any]] | None) -> dict[str, Any]:
    """The optional files and embeds of a private message, left out of the body when empty."""
    return {
        **({"attachment_ids": attachment_ids} if attachment_ids else {}),
        **({"embeds": embeds} if embeds else {}),
    }


class AsyncClient:
    """An authenticated async slim-m REST client for one bot token."""

    def __init__(self, base: str, token: str, user_agent: str, *, timeout: float = DEFAULT_TIMEOUT) -> None:
        if not base or not token:
            raise ValueError("an AsyncClient needs both a base URL and a token")
        problem = base_url_problem(base)
        if problem is not None:
            raise ValueError(problem)
        self.base = base.rstrip("/")
        self.token = token
        self.user_agent = user_agent
        # The level a call that finally failed is logged at; a bot without a connection lowers it, its outage line says it already.
        self.failure_level = logging.INFO
        self._http = httpx.AsyncClient(
            base_url=self.base,
            timeout=timeout,
            headers={"authorization": f"Bearer {token}", "user-agent": user_agent},
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> AsyncClient:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()

    def socket_url(self) -> str:
        return socket_url(self.base)

    async def _send_once(
        self, method: str, path: str, body: Any, params: dict[str, Any] | None,
        headers: dict[str, str] | None, raw_body: bytes | None,
    ) -> httpx.Response:
        if raw_body is not None:
            return await self._http.request(method, path, content=raw_body, params=params, headers=headers)
        return await self._http.request(method, path, json=body, params=params, headers=headers)

    async def call(
        self, method: str, path: str, body: Any = None, *, params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None, raw_body: bytes | None = None,
        retries: int = 5, base_delay: float = 0.5, max_delay: float = 8.0, max_retry_after: float = MAX_RETRY_AFTER,
        only_unprocessed: bool = False, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        on_headers: Callable[[Mapping[str, str]], None] | None = None,
    ) -> Any:
        """One authenticated call, retrying an uncertain outcome and a 429 that names a wait; `raw_body` sends bytes as-is.
        `only_unprocessed` retries just that 429, for a write with no idempotency key; `on_headers` gets the success response's headers."""
        attempt = 0
        while True:
            try:
                response = await self._send_once(method, path, body, params, headers, raw_body)
            except httpx.HTTPError as err:
                failure = ApiError(None, str(err) or type(err).__name__)
                if attempt >= retries or only_unprocessed:
                    self._note_failure(method, path, failure)
                    raise failure from err
                wait = _backoff(attempt, base_delay, max_delay)
            else:
                if response.status_code < 400:
                    if on_headers is not None:
                        on_headers(response.headers)
                    return response.json() if response.content else None
                failure = _error_from_response(response)
                wait = _wait_before_retry(failure, attempt, base_delay, max_delay, max_retry_after, only_unprocessed)
                if attempt >= retries or wait is None:
                    self._note_failure(method, path, failure)
                    raise failure
            await sleep(wait)
            attempt += 1

    def _note_failure(self, method: str, path: str, failure: ApiError) -> None:
        """One line for a call that will not be tried again, so a handler that swallows it still leaves a trace."""
        log.log(self.failure_level, "%s %s failed: %s", method, route_of(path), failure)

    async def download(self, path: str, *, max_bytes: int = DEFAULT_DOWNLOAD_BYTES) -> bytes:
        """The raw body of `GET path` with `call`'s auth and base URL, within DEFAULT_TIMEOUT; `ApiError` on failure, `ResponseTooLarge` past `max_bytes`."""
        chunks: list[bytes] = []
        size = 0
        try:
            async with asyncio.timeout(DEFAULT_TIMEOUT), self._http.stream("GET", path) as response:
                if response.status_code >= 400:
                    await response.aread()
                    raise _error_from_response(response)
                declared = response.headers.get("content-length")
                if declared is not None and declared.isdigit() and int(declared) > max_bytes:
                    raise ResponseTooLarge(max_bytes)
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise ResponseTooLarge(max_bytes)
                    chunks.append(chunk)
        except TimeoutError as err:
            raise ApiError(None, "the download timed out") from err
        except httpx.HTTPError as err:
            raise ApiError(None, str(err) or type(err).__name__) from err
        return b"".join(chunks)

    async def me(self) -> Any:
        return await self.call("GET", "/me")

    async def ws_ticket(self) -> str:
        ticket = await self.call("POST", "/auth/ws-ticket")
        return ticket["ticket"]

    async def get_user(self, user_id: str) -> Any:
        return await self.call("GET", f"/users/{_seg(user_id)}")

    async def list_members(self, *, after: str | None = None, limit: int = 200) -> Any:
        params: dict[str, Any] = {"limit": limit}
        if after:
            params["after"] = after
        return await self.call("GET", "/members", params=params)

    async def member_permissions(self, user_id: str, *, channel_id: str | None = None) -> Any:
        """A member's effective permission bits, deployment-wide or in `channel_id`; a bot may read these without MANAGE_ROLES."""
        params = {"channel_id": channel_id} if channel_id is not None else None
        return await self.call("GET", f"/members/{_seg(user_id)}/permissions", params=params)

    async def channel_permissions(self, channel_id: str) -> Any:
        """The bot's own effective permission bits in `channel_id`, all zero when it cannot view it."""
        return await self.call("GET", f"/channels/{_seg(channel_id)}/permissions")

    async def list_channels(self) -> Any:
        return await self.call("GET", "/channels")

    async def list_roles(self) -> Any:
        return await self.call("GET", "/roles")

    async def assign_role(self, user_id: str, role_id: str) -> None:
        await self.call("PUT", f"/members/{_seg(user_id)}/roles/{_seg(role_id)}")

    async def unassign_role(self, user_id: str, role_id: str) -> None:
        await self.call("DELETE", f"/members/{_seg(user_id)}/roles/{_seg(role_id)}")

    async def time_out_member(self, user_id: str, duration_seconds: int, *, reason: str | None = None) -> Any:
        """Needs KICK_MEMBERS; returns `{user_id, until}`, `until` in Unix milliseconds. The server caps it at 28 days."""
        return await self.call(
            "PUT", f"/members/{_seg(user_id)}/timeout", {"duration_seconds": duration_seconds, "reason": reason},
        )

    async def lift_member_timeout(self, user_id: str) -> None:
        """Needs KICK_MEMBERS; idempotent, so lifting one that already lapsed is not an error."""
        await self.call("DELETE", f"/members/{_seg(user_id)}/timeout")

    async def send(
        self, channel_id: str, content: str, *, message_id: str | None = None, reply_to_id: str | None = None,
        attachment_ids: list[str] | None = None, embeds: list[dict[str, Any]] | None = None,
        fallback_content: str | None = None, components: Rows | None = None, repost_of_author_id: str | None = None,
        mentions: Iterable[str] = (),
    ) -> Message:
        """Posts a message under a stable id; a 400 with `embeds` set retries once as plain `fallback_content`, buttons kept.
        Only `mentions` stay mentions; `repost_of_author_id` hides the quote from members who blocked its author (an older server ignores it)."""
        message_id = message_id or str(uuid.uuid4())
        mentions = tuple(mentions)
        body: dict[str, Any] = {"id": message_id, "content": limit_message(content, mentions)}
        if reply_to_id:
            body["reply_to_id"] = reply_to_id
        if attachment_ids:
            body["attachment_ids"] = attachment_ids
        if embeds:
            body["embeds"] = embeds
        if components:
            body["components"] = components_to_wire(components)
        if repost_of_author_id:
            body["repost_of_author_id"] = repost_of_author_id
        try:
            data = await self.call("POST", f"/channels/{_seg(channel_id)}/messages", body)
        except ApiError as err:
            if err.status != 400 or not embeds or fallback_content is None:
                raise
            log.warning("the server refused the embed (%s); sending %s as plain text", err.reason, message_id)
            plain = {key: value for key, value in body.items() if key != "embeds"}
            data = await self.call("POST", f"/channels/{_seg(channel_id)}/messages", {**plain, "content": limit_message(fallback_content, mentions)})
        return Message(data, client=self, channel_id=channel_id)

    async def try_send(self, channel_id: str, content: str, **options: Any) -> bool:
        """`send` for a post that may go missing: False, with one log line, when the bot may not write there or the channel is gone.
        Any other fault is raised; `options` are `send`'s."""
        try:
            await self.send(channel_id, content, **options)
        except ApiError as err:
            if not _is_channel_refusal(err):
                raise
            log.warning("could not post in channel %s: %s", channel_id, err)
            return False
        return True

    async def deliver(self, channel_id: str, content: str, *, message_id: str, **options: Any) -> bool:
        """`send` under a fixed id, for a post that must not be lost: False means try again later, True that it is posted or can never be.
        A 403 or 404 is about the channel, so later; a 400 or 413 is about the text, so skip it. `options` are `send`'s."""
        try:
            await self.send(channel_id, content, message_id=message_id, **options)
        except ApiError as err:
            if is_token_revoked(err):
                raise
            skipped = err.status == 413 or (is_refusal(err) and not _is_channel_refusal(err))
            log.warning(
                "message %s for channel %s was %s: %s", message_id, channel_id, "refused and is skipped" if skipped else "not delivered, trying later", err,
            )
            return skipped
        return True

    async def send_ephemeral(
        self, channel_id: str, in_reply_to_id: str, content: str, *,
        attachment_ids: list[str] | None = None, embeds: list[dict[str, Any]] | None = None,
    ) -> Any:
        """Answers the author of `in_reply_to_id` privately; only a rate limit is retried, since a repeat would be a second reply. See docs/framework.md."""
        body = {"in_reply_to_id": in_reply_to_id, "content": cut_message(content), **_rich(attachment_ids, embeds)}
        return await self.call("POST", f"/channels/{_seg(channel_id)}/ephemeral-messages", body, only_unprocessed=True)

    async def send_ephemeral_to_press(
        self, channel_id: str, interaction_id: str, content: str, *,
        attachment_ids: list[str] | None = None, embeds: list[dict[str, Any]] | None = None,
    ) -> Any:
        """Answers whoever pressed the button behind `interaction_id`; only a rate limit is retried, and a separate field from a message anchor."""
        body = {"interaction_id": interaction_id, "content": cut_message(content), **_rich(attachment_ids, embeds)}
        return await self.call("POST", f"/channels/{_seg(channel_id)}/ephemeral-messages", body, only_unprocessed=True)

    async def edit_components(
        self, channel_id: str, message_id: str, components: Rows, *, interaction_id: str | None = None,
    ) -> Any:
        """Replaces the buttons on this bot's own message (`[]` clears them); `interaction_id` answers that press."""
        body: dict[str, Any] = {"components": components_to_wire(components)}
        if interaction_id:
            body["interaction_id"] = interaction_id
        return await self.call("PUT", f"/channels/{_seg(channel_id)}/messages/{_seg(message_id)}/components", body)

    async def ack_interaction(self, channel_id: str, interaction_id: str) -> None:
        """Says a button press was seen and needs no visible answer."""
        await self.call("POST", f"/channels/{_seg(channel_id)}/interactions/{_seg(interaction_id)}/ack")

    async def get_message(self, channel_id: str, message_id: str) -> Message:
        """Fetches one message by id; a channel the bot cannot view answers the same 404 as a missing message."""
        data = await self.call("GET", f"/channels/{_seg(channel_id)}/messages/{_seg(message_id)}")
        return Message(data, client=self, channel_id=channel_id)

    async def edit_message(
        self, channel_id: str, message_id: str, content: str, *, embeds: list[dict[str, Any]] | None = None,
        mentions: Iterable[str] = (),
    ) -> Any:
        """Edits a message; `embeds` replaces its embeds (an empty list clears them), None leaves them.
        As in `send`, only what `mentions` names stays a mention."""
        body: dict[str, Any] = {"content": limit_message(content, mentions)}
        if embeds is not None:
            body["embeds"] = embeds
        return await self.call("PATCH", f"/channels/{_seg(channel_id)}/messages/{_seg(message_id)}", body)

    async def history(
        self, channel_id: str, *, before: int | None = None, around: int | None = None, limit: int = 50,
    ) -> list[Message]:
        """Up to 100 messages, the newest first; the last one's `seq` as `before` reads the page before it, `around` the page around a `seq`."""
        params = {key: value for key, value in (("before", before), ("around", around), ("limit", limit)) if value is not None}
        page = await self.call("GET", f"/channels/{_seg(channel_id)}/messages", params=params)
        return [Message(data, client=self, channel_id=channel_id) for data in page]

    async def delete_message(self, channel_id: str, message_id: str) -> None:
        await self.call("DELETE", f"/channels/{_seg(channel_id)}/messages/{_seg(message_id)}")

    async def add_reaction(self, message_id: str, emoji: str) -> None:
        await self.call("PUT", f"/messages/{_seg(message_id)}/reactions/{_seg(emoji)}")

    async def remove_reaction(self, message_id: str, emoji: str) -> None:
        await self.call("DELETE", f"/messages/{_seg(message_id)}/reactions/{_seg(emoji)}")

    async def reaction_users(self, message_id: str, emoji: str) -> list[str]:
        """The user ids of everybody who left `emoji` on a message, the first one first; read page by page."""
        user_ids: list[str] = []
        after: str | None = None
        while True:
            params = {"limit": 100, **({"after": after} if after else {})}
            page = await self.call("GET", f"/messages/{_seg(message_id)}/reactions/{_seg(emoji)}", params=params)
            user_ids += [user["user_id"] for user in page["users"]]
            after = page.get("next_cursor")
            if not after:
                return user_ids

    async def clear_reactions(self, message_id: str, *, emoji: str | None = None, user_id: str | None = None) -> None:
        """Takes reactions of others off a message: all, one emoji's, or one member's; needs MANAGE_MESSAGES."""
        params = {key: value for key, value in (("emoji", emoji), ("user_id", user_id)) if value is not None}
        await self.call("DELETE", f"/messages/{_seg(message_id)}/reactions", params=params or None)

    async def pin_message(self, channel_id: str, message_id: str) -> None:
        await self.call("PUT", f"/channels/{_seg(channel_id)}/messages/{_seg(message_id)}/pin")

    async def unpin_message(self, channel_id: str, message_id: str) -> None:
        await self.call("DELETE", f"/channels/{_seg(channel_id)}/messages/{_seg(message_id)}/pin")

    async def list_pinned_messages(self, channel_id: str, *, limit: int | None = None) -> Any:
        params = {"limit": limit} if limit else None
        return await self.call("GET", f"/channels/{_seg(channel_id)}/pins", params=params)

    async def open_thread(self, channel_id: str, message_id: str) -> Any:
        return await self.call("POST", f"/channels/{_seg(channel_id)}/messages/{_seg(message_id)}/thread")

    async def send_poll(
        self, channel_id: str, question: str, options: Iterable[str], *, closes_in: float | None = None,
        multiple: bool = False, ranked: bool = False, content: str = "", message_id: str | None = None,
        reply_to_id: str | None = None, mentions: Iterable[str] = (),
    ) -> Message:
        """Posts a poll with 2 to 10 options; `closes_in` seconds from now it ends, at most 31 days, and without it when somebody ends it.
        `multiple` lets everybody pick several, `ranked` lets them put the options in order, `content` is a line above it."""
        body: dict[str, Any] = {
            "id": message_id or str(uuid.uuid4()), "question": clip(question, MAX_POLL_QUESTION),
            "options": [clip(option, MAX_POLL_OPTION) for option in options], "multiple": multiple, "ranked": ranked,
        }
        if content:
            body["content"] = limit_message(content, mentions)
        if closes_in is not None:
            body["close_at"] = int((time.time() + closes_in) * 1000)
        if reply_to_id:
            body["reply_to_id"] = reply_to_id
        data = await self.call("POST", f"/channels/{_seg(channel_id)}/messages/polls", body)
        return Message(data, client=self, channel_id=channel_id)

    async def end_poll(self, message_id: str) -> None:
        """Ends a poll before its time: the bot's own, or any with MANAGE_MESSAGES."""
        await self.call("POST", f"/messages/{_seg(message_id)}/polls/end")

    async def vote_poll(self, message_id: str, option: int) -> None:
        await self.call("PUT", f"/messages/{_seg(message_id)}/polls/vote", {"option": option})

    async def upload_attachment(self, data: bytes, *, filename: str | None = None) -> Attachment:
        """Uploads raw bytes and returns an `Attachment` whose `.id` `send`'s `attachment_ids` accepts."""
        path = "/attachments"
        if filename:
            path += f"?filename={urllib.parse.quote(filename, safe='')}"
        response = await self.call(
            "POST", path, raw_body=data, headers={"content-type": "application/octet-stream"}
        )
        return Attachment(response)

    async def set_avatar(self, picture: PictureSource) -> Any:
        """Sets this account's picture from bytes or a path: a still image of at most 2 MiB; raises `PictureError`."""
        return await self._set_picture("avatar", picture)

    async def clear_avatar(self) -> None:
        await self.call("DELETE", "/me/avatar")

    async def set_banner(self, picture: PictureSource) -> None:
        """Sets the banner behind this account's card, an image or a gif of at most 2 MiB; raises `PictureError`."""
        await self._set_picture("banner", picture)

    async def clear_banner(self) -> None:
        await self.call("DELETE", "/me/banner")

    async def _set_picture(self, kind: str, picture: PictureSource) -> Any:
        data = await read_picture(picture)
        try:
            return await self.call("POST", f"/me/{kind}", raw_body=data, headers={"content-type": "application/octet-stream"})
        except ApiError as err:
            if err.status not in (400, 413):
                raise
            raise PictureError(f"the server refused the {kind}: {err.reason or 'it is too large'}") from err

    async def voice_token(self, channel_id: str) -> Any:
        """Mints a join token for a channel's LiveKit room; see `crates/slimm-server/src/http/voice.rs`."""
        return await self.call("POST", f"/channels/{_seg(channel_id)}/voice/token")

    async def voice_heartbeat(self, channel_id: str) -> None:
        """Refreshes this caller's liveness on a channel's call; send every ~15s while connected."""
        await self.call("POST", f"/channels/{_seg(channel_id)}/voice/heartbeat")

    async def forget_voice_heartbeat(self, channel_id: str) -> None:
        """Tells the server this caller left a channel's call cleanly."""
        await self.call("DELETE", f"/channels/{_seg(channel_id)}/voice/heartbeat")

    async def voice_roster(self, channel_id: str) -> Any:
        """Who is currently connected to a channel's voice room."""
        return await self.call("GET", f"/channels/{_seg(channel_id)}/voice/roster")

    async def get_watch_session(self, channel_id: str) -> Any:
        """What the call is watching and where it is; 404 when nothing is playing or the bot has gone quiet."""
        return await self.call("GET", f"/channels/{_seg(channel_id)}/watch-session")

    async def set_watch_session(
        self, channel_id: str, *, item_id: str, title: str, playing: bool, position_ms: int,
        duration_ms: int | None = None, seeked: bool = False, controller_user_id: str | None = None,
        direct_play: dict[str, Any] | None = None, provider: str | None = None, player: dict[str, Any] | None = None,
    ) -> None:
        """States the call's watch session (decision 0050); a bot-only write that needs this bot on the call's heartbeat.
        `seeked` moves the epoch, a 409 is not retried, no `direct_play` withdraws the offer, `provider="youtube"` names a video id, and `player` is described in docs/framework.md."""
        body: dict[str, Any] = {"item_id": item_id, "title": title, "playing": playing, "position_ms": position_ms}
        if provider is not None:
            body["provider"] = provider
        if duration_ms is not None:
            body["duration_ms"] = duration_ms
        if seeked:
            body["seeked"] = True
        if controller_user_id is not None:
            body["controller_user_id"] = controller_user_id
        if direct_play is not None:
            body["direct_play"] = direct_play
        if player is not None:
            body["player"] = player
        await self.call("PUT", f"/channels/{_seg(channel_id)}/watch-session", body, retries=0)

    async def tick_watch_session(self, channel_id: str, *, playing: bool, position_ms: int) -> None:
        """Re-samples the session; send about every 5 seconds, paused or not, since it is the session's heartbeat."""
        await self.call(
            "POST", f"/channels/{_seg(channel_id)}/watch-session/tick", {"playing": playing, "position_ms": position_ms}, retries=0,
        )

    async def end_watch_session(self, channel_id: str) -> None:
        """Ends this bot's session; leaving the call with `forget_voice_heartbeat` ends it too."""
        await self.call("DELETE", f"/channels/{_seg(channel_id)}/watch-session", retries=0)

    async def list_dms(self) -> list[DmConversation]:
        return [DmConversation(d) for d in await self.call("GET", "/dms")]

    async def open_dm(self, user_id: str) -> DmConversation:
        return DmConversation(await self.call("POST", f"/dms/{_seg(user_id)}"))

    async def close_dm(self, user_id: str) -> None:
        await self.call("DELETE", f"/dms/{_seg(user_id)}")
