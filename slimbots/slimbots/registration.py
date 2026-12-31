"""Publishing a bot's prefix and commands (decision 0031); see docs/framework.md."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from .hidden_chars import is_hidden_char
from .http import ApiError

if TYPE_CHECKING:
    from .commands import Command
    from .http import AsyncClient

log = logging.getLogger("slimbots")

DROPPED_HEADER = "x-slimm-dropped-commands"
MAX_NAME_LEN = 32
_VALID_NAME = re.compile(r"[A-Za-z0-9_-]+")


class RegistrationRejected(ApiError):
    """The server answered a registration with 400: the same body is refused every time, so retrying only spins."""

    def __init__(self, route: str, cause: ApiError) -> None:
        super().__init__(cause.status, cause.body)
        self.route = route


class RegistrationConflict(ApiError):
    """The server answered 409: another bot holds this prefix and command name, or the prefix is not the assigned one."""

    def __init__(self, route: str, cause: ApiError) -> None:
        super().__init__(cause.status, cause.body)
        self.route = route


MAX_REGISTERED_COMMANDS = 50
MAX_DESCRIPTION_LEN = 100
COMMANDS_PATH = "/bots/commands"
MAX_USAGE_LEN = 80


def registration_body(prefix: str, commands: list[Command], channels: list[str] | None = None) -> dict[str, Any]:
    """Every registered name and alias as its own composer entry; a group still counts as just one.
    A name the server would refuse is left out with a warning, so one bad alias cannot stop the whole registration."""
    entries: list[dict[str, Any]] = []
    left_out: list[str] = []
    seen: set[str] = set()
    for command in commands:
        for name in command.names:
            if not _registrable(name, seen):
                continue
            if len(entries) >= MAX_REGISTERED_COMMANDS:
                left_out.append(name)
                continue
            seen.add(name.lower())
            entry = _entry(command, name)
            # Only a bot limited to some channels keeps a command out of its private chat.
            if channels is not None and not command.runs_in_private(""):
                entry["dm"] = False
            entries.append(entry)
    if left_out:
        log.warning(
            "the server lists %d command names per bot; these are not registered and cannot get a private answer: %s",
            MAX_REGISTERED_COMMANDS, ", ".join(left_out),
        )
    body: dict[str, Any] = {"prefix": prefix, "commands": entries}
    if channels is not None:
        body["channels"] = channels
    return body


def _registrable(name: str, seen: set[str]) -> bool:
    if not name or len(name) > MAX_NAME_LEN or not _VALID_NAME.fullmatch(name):
        log.warning("command name %r is not registered with the server: names are 1-%d letters, digits, - or _", name, MAX_NAME_LEN)
        return False
    if name.lower() in seen:
        log.warning("command name %r is not registered with the server: another name differs from it only by case", name)
        return False
    return True


def clean_text(text: str, limit: int) -> str:
    """Whitespace collapsed to single spaces and hidden characters removed, as the server's label checks require."""
    visible = "".join(" " if char.isspace() else char for char in text if char.isspace() or not is_hidden_char(char))
    return " ".join(visible.split())[:limit].rstrip()


def _entry(command: Command, name: str) -> dict[str, Any]:
    description = clean_text(command.help or "", MAX_DESCRIPTION_LEN) or clean_text(command.name, MAX_DESCRIPTION_LEN) or name
    entry: dict[str, Any] = {"name": name, "description": description}
    usage = clean_text(command.usage, MAX_USAGE_LEN) if command.usage else ""
    if usage:
        entry["usage"] = usage
    if command.requires is not None:
        entry["permission"] = int(command.requires)
    if command.options:
        entry["options"] = command.options
    return entry


def dropped_names(headers: Mapping[str, str]) -> list[str]:
    """The command names the server left out of a registration, from its x-slimm-dropped-commands header."""
    return [name.strip() for name in headers.get(DROPPED_HEADER, "").split(",") if name.strip()]


def _say(level: int, key: str, message: str, *args: Any) -> None:
    """Logs every time; a `Bot` passes its own, which says each `key` once per process."""
    log.log(level, message, *args)


async def register_commands(
    client: AsyncClient, *, prefix: str, commands: list[Command], on_dropped: Callable[[list[str]], None] | None = None,
    say: Callable[..., None] = _say, channels: list[str] | None = None,
) -> bool:
    """PUT /bots/commands with the bot's whole set; returns False, quietly, against a server too old to have the route.
    Names the server gave to another bot are logged and passed to `on_dropped` (decision 0069)."""

    def note_headers(headers: Mapping[str, str]) -> None:
        dropped = dropped_names(headers)
        if not dropped:
            return
        names = ", ".join(dropped)
        # Every bot has a `help`, so in a Space with two bots one of them always goes without it.
        level = logging.INFO if dropped == ["help"] else logging.WARNING
        say(level, f"dropped {names}", "the server left these commands out because another bot holds them under %r: %s", prefix, names)
        if on_dropped is not None:
            on_dropped(dropped)

    async def put(body: dict[str, Any]) -> None:
        await client.call("PUT", COMMANDS_PATH, body, on_headers=note_headers)

    try:
        try:
            await put(registration_body(prefix, commands, channels))
        except ApiError as err:
            if err.status not in (400, 413) or channels is None:
                raise
            # A server that will not take where the bot answers still gets its commands.
            log.warning("the server refused the channel list, publishing the commands without it: %s", err.reason or err)
            await put(registration_body(prefix, commands))
        return True
    except ApiError as err:
        if err.status in (404, 405):
            return False
        if err.status == 400:
            raise RegistrationRejected(COMMANDS_PATH, err) from err
        if err.status == 409:
            raise RegistrationConflict(COMMANDS_PATH, err) from err
        raise
