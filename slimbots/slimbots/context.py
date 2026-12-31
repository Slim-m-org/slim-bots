"""What a command handler receives: who sent it, where, and how to answer."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from .http import ApiError, is_forbidden, is_refusal, is_token_revoked
from .mentions import MAX_MESSAGE_CHARS
from .permissions import Permissions
from .text import clip

if TYPE_CHECKING:
    from .bot import Bot
    from .commands import Command
    from .components import Rows
    from .embeds import Embed
    from .models import Member, Message

log = logging.getLogger(__name__)

# Internal event: a message outside the bot's channels, which `ctx.confirm()` hears in a private chat or a thread.
MESSAGE_ELSEWHERE = "_message_elsewhere"
TYPING_REFRESH_SECONDS = 4  # comfortably under slim-m's 6-second typing TTL


class _Typing:
    """Keeps a channel's typing indicator alive for `async with ctx.typing():`'s whole body; a failed refresh never reaches the body."""

    def __init__(self, bot: Bot, channel_id: str | None) -> None:
        self._bot = bot
        self._channel_id = channel_id
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> _Typing:
        await self._pulse()
        self._task = asyncio.create_task(self._refresh_loop())
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        assert self._task is not None
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task

    async def _pulse(self) -> None:
        try:
            await self._bot.start_typing(self._channel_id)
        except Exception as err:
            log.warning("could not show typing in %s: %s", self._channel_id, err)

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(TYPING_REFRESH_SECONDS)
            await self._pulse()


async def permissions_of(bot: Bot, user_id: str, channel_id: str | None) -> int:
    """A member's effective bits in `channel_id`, zero when they cannot be read, so a check that fails to ask refuses."""
    if channel_id is None or bot.space is None:
        return Permissions.NONE
    try:
        return await bot.space.permissions_in(user_id, channel_id)
    except (ApiError, KeyError, TypeError, ValueError) as err:
        if is_token_revoked(err):
            raise
        log.warning("could not read a member's permissions in channel %s: %s", channel_id, err)
        return Permissions.NONE


