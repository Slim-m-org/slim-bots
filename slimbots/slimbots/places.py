"""Where a bot limited by SLIMM_CHANNELS answers, and what it says to a command typed anywhere else; see docs/framework.md."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from .context import Context, permissions_of
from .http import ApiError, is_token_revoked
from .permissions import Permissions
from .commands import split_first_word

if TYPE_CHECKING:
    from .bot import Bot
    from .commands import Command
    from .models import Member

log = logging.getLogger("slimbots")

POINTER_SECONDS = 60
MAX_NAMED = 3
MOVED_NOTE = "I answered in a private message."


class Places:
    """What a bot has learned about channels outside its own, and whom it pointed elsewhere lately."""

    def __init__(self, bot: Bot) -> None:
        self._bot = bot
        self._private: set[str] = set()
        self._parents: dict[str, str | None] = {}
        self._pointed: dict[str, float] = {}

    def answering(self) -> list[str] | None:
        """The channels this bot answers commands in; None when it is not limited, which is every channel it can view."""
        bot = self._bot
        if bot.channels is None:
            return None
        calls: set[str] = set()
        if bot.listen_voice_chats and bot.space is not None:
            calls = {channel.id for channel in bot.space.channels.values() if channel.hosts_call}
        return sorted(bot.channels | calls)

    async def is_private(self, channel_id: str) -> bool:
        """Whether `channel_id` is a one to one chat with this bot; a group conversation is not one."""
        if channel_id in self._private:
            return True
        if self._bot.space is not None and channel_id in self._bot.space.channels:
            return False
        try:
            listed = await self._read("/dms")
            self._private.update(dm["channel_id"] for dm in listed or [] if dm.get("group") is None)
        except (ApiError, KeyError, TypeError, AttributeError) as err:
            _reraise_revoked(err)
            log.warning("could not tell whether %s is a private chat: %s", channel_id, err)
        return channel_id in self._private

    async def is_own_thread(self, channel_id: str) -> bool:
        """Whether `channel_id` is a thread of a channel this bot answers in."""
        return await self._parent_of(channel_id) in (self.answering() or ())

    async def _parent_of(self, channel_id: str) -> str | None:
        """The channel a thread hangs off, None for anything else."""
        if channel_id not in self._parents:
            try:
                data = await self._read(f"/channels/{channel_id}/thread-parent")
                self._parents[channel_id] = data.get("parent_channel_id")
            except (ApiError, TypeError, AttributeError) as err:
                _reraise_revoked(err)
                return None
        return self._parents[channel_id]

    async def _read(self, path: str) -> Any:
        assert self._bot.client is not None
        return await self._bot.client.call("GET", path)

    async def _open_to(self, member_id: str) -> list[str]:
        """The configured channels this member could type a command in: a private chat gives nobody more than that."""
        needed = Permissions.VIEW_CHANNEL | Permissions.SEND_MESSAGES
        seen = []
        for channel_id in sorted(self._bot.channels or ()):
            if Permissions.contains(await permissions_of(self._bot, member_id, channel_id), needed):
                seen.append(channel_id)
        return seen

    async def where(self, member_id: str) -> str | None:
        """`#a or #b` for the channels this member can use the bot in, None when none can be named."""
        assert self._bot.space is not None
        known = self._bot.space.channels
        names = [f"#{known[c].name}" for c in await self._open_to(member_id) if c in known][:MAX_NAMED]
        if not names:
            return None
        return " or ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)

    def _may_point(self, member_id: str) -> bool:
        now = self._bot._clock()
        last = self._pointed.get(member_id)
        if last is not None and now - last < POINTER_SECONDS:
            return False
        self._pointed = {m: at for m, at in self._pointed.items() if now - at < POINTER_SECONDS}
        self._pointed[member_id] = now
        return True

    async def command_elsewhere(self, message: dict[str, Any], channel_id: str) -> None:
        """A message from a channel a limited bot does not answer in: its own commands are never met with silence."""
        bot = self._bot
        assert bot.authors is not None
        author_id = message.get("author_id")
        content = message.get("content") or ""
        invocation = bot._strip_invocation(content)
        if not author_id or author_id == bot.me_id or invocation is None:
            return
        word, raw_args = split_first_word(invocation)
        command = bot.get_command(word)
        if command is None or await bot.authors.is_automated(author_id):
            return
        private = await self.is_private(channel_id)
        if not private:
            if await self.is_own_thread(channel_id):
                await bot.process_message(message)
                return
            # Every bot has a `help`, so a bare one is nobody's in particular; `@name help` still is.
            shared = command.name == "help" and content.startswith(bot.prefix)
            if shared or bot._is_dropped_by_prefix(message, word):
                return
        author = await bot._resolve_author(author_id)
        if author is None:
            return
        ctx = Context(
            bot=bot, message=message, author=author, channel_id=channel_id,
            command=command, invoked_with=word, raw_args=raw_args,
        )
        ctx.is_dm = private
        await (self._in_private(ctx, command) if private else self._in_another_channel(ctx, command))

    async def _may_run_privately(self, ctx: Context, command: Command) -> bool:
        if not command.runs_in_private(ctx.raw_args):
            return False
        ctx.home = next(iter(await self._open_to(ctx.author.id)), None)
        return ctx.home is not None

    async def _in_private(self, ctx: Context, command: Command) -> None:
        if await self._may_run_privately(ctx, command):
            await self._bot._invoke(ctx, command)
        else:
            await ctx.use_in_channel()

    async def _in_another_channel(self, ctx: Context, command: Command) -> None:
        if await self._may_run_privately(ctx, command):
            typed_in = ctx.channel_id
            if await self._move(ctx):
                await self._bot._invoke(ctx, command)
                if self._may_point(ctx.author.id):
                    await self._whisper(ctx, typed_in, MOVED_NOTE, else_dm=False)
                return
        if not self._may_point(ctx.author.id):
            return
        where = await self.where(ctx.author.id)
        text = f"I answer in {where}." if where else "I don't answer in this channel."
        await self._whisper(ctx, ctx.channel_id, text, else_dm=True)

    async def _move(self, ctx: Context) -> bool:
        """Turns `ctx` to the private chat with its author; False when there is none to be had."""
        assert self._bot.client is not None
        try:
            dm = await self._bot.client.open_dm(ctx.author.id)
        except ApiError as err:
            _reraise_revoked(err)
            log.warning("could not open a private chat with %s: %s", ctx.author.id, err)
            return False
        self._private.add(dm.channel_id)
        ctx.channel_id = dm.channel_id
        ctx.message = {**ctx.message, "channel_id": dm.channel_id}
        ctx.is_dm = ctx.moved = True
        return True

    async def _whisper(self, ctx: Context, channel_id: str | None, text: str, *, else_dm: bool) -> None:
        """Says `text` where the command was typed, only to its author; by private message when the server will not."""
        client = self._bot.client
        assert client is not None and channel_id is not None
        try:
            await client.send_ephemeral(channel_id, ctx.message["id"], text)
        except ApiError as err:
            _reraise_revoked(err)
            if not else_dm:
                return
            try:
                await client.send((await client.open_dm(ctx.author.id)).channel_id, text)
            except ApiError as again:
                _reraise_revoked(again)
                log.warning("could not tell %s where the bot answers: %s", ctx.author.id, again)


def _reraise_revoked(err: BaseException) -> None:
    if is_token_revoked(err):
        raise err


async def cannot_send(bot: Bot, channel_id: str) -> bool:
    """Whether the bot itself lacks the right to write in `channel_id`; False when that cannot be read."""
    assert bot.client is not None
    try:
        data = await bot.client.channel_permissions(channel_id)
        return not Permissions.contains(int(data["permissions"]), Permissions.SEND_MESSAGES)
    except (ApiError, KeyError, TypeError, ValueError) as err:
        _reraise_revoked(err)
        return False


async def help_footer(bot: Bot, member: Member) -> str | None:
    """The line under `help` in a private chat, when some commands are not for it."""
    if all(command.runs_in_private("") for command in bot.unique_commands()):
        return None
    where = await bot.places.where(member.id)
    return f"The other commands work in {where}." if where else "The other commands only work in a channel."
