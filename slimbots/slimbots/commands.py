"""A registered `@bot.command`: argument conversion, cooldowns, and permission gating."""

from __future__ import annotations

import inspect
import re
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping, Sequence

from .arguments import converter_for, named_values, without_none
from .choices import canonical_choice, option_entries, validate_choices
from .exceptions import BadArgument, CheckFailure, CommandOnCooldown, MissingPermissions, MissingRequiredArgument
from .limits import Cooldown
from .mentions import MAX_MESSAGE_CHARS
from .models import Member
from .text import pages

if TYPE_CHECKING:
    from .bot import Bot
    from .context import Context

_NO_DEFAULT = inspect.Parameter.empty
# A role is written `@[Core Team]`, one word although it may hold spaces.
_WORD = re.compile(r"(?:@\[[^\]\n]*\]|\S)+")
_WHITESPACE = re.compile(r"\s+")
_COOLDOWN_BUCKETS = ("user", "channel", "deployment")
_DEPLOYMENT_COOLDOWN_KEY = "*"
MAX_PRIVATE_ANSWERS = 3  # the server refuses a fourth to the same message


def split_first_word(text: str) -> tuple[str, str]:
    """`text`'s first word and the rest after the whitespace that follows it, the rest left exactly as typed."""
    parts = _WHITESPACE.split(text, maxsplit=1)
    return parts[0], parts[1] if len(parts) > 1 else ""


def _handler_params(func: Callable[..., Any]) -> list[inspect.Parameter]:
    """`func`'s parameters after `ctx`, with postponed (string) annotations resolved; one that won't resolve stays a string."""
    namespace = getattr(func, "__globals__", {})
    resolved = []
    for param in list(inspect.signature(func).parameters.values())[1:]:
        if isinstance(param.annotation, str):
            try:
                param = param.replace(annotation=eval(param.annotation, namespace))  # noqa: S307
            except Exception:  # noqa: BLE001 - `converter_for` says what an unresolvable name means
                pass
        if param.kind is not param.VAR_KEYWORD:
            resolved.append(without_none(param))
    return resolved


def _cooldown_key(bucket: str, ctx: Context) -> str:
    """The bucket a cooldown is tracked under: one deployment is one bot process, so `deployment` is a single key."""
    if bucket == "channel":
        return ctx.channel_id or _DEPLOYMENT_COOLDOWN_KEY
    if bucket == "deployment":
        return _DEPLOYMENT_COOLDOWN_KEY
    return ctx.author.id


def _validate_cooldown_bucket(bucket: str) -> str:
    if bucket not in _COOLDOWN_BUCKETS:
        raise ValueError(f"cooldown_bucket must be one of {_COOLDOWN_BUCKETS}, got {bucket!r}")
    return bucket


def _usage_token(param: inspect.Parameter) -> str:
    is_rest = param.annotation is str
    name = param.name
    if param.kind is param.VAR_POSITIONAL:
        return f"[{name}...]"
    if param.default is not _NO_DEFAULT:
        return f"[{name}]"
    return f"<{name}...>" if is_rest else f"<{name}>"