class Context:
    """One invocation of one command."""

    def __init__(
        self, *, bot: Bot, message: dict[str, Any], author: Member, channel_id: str | None,
        command: Command | None = None, invoked_with: str | None = None, raw_args: str = "",
    ) -> None:
        self.bot = bot
        self.message = message
        self.author = author
        self.channel_id = channel_id
        self.command = command
        self.invoked_with = invoked_with
        self.raw_args = raw_args
        # Set only for a bot limited to some channels: a one to one chat, and a command moved there from elsewhere.
        self.is_dm = False
        self.moved = False
        # The channel whose rights count in a private chat.
        self.home: str | None = None

    @property
    def reply_to_id(self) -> str | None:
        """The message a reply hangs off; None once the command was moved to the private chat, where that message is not."""
        return None if self.moved else self.message.get("id")

    @property
    def permission_channel(self) -> str | None:
        """Where the author's rights are checked: a private chat grants none, so there it is the bot's own channel."""
        return (self.is_dm and (self.home or self.bot.channel)) or self.channel_id

    async def use_in_channel(self) -> None:
        """Answers a command that was typed in the private chat and belongs in a channel."""
        where = await self.bot.places.where(self.author.id)
        await self.send(f"Use this in {where}." if where else "This command only works in a channel.")

    @property
    def replayed(self) -> bool:
        """True when this command was typed while the bot was offline and is being run on reconnect."""
        return self.bot.is_replay(self.message)

    @property
    def channel(self) -> Any:
        assert self.bot.space is not None
        return self.bot.space.channels.get(self.channel_id or "")

    def _prepare(self, content: str | None, embed: Embed | None) -> tuple[str, list[dict[str, Any]] | None, str | None]:
        """Body content (never blank - slim-m refuses that) and the fallback text for a server that rejects `embeds`."""
        if embed is None:
            return content or "", None, None
        rendered = clip(embed.render_fallback(), MAX_MESSAGE_CHARS)
        body_content = content if content else rendered
        fallback = f"{content}\n{rendered}" if content else rendered
        return body_content, [embed.to_wire()], fallback

    async def send(
        self, content: str | None = None, *, embed: Embed | None = None, channel_id: str | None = None,
        mentions: Iterable[str] = (), components: Rows | None = None, attachment_ids: list[str] | None = None,
    ) -> Message:
        """Posts in this channel, or `channel_id`; `components` are rows of buttons, `attachment_ids` what `upload_attachment` gave."""
        assert self.bot.client is not None
        target = channel_id or self.channel_id
        assert target is not None, "send() needs a channel_id - this message's own channel_id was missing"
        body_content, embeds, fallback = self._prepare(content, embed)
        options: dict[str, Any] = dict(
            embeds=embeds, fallback_content=fallback, mentions=mentions, components=components, attachment_ids=attachment_ids,
        )
        try:
            return await self.bot.client.send(target, body_content, **options)
        except ApiError as err:
            if target != self.channel_id or not await self._muted(err):
                raise
            return await self._send_private(body_content, options)

    async def reply(
        self, content: str | None = None, *, embed: Embed | None = None, repost_of_author_id: str | None = None,
        mentions: Iterable[str] = (), components: Rows | None = None, attachment_ids: list[str] | None = None,
    ) -> Message:
        """`send`, as a reply to the command."""
        assert self.bot.client is not None
        assert self.channel_id is not None, "reply() needs a channel_id - this message's own channel_id was missing"
        body_content, embeds, fallback = self._prepare(content, embed)
        options: dict[str, Any] = dict(
            embeds=embeds, fallback_content=fallback, repost_of_author_id=repost_of_author_id, mentions=mentions,
            components=components, attachment_ids=attachment_ids,
        )
        try:
            return await self.bot.client.send(self.channel_id, body_content, reply_to_id=self.reply_to_id, **options)
        except ApiError as err:
            if not await self._muted(err):
                raise
            return await self._send_private(body_content, options)

    async def _muted(self, err: ApiError) -> bool:
        """Whether `err` is this channel refusing the bot's own words for want of the right to send."""
        from .places import cannot_send

        if self.is_dm or self.channel_id is None or not is_forbidden(err):
            return False
        return await cannot_send(self.bot, self.channel_id)

    async def _send_private(self, content: str, options: dict[str, Any]) -> Message:
        assert self.bot.client is not None
        dm = await self.bot.client.open_dm(self.author.id)
        return await self.bot.client.send(dm.channel_id, content, **options)

    async def send_poll(self, question: str, options: Iterable[str], **settings: Any) -> Message:
        """Posts a poll in this channel; `settings` are those of `AsyncClient.send_poll`, such as `closes_in=3600`."""
        assert self.bot.client is not None and self.channel_id is not None
        return await self.bot.client.send_poll(self.channel_id, question, options, **settings)

    async def reply_ephemeral(
        self, content: str = "", *, embed: Embed | None = None, attachment_ids: list[str] | None = None,
        public_fallback: bool | str = False,
    ) -> Any:
        """Answers only this message's author, never stored. `public_fallback=True` lets an old server say the same words in the channel;
        a text goes there instead of them, also when a private answer comes too late. See docs/framework.md."""
        assert self.bot.client is not None
        assert self.channel_id is not None, "reply_ephemeral() needs this message's channel_id, which was missing"
        message_id = self.message.get("id")
        assert message_id is not None, "reply_ephemeral() answers a message, and this one has no id"
        if self.is_dm:
            # Nobody else reads it there, and the server refuses this kind for a name another bot holds.
            return await self.reply(content, embed=embed, attachment_ids=attachment_ids)
        try:
            return await self.bot.client.send_ephemeral(
                self.channel_id, message_id, content,
                attachment_ids=attachment_ids, embeds=[embed.to_wire()] if embed else None,
            )
        except ApiError as err:
            if await self._muted(err):
                body, embeds, fallback = self._prepare(content, embed)
                return await self._send_private(body, dict(embeds=embeds, fallback_content=fallback, attachment_ids=attachment_ids))
            if isinstance(public_fallback, str) and (_predates_ephemeral(err) or (is_forbidden(err) and is_refusal(err))):
                return await self.reply(public_fallback)
            if public_fallback is True and _predates_ephemeral(err):
                return await self.reply(content, embed=embed)
            raise

    async def author_permissions(self, channel_id: str | None = None) -> int:
        """The author's effective bits in `channel_id` (default: this command's channel), zero when they cannot be read."""
        return await permissions_of(self.bot, self.author.id, channel_id or self.permission_channel)

    async def author_can(self, permission: int, channel_id: str | None = None) -> bool:
        """Whether the author holds `permission` in `channel_id` (default: this command's channel); False when it cannot be checked."""
        return Permissions.contains(await self.author_permissions(channel_id), permission)

    def typing(self) -> _Typing:
        """`async with ctx.typing():` shows a typing indicator for the block's whole duration, not just one refresh."""
        return _Typing(self.bot, self.channel_id)

    async def confirm(self, prompt: str, *, timeout: float = 30) -> bool:
        """Asks a yes/no question and waits for this author's reply here; True/False, or False on a timeout."""
        await self.reply(f"{prompt} (yes/no)")

        def is_a_yes_or_no_reply(message: dict[str, Any]) -> bool:
            same_place = message.get("channel_id") == self.channel_id and message.get("author_id") == self.author.id
            return same_place and (message.get("content") or "").strip().lower() in ("yes", "no", "y", "n")

        event = "on_raw_message" if self.bot._listens_in(self.channel_id) else MESSAGE_ELSEWHERE
        try:
            message = await self.bot.wait_for(event, check=is_a_yes_or_no_reply, timeout=timeout)
        except asyncio.TimeoutError:
            return False
        return message.get("content", "").strip().lower() in ("yes", "y")


def _predates_ephemeral(err: ApiError) -> bool:
    """An older server's missing route; never a proxy's own 404 page, nor today's 404 for a command deleted before the answer."""
    return err.status == 405 or (err.status == 404 and (not err.body or err.reason == "not found"))
