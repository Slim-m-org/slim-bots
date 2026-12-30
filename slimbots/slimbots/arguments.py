"""What a command's parameter types turn a typed word into; see docs/framework.md."""

from __future__ import annotations

import inspect
import logging
import types
from datetime import date, datetime, time, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal, Union, get_args, get_origin

from .converters import Duration, TimeOfDay
from .exceptions import BadArgument
from .http import ApiError, is_not_found, is_token_revoked
from .models import Channel, Member, Role
from .permissions import Permissions

if TYPE_CHECKING:
    from .context import Context

log = logging.getLogger(__name__)

# Takes the context, the word as typed and the parameter's name, for the sentence that says what is wrong with the word.
Converter = Callable[["Context", str, str], Awaitable[Any]]

_YES = frozenset({"yes", "y", "true", "on", "1"})
_NO = frozenset({"no", "n", "false", "off", "0"})
_NOT_ONE_WORD = (list, tuple, set, frozenset, dict, bytes, type, date, datetime, time, timedelta)


async def _text(ctx: Context, word: str, name: str) -> str:
    return word


async def _int(ctx: Context, word: str, name: str) -> int:
    try:
        return int(word)
    except ValueError as err:
        raise BadArgument(f"`{name}` must be a whole number, got `{word}`") from err


async def _float(ctx: Context, word: str, name: str) -> float:
    try:
        return float(word)
    except ValueError as err:
        raise BadArgument(f"`{name}` must be a number, got `{word}`") from err


async def _bool(ctx: Context, word: str, name: str) -> bool:
    if word.lower() not in _YES | _NO:
        raise BadArgument(f"`{name}` must be yes or no, got `{word}`")
    return word.lower() in _YES


async def _duration(ctx: Context, word: str, name: str) -> Duration:
    parsed = Duration.parse(word)
    if parsed is None:
        raise BadArgument(f"`{name}` must be a duration like `10m` or `2h30m`, got `{word}`")
    return parsed


async def _time_of_day(ctx: Context, word: str, name: str) -> TimeOfDay:
    parsed = TimeOfDay.parse(word)
    if parsed is None:
        raise BadArgument(f"`{name}` must be a time like `14:30`, got `{word}`")
    return parsed


async def _member(ctx: Context, word: str, name: str) -> Member:
    assert ctx.bot.space is not None
    needle = word.lstrip("@")
    member = await ctx.bot.space.get_member(needle, usernames_only=word.startswith("@"))
    if member is None and not word.startswith("@") and len(ctx.bot.space.members_named(needle)) > 1:
        raise BadArgument(f"more than one member is called `{word}` - use their @username")
    if member is None:
        try:
            member = await ctx.bot.space.fetch_member(needle)
        except ApiError as err:
            if is_token_revoked(err):
                raise
            # A name is no id, so the server refuses it with a 400; anything else says nothing about the member.
            if err.status != 400 and not is_not_found(err):
                raise BadArgument(f"could not look up `{word}`; try again in a moment") from err
    if member is None:
        raise BadArgument(f"no member called `{word}` here")
    return member


async def _channel(ctx: Context, word: str, name: str) -> Channel:
    assert ctx.bot.space is not None
    needle = word.removeprefix("#")
    channels = ctx.bot.space.channels
    if needle not in channels and sum(c.name.lower() == needle.lower() for c in channels.values()) > 1:
        raise BadArgument(f"more than one channel is called `{word}` - use its id")
    channel = ctx.bot.space.get_channel(needle)
    # A channel only the bot can see is not there for the member who typed its name.
    if channel is None or not await ctx.author_can(Permissions.VIEW_CHANNEL, channel.id):
        raise BadArgument(f"no channel called `{word}` here")
    return channel


async def _role(ctx: Context, word: str, name: str) -> Role:
    assert ctx.bot.space is not None
    if ctx.bot.space.roles_readable is False:
        raise BadArgument("I can't look up roles: my account needs the Manage roles permission")
    role = ctx.bot.space.get_role(word.removeprefix("@").removeprefix("[").removesuffix("]").strip())
    if role is None:
        raise BadArgument(f"no role called `{word}` here")
    return role


_BY_TYPE: dict[Any, Converter] = {
    str: _text, int: _int, float: _float, bool: _bool, Duration: _duration, TimeOfDay: _time_of_day,
    Member: _member, Channel: _channel, Role: _role,
}


def named_values(annotation: Any) -> dict[str, Any]:
    """The words a `Literal` or an Enum allows, each with the value it stands for; empty for any other type."""
    if get_origin(annotation) is Literal:
        return {str(value): value for value in get_args(annotation)}
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return {member.name: member for member in annotation}
    return {}


def _by_name(values: dict[str, Any]) -> Converter:
    async def convert(ctx: Context, word: str, name: str) -> Any:
        return values[word]
    return convert


def _by_calling(make: Callable[[str], Any]) -> Converter:
    """For any type or function that takes the word, such as `Decimal`; a coroutine function works too."""
    async def convert(ctx: Context, word: str, name: str) -> Any:
        try:
            made = make(word)
            return await made if inspect.isawaitable(made) else made
        except (ValueError, TypeError, ArithmeticError) as err:
            raise BadArgument(f"`{name}` cannot be `{word}`") from err
    return convert


def converter_for(param: inspect.Parameter) -> Converter:
    """How `param`'s word is read; a type no word can become is a TypeError when the command is declared, not when it is used."""
    kind = param.annotation
    if isinstance(kind, str):
        log.warning("the type `%s` of `%s` is not known where the command is declared, so it gets the typed text", kind, param.name)
        return _text
    if kind is param.empty or kind is Any:
        return _text
    if kind in _BY_TYPE:
        return _BY_TYPE[kind]
    values = named_values(kind)
    if values:
        return _by_name(values)
    if callable(kind) and get_origin(kind) is None and kind not in _NOT_ONE_WORD:
        return _by_calling(kind)
    raise TypeError(f"`{param.name}` has the type {kind!r}, which one typed word cannot become; docs/framework.md lists the types")


def without_none(param: inspect.Parameter) -> inspect.Parameter:
    """`who: Member | None` asks for a Member, and is None when nothing was typed."""
    if get_origin(param.annotation) not in (Union, types.UnionType):
        return param
    kinds = [kind for kind in get_args(param.annotation) if kind is not type(None)]
    if len(kinds) != 1:
        return param
    may_default = param.default is param.empty and param.kind is not param.VAR_POSITIONAL
    return param.replace(annotation=kinds[0], default=None if may_default else param.default)
