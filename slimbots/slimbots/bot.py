"""`Bot`: the one constructor a script needs - config, auth, the websocket,
reconnect, command dispatch, and `run()`.
"""

from __future__ import annotations

import asyncio
import difflib
import importlib
import importlib.metadata
import logging
import math
import os
import random
import sqlite3
import time
import urllib.parse
from types import ModuleType
from typing import Any, Awaitable, Callable, Coroutine, Iterable, Literal, Mapping, NoReturn, Sequence

from . import catchup, connector, cursor, default_icon, look, position
from . import events as ev
from .authors import AuthorFilter
from .canvas import Canvas
from .client import base_url_problem
from .commands import Command, Group, by_name, help_pages, split_first_word
from .context import MESSAGE_ELSEWHERE, Context
from .exceptions import CommandError, CommandNotFound, MissingPermissions
from .gateway import Gateway
from .interactions import ButtonHandler, ButtonRoutes, dispatch_press, dispatch_ui
from .http import ApiError, AsyncClient, is_forbidden, is_token_revoked
from .lifecycle import Periodic, guard_dispatch, log_failure, refusal_words, run_periodic, run_with_shutdown
from .logs import name_nameless, remember_secrets, setup_logging
from .models import Member
from .outage import Outage, server_restarted
from .reconnect import Backoff
from .places import Places, help_footer
from .registration import RegistrationConflict, RegistrationRejected, register_commands
from .runs import RunHandler, RunRoutes, dispatch_run
from .ui import UiEntry, UiHandler, UiOption, UiRoutes, register_ui
from .space import Space
from .store import Store
from .voice import Voice


def library_version() -> str:
    """The installed `slim-m` package version, or "dev" when running from a checkout that was never installed."""
    try:
        return importlib.metadata.version("slim-m")
    except importlib.metadata.PackageNotFoundError:
        return "dev"


DEFAULT_USER_AGENT = f"slimbots/{library_version()}"
DEFAULT_CURSOR_DB = "slimbots-cursor.db"
DEFAULT_MAX_REPLAY_AGE = 300.0


def env_cursor_path() -> str:
    """The cursor db a bot with no store of its own uses: SLIMM_CURSOR_DB, else the default file."""
    return os.environ.get("SLIMM_CURSOR_DB") or DEFAULT_CURSOR_DB

# The exit code for a token the server refuses: starting again cannot help, so a supervisor may leave the bot down.
TOKEN_REFUSED_EXIT = 77
TOKEN_REFUSED = "the server refuses this bot's token; it was replaced, revoked or mistyped"
# After a server restart every bot comes back at once, so the first try waits a random time in this range.
AFTER_RESTART_SECONDS = (1.0, 10.0)

log = logging.getLogger(__name__)
UNEXPECTED_ERROR_REPLY = "something went wrong running that command; try again in a moment."

# Seconds before an unrecognised channel id may trigger another channel-list refresh.
CHANNEL_MISS_REFRESH_SECONDS = 30.0

# Frames that can change which channels the bot may see, beyond the channel lifecycle frames themselves.
_VISIBILITY_FRAMES = frozenset({"overwrite.changed", "role.changed", "member.role_changed"})

TRUTHY = frozenset({"1", "true", "yes", "on"})
FALSY = frozenset({"0", "false", "no", "off"})