class Command:
    """One `@bot.command`-decorated handler, plus everything it was declared with."""

    def __init__(
        self, func: Callable[..., Awaitable[Any]], *, name: str, aliases: tuple[str, ...] = (),
        help: str | None = None, usage: str | None = None, cooldown: float | None = None,
        cooldown_bucket: str = "user", requires: int | None = None, requires_message: str | None = None, check: Callable[[Context], Any] | None = None,
        choices: Mapping[str, Sequence[str]] | None = None, suggest: Mapping[str, Sequence[str]] | None = None,
        dm: bool = False,
    ) -> None:
        if dm and requires is not None:
            raise ValueError(f"command `{name}` cannot take both `dm=True` and `requires=`: a private chat grants no rights")
        # It concerns only the caller, so a bot limited to some channels also runs it in a private chat.
        self.dm = dm
        self.func = func
        self.name = name
        self.aliases = list(aliases)
        self.help = help or ""
        self.requires = requires
        self.requires_message = requires_message
        self.check = check
        self.cooldown = Cooldown(cooldown) if cooldown else None
        self.cooldown_bucket = _validate_cooldown_bucket(cooldown_bucket)
        self.params = _handler_params(func)
        self._converters = [converter_for(param) for param in self.params]
        typed = {param.name: tuple(words) for param in self.params if (words := named_values(param.annotation))}
        self.choices = validate_choices(self.params, {**(choices or {}), **typed})
        self.suggested = validate_choices(self.params, suggest)
        self._usage = usage

    @property
    def usage(self) -> str:
        return self._usage or " ".join(_usage_token(p) for p in self.params)

    @usage.setter
    def usage(self, value: str | None) -> None:
        self._usage = value

    @property
    def names(self) -> list[str]:
        return [self.name, *self.aliases]

    def runs_in_private(self, raw_args: str) -> bool:
        """Whether these words may run in the one to one chat with a bot that is limited to some channels."""
        return self.dm

    def check_permission(self, member: Member) -> None:
        if self.requires is not None and not member.has_permission(self.requires):
            raise MissingPermissions(self.requires, self.requires_message)

    def check_cooldown(self, ctx: Context) -> None:
        if self.cooldown is None:
            return
        message = self.cooldown.check(_cooldown_key(self.cooldown_bucket, ctx))
        if message:
            raise CommandOnCooldown(message)

    @property
    def options(self) -> list[dict[str, Any]]:
        """The wire `options` this command advertises; empty unless some argument has choices or suggestions."""
        return option_entries(self.params, {**self.suggested, **self.choices}, _NO_DEFAULT)

    def _pick(self, name: str, token: str) -> str:
        """`token` in its declared spelling when `name` has choices; anything else is a BadArgument naming them."""
        values = self.choices.get(name)
        if values is None:
            return token
        picked = canonical_choice(token, values)
        if picked is None:
            raise BadArgument(f"`{name}` must be one of: {', '.join(values)}")
        return picked

    def _rest_value(self, raw_args: str, words: list[re.Match[str]], i: int, param: inspect.Parameter) -> str:
        """The rest-of-message value for the last, str-annotated param, line breaks and spacing kept; its default if nothing is left."""
        if i < len(words):
            return raw_args[words[i].start():].rstrip()
        if param.default is not _NO_DEFAULT:
            return param.default
        raise MissingRequiredArgument(param.name)

    async def convert_args(self, ctx: Context, raw_args: str) -> list[Any]:
        """One value per parameter in order, `*names` as many as were typed; see docs/framework.md."""
        words = list(_WORD.finditer(raw_args))
        values: list[Any] = []
        i = 0
        for param, convert in zip(self.params, self._converters):
            if param.kind is param.VAR_POSITIONAL:
                values += [await convert(ctx, self._pick(param.name, word.group()), param.name) for word in words[i:]]
                i = len(words)
                continue
            if param is self.params[-1] and param.annotation in (str, _NO_DEFAULT):
                rest = self._rest_value(raw_args, words, i, param)
                values.append(self._pick(param.name, rest) if i < len(words) else rest)
                i = len(words)
                continue
            if i >= len(words):
                if param.default is not _NO_DEFAULT:
                    values.append(param.default)
                    continue
                raise MissingRequiredArgument(param.name)
            values.append(await convert(ctx, self._pick(param.name, words[i].group()), param.name))
            i += 1
        return values

    async def call(self, ctx: Context, values: list[Any]) -> Any:
        """Runs the handler with what `convert_args` made; the parameters after a `*` are passed by name."""
        named = [param.name for param in self.params if param.kind is param.KEYWORD_ONLY]
        first_named = len(values) - len(named)
        return await self.func(ctx, *values[:first_named], **dict(zip(named, values[first_named:])))

    def reset_cooldown(self, ctx: Context) -> None:
        """Gives the waiting time back, for a handler that refused what was typed and did nothing."""
        if self.cooldown is not None:
            self.cooldown.reset(_cooldown_key(self.cooldown_bucket, ctx))

    async def _wait_and_check(self, ctx: Context) -> None:
        """Raises unless this may run now: the cooldown, then the custom check."""
        self.check_cooldown(ctx)
        if self.check is not None and not await _maybe_await(self.check(ctx)):
            raise CheckFailure("you can't use that command right now")

    async def invoke(self, ctx: Context) -> Any:
        """The permission, then the words, then the waiting time and the check, so a mistyped command costs no wait."""
        self.check_permission(ctx.author)
        args = await self.convert_args(ctx, ctx.raw_args)
        await self._wait_and_check(ctx)
        return await self.call(ctx, args)


def by_name(commands: Mapping[str, Command], word: str) -> Command | None:
    """The command registered as `word`, or as it in any other case; names are never registered twice that way."""
    found = commands.get(word)
    if found is not None:
        return found
    wanted = word.lower()
    return next((command for name, command in commands.items() if name.lower() == wanted), None)


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


class Group(Command):
    """A command that dispatches its first argument token to `@group.command()`-registered subcommands."""

    def __init__(
        self, func: Callable[..., Awaitable[Any]], *, name: str, aliases: tuple[str, ...] = (),
        help: str | None = None, cooldown: float | None = None, cooldown_bucket: str = "user",
        requires: int | None = None, requires_message: str | None = None, check: Callable[[Context], Any] | None = None,
        suggest: Mapping[str, Sequence[str]] | None = None, dm: bool = False,
    ) -> None:
        super().__init__(
            func, name=name, aliases=aliases, help=help, cooldown=cooldown, cooldown_bucket=cooldown_bucket,
            requires=requires, requires_message=requires_message, check=check, suggest=suggest, dm=dm,
        )
        self.subcommands: dict[str, Command] = {}
        self._unique_subcommands: list[Command] = []

    def command(
        self, name: str | None = None, *, aliases: tuple[str, ...] = (), help: str | None = None,
        usage: str | None = None, cooldown: float | None = None, cooldown_bucket: str = "user",
        requires: int | None = None, requires_message: str | None = None, check: Callable[[Context], Any] | None = None,
        choices: Mapping[str, Sequence[str]] | None = None, suggest: Mapping[str, Sequence[str]] | None = None,
        dm: bool | None = None,
    ) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
        """`dm` left unset follows the group, except that a subcommand with `requires=` stays in the channel."""
        in_private = self.dm and requires is None if dm is None else dm

        def decorator(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
            sub = Command(
                func, name=name or func.__name__, aliases=aliases, help=help, usage=usage,
                cooldown=cooldown, cooldown_bucket=cooldown_bucket, requires=requires, requires_message=requires_message, check=check,
                choices=choices, suggest=suggest, dm=in_private,
            )
            for sub_name in sub.names:
                if by_name(self.subcommands, sub_name) is not None:
                    raise ValueError(f"subcommand name/alias `{sub_name}` is already registered under `{self.name}`")
                self.subcommands[sub_name] = sub
            self._unique_subcommands.append(sub)
            return func
        return decorator

    def unique_subcommands(self) -> list[Command]:
        return list(self._unique_subcommands)

    def runs_in_private(self, raw_args: str) -> bool:
        name_token, _ = split_first_word(raw_args)
        subcommand = by_name(self.subcommands, name_token) if name_token else None
        return self.dm if subcommand is None else subcommand.dm

    @property
    def usage(self) -> str:
        if not self._unique_subcommands:
            return " ".join(_usage_token(p) for p in self.params)
        return "|".join(s.name for s in self._unique_subcommands) + " ..."

    async def invoke(self, ctx: Context) -> Any:
        """Dispatches by the first token of `ctx.raw_args`; anything else falls to the group's own handler."""
        name_token, remainder = split_first_word(ctx.raw_args)
        subcommand = by_name(self.subcommands, name_token) if name_token else None
        if subcommand is None:
            return await super().invoke(ctx)
        self.check_permission(ctx.author)
        subcommand.check_permission(ctx.author)
        args = await subcommand.convert_args(ctx, remainder)
        await self._wait_and_check(ctx)
        ctx.raw_args = remainder
        ctx.invoked_with = f"{self.name} {subcommand.name}"
        await subcommand._wait_and_check(ctx)
        return await subcommand.call(ctx, args)


def build_help_text(bot: Bot, *, command_name: str | None = None, private: bool = False) -> str:
    """The auto-generated `help` command's reply: one command or subcommand, or the full list."""
    if command_name:
        return _describe(bot, command_name)
    lines = [_help_header(bot)]
    for command in bot.unique_commands():
        if private and not command.runs_in_private(""):
            continue
        usage = f" {command.usage}" if command.usage else ""
        summary = f" - {command.help}" if command.help else ""
        lines.append(f"`{bot.prefix}{command.name}{usage}`{summary}")
    return "\n".join(lines)


def help_pages(bot: Bot, *, command_name: str | None = None, private: bool = False, footer: str | None = None) -> list[str]:
    """`build_help_text` in as many messages as one command may be answered with in private."""
    text = build_help_text(bot, command_name=command_name, private=private)
    if footer:
        text = f"{text}\n{footer}"
    said = pages(text)
    if len(said) <= MAX_PRIVATE_ANSWERS:
        return said
    more = f"`{bot.prefix}help <command>` tells you about one that is not in this list."
    said = pages(text, MAX_MESSAGE_CHARS - len(more) - 1)[:MAX_PRIVATE_ANSWERS]
    return [*said[:-1], f"{said[-1]}\n{more}"]


def _help_header(bot: Bot) -> str:
    """Names the bot, so several bots answering one channel are told apart."""
    if not bot.username:
        return f"**Commands** (prefix `{bot.prefix}`)"
    address = f", or `@{bot.username} <command>`" if bot.mention_commands else ""
    return f"**{bot.username} commands** (prefix `{bot.prefix}`{address})"


def _describe(bot: Bot, command_name: str) -> str:
    """One command's help, descending into a subcommand when `command_name` names one."""
    head, _, sub_name = command_name.partition(" ")
    command = bot.get_command(head)
    if command is None:
        return f"no command called `{head}`"
    if sub_name:
        subcommand = by_name(command.subcommands, sub_name) if isinstance(command, Group) else None
        if subcommand is None:
            return f"no subcommand called `{sub_name}` under `{head}`"
        return _render(bot, f"{head} {subcommand.name}", subcommand)
    lines = [_render(bot, command.name, command)]
    if isinstance(command, Group) and command.unique_subcommands():
        lines.append("subcommands: " + ", ".join(s.name for s in command.unique_subcommands()))
    return "\n".join(lines)


def _render(bot: Bot, display_name: str, command: Command) -> str:
    usage = f" {command.usage}" if command.usage else ""
    lines = [f"`{bot.prefix}{display_name}{usage}`".rstrip()]
    if command.aliases:
        lines.append(f"aliases: {', '.join(command.aliases)}")
    if command.help:
        lines.append(command.help)
    return "\n".join(lines)