def _split_list(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


EventFrame = tuple[str, "type[Any] | None"]

# Deployment-wide frame types: (handler name, payload class or None for the raw frame); member.joined is special-cased below.
_GLOBAL_EVENT_FRAMES: dict[str, EventFrame] = {
    "member.removed": ("on_member_removed", None),
    "member.restored": ("on_member_restored", None),
    "member.role_changed": ("on_member_role_changed", None),
    "role.changed": ("on_role_changed", None),
    "member.timeout": ("on_member_timeout", None),
    "presence.changed": ("on_presence_changed", ev.PresenceChanged),
    "profile.changed": ("on_profile_changed", ev.ProfileChanged),
    "channel.created": ("on_channel_created", ev.ChannelCreated),
    "channel.updated": ("on_channel_updated", ev.ChannelUpdated),
    "channel.deleted": ("on_channel_deleted", ev.ChannelDeleted),
    "category.changed": ("on_category_changed", ev.CategoryChanged),
    "call.ringing": ("on_call_ringing", ev.CallRinging),
    "call.ring_ended": ("on_call_ring_ended", ev.CallRingEnded),
    "reports.changed": ("on_reports_changed", ev.ReportsChanged),
}

# Channel-scoped frame types - dispatched only for a channel in `channels`, the same gate message.created gets.
_CHANNEL_EVENT_FRAMES: dict[str, EventFrame] = {
    "canvas.object.placed": ("on_canvas_object_placed", None),
    "canvas.objects.removed": ("on_canvas_objects_removed", None),
    "canvas.cleared": ("on_canvas_cleared", None),
    "message.edited": ("on_message_edited", ev.MessageEdited),
    "message.deleted": ("on_message_deleted", ev.MessageDeleted),
    "reactions.changed": ("on_reactions_changed", ev.ReactionsChanged),
    "thread.updated": ("on_thread_updated", ev.ThreadUpdated),
    "message.pinned": ("on_message_pinned", ev.MessagePinned),
    "message.unpinned": ("on_message_unpinned", ev.MessageUnpinned),
    "poll.voted": ("on_poll_voted", ev.PollVoted),
    "typing.started": ("on_typing_started", ev.TypingStarted),
    "typing.stopped": ("on_typing_stopped", ev.TypingStopped),
    "overwrite.changed": ("on_overwrite_changed", ev.OverwriteChanged),
    "voice.activity": ("on_voice_activity", ev.VoiceActivityChanged),
    "canvas.objects.restored": ("on_canvas_objects_restored", ev.CanvasObjectsRestored),
    "canvas.cursor.moved": ("on_canvas_cursor_moved", ev.CanvasCursorMoved),
    "canvas.stroke_preview.updated": ("on_canvas_stroke_preview_updated", ev.CanvasStrokePreviewUpdated),
    "voice.participant_joined": ("on_voice_join", ev.VoiceJoined),
    "voice.participant_left": ("on_voice_leave", ev.VoiceLeft),
    "voice.screen_share_changed": ("on_screen_share", ev.ScreenShareChanged),
    "canvas.object.edited": ("on_canvas_object_edited", ev.CanvasObjectEdited),
    "canvas.object.moved": ("on_canvas_object_moved", ev.CanvasObjectMoved),
    "canvas.object.reordered": ("on_canvas_object_reordered", ev.CanvasObjectReordered),
    "canvas.media_slot.changed": ("on_canvas_media_slot_changed", ev.CanvasMediaSlotChanged),
}


# Every name `@bot.event` can be given; another one would never be called.
KNOWN_EVENTS = frozenset(
    {name for name, _ in [*_GLOBAL_EVENT_FRAMES.values(), *_CHANNEL_EVENT_FRAMES.values()]}
    | {"on_connect", "on_ready", "on_frame", "on_message", "on_raw_message", "on_interaction", "on_member_join"}
    | {"on_member_deleted", "on_command_error", "on_command_not_found"}
)

# What a setting of each type must look like, for the sentence that says it does not.
_SETTING_WORDS: dict[Any, str] = {int: "a whole number", float: "a number", bool: "1 or 0"}


def _from_text(raw: str, kind: type) -> Any:
    """An environment setting as `kind`; a ValueError when it is not one."""
    if kind is int:
        return int(raw)
    if kind is float:
        value = float(raw)
        if not math.isfinite(value):
            raise ValueError(raw)
        return value
    if kind is bool:
        word = raw.strip().lower()
        if word not in TRUTHY | FALSY:
            raise ValueError(raw)
        return word in TRUTHY
    return _split_list(raw) if kind is list else raw


def _outside(value: Any, minimum: float | None, maximum: float | None) -> str | None:
    """How to say that `value` breaks its limits, or None when it keeps them."""
    if (minimum is None or value >= minimum) and (maximum is None or value <= maximum):
        return None
    if minimum is None or maximum is None:
        return f"at least {minimum}" if maximum is None else f"at most {maximum}"
    return f"{minimum} to {maximum}"


def _start_refusal(problems: list[str]) -> str:
    if len(problems) == 1:
        return problems[0]
    return "\n- ".join(["this bot cannot start until these are put right:", *problems])


class Bot:
    """Owns everything a bot script would otherwise wire up by hand."""

    def __init__(
        self, prefix: str = "!", *, url: str | None = None, token: str | None = None,
        user_agent: str = DEFAULT_USER_AGENT, ignore_bots: bool = True, base_delay: float = 1.0,
        max_delay: float = 60.0, help_command: bool = True, channels: set[str] | list[str] | None = None,
        require_channels: bool = False, cursor_path: str | None = None, default_data_path: str | None = None,
        store_migrate: Callable[[Any], None] | None = None, listen_voice_chats: bool = False,
        mention_commands: bool = True, max_replay_age: float | None = DEFAULT_MAX_REPLAY_AGE, ordered_events: bool = False,
        connector: bool | None = None, one_channel: bool = False,
    ) -> None:
        # For the bot's own lines: `bot.log.info("...")`, shown by `run_cli` with time, level and name.
        self.log = logging.getLogger("bot")
        self.prefix = os.environ.get("SLIMM_PREFIX") or prefix
        self.username: str | None = None
        self.permissions_readable: bool | None = None
        self.mention_commands = mention_commands
        self.max_replay_age = max_replay_age
        self.ordered_events = ordered_events
        self.listen_voice_chats = listen_voice_chats or os.environ.get("SLIMM_LISTEN_VOICE_CHATS") == "1"
        self._url = url
        self._token = token
        self.user_agent = user_agent
        self.ignore_bots = ignore_bots
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.channels: set[str] | None = set(channels) if channels else None
        self.require_channels = require_channels or one_channel
        self.one_channel = one_channel
        self.cursor_path = cursor_path
        self.default_data_path = default_data_path
        self.data_path = os.environ.get("SLIMM_DB_PATH") or default_data_path
        self._store_migrate = store_migrate
        self._setting_errors: list[str] = []
        # A connector reads its settings from the host it is installed in; see slimbots/connector.py.
        self.connector = os.environ.get("SLIMM_CONNECTOR") == "1" if connector is None else connector
        self._host_settings: dict[str, Any] | None = None
        self._connector_transport: Any = None
        self.commands: dict[str, Command] = {}
        self._unique_commands: list[Command] = []
        self._listeners: dict[str, list[Callable[..., Awaitable[Any]]]] = {}
        self._buttons = ButtonRoutes()
        self._ui = UiRoutes()
        self._runs = RunRoutes()
        self._ui_registered = False
        self._ui_lock = asyncio.Lock()
        self._global_checks: list[Callable[[Context], Awaitable[str | None]]] = []
        self.client: AsyncClient | None = None
        self.space: Space | None = None
        self.authors: AuthorFilter | None = None
        self.me_id: str | None = None
        self._cursor_conn: sqlite3.Connection | None = None
        self._pictures: dict[str, str] = {}
        self._picture_locks = {kind: asyncio.Lock() for kind, _ in look.SETTINGS}
        self._refused_pictures: dict[str, tuple[str, str]] = {}
        self._look_applied = False
        self._ready_dispatched = asyncio.Event()
        self._position: position.Position | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._handler_tail: asyncio.Task[Any] | None = None
        self._periodic: dict[str, Periodic] = {}
        self._periodic_started: set[str] = set()
        self._fatal_error: BaseException | None = None
        self._main_task: asyncio.Task[Any] | None = None
        self._gateway: Gateway | None = None
        self._dropped_commands: set[str] = set()
        self._said: set[str] = set()
        self._held_live: list[tuple[str | None, dict[str, Any]]] | None = None
        self._replayed_ids: set[str] = set()
        self.moderation_head: int | None = None
        self._clock: Callable[[], float] = time.monotonic
        self._wall_clock: Callable[[], float] = time.time
        self._jitter: Callable[[float, float], float] = random.uniform
        self._channel_miss_at: dict[str, float] = {}
        self.places = Places(self)
        self._registered_channels: list[str] | None = None
        self.store: Store | None = None
        self._extensions: dict[str, ModuleType] = {}
        self.voice = Voice(self)
        if help_command:
            self._register_default_help()

    def load_extension(self, module: str | ModuleType) -> ModuleType:
        """Imports `module` (a name, or an already-imported module) and calls its `setup(bot)`; see docs/framework.md."""
        name = module if isinstance(module, str) else module.__name__
        if name in self._extensions:
            return self._extensions[name]
        if isinstance(module, str):
            module = importlib.import_module(module)
        module.setup(self)  # type: ignore[attr-defined]
        self._extensions[name] = module
        return module

    async def set_avatar(self, picture: look.PictureSource) -> bool:
        """Sets the bot's picture from bytes or a path, only when it differs from the last one it uploaded."""
        return await look.set_picture(self, "avatar", picture)

    async def clear_avatar(self) -> None:
        await look.clear_picture(self, "avatar")

    async def set_banner(self, picture: look.PictureSource) -> bool:
        """Sets the bot's banner from bytes or a path, only when it differs from the last one it uploaded."""
        return await look.set_picture(self, "banner", picture)

    async def clear_banner(self) -> None:
        await look.clear_picture(self, "banner")

    def canvas(self, channel_id: str) -> Canvas:
        """A `Canvas` for `channel_id`, wired with this bot's client and gateway - never tied to a command's own channel."""
        assert self.client is not None, "canvas() needs an open connection"
        return Canvas(self.client, channel_id, bot=self)

    async def open_store(self, *, migrate: Callable[[Any], None] | None = None, path: str | None = None) -> Store:
        """Opens (or returns the already-open) thread-offloaded `Store` at `path` or `self.data_path`."""
        if self.store is None:
            resolved_path = path or self.data_path
            if resolved_path is None:
                raise RuntimeError("open_store needs a path - pass path=, or set default_data_path/SLIMM_DB_PATH")
            self.store = Store(resolved_path, migrate=migrate)
            await self.store.open()
        return self.store

    def check(self, func: Callable[[Context], Awaitable[str | None]]) -> Callable[[Context], Awaitable[str | None]]:
        """Registers an async predicate run before every command; a truthy string return refuses with that reply."""
        self._global_checks.append(func)
        return func

    def background(self, coro: Coroutine[Any, Any, Any], *, name: str | None = None, once: bool = False) -> asyncio.Task[Any]:
        """Runs `coro` as a supervised task: held strongly, cancelled on shutdown, and a real exception stops the bot.
        `once` keeps a task of that `name` that is still running and returns it, for a loop started in `on_ready`."""
        if once and name is None:
            coro.close()
            raise ValueError("background(once=True) needs a name=, which says which running task to keep")
        running = next((t for t in self._background_tasks if t.get_name() == name and not t.done()), None) if once else None
        if running is not None:
            coro.close()
            return running
        task = asyncio.create_task(coro, name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._on_background_done)
        return task

    def every(
        self, seconds: float | Callable[[], float], *, name: str, fatal: tuple[type[BaseException], ...] = (),
        delay_first: bool = False, on: Literal["connect", "ready"] = "connect",
        enabled: Callable[[], bool] | None = None, before: Callable[[], Awaitable[Any]] | None = None,
    ) -> Callable[[Callable[[], Awaitable[Any]]], Callable[[], Awaitable[Any]]]:
        """Runs the decorated coroutine every `seconds` as a supervised task, started once per process, not per reconnect."""
        def decorator(func: Callable[[], Awaitable[Any]]) -> Callable[[], Awaitable[Any]]:
            if name in self._periodic:
                raise ValueError(f"a periodic task called `{name}` is already registered")
            self._periodic[name] = Periodic(func, seconds, tuple(fatal), delay_first, before)

            async def start() -> None:
                if name in self._periodic_started:
                    return
                if enabled is not None and not enabled():
                    self._say_once(logging.INFO, name, "`%s` does not run: this bot's settings leave it switched off", name)
                    return
                self._periodic_started.add(name)
                self.background(self.periodic(name), name=name)

            self._listeners.setdefault(f"on_{on}", []).append(start)
            return func
        return decorator

    def periodic(self, name: str) -> Coroutine[Any, Any, None]:
        """The loop registered under `name` by `every`, for a test to drive without a connection."""
        return run_periodic(name, self._periodic[name])

    def _on_background_done(self, task: asyncio.Task[Any]) -> None:
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        err = task.exception()
        if err is None:
            return
        self._fatal_error = err
        label = task.get_name() or "background task"
        if is_token_revoked(err):
            log.critical("%s: %s", label, TOKEN_REFUSED)
        else:
            log_failure(log, err, "%s failed", label)
        if self._main_task is not None:
            self._main_task.cancel()

    def _say_once(self, level: int, key: str, message: str, *args: Any) -> None:
        """Logs a note about `key` the first time only, for something each reconnect finds again."""
        if key not in self._said:
            self._said.add(key)
            log.log(level, message, *args)

    def setting(
        self, name: str, default: Any = None, *, type: type = str, required: bool = False,
        minimum: float | None = None, maximum: float | None = None,
    ) -> Any:
        """One config value, converted by `type`: a connector's host value first, then the environment.
        A missing `required` one, a word that is no `type` and a number outside its limits stop the bot at `start()`, all named at once."""
        hosted = self._host_setting(name)
        raw = os.environ.get(name)
        if hosted is None and not raw:
            if required:
                self._setting_errors.append(f"{name} is not set")
            return default
        if type is dict:
            return self._pairs_setting(name, str(raw if hosted is None else hosted))
        try:
            value = _from_text(str(raw), type) if hosted is None else connector.from_host(hosted, type)
        except (TypeError, ValueError):
            self._setting_errors.append(f"{name} must be {_SETTING_WORDS.get(type, type.__name__)}")
            return default
        limits = _outside(value, minimum, maximum)
        if limits is not None:
            self._setting_errors.append(f"{name} must be {limits}")
            return default
        return value

    def _host_setting(self, name: str) -> Any:
        """The host's value for `name`, or None; the settings are read once, with this bot's own token."""
        if not self.connector:
            return None
        if self._host_settings is None:
            base = self._url or os.environ.get("SLIMM_URL", "")
            token = self._token or os.environ.get("SLIMM_BOT_TOKEN", "")
            try:
                self._host_settings = connector.fetch_settings(base, token, transport=self._connector_transport)
            except connector.ConnectorError as err:
                self._setting_errors.append(f"connector settings ({err})")
                self._host_settings = {}
            remember_secrets(self._host_settings)
        return self._host_settings.get(connector.setting_key(name))

    def _pairs_setting(self, name: str, raw: str) -> dict[str, str]:
        """`"a:1,b:2"` -> `{"a": "1", "b": "2"}` in order; a malformed entry is reported at `start()` like a missing one."""
        pairs = {}
        for entry in _split_list(raw):
            key, _, value = entry.partition(":")
            if not key.strip() or not value.strip():
                self._setting_errors.append(f"{name} (bad entry {entry!r})")
                continue
            pairs[key.strip()] = value.strip()
        return pairs

    def command(
        self, name: str | None = None, *, aliases: tuple[str, ...] = (), help: str | None = None, usage: str | None = None,
        cooldown: float | None = None, cooldown_bucket: str = "user", requires: int | None = None, requires_message: str | None = None,
        check: Callable[[Context], Any] | None = None, choices: Mapping[str, Sequence[str]] | None = None,
        suggest: Mapping[str, Sequence[str]] | None = None, dm: bool = False,
    ) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
        def decorator(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
            self.add_command(Command(
                func, name=name or func.__name__, aliases=aliases, help=help, usage=usage,
                cooldown=cooldown, cooldown_bucket=cooldown_bucket, requires=requires, requires_message=requires_message, check=check,
                choices=choices, suggest=suggest, dm=dm,
            ))
            return func
        return decorator

    def group(
        self, name: str | None = None, *, aliases: tuple[str, ...] = (), help: str | None = None,
        cooldown: float | None = None, cooldown_bucket: str = "user", requires: int | None = None, requires_message: str | None = None,
        check: Callable[[Context], Any] | None = None, suggest: Mapping[str, Sequence[str]] | None = None,
        dm: bool = False,
    ) -> Callable[[Callable[..., Awaitable[Any]]], Group]:
        def decorator(func: Callable[..., Awaitable[Any]]) -> Group:
            grp = Group(
                func, name=name or func.__name__, aliases=aliases, help=help,
                cooldown=cooldown, cooldown_bucket=cooldown_bucket, requires=requires, requires_message=requires_message, check=check,
                suggest=suggest, dm=dm,
            )
            self.add_command(grp)
            return grp
        return decorator

    def add_command(self, command: Command) -> None:
        for name in command.names:
            clash = next((known for known in self.commands if known.lower() == name.lower()), None)
            if clash is not None:
                raise ValueError(f"command name/alias `{name}` is already registered (as `{clash}`; names compare case-insensitively)")
            self.commands[name] = command
        self._unique_commands.append(command)

    @property
    def channel(self) -> str | None:
        """The one configured channel, when `channels` names exactly one; None otherwise."""
        if self.channels and len(self.channels) == 1:
            return next(iter(self.channels))
        return None

    @property
    def connected(self) -> bool:
        """Whether the bot hears its server right now."""
        return self._gateway is not None

    def get_command(self, name: str) -> Command | None:
        """The command of that name or alias, whatever case it is typed in."""
        return by_name(self.commands, name)

    def unique_commands(self) -> list[Command]:
        return list(self._unique_commands)

    def event(self, func: Callable[..., Awaitable[Any]] | None = None, *, name: str | None = None) -> Any:
        def decorator(f: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
            self._listeners.setdefault(name or f.__name__, []).append(f)
            return f
        return decorator(func) if func else decorator

    def button(self, custom_id: str | None = None, *, prefix: str | None = None) -> Callable[[ButtonHandler], ButtonHandler]:
        """`@bot.button("hit")` runs for a press of that custom_id; `prefix=` matches a family. See docs/framework.md."""
        def decorator(func: ButtonHandler) -> ButtonHandler:
            self._buttons.add(custom_id, prefix, func)
            return func
        return decorator

    def manifest_command(self, name: str) -> Callable[[RunHandler], RunHandler]:
        """`@bot.manifest_command("servers")` answers a connector's manifest command or panel with text or a scene."""
        def decorator(func: RunHandler) -> RunHandler:
            self._runs.add(name, func)
            return func
        return decorator

    def message_menu(
        self, entry_id: str, label: str, *, permission: int | None = None,
    ) -> Callable[[UiHandler], UiHandler]:
        """`@bot.message_menu("translate", "Translate")` adds a row to every message's menu; the handler gets the `Interaction`."""
        def decorator(func: UiHandler) -> UiHandler:
            self._ui.add("message_menu", UiEntry(entry_id, label, permission=permission), func)
            return func
        return decorator

    def call_control(
        self, entry_id: str, label: str, *, icon: str | None = None, permission: int | None = None,
        options: Sequence[tuple[str, str]] = (),
    ) -> Callable[[UiHandler], UiHandler]:
        """`@bot.call_control("pause", "Pause", icon="pause")` adds a button to the call dock while this bot is on the call.
        `options=[("low", "Low 480p"), ...]` makes it open a choice instead, and the pick arrives as `interaction.option_id`."""
        choices = tuple(UiOption(option_id, option_label) for option_id, option_label in options)
        entry = UiEntry(entry_id, label, icon=icon, permission=permission, options=choices)

        def decorator(func: UiHandler) -> UiHandler:
            self._ui.add("call_control", entry, func)
            return func
        return decorator

    def seek_control(self, entry_id: str) -> Callable[[UiHandler], UiHandler]:
        """`@bot.seek_control("seek")` handles the seek bar of a watch session stated with `player={"seek_control_id": "seek"}`.
        The place the member picked arrives as `interaction.option_id`, in whole milliseconds. It shows no button."""
        def decorator(func: UiHandler) -> UiHandler:
            self._ui.add_seek(entry_id, func)
            return func
        return decorator

    async def update_call_control(self, entry_id: str, *, icon: str | None = None, label: str | None = None) -> bool:
        """Changes a registered control's icon or label and re-sends the set; a no-op, returning False, when unchanged."""
        if not self._ui.restyle(entry_id, icon=icon, label=label):
            return False
        async with self._ui_lock:
            if self.client is not None and self._ui_registered:
                await register_ui(self.client, self._ui)
        return True

    async def wait_for(
        self, event: str, *, check: Callable[..., bool] | None = None, timeout: float | None = None,
    ) -> Any:
        """Waits for the next `event` (an `on_*` name) where `check(*args)` is true; raises `asyncio.TimeoutError`."""
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

        async def listener(*args: Any) -> None:
            if check is not None and not check(*args):
                return
            if not future.done():
                future.set_result(args[0] if len(args) == 1 else args)

        self._listeners.setdefault(event, []).append(listener)
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._listeners[event].remove(listener)

    def _register_default_help(self) -> None:
        @self.command(name="help", help="Show this list, or one command's usage", dm=True)
        async def help_command(ctx: Context, command_name: str | None = None) -> None:
            footer = await help_footer(self, ctx.author) if ctx.is_dm and not command_name else None
            for page in help_pages(self, command_name=command_name, private=ctx.is_dm, footer=footer):
                await ctx.reply_ephemeral(page, public_fallback=True)

    async def _dispatch_event(self, name: str, *args: Any) -> None:
        for handler in list(self._listeners.get(name, [])):
            await guard_dispatch(handler, *args)

    async def _resolve_author(self, author_id: str) -> Member | None:
        assert self.space is not None, "_resolve_author needs an open connection"
        member = await self.space.find_member(author_id)
        if member is None:
            log.debug("no such user %s; dropped what they sent", author_id)
        if member is not None and self.space.roles_readable is False and self.permissions_readable:
            await self._refresh_author_permissions(member)
        return member

    async def _refresh_author_permissions(self, member: Member) -> None:
        assert self.space is not None
        try:
            await self.space.refresh_permissions(member)
        except ApiError as err:
            log.error("could not read a member's permissions (%s); a requires= command will refuse them", err)

    async def _adopt_assigned_prefix(self, me: dict[str, Any]) -> None:
        """The server assigns each bot its prefix; it wins over the constructor default and SLIMM_PREFIX."""
        assigned = me.get("bot_prefix")
        if not assigned:
            return
        if assigned != self.prefix:
            log.warning("using the prefix %r the server assigned this bot, not the configured %r", assigned, self.prefix)
        self.prefix = assigned

    async def _register_commands(self) -> None:
        assert self.client is not None
        # A connector's commands are declared in its manifest, so it publishes none of its own.
        if self.connector:
            return
        self._registered_channels = self.places.answering()
        dropped: list[str] = []
        try:
            await register_commands(
                self.client, prefix=self.prefix, commands=self.unique_commands(), on_dropped=dropped.extend, say=self._say_once,
                channels=self._registered_channels,
            )
            # Only after an answer: a failed try must not make this bot answer to names another bot holds.
            self._note_dropped_commands(dropped)
        except RegistrationConflict as err:
            log.error("the server refused this bot's commands: %s", err.reason or err)

    async def _sync_command_channels(self) -> None:
        """Publishes the commands again once the channels this bot answers in are not the ones it named."""
        if self._gateway is not None and self.places.answering() != self._registered_channels:
            await guard_dispatch(self._register_commands)

    def _note_dropped_commands(self, names: list[str]) -> None:
        self._dropped_commands = {name.lower() for name in names}

    async def process_message(self, message: dict[str, Any]) -> None:
        """One `message.created` payload: the bot-ignore default, command
        parsing, argument conversion, and dispatch to the matched handler."""
        assert self.authors is not None, "process_message needs an open connection"
        author_id = message.get("author_id")
        if not author_id or author_id == self.me_id:
            return
        if self.ignore_bots and await self.authors.is_automated(author_id):
            return

        invocation = self._strip_invocation(message.get("content") or "")
        if invocation is None:
            await self._dispatch_event("on_message", message)
            return

        invoked_with, raw_args = split_first_word(invocation)
        command = self.get_command(invoked_with)
        if command is not None and self._is_dropped_by_prefix(message, invoked_with):
            log.debug("ignored %s%s: the server gave that command to another bot", self.prefix, invoked_with)
            return
        if command is None:
            if self._listeners.get("on_command_not_found"):
                await self._dispatch_not_found(message, author_id, invoked_with, raw_args)
            return

        author = await self._resolve_author(author_id)
        if author is None:
            return
        ctx = Context(
            bot=self, message=message, author=author, channel_id=message.get("channel_id"),
            command=command, invoked_with=invoked_with, raw_args=raw_args,
        )
        await self._invoke(ctx, command)

    def _is_dropped_by_prefix(self, message: dict[str, Any], invoked_with: str) -> bool:
        """A prefixed use of a command the server gave to another bot; an @mention still reaches this bot."""
        return invoked_with.lower() in self._dropped_commands and (message.get("content") or "").startswith(self.prefix)

    def _strip_invocation(self, content: str) -> str | None:
        """The text after the prefix or an `@username` address, or None when `content` addresses this bot by neither."""
        if content.startswith(self.prefix):
            return content[len(self.prefix):]
        if self.mention_commands and self.username:
            address = f"@{self.username.lower()} "
            if content.lower().startswith(address):
                return content[len(address):].lstrip()
        return None

    def _listens_in(self, channel_id: str | None) -> bool:
        """Whether frames for `channel_id` are ours: scoped in, or the chat of a channel that hosts a call when that is opted into."""
        if self.channels is None or channel_id in self.channels:
            return True
        if not self.listen_voice_chats or self.space is None:
            return False
        channel = self.space.channels.get(channel_id) if channel_id else None
        return channel is not None and channel.hosts_call

    async def _accepts_channel(self, channel_id: str | None, kind: str) -> bool:
        """`_listens_in`, plus one rate-limited channel refresh when `channel_id` is unknown; logs a drop at debug."""
        if self._listens_in(channel_id):
            return True
        if await self._refresh_on_unknown_channel(channel_id) and self._listens_in(channel_id):
            return True
        log.debug("dropped %s frame: not listening in channel %s", kind, channel_id)
        return False

    async def _accepts_press(self, channel_id: str | None, kind: str) -> bool:
        """A button is only where this bot posted it, which includes a private chat or a thread it answered a command in."""
        if await self._accepts_channel(channel_id, kind):
            return True
        return bool(channel_id) and (await self.places.is_private(channel_id) or await self.places.is_own_thread(channel_id))

    async def _refresh_on_unknown_channel(self, channel_id: str | None) -> bool:
        """Refreshes `space.channels` for an id it lacks, at most once per id per window; True when it refreshed."""
        if not self.listen_voice_chats or self.space is None or not channel_id or channel_id in self.space.channels:
            return False
        now = self._clock()
        last = self._channel_miss_at.get(channel_id)
        if last is not None and now - last < CHANNEL_MISS_REFRESH_SECONDS:
            return False
        self._channel_miss_at = {c: t for c, t in self._channel_miss_at.items() if now - t < CHANNEL_MISS_REFRESH_SECONDS}
        self._channel_miss_at[channel_id] = now
        await self._refresh_channels_guarded()
        return True

    async def _refresh_channels_guarded(self) -> None:
        assert self.space is not None
        await guard_dispatch(self.space.refresh_channels)

    async def _track_channels(self, kind: str, frame: dict[str, Any]) -> None:
        """Keeps `space.channels` current from the lifecycle frames, and from ones that can change visibility."""
        if self.space is None:
            return
        if kind in ("channel.created", "channel.updated", "channel.deleted"):
            await guard_dispatch(self._apply_channel_frame, frame)
        elif kind in _VISIBILITY_FRAMES and (kind != "member.role_changed" or frame.get("user_id") == self.me_id):
            await self._refresh_channels_guarded()

    async def _track_roles(self, kind: str, frame: dict[str, Any]) -> None:
        """Keeps the cached roles and members current, so a `requires=` check never trusts a revoked or missing role."""
        if self.space is None:
            return
        if kind == "role.changed":
            await guard_dispatch(self._reload_roles)
            return
        if kind != "member.role_changed":
            return
        if self.me_id is not None and frame.get("user_id") == self.me_id:
            self.permissions_readable = None
            await guard_dispatch(self._reload_roles)
        if frame.get("user_id") in self.space.members:
            await guard_dispatch(self.space.fetch_member, frame["user_id"])

    async def _track_members(self, kind: str, frame: dict[str, Any]) -> None:
        """Keeps `space.members` current from removal, restore, profile, timeout, join gate and ownership frames."""
        if self.space is None:
            return
        user_id = frame.get("user_id")
        if kind == "owner.changed":
            await self._refetch_owners(user_id)
            return
        if not user_id:
            return
        cached = self.space.members.get(user_id)
        if kind == "member.removed":
            self.space.members.pop(user_id, None)
        elif kind == "member.timeout" and cached is not None:
            until = frame.get("until")
            cached.timed_out_until = until if isinstance(until, int) else None
        elif kind == "member.restored" or (kind in ("profile.changed", "join_gate.changed") and cached is not None):
            await guard_dispatch(self.space.fetch_member, user_id)

    async def _refetch_owners(self, heir: str | None) -> None:
        """Refetches the cached owner and the heir, so the owner's every-bit grant moves with ownership."""
        assert self.space is not None
        stale = {m.id for m in self.space.members.values() if m.is_owner}
        for user_id in sorted(stale | ({heir} if heir else set())):
            await guard_dispatch(self.space.fetch_member, user_id)

    async def _reload_roles(self) -> None:
        """Reloads the role table and recomputes every cached member, also when the table was just lost."""
        assert self.space is not None
        try:
            await self._load_roles()
        finally:
            self.space.reapply_roles()

    async def _load_roles(self) -> bool:
        """Loads the role table; False, with the cause logged, when this bot may not read roles."""
        assert self.space is not None
        try:
            await self.space.refresh_roles()
        except ApiError as err:
            if not is_forbidden(err):
                raise
            await self._note_roles_unreadable()
            return False
        return True

    async def _note_roles_unreadable(self) -> None:
        """Probes the read-only permissions route once and logs what that means for `requires=` commands."""
        if self.permissions_readable is not None:
            return
        assert self.client is not None
        try:
            await self.client.member_permissions(self.me_id or "")
        except ApiError as err:
            self.permissions_readable = False
            log.error(
                "cannot read roles (GET /roles needs MANAGE_ROLES) and the permissions route failed (%s): "
                "commands that use requires= will refuse everyone. Grant this bot MANAGE_ROLES or upgrade the server.",
                err,
            )
            return
        self.permissions_readable = True
        self._say_once(
            logging.INFO, "roles",
            "cannot read roles (GET /roles needs MANAGE_ROLES); reading each member's permissions from "
            "GET /members/{id}/permissions instead",
        )

    def _track_calls(self, kind: str, frame: dict[str, Any]) -> None:
        """Never gated on `channels`: `voice.find_member` knows every call the bot can see."""
        if kind == "voice.participant_joined":
            self.voice._note_joined(frame["channel_id"], frame["user_id"])
        elif kind == "voice.participant_left":
            self.voice._note_left(frame["channel_id"], frame["user_id"])

    async def _apply_channel_frame(self, frame: dict[str, Any]) -> None:
        assert self.space is not None
        self.space.apply_channel_frame(frame)

    async def _dispatch_not_found(self, message, author_id, invoked_with, raw_args):
        """Off by default: only resolves the author and builds a `ctx` when something is actually listening."""
        author = await self._resolve_author(author_id)
        if author is None:
            return
        ctx = Context(
            bot=self, message=message, author=author, channel_id=message.get("channel_id"),
            invoked_with=invoked_with, raw_args=raw_args,
        )
        await self._dispatch_event("on_command_not_found", ctx, CommandNotFound(invoked_with))

    def _permission_refusal(self, err: CommandError) -> str | None:
        """Names the real cause when a permission check failed only because this bot cannot read roles."""
        if isinstance(err, MissingPermissions) and self.permissions_readable is False:
            return "I can't check permissions yet: my account needs the Manage roles permission."
        return None

    async def _invoke(self, ctx, command):
        try:
            for global_check in self._global_checks:
                refusal = await global_check(ctx)
                if refusal:
                    await self._reply_refusal(ctx, refusal)
                    return
            await command.invoke(ctx)
        except MissingPermissions as err:
            await self._reply_refusal(ctx, str(err))
            await self._dispatch_event("on_command_error", ctx, err)
        except CommandError as err:
            await self._reply_refusal(ctx, self._permission_refusal(err) or str(err))
            await self._dispatch_event("on_command_error", ctx, err)
        except ApiError as err:
            if is_token_revoked(err):
                raise
            log_failure(log, err, "command `%s` in channel %s stopped", command.name, ctx.channel_id)
            await self._reply_refusal(ctx, refusal_words(err) or UNEXPECTED_ERROR_REPLY)
            await self._dispatch_event("on_command_error", ctx, err)
        except Exception as err:
            log.error("unhandled error in command `%s`", command.name, exc_info=err)
            await self._reply_unexpected(ctx)
            await self._dispatch_event("on_command_error", ctx, err)

    async def _reply_refusal(self, ctx: Context, text: str) -> None:
        """Tells the invoker why a command did nothing; a reply the server refuses, such as to a deleted command, is only logged."""
        try:
            await ctx.reply_ephemeral(text, public_fallback=True)
        except ApiError as err:
            if is_token_revoked(err):
                raise
            log_failure(log, err, "could not tell the invoker why `%s` did nothing", ctx.invoked_with)

    async def _reply_unexpected(self, ctx: Context) -> None:
        """Tells the invoker something broke, with no detail: the traceback stays in the log, never the chat."""
        try:
            await ctx.reply_ephemeral(UNEXPECTED_ERROR_REPLY, public_fallback=True)
        except Exception:
            log.exception("could not tell the invoker a command failed")

    async def _handle_frame(self, frame: dict[str, Any]) -> None:
        """One server frame: a malformed one is logged and skipped, and only a revoked token ends the connection."""
        await guard_dispatch(self._route_frame, frame)

    async def _route_frame(self, frame: dict[str, Any]) -> None:
        kind: str = frame.get("type") or ""
        self._spawn_event("on_frame", frame)
        await self._track_channels(kind, frame)
        await self._track_roles(kind, frame)
        await self._track_members(kind, frame)
        self._track_calls(kind, frame)
        await self._sync_command_channels()
        if kind == "message.created":
            await self._route_message(frame)
        elif kind == "interaction.created":
            # A call control is used on a call, and the server offers a message menu in every channel the bot can view, so scope never gates either.
            if frame.get("kind") in ("call_control", "message_menu") or await self._accepts_press(frame.get("channel_id"), kind):
                is_button = frame.get("kind", "button") == "button"
                dispatch = dispatch_press(self, self._buttons, frame) if is_button else dispatch_ui(self, self._ui, frame)
                self.background(dispatch, name=f"press-{frame.get('interaction_id', '?')}")
        elif kind == "connector.run":
            self.background(dispatch_run(self, self._runs, frame), name=f"run-{frame.get('run_id', '?')}")
        elif kind == "member.joined":
            # Special-cased, not a _GLOBAL_EVENT_FRAMES entry: on_member_join needs a resolved Member, which payload_cls(frame) cannot fetch.
            self._start_handler("on_member_join", self._dispatch_member_join, frame.get("user_id"))
        elif kind in _GLOBAL_EVENT_FRAMES:
            self._spawn_typed(*_GLOBAL_EVENT_FRAMES[kind], frame)
            if kind == "member.removed" and frame.get("deleted") is True:
                # A deletion cannot be undone the way a removal can, so this is where a bot purges what it stores.
                self._spawn_typed("on_member_deleted", None, frame)
        elif kind in _CHANNEL_EVENT_FRAMES and await self._accepts_channel(frame.get("channel_id"), kind):
            self._spawn_typed(*_CHANNEL_EVENT_FRAMES[kind], frame)

    async def _route_message(self, frame: dict[str, Any]) -> None:
        channel_id = frame.get("channel_id")
        if not await self._accepts_channel(channel_id, "message.created"):
            if channel_id:
                message = frame.get("message") or {}
                self._spawn_event(MESSAGE_ELSEWHERE, message)
                self.background(guard_dispatch(self.places.command_elsewhere, message, channel_id), name=f"elsewhere-{channel_id}")
            return
        message = frame.get("message") or {}
        if message.get("id") in self._replayed_ids:
            return
        self._spawn_event("on_raw_message", message)
        if self._held_live is not None:
            self._held_live.append((channel_id, message))
            return
        self._note_seq(channel_id, message.get("seq"))
        self.background(guard_dispatch(self.process_message, message), name=f"message-{message.get('id', '?')}")

    def _spawn_event(self, name: str, *args: Any) -> None:
        if self._listeners.get(name):
            self._start_handler(name, self._dispatch_event, name, *args)

    def _spawn_typed(self, name: str, payload_cls: type[Any] | None, frame: dict[str, Any]) -> None:
        if self._listeners.get(name):
            self._start_handler(name, self._dispatch_typed, name, payload_cls, frame)

    def _start_handler(self, name: str, func: Callable[..., Awaitable[Any]], *args: Any) -> None:
        """Runs a frame's handlers as their own task, so a slow one never holds up the next frame; `ordered_events` chains them."""
        previous = self._handler_tail if self.ordered_events else None

        async def run() -> None:
            if previous is not None and not previous.done():
                await asyncio.wait([previous])
            await guard_dispatch(func, *args)

        task = self.background(run(), name=name)
        if self.ordered_events:
            self._handler_tail = task

    async def _dispatch_typed(self, name: str, payload_cls: type[Any] | None, frame: dict[str, Any]) -> None:
        """Wraps `frame` in `payload_cls` unless it is `None` (the pre-typed events keep the raw frame dict)."""
        payload = payload_cls(frame) if payload_cls else frame
        await self._dispatch_event(name, payload)

    async def _dispatch_member_join(self, user_id: str | None) -> None:
        member = await self._resolve_author(user_id) if user_id else None
        if member is not None:
            await self._dispatch_event("on_member_join", member)

    def _note_seq(self, channel_id: str | None, seq: int | None) -> None:
        if self._position is not None and seq is not None and channel_id is not None:
            self._position.note(channel_id, seq)

    def _catch_up_channels(self) -> list[str]:
        """The configured channels, or every visible channel for a bot that was not scoped."""
        if self.channels:
            return sorted(self.channels)
        return sorted(self.space.channels) if self.space is not None else []

    async def _catch_up(self) -> None:
        """Replays the `/sync` backlog through `process_message`, page by page, noting the place as it goes."""
        assert self.client is not None, "_catch_up needs start() to have run"
        place = self._position
        pending = self._catch_up_channels()
        if not pending or place is None:
            return
        pending = await self._bootstrap_channels(pending, place)
        while pending:
            scopes = [{"channel_id": c, "after_seq": place.get(c)} for c in pending]
            more, starved = [], []
            for scope in await catchup.sync(self.client, scopes):
                channel_id = scope["channel_id"]
                if scope["messages"]:
                    await self._replay_page(channel_id, scope["messages"])
                elif scope["reset"]:
                    # Too far behind to replay; an older server does not say in the answer where the channel is now.
                    newest = scope.get("latest_seq")
                    place.note(channel_id, newest if isinstance(newest, int) else await catchup.newest_seq(self.client, channel_id))
                    continue
                if scope.get("has_more"):
                    (more if scope["messages"] else starved).append(channel_id)
            # A scope the shared response budget left empty can only get a page once another scope has used one.
            pending = more + (starved if more else [])

    async def _bootstrap_channels(self, channels: list[str], place: position.Position) -> list[str]:
        """Starts each channel this bot has never read at its newest message, all of them with one request where the server can.
        A channel the server refuses for good is logged by id and left out of this catch-up."""
        assert self.client is not None
        new = [channel_id for channel_id in channels if place.get(channel_id) is None]
        for channel_id, newest in (await catchup.newest_seqs(self.client, new) if new else {}).items():
            place.note(channel_id, newest)
        skipped = set()
        for channel_id in new:
            if place.get(channel_id) is not None:
                continue
            try:
                place.note(channel_id, await catchup.newest_seq(self.client, channel_id))
            except ApiError as err:
                if err.status not in (400, 403, 404):
                    raise
                self._say_once(logging.WARNING, f"skipped {channel_id}", "skipping channel %s, can this bot view it? %s", channel_id, err)
                skipped.add(channel_id)
        return [channel_id for channel_id in channels if channel_id not in skipped]

    async def _replay_page(self, channel_id: str, messages: list[dict[str, Any]]) -> None:
        assert self._position is not None
        for message in messages:
            self._replayed_ids.add(message["id"])
            if self._is_stale_command(message):
                log.info("skipped a command typed while this bot was offline: message %s", message["id"])
                continue
            await guard_dispatch(self.process_message, message)
        self._position.note(channel_id, messages[-1]["seq"])
        # Saved page by page, so a bot stopped in a long replay does not start over.
        await self._position.save()

    def is_replay(self, message: dict[str, Any]) -> bool:
        """True while `message` is a backlog message being replayed after a reconnect, not a live one."""
        return message.get("id") in self._replayed_ids

    def _is_stale_command(self, message: dict[str, Any]) -> bool:
        """A replayed command older than `max_replay_age`; plain messages are never stale, so event handlers see them all."""
        created_at = message.get("created_at")
        if self.max_replay_age is None or not isinstance(created_at, int):
            return False
        if self._strip_invocation(message.get("content") or "") is None:
            return False
        return self._wall_clock() * 1000 - created_at > self.max_replay_age * 1000

    async def _connect_once(self, mark_ready: Callable[[], None]) -> None:
        assert self.client is not None and self.space is not None, "_connect_once needs start() to have run"
        me = await self.client.me()
        self.me_id = me["id"]
        self.username = me.get("username")
        await self._adopt_assigned_prefix(me)
        await self._register_commands()
        if self._ui:
            self._ui_registered = await register_ui(self.client, self._ui)
        name_nameless(self.username)
        # Subscribed before the snapshot, so a change landing while the bot connects arrives as a queued frame.
        async with await Gateway.open(self.client) as gateway:
            await self.space.refresh_channels()
            # A bot that also answers in call channels only knows them now.
            if self.places.answering() != self._registered_channels:
                await self._register_commands()
            self.permissions_readable = None
            await self._load_roles()
            await self.space.refresh_members()
            await self._dispatch_event("on_connect")
            self._gateway = gateway
            self.voice.forget_members()
            head = gateway.hello.get("moderation_seq")
            self.moderation_head = head if isinstance(head, int) else None
            try:
                await self._serve(gateway, mark_ready)
            finally:
                self._gateway = None
                self._held_live = None

    async def _serve(self, gateway: Gateway, mark_ready: Callable[[], None]) -> None:
        """Runs the frame loop and the backlog replay side by side, so a replayed command has a live socket."""
        # Not at the top: `python -m slimbots.health` imports this file first, and Python warns about a module that is already there.
        from . import health
        self._held_live = []
        self._replayed_ids.clear()
        ready = asyncio.create_task(self._catch_up_then_ready(mark_ready))
        pump = asyncio.create_task(self._pump_frames(gateway))
        healthy = asyncio.create_task(health.keep_touching())
        pending = {ready, pump}
        try:
            while pump in pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
        finally:
            for task in (ready, pump, healthy):
                task.cancel()
            await asyncio.gather(ready, pump, healthy, return_exceptions=True)

    async def _pump_frames(self, gateway: Gateway) -> None:
        async for frame in gateway.frames():
            await self._handle_frame(frame)

    async def _catch_up_then_ready(self, mark_ready: Callable[[], None]) -> None:
        await self._catch_up()
        self._release_held_messages()
        mark_ready()
        if not self._look_applied:
            self._look_applied = True
            # Behind the connection, never in its way: an upload can be slow or refused.
            self.background(look.apply_configured(self), name="configured-look")
            self.background(default_icon.apply_icon(self), name="default-icon")
        await self._dispatch_event("on_ready")
        self._ready_dispatched.set()

    def _release_held_messages(self) -> None:
        """Processes the live messages held during the replay, minus any the replay already covered; never awaits."""
        for channel_id, message in self._held_live or []:
            if message.get("id") in self._replayed_ids:
                continue
            self._note_seq(channel_id, message.get("seq"))
            self.background(guard_dispatch(self.process_message, message), name=f"message-{message.get('id', '?')}")
        self._held_live = None

    async def send_frame(self, frame):
        """Sends a client->server frame (typing, canvas.cursor, canvas.stroke_preview) over the open gateway."""
        if self._gateway is None:
            raise RuntimeError("not connected - send_frame needs an open gateway")
        await self._gateway.send(frame)

    async def start_typing(self, channel_id):
        """One typing refresh; slim-m has no explicit stop frame, it lapses on its own after a few seconds."""
        await self.send_frame({"type": "typing", "channel_id": channel_id})

    async def _run_forever(self):
        assert self.client is not None, "_run_forever needs start() to have run"
        client = self.client
        backoff = Backoff(self.base_delay, self.max_delay, clock=self._clock, jitter=self._jitter)
        outage = Outage(log, urllib.parse.urlsplit(client.base).netloc, self._clock)

        def ready() -> None:
            backoff.ready()
            client.failure_level = logging.INFO
            outage.over(self._introduction())

        while True:
            backoff.connecting()
            client.failure_level = logging.DEBUG
            failure = None
            try:
                await self._connect_once(ready)
            except RegistrationRejected as err:
                log.critical("the server refused this bot's registration at %s: %s", err.route, err)
                return 1
            except Exception as err:
                if is_token_revoked(err):
                    log.critical(TOKEN_REFUSED)
                    return TOKEN_REFUSED_EXIT
                if self.connector and is_forbidden(err):
                    self._say_once(logging.ERROR, "connector", "the host refused this connector: %s; check what the Dock approved", err)
                failure = err
            wait = backoff.next_wait()
            if failure is not None:
                outage.failed(failure)
                if server_restarted(failure):
                    wait = max(wait, self._jitter(*AFTER_RESTART_SECONDS))
            await asyncio.sleep(wait)

    def _introduction(self) -> str:
        """Who this bot is, for the line of its first connection."""
        channels = len(self.space.channels) if self.space is not None else 0
        return f"@{self.username}: {channels} channels, {len(self._unique_commands)} commands, slim-m bots library {library_version()}"

    def _resolve_channels_from_env(self):
        raw = os.environ.get("SLIMM_CHANNELS", "")
        return {c.strip() for c in raw.split(",") if c.strip()}

    def _address(self, url: str | None, token: str | None) -> tuple[str, str]:
        base = url or self._url or os.environ.get("SLIMM_URL", "")
        return base, token or self._token or os.environ.get("SLIMM_BOT_TOKEN", "")

    def _take_channels_from_env(self) -> None:
        if self.channels is None:
            self.channels = self._resolve_channels_from_env() or None

    def _config_problems(self, base: str, token: str) -> list[str]:
        """A sentence for every setting that is missing or wrong; empty when the bot can start."""
        self._take_channels_from_env()
        problems = []
        if not base:
            problems.append("SLIMM_URL is not set")
        elif problem := base_url_problem(base):
            problems.append(f"SLIMM_URL: {problem}")
        if not token:
            problems.append("SLIMM_BOT_TOKEN is not set")
        if self.require_channels and not self.channels:
            problems.append("SLIMM_CHANNELS is not set")
        elif self.one_channel and self.channels and len(self.channels) > 1:
            problems.append(f"SLIMM_CHANNELS must be one channel, and it names {len(self.channels)}")
        return problems + self._setting_errors

    def _resolve_config(self, url, token):
        """`(base, token)`, or a `RuntimeError` naming every wrong or missing piece of config at once."""
        base, token = self._address(url, token)
        problems = self._config_problems(base, token)
        if problems:
            raise RuntimeError(_start_refusal(problems))
        return base, token

    def _open_cursor(self):
        path = self.cursor_path or self.data_path or os.environ.get("SLIMM_CURSOR_DB") or DEFAULT_CURSOR_DB
        self._cursor_conn = sqlite3.connect(path, isolation_level=None, timeout=position.BUSY_SECONDS)
        cursor.init_table(self._cursor_conn)
        self._position = position.Position(self._cursor_conn)

    def _warn_of_unknown_events(self) -> None:
        for name in sorted(set(self._listeners) - KNOWN_EVENTS):
            likely = difflib.get_close_matches(name, KNOWN_EVENTS, n=1)
            hint = f"did you mean `{likely[0]}`?" if likely else "docs/framework.md lists the events"
            log.warning("nothing ever calls `%s`; %s", name, hint)

    async def start(self, *, url=None, token=None):
        base, token = self._resolve_config(url, token)
        self._warn_of_unknown_events()
        self.client = AsyncClient(base, token, self.user_agent)
        self.space = Space(self.client)
        self.authors = AuthorFilter(self.client, space=self.space)
        self._open_cursor()
        if self._store_migrate is not None:
            await self.open_store(migrate=self._store_migrate)
        self._main_task = asyncio.create_task(self._run_forever())
        try:
            return await run_with_shutdown(self._main_task)
        finally:
            for task in self._background_tasks:
                task.cancel()
            if self._background_tasks:
                await asyncio.gather(*self._background_tasks, return_exceptions=True)
            await self.voice.leave_all()
            await self.client.aclose()
            if self._position is not None:
                await self._position.close()
            if self.store is not None:
                await self.store.close()

    def run_cli(self, *, check: Callable[[], str | None] | Iterable[Callable[[], str | None]] = (), logs: bool = True) -> NoReturn:
        """The `__main__` entry point: exits with one message that names every wrong setting and every `check` that found something.
        Sets up the log's output unless the program did so itself or `logs` is False."""
        if logs:
            setup_logging()
        checks = [check] if callable(check) else list(check)
        # A check may read `channels`, and may load the settings itself, so they are judged after it.
        self._take_channels_from_env()
        found = [problem for preflight in checks if (problem := preflight())]
        problems = self._config_problems(*self._address(None, None)) + found
        if problems:
            raise SystemExit(_start_refusal(problems))
        try:
            code = self.run() or 0
        except RuntimeError as err:
            raise SystemExit(str(err))
        raise SystemExit(code)

    def run(self, *, url=None, token=None):
        """A cancelled `start()` (SIGTERM, or a fatal background task) becomes 0 for a clean shutdown, 1 otherwise.
        A token the server refuses is 77, so a supervisor can tell it from a crash."""
        try:
            return asyncio.run(self.start(url=url, token=token)) or 0
        except asyncio.CancelledError:
            if self._fatal_error is None:
                return 0
            return TOKEN_REFUSED_EXIT if is_token_revoked(self._fatal_error) else 1
