# The slimbots framework

`slimbots` 0.3 is a discord.py-shaped framework, not just transport plumbing.
This is where the how-and-why lives, so docstrings in the code can stay one or two lines.
Read `bots/casino/` for a real bot built on it.

## Why the reversal

The pre-0.3 library was deliberately thin: no typed model, no cache, no event hierarchy.
Seven real bots later, every one of them had rebuilt its own regex command wall, its own member-lookup-by-name, and its own startup wiring.
That is the sign the abstraction was missing, not that each bot did something wrong, so 0.3 builds it once, in the library.

Every template in this repo is on `Bot` now; the pre-0.3 sync primitives (`Client`, `Connection`, `run_forever`, `cursor.bootstrap`/`sync`, `testing.FakeClient`) are gone entirely rather than kept around unused - see "Removed in 0.3.0" below.
`bot-ping` stays free of the library on purpose and never used them either; nothing else in the repo needed them once the port finished.

## Shape

```python
from slimbots import Bot, Member

bot = Bot(prefix="!")

@bot.command(aliases=["bal"], help="Show your chip balance")
async def balance(ctx):
    await ctx.reply(f"{ctx.author.display_name}: {wallet(ctx.author.storage_key)} chips")

@bot.command(help="Give chips to someone", cooldown=5)
async def give(ctx, amount: int, member: Member):
    ...

@bot.event
async def on_member_removed(frame):
    ...

if __name__ == "__main__":
    bot.run_cli()  # reads SLIMM_URL and SLIMM_BOT_TOKEN from the environment
```

`bot.run_cli(check=...)` is the `__main__` entry point: it sets up the log, looks at every setting and runs each pre-flight check (a function returning a problem string or `None`), names all it found in one message, and otherwise runs the bot.
`bot.run()` is the same without the log and the message, for a program that starts a bot among other things.
The exit code is 0 after a clean stop, 1 after an error, and 77 when the server refuses the token, so whatever restarts the bot can leave that one alone: it would be refused every time.

`Bot(...)` owns config, auth, the websocket, reconnect with backoff, the `seq`-less full-roster refresh, command registration, graceful SIGTERM, and `run()`/`start()`.
A dropped connection is retried after `base_delay` (1s), doubling to `max_delay` (60s), each wait jittered to between half and one and a half times that, so bots that lost the server together do not return together.
The wait starts over only for a connection that stayed ready for 30 seconds, so a server that accepts the socket and drops it again keeps being retried at the longer wait.
A hello the server never answers is given up on after 15 seconds and retried like any other failed connection.
When the server says it is restarting, each bot waits between 1 and 10 seconds before it comes back, since they all lost it in the same moment.
A bot script imports `Bot` and little else.

## Commands

`@bot.command(name=None, aliases=(), help=None, usage=None, cooldown=None, cooldown_bucket="user", requires=None, requires_message=None, check=None, choices=None, suggest=None)` registers a function `async def name(ctx, *typed_args)`.
`requires` is a `Permissions` bit; a member without it gets a private `MissingPermissions` reply (`requires_message` if given), before the arguments are parsed.
Arguments convert from the function's own annotations (`slimbots/commands.py`):

- `int` / `float` / `bool` - parsed from one whitespace-separated token (`yes`, `on`, `true`, `1` and their opposites for a `bool`), or a clear `BadArgument` reply, never a traceback.
- `str` - one token, unless it is the *last* parameter, in which case it consumes the rest of the message exactly as typed, line breaks and spacing kept (`!say hello there` -> `text="hello there"`). Any whitespace, a line break included, may follow the command name.
  Because the rest is verbatim, a handler that splits it itself splits on any whitespace (`rest.split(None, 1)`), never on one space: `!remind every monday at  09:00` and `at\n09:00` are both valid.
- `Member` - resolved from `@username` or a bare username/id against `bot.space`, or a `BadArgument` naming the token that did not resolve; a server that cannot be asked right now is answered as that, not as "no such member".
- `Channel` - `#general` or an id, and only a channel the member who typed the command can see.
- `Role` - a role's name or id, `@[Core Team]` when the name has a space.
- `Duration` - `10m`, `2h30m`, `1d`, `1w` parsed to an int count of seconds (`slimbots/converters.py`); replaces a bot's own duration regex.
- `TimeOfDay` - `HH:MM` parsed to a `.hour`/`.minute` pair, range-checked; replaces a bot's own clock regex.
- An `Enum` (by its members' names) and a `Literal` accept only what they list, ignoring case, and the composer offers them like `choices=` below.
- Any function or class that takes the word is called with it, such as `Path` or `date.fromisoformat`; a `ValueError` it raises is a `BadArgument`.
- `Duration | None` and `Optional[Duration]` are a `Duration` that may be left out.
- A parameter with a default is optional; a missing required one raises `MissingRequiredArgument` naming it.
- A parameter after `*` is handed over by name, so `*, reason: str = ""` takes the rest of the message, and `*names: Member` takes any number of words, each converted.

A type that cannot stand for one word (`list`, `list[str]`, `int | str`, `date`) raises a `TypeError` when the command is declared, not when somebody types it.
The words fill the parameters from left to right, and one that does not fit an optional parameter is refused instead of being handed to the next: with `duration: Duration | None = None, *, reason: str = ""`, `!mute @kim spam` answers that `spam` is no duration.

Command and subcommand names are matched without regard to case, so `!Ping` and `@helper Ping` run `ping`.
The permission is checked first, then the words are read, then the waiting time starts and the `check` runs, so a mistyped command costs no wait; a handler that refuses a value itself calls `ctx.command.reset_cooldown(ctx)`.

`choices={"param": ("a", "b")}` fixes the values a parameter accepts: a value is matched ignoring case and handed to the function in its declared spelling, any other is a `BadArgument` naming the choices, and the composer offers them as a pick list after the command (below).
A choice is 1-100 characters with no whitespace, a parameter has at most 25, and a command with choices takes at most 5 parameters; a name that is no parameter, or a list the server would refuse, raises when the command is declared.
A `@group.command()` subcommand takes `choices=` and enforces it, but only a top-level command advertises its choices.
`suggest={"param": ("a", "b")}` advertises the same pick list but enforces nothing: a value outside it is delivered and runs, which is what a command whose first word is either a mode or free text needs (`@bot.group` takes it too, so `!draw` offers `photo`, `shaded` and the rest while `!draw a cat` still works). The composer opens the list as soon as the keyword and a space are typed, no `/` needed; it shows the values only, with the parameter's name beside each, so name the parameter for what the list is.

`help` is auto-generated from the registered set (name, aliases, usage, help text) unless a bot registers its own `help` command first.
It is a private reply, in up to three messages when the list is long, which is as many as one command may have.

`cooldown_bucket` picks who a `cooldown=` applies to: `"user"` (the default - each member gets their own timer), `"channel"` (one timer shared by everyone in that channel), or `"deployment"` (one timer for the whole bot, every channel). A `@group.command()` subcommand takes the same two keywords independently of its group's.

`@bot.check` registers an async predicate run before every command dispatch (a global cooldown/rate-limit rather than one command's own, for example): return a string to refuse with that reply, or `None`/falsy to let the command through.

`@bot.group(name=None, ...)` registers a command that dispatches its first argument token to a `@group.command(name=...)`-registered subcommand (`!remind in 10m text` -> the `remind` group's `in` subcommand), falling back to the group's own decorated function for a bare or unrecognised invocation.
This is what replaced every bot's own `TRIGGER_X = re.compile(...)` wall of shapes under one command name; `bot-reminders`' `!remind`/`!reminders` are the worked example.
`!help remind` lists the subcommands and `!help remind in` shows one; command registration still counts a whole group as one entry, not one per subcommand (below).

A prefixed message naming no registered command is silent by default - it fires `on_command_not_found(ctx, error)` if, and only if, something is actually listening for it, so a stray `!` in ordinary conversation costs nothing (no author lookup, no `ctx` built) when nobody cares.
`error` is a real `CommandNotFound` (`error.invoked_with`, `str(error)`), not just a name string, for the same reason every other command failure is a real exception rather than a tuple.
When the server refuses something because the bot's own account lacks a permission, the reply names it ("I can't do that: my account is missing a permission (Kick members).").
A command that raises anything else is logged with its traceback and answered with one generic line, sent privately (publicly on a server without private replies); the exception text never reaches chat, and `on_command_error` still fires.
The same goes for an event listener, a button handler, a periodic task and the connection loop: a bug in one is logged through `logging` with its traceback, while an `ApiError`, an `OSError` or a dropped websocket (a restart of the server, a proxy 502 on the upgrade) gets a single warning line.

## Identity

Store your own data under `member.storage_key` (an alias for the stable slim-m user id, never `username`, which can change).
Look a stored key back up to a live member with `await bot.space.resolve_member(key)`, which fetches directly if the id fell out of the cached roster.
`await bot.space.find_member(user_id)` is the same cache-then-fetch but returns `None` only when the server answers 404 for that user.
Any other failure (a 5xx, a network error, a revoked token) raises `ApiError`, so a handler that can carry on without the name catches it and one that cannot lets it reach the dispatch guard, which logs it.
One line each way, by construction: neither name is spelled `id`, so a bot cannot casually key on the wrong field.

## Picture and banner

`await bot.set_avatar(picture)` and `await bot.set_banner(picture)` take the file's bytes or its path, and `bot.clear_avatar()` and `bot.clear_banner()` remove it.
A picture is at most 2 MiB and 4096 pixels on a side, PNG, JPEG, GIF or WebP; an avatar must be still, a banner may be animated.
A file that cannot be read, is too large or is the wrong type raises `PictureError`, before any request where the library can tell and with the server's own reason otherwise.

Call them from `on_ready`, or just name files in `SLIMM_BOT_AVATAR` and `SLIMM_BOT_BANNER`.
Every bot built on `Bot` uploads those in the background once it is ready, so they never delay the connection.
Each gets one attempt per process with a 30 second limit, and a failure is logged with its reason.
A file you change while the bot runs is picked up at the next start.
A banner has no default; a picture does: an `icon.png` beside the program you started is uploaded to a bot whose account has no picture, and a newer `icon.png` replaces it only while the one shown is still the bot's own upload.
The icon goes up after `on_ready` has run, or after 30 seconds if it has not returned, so a picture `on_ready` sets itself wins.
It needs the state file described below: where that file cannot be written, nothing is uploaded.
A picture somebody else set or removed is left alone, as is one your own code set or cleared, and `SLIMM_BOT_AVATAR=off` switches the icon off (an empty value counts as unset).

The bot remembers a hash of what it last uploaded, per account, in the same sqlite file as its cursor, and returns `False` without uploading when the file has not changed.
So somebody who changes or removes the picture in Space settings keeps their choice across restarts, until the bot's own file changes: the last upload wins.
A file the server refused raises the same `PictureError` again without being sent, until the file changes or the bot restarts.
The next start tries it once more, since a proxy's limit or an older server may have been what refused it.
If that sqlite file cannot be written or does not survive a restart, the bot remembers only for as long as it runs: the next start uploads again and replaces what was chosen.
The icon is stricter: it uploads nothing without a writable file, and a lost file means a picture an admin removed comes back once.
Keep the file, or set `SLIMM_BOT_AVATAR=off`.
A connector's token may not use these routes.

`AsyncClient.set_avatar`/`set_banner`/`clear_avatar`/`clear_banner` are the same calls without the memory.

## The Space model

`bot.space` is `members`, `channels`, `roles` as live dicts, refreshed once per connect, kept current from the `channel.*`, `role.changed`, `member.role_changed`, `member.removed`, `member.restored`, `profile.changed`, `member.timeout`, `join_gate.changed` and `owner.changed` frames (a role change reloads the roles when the token may read them and re-derives every cached member's permissions; a member's role change refetches that member if it is cached, and one on the bot itself also reloads the roles, so gaining or losing role read takes effect without a restart; a timeout frame sets the cached `timed_out_until`; an ownership hand-off refetches the old and new owner), and reloadable on demand.
The snapshot is taken after the gateway is open, so a change made while the bot connects arrives as a queued frame and is applied on top of it.

- `space.get_member(id_or_name)` matches an id, then a username, then a display name only one member has, so a shared or copied display name never picks the wrong person; `space.get_channel(...)`, `space.get_role(...)`
- `await space.find_channel_by_path("category/channel")` (or a bare `"channel"`) returns the channel id by name without case, or `None`
- `await space.refresh_members()` / `refresh_channels()` / `refresh_roles()`
- `await space.grant_role(member, role)` / `revoke_role(...)` - real calls, not stubs, so a ported bot-roles hands out roles through the library.
- `Member.has_permission(permission)` checks the *caller's* base (deployment-level) permissions, the same set `GET /me` calls "base permissions", never the bot's own.
  `space.refresh_roles()` needs the bot's own token to hold `MANAGE_ROLES` (the same gate `GET /roles` has).
  Without it, every `has_permission` check answers `False`, deny by default, same as an unresolvable role-gated command anywhere else.
  Losing it empties `space.roles`, so no cached bit comes from a table the bot can no longer read; a bot that checks permissions outside a command reads them with `space.refresh_permissions(member)` while `space.roles_readable` is False.
- `await space.permissions_in(member_id, channel_id)` reads a member's effective bits in one channel from the bot-only `GET /members/{id}/permissions?channel_id=`, overwrites and timeouts applied, and zero unless both the member and the bot can view the channel.
  `await ctx.author_can(Permissions.X, channel_id)` is the check a command makes before acting somewhere for its author, such as drawing on a call's canvas or speaking into it; it defaults to the command's own channel and answers False when the bits cannot be read.
  It needs a slim-m server with the channel-scoped read (the first release after 0.117.0); an older server ignores `channel_id`, so the check falls back to deployment-wide bits and logs that once.
- `Member.is_owner` marks the Space owner, who holds every permission whatever their roles, as the server rules.
- `member.outranks(other)` answers the server's role ladder: True when `other`'s highest role sits strictly below this member's, the Space owner above everyone, and `None` when either rank is unknown.
  `member.top_role_position` and `member.is_owner` come from the member payload; an older server without them falls back to `Role.position` from the role table.
  `await space.ladder_reach(invoker, target)` rereads both ranks first, so a moderation command acting with the bot's authority refuses what the server would refuse the invoker.

`on_member_join(member)` fires on a real `member.joined` frame - registration, or an existing account spending an invite code, never a restore (`on_member_restored` already covers that).
It is the one handler in this list that does not take a raw frame or an `events.py` payload: the frame carries only a `user_id`, so `Bot._handle_frame` resolves it to a live `Member` (`bot.space.resolve_member`, the same cache-then-fetch `_resolve_author` already does for a message's own author) before dispatching, which is why it lives as its own special case above `_GLOBAL_EVENT_FRAMES` rather than another entry in it.
`bot-greeter` is the worked example: a configured welcome message posted to a configured channel.

`on_member_removed(frame)` fires for every member who leaves, removed or deleted; a removal can be undone with `on_member_restored`, so stop acting for them there but keep what you store.
`on_member_deleted(frame)` fires after it only when the account itself was deleted (`frame["deleted"]` is true), which cannot be undone: delete every row your bot keeps for `frame["user_id"]` there.
An older server never sends `deleted`, so on one `on_member_deleted` never fires.

## Typed events

Every frame kind `frames.rs` defines gets an `@bot.event` handler now, not just the eight the framework already dispatched - `on_message_edited`, `on_message_deleted`, `on_reactions_changed`, `on_thread_updated`, `on_message_pinned`/`on_message_unpinned`, `on_poll_voted`, `on_presence_changed`, `on_profile_changed`, `on_typing_started`/`on_typing_stopped`, `on_channel_created`/`on_channel_updated`/`on_channel_deleted`, `on_category_changed`, `on_overwrite_changed`, `on_voice_activity`, `on_voice_join`/`on_voice_leave`, `on_screen_share`, `on_call_ringing`/`on_call_ring_ended`, the remaining canvas events (`on_canvas_objects_restored`, `on_canvas_cursor_moved`, `on_canvas_stroke_preview_updated`, `on_canvas_object_moved`, `on_canvas_object_edited`, `on_canvas_object_reordered`, `on_canvas_media_slot_changed`), and `on_reports_changed`.
Each of these hands the handler a small typed object from `slimbots/events.py` (`event.channel_id`, `event.message`, and so on) instead of the raw frame dict - the eight pre-existing handlers keep getting the raw frame, unchanged, so a bot that reads `frame["user_id"]` today does not break.
`bot._handle_frame`'s own dispatch tables (`_GLOBAL_EVENT_FRAMES`/`_CHANNEL_EVENT_FRAMES`) now map a frame kind to `(handler_name, payload_class)`; `payload_class` of `None` means "pass the raw frame", which is how the eight originals stay backward compatible.
`on_member_join` is dispatched outside both tables, for the reason given above: its payload is an async-resolved `Member`, not something `payload_cls(frame)` can build.

Global versus channel-scoped follows the same test as before: an event about a channel's own activity (a message edit, a reaction, typing, canvas ops) is channel-scoped, gated the same way `message.created` is; an event about something that is not naturally inside one of a bot's watched channels - a member's presence, a channel being created in the first place, a DM call ring - is global, ungated by `channels`.
A handler whose name is close to an event but is none (`on_mesage`) would never run, so the bot names it, and the likely right one, when it starts.

`on_voice_join(event)` and `on_voice_leave(event)` carry `.channel_id` and `.user_id`, and `on_screen_share(event)` also `.is_sharing_screen`.
They are channel-scoped, so with `channels=` the call's own channel has to be among them.
They fire for the bot itself too, and not for a person who appears offline.
Like presence they are live only: what happened while the bot was away is not told afterwards, and they need a server with the LiveKit webhook set up.

`await bot.client.get_message(channel_id, message_id)` reads one message, for an event that carries only its id.

## The Canvas model

A channel's kind says little about what it offers, so ask the `Channel` instead of comparing `kind`.
`channel.has_canvas` is whether there is a board there now, and `channel.hosts_call` is whether the channel can host a call.
They read the server's `canvas_enabled` and `voice_enabled` flags, and when a server sends neither (before canvas channels) they fall back to the older rule: voice and DM channels have a board, voice channels have a call, text has neither, and a thread (any channel with a `parent_message_id`) never has either.
A canvas that is off answers 403 with `code: "canvas_off"`; a bot that races a toggle can match that code on `ApiError.body`.

`Canvas(bot.client, channel_id)` wraps one channel's Voice Canvas: `await canvas.place(kind, x=, y=, w=, h=, props=)`, `move(object_id, x=, y=)`, `edit(object_id, props)`, `remove(object_ids)`, `clear(before_seq)`, `restore(target_op)`, `reorder(object_id, z_index)`, and `viewport(min_x=, min_y=, max_x=, max_y=)` for a bounded-rectangle read - `bot-canvas-board` is the worked example (a fixed-size sticky-note board).
`Canvas` was never tied to "the channel a command came from" - `channel_id` is just whatever you pass it, so a bot can take commands in one channel and draw on a different one's canvas without anything special. `bot.canvas(channel_id)` is the convenience form of the same thing: `bot.canvas(channel_id)` is exactly `Canvas(bot.client, channel_id, bot=bot)`, wired for the live gateway signals (`send_cursor`/`send_stroke_preview`) too, without repeating `bot.client`/`bot=bot` at every call site.
`await canvas.edit(object_id, {"text": "3 of 5 done"})` changes a note where it stands: a prop you leave out stays as it is and `None` takes one away, except in a text box, whose props are replaced as a whole.
Its answer's `affected` is 0 when the object is gone, which is when to place a new one.
`await canvas.place_many([{kind, x, y, w, h, props?, id?}, ...])` places up to 200 objects in one `POST canvas/objects/batch` and returns their ids; it raises `BatchUnavailable` when the server has no such route (404 or 405) so a bot can fall back to `place`, and an ordinary `ApiError` (429 included) otherwise.
New after 0.17.0: a bot that calls it needs the next `slim-m` release and a server with the route.
`clear`/`restore`/`reorder` are the same `POST canvas/ops` endpoint `move`/`remove` already use, just a different `kind` - `clear` needs MANAGE_CANVAS unconditionally and a `before_seq` fence (never optional, so a lost response retried without one cannot wipe an interval it should not); `restore` names a prior `remove`/`clear` op's own id, not an object id; `reorder` takes an explicit `z_index` the caller computes (typically one above/below every value it already knows, for "bring to front"/"send to back") rather than a server-computed delta.
`on_canvas_object_placed`, `on_canvas_objects_removed` and `on_canvas_cleared` are channel-scoped events - dispatched only for a channel in `channels`, the same gate `message.created` gets, since (unlike the member/role events) these carry a `channel_id` and are not deployment-wide.

## Voice

`await bot.voice.join(channel_id)` mints a token through `POST .../voice/token`, connects over LiveKit, and returns a `VoiceSession` that heartbeats itself as a `bot.background()` task for as long as it holds the room - `crates/slimm-server/src/voice/heartbeat.rs` evicts a participant whose heartbeat goes stale, so a bot that stops sending one is a bot that gets kicked. `session.can_publish` mirrors the caller's `SPEAK` grant, the same way a human's token does; `await session.publish_screen_share(width=, height=, sample_rate=, num_channels=, video_max_bitrate=, video_max_framerate=, audio_max_bitrate=, simulcast=, audio_queue_ms=, video_codec=, video_encoder=)` publishes a video+audio pair tagged `SOURCE_SCREENSHARE`/`SOURCE_SCREENSHARE_AUDIO` - the same sources a person's own "share your screen" button publishes, so a client renders and plays a bot's stream on the call stage with no bot-specific code - and hands back the `VideoSource`/`AudioSource` a bot pushes its own decoded frames into. The three ceilings default to `None` (the library's own default for an unset `VideoEncoding`/`AudioEncoding`); `degradation_preference` is always set to `MAINTAIN_RESOLUTION`, since pre-recorded video reads worse blurry than a little choppy. `simulcast` defaults to `False`, where livekit's own default is on: a screen share's second layer is encoded at about 3 fps, and a client whose tile is smaller than the top layer is sent that layer, so a movie turns into a slideshow while the extra encode roughly doubles the CPU cost. `audio_queue_ms` sizes the `AudioSource` queue, which livekit defaults to 1000 ms: whatever is queued still plays after a bot stops feeding it, so a bot that seeks or pauses wants it short and calls `clear_queue()` on the source when it cuts to other audio. The audio track is published with `dtx=False, red=True`: livekit's default is DTX on, which stops sending packets in quiet passages and reads as dropouts on a film, so the encoder now sends silence frames while idle (a small kbps cost, worth it for an unbroken track); RED repeats the previous frame to repair a lost packet. `video_codec` (`"vp8"`, `"h264"`, ...) and `video_encoder` (`"nvenc"`, `"vaapi"`, `"software"`, ...) pick livekit's codec and encoder backend; `None` keeps livekit's choice (VP8 in software). H.264 only pays off on a hardware encoder, and every viewer has to decode it. `await session.unpublish_screen_share()` takes the pair down again so a bot can republish at another size or ceiling (a `VideoSource`'s size is fixed once built). `await session.leave()` stops the heartbeat, disconnects, and forgets the heartbeat server-side; safe to call more than once.

Joining a call the bot is already in returns the session it has, so two commands for one call share it.
`session.ended` is True once the bot left or was put out.

A session can also end without the bot asking: a moderator kicks or moves the bot, or LiveKit restarts, and the room fires `disconnected`; or the server refuses the heartbeat for good (a 403 after `CONNECT` is revoked, a 404, a 501 on a deployment with no voice).
Either way only that session ends: it stops heartbeating, leaves the room, sets `session.lost`, and runs whatever was registered with `session.on_disconnect(callback)`, an `async def callback()` that stops the player (`bot-music` and `bot-jellyfin` both do).
A heartbeat that fails for any other reason (a network error, a 5xx) is logged and tried again 15 seconds later; a revoked token (401) is still fatal, like any background task.
A handler added after the session was lost runs at once, and one that raises is logged without stopping the bot.
New in 0.20.0: `session.lost` and `on_disconnect` need that `slim-m` release, and `scripts/check_bot_pr.py` holds a bot that calls `on_disconnect` to it.
`Bot.start()` leaves every open session (best effort, 5 seconds) before it closes the client, so a redeploy does not leave the bot on the call until LiveKit times it out; `FakeVoiceSession.simulate_disconnect()` is the test hook for the dropped-room case.

The real work happens through `livekit.rtc`, loaded dynamically (`importlib.import_module`, not a static `import`) so neither pyright nor a bot that never touches voice needs the package installed - `bot-jellyfin`'s `!watch` (`stream_session.py`) is the worked example: Jellyfin transcodes server-side, a local `ffmpeg` decodes to raw frames, and those get pushed into the sources `publish_screen_share` returns at the source's own pace.

A bot that decodes media with ffmpeg and pushes it into LiveKit (`bot-music`, `bot-jellyfin`) shares a few helpers.
`slimbots.media` holds the PCM format (`PCM_SAMPLE_RATE`, `PCM_CHANNELS`, `pcm_chunk_bytes()`), `ffmpeg_binary(error)`, `reap(process)` to kill an ffmpeg and drain its pipe, and `format_hms` and `parse_hms`.
`slimbots.voice` adds four functions.
`join_to_speak(bot.voice, channel_id, label=, to=)` joins, and raises a `VoiceError` whose text is the reply when the join fails or the bot cannot speak.
`start_or_leave(session, start(), doing=)` leaves the call and raises a reply when starting fails, and re-raises a revoked token.
A leave that itself fails is logged, so the start error is the one the reply names.
`publish_microphone(session, max_bitrate=)` publishes a speaking track at a music-grade bitrate (DTX off, RED on, like the screen-share audio); `audio_queue_ms=` shortens its buffer from livekit's second, so a pause or skip is heard sooner, and `source.clear_queue()` drops what is still waiting.
`watch_empty(bot, channel_id, wake, on_empty)` is the loop that stops a player when only bots are left in the call; a second bot does not count as company.
The roster leaves out people who appear offline, so it also counts whoever is in the room the bot itself is in.
They take the voice object or session as an argument, so `FakeVoice` and `FakeVoiceSession` work with them unchanged.

`await bot.voice.find_member(user_id)` answers "which call channel (a voice channel, or a canvas channel with its call on) is this person actually in right now", never "which channel did their command come from" - a command typed in a text channel has no voice call of its own, so a voice-aware command needs this rather than joining `ctx.channel_id`.
It prefers live state: `voice.participant_joined`/`voice.participant_left` (decision 0032, `{channel_id, user_id}`) update an in-memory cache as they arrive, ungated by `channels=` since presence needs tracking across every voice channel the bot can see, not just the ones it watches for commands.
The cache is dropped on every reconnect, because the frames a down socket missed are not replayed.
A cache miss falls back to `GET .../voice/roster` on every channel that hosts a call the bot can see, fetched concurrently; a match populates the cache so a second lookup for the same person is free. These events only flow at all on a deployment with the LiveKit webhook configured (decision 0032's own caveat); the roster fallback is what keeps `find_member` correct regardless.
A member is in at most one call; if roster data somehow shows otherwise (no timestamp travels with it to say which is newer), the last channel checked wins, arbitrarily - the live-event cache is what actually resolves a genuine order between two joins, since the frame that arrived last wins.

## Config, settings, channel scoping, and durable cursors - all owned by Bot

`Bot()` reads `SLIMM_URL`/`SLIMM_BOT_TOKEN` itself, and `SLIMM_CHANNELS` (comma-separated ids) too when `channels=` is not passed explicitly - a bot script never needs `import os` just to read these three.
`Bot(require_channels=True)` reports a missing `SLIMM_CHANNELS` like a missing URL or token, instead of the bot re-checking it, and `Bot(one_channel=True)` also reports more than one.
`bot.channel` is the lone configured channel when `channels` names exactly one - the common case for a bot that posts to one place.

`bot.setting(name, default=None, *, type=str, required=False, minimum=None, maximum=None)` reads one of a bot's *own* env vars the same way, converting via `type` (`int`, `float`, `bool`, `list` for a comma-separated one, or `dict` for comma-separated `key:value` pairs) - `bot-jellyfin`'s nine `JELLYFIN_*` variables are the worked example.
A `bool` is `1`, `true`, `yes` or `on`, or `0`, `false`, `no` or `off`; any other word is a mistake, not a silent "off".
Give a number of seconds a `minimum=`, so that a typed 0 cannot turn a poll into a flood.
Nothing is raised at the `setting()` call itself, which usually runs at import time, before `Bot.start()`: a missing `required=True` value, a word that is no `type` and a number outside its limits are collected.
When the bot starts, one message names all of them, with a missing `SLIMM_URL`, token or channel and what the `check=` functions of `run_cli` found, so a set-up is put right in one round.
`start()` also refuses a `SLIMM_URL` that is plaintext http to anything but loopback before any request, since every call carries the bot token.

A bot installed from the Dock as a connector (slim-m decision 0090; its manifest is the bot's `connector.json`) has its settings filled in the app, not the environment.
`Bot(connector=True)`, or `SLIMM_CONNECTOR=1`, makes `bot.setting("PELICAN_URL")` read the host's `pelican_url` first, from `GET /connectors/me` with the bot's own token, once, at the first `setting()` call.
A setting the host leaves unset falls back to the environment, and a refused read (not a connector token, the connector turned off) is reported at `start()` like a missing setting.
The values are read once, so a changed setting applies on the next restart.

A connector's manifest may declare `command` and `panel` extension points (and `slash-command`s that run them), which members find where they find any module's.
The host forwards each run as a `connector.run` frame, and `@bot.manifest_command("servers")` answers it: the handler gets a `Run` (`command`, `input`, `caller.id` and `caller.name`, `channel_id`, and for a scene press `action` and `state`) and returns text, a `scene(width, height, ops, ...)` or `None`.
Raising `RunError("why")` answers the member with that text as the error, a crash answers a generic error, and a handler still running half a second before the host's deadline (6 seconds) is answered as too slow.
Each run is answered once with `POST /connectors/me/runs/{run_id}`; an answer the host stopped waiting for is dropped.
`caller.id` is the module's opaque id for that member, never their account id.
In connector mode the bot publishes no `PUT /bots/commands` registration, since the manifest declares its commands; prefix commands still work when typed.
An answer is at most 1 MiB, and a bigger one is answered as too large instead of being refused by the host.

The host holds a connector's token to its own route table, so the bot needs the permissions its manifest asked for and the admin approved: reading the channel and member directories at start needs `view_channel`, and a connector that was approved less is refused with a reason that the bot prints.
The generic bot routes (`/bots/{id}/token`, `/revoke`, `/permissions`) answer 404 for a connector, and a connector's posted output reaches `@everyone` or `@here` only when both the member who ran the command and the connector hold `mention_everyone`.
The `{{mention:<caller id>}}` token is a WASM module's `message.post` feature; a connector's `caller.id` names no account, so a connector cannot mention a member that way.

A connector the host runs for you (a host-run connector) gets `SLIMM_API_URL`, `SLIMM_URL`, `SLIMM_TOKEN`, `SLIMM_BOT_TOKEN` and `SLIMM_CONNECTOR=1`, and `HTTP_PROXY` and `HTTPS_PROXY` (both cases) pointing at its egress gateway, which is its only route out.
The server's address is plain http there, so with `SLIMM_CONNECTOR=1` and a proxy set, `base_url_problem` accepts exactly `SLIMM_API_URL` and nothing else.
REST goes through httpx and the websocket through `websockets` 15 or later, and both honour those variables, so a connector's own outbound calls (httpx, `JsonService`) take the same route and only reach the hosts the admin approved.
The root filesystem is read-only: keep the cursor and any store on `/data` or `/tmp` (`SLIMM_CURSOR_DB`, `SLIMM_DB_PATH`).

## Where a bot listens, and how it is addressed

`channels=`/`SLIMM_CHANNELS` scopes which channels a bot reads.
A voice channel's chat is a separate channel with its own id, so a bot scoped to a text channel never sees it; `Bot(listen_voice_chats=True)` (or `SLIMM_LISTEN_VOICE_CHATS=1`) also accepts the chat of any channel that hosts a call (a voice channel, or a canvas channel with its call on).
The bot still needs `VIEW_CHANNEL` there, and `SEND_MESSAGES` to answer.

Several bots in one channel would all answer `!help`.
Give each its own prefix with `SLIMM_PREFIX` (it overrides the `prefix=` the script passes), or address one by name with `@username <command>`, which every bot accepts unless built with `mention_commands=False`.
The default `help` header names the bot and shows both forms.

### Typed outside the bot's channels

A bot limited by `channels` still meets its own commands typed elsewhere.
`@bot.command(dm=True)` marks a command that concerns only the caller: it runs in the one to one chat with the bot, and typed in another channel it is answered in that chat.
A subcommand follows its group unless it says otherwise or takes `requires=`.
`dm=True` and `requires=` cannot be combined, and only a member who can write in one of the bot's channels may run such a command.
Every other command of the bot gets a short pointer to its channels, seen only by the person who typed it.
A bare `!help` in another channel gets nothing, since every bot has one; `@username help` is answered.
In a private chat `ctx.is_dm` is true and `ctx.author_can` asks about the bot's channel; answer `await ctx.use_in_channel()` for a form of a command that belongs there.
Reply to `ctx.reply_to_id`, not `ctx.message["id"]`, since a command moved to the private chat has no message there.
The bot publishes `channels` with its commands, so the app lists them only where it answers.
A thread of one of its channels counts as that channel.

## Background tasks

`bot.background(coro, *, name=None)` is the one way a bot should ever start a loop that outlives one command - `bot-casino`'s hourly prune, `bot-reminders`' due-checker and pruner, `bot-jellyfin`'s poll loop.
A plain `asyncio.create_task(...)` is only weakly referenced by the event loop, so a fire-and-forget task like that can be garbage-collected mid-run and stop silently; `bot.background` stores the task in `bot._background_tasks` for as long as it is running, which is also what a shutdown walks to cancel every one of them cleanly.
An exception out of a background task (a 401 included, which stays terminal exactly like one on the socket) is treated as fatal: it is logged, the bot's main loop is cancelled, and `bot.run()` exits non-zero so a container orchestrator restarts it, rather than the task's failure going unnoticed while the rest of the bot carries on.
`on_connect` and `on_ready` run again after every reconnect, so a loop started there needs a name and `once=True`: while a task of that name still runs, it is returned and no second one is started.
Such a loop goes on while the bot is away from its server; `bot.connected` says whether it hears the server right now.
A plain repeat needs none of this; use `every`.

`@bot.every(seconds, *, name, fatal=(), delay_first=False, on="connect", enabled=None, before=None)` is the loop most bots want: it runs the decorated coroutine every `seconds` as a supervised background task, started once per process rather than once per reconnect.
A failed cycle is logged and retried on the next one, whatever it raised; a revoked token and any exception type in `fatal` (a rejected service key, say) end the loop and so, as above, the bot.
`seconds` may be a function, read every cycle; a number the coroutine returns is a minimum wait before the next one, which is how a rate-limited poll backs off.
`delay_first=True` waits one interval before the first run, `on="ready"` starts it after the backlog replay instead of on connect, `enabled` is a function that keeps it off while false (said once in the log), and `before` is a coroutine awaited once ahead of the first run (if it raises, that cycle failed like any other and the next one tries it again).
`bot.periodic(name)` returns the loop for a test to drive without a connection.

`Bot(default_data_path="casino.db")` gives `bot.data_path`: `SLIMM_DB_PATH` if set, else that default - the one place a bot's own sqlite file path is derived, instead of every bot re-deriving `os.environ.get("SLIMM_DB_PATH", "...")` by hand.

Every bot gets a persisted, cross-restart `seq` cursor for free, at `bot.data_path` when the bot has one (sharing the same file as its business data, the way `bot-casino` does) or a generic default (`slimbots-cursor.db`) otherwise; `Bot` bootstraps and `/sync`-replays the backlog through `process_message` on every connect, before `on_ready` fires (the socket is already open, so a replayed command can use `ctx.typing()` and `ctx.confirm`, and a live message that arrives meanwhile is held and processed once the replay ends) - no bot code calls `cursor`/`catchup` directly any more.
A first start has nothing to replay: it asks the server once for the newest seq of every channel and goes on from there, so it takes no longer in a Space with hundreds of channels.
A channel the bot is told to read and may not see is named once in the log.
The replay follows the server's `has_more` page by page until the backlog is drained, and a channel the server says is too far behind to replay (`reset`) skips ahead to its newest message instead of replaying anything.
A bot without `channels=` replays every channel it can see, the same as a scoped one.
A replayed command older than `max_replay_age` (300 seconds by default, `None` to replay all) is skipped with one log line while the cursor still advances; plain messages are never skipped, so event handlers see the whole backlog.
A handler can tell a replayed command with `ctx.replayed` (or `bot.is_replay(message)`); `on_raw_message` and the other frame events are live only and never fire for a replay.
Unscoped bots, decided per bot: `deals`, `feeds`, `game-status`, `tickets` and `pelican` have no `on_message` handler, so a replay only runs a command typed within `max_replay_age`, the same as a scoped bot.
`automod` judges live messages in `on_raw_message`, which a replay never reaches, and what was posted while it was away in `on_message`, where `bot.is_replay(message)` keeps it from judging a message twice.
`greeter` acts on `on_member_join`, a live frame, so nothing is re-greeted.
`cursor_path=` on `Bot()` still exists to point the cursor at a file *other* than `data_path`, for the rare bot that wants them separate.
A live message's seq is noted in memory and written about a tenth of a second later with its neighbours in one transaction, from a thread, so a burst of messages costs one commit and the bot never waits for the disk (`slimbots/position.py`).
A write that fails (a full disk, a lock another program holds for more than a second) is logged once and tried again after 1 second, then 2, up to every minute, with a second line when it works again.
What is noted is also written when the bot stops.
A hard crash can therefore lose the last tenth of a second of seqs, and a command in that window is replayed on the next start if it is within `max_replay_age`.

`on_raw_message(message)` still fires for every in-scope message, command or not - for a bot that wants its own hook into every message, not for cursor-keeping any more.
`on_frame(frame)` fires for every frame of any type, recognised or not, before any other dispatch - a liveness signal (a modlog-style bot marking itself "still connected") is the reason this exists; most bots have no reason to listen for it.
`slimbots.catchup`/`cursor` are still there for a bot that wants to manage its own separate cursor outside what `channels=` already covers, but neither is needed for the common case any more.

## The async store

`Bot(store_migrate=init_db)` opens `bot.store` automatically during `start()`, off the event loop, the same way `channels=` opens a cursor - most bots never need to call `open_store` by hand.
`await bot.open_store(migrate=init_db)` does the same thing directly: opens a `Store` at `bot.data_path` (or an explicit `path=`) and returns it as `bot.store`; calling it again just returns the same one.
`Store` owns a single sqlite connection but runs every query on its own worker thread, one call at a time, so `await bot.store.run(get_balance, ctx.author.id)` never blocks the event loop the way a bare `bot.db.execute(...)` used to.
Each `run()` is one transaction: what the function wrote is saved when it returns, and none of it when it raises, so taking chips from one member and giving them to another cannot stop half way.
The function needs no `commit()`; one that has it, or opens its own `BEGIN IMMEDIATE` before it writes, works too, and what it committed stays committed.
After a write, `commit()` first and only then run a `BEGIN`, `VACUUM`, `PRAGMA wal_checkpoint` or `PRAGMA journal_mode`: SQLite takes none of them inside a transaction.
`migrate` is a plain `def migrate(conn): ...` run once, off the event loop, right after the connection opens - `init_db` in every bot that already had one.

The functions passed to `run()` are unchanged from before this - `get_balance(conn, user_id)`, `due_reminders(conn, now)`, and so on all still take a raw `sqlite3.Connection` and run synchronously; `run()` just moves *where* that call happens.
That is why `bots/casino/test_concurrency.py` did not need to change at all: it drives those same functions directly against its own real connections on real threads, never through `Bot` or `Store`.
Two tables nearly every polling bot used to hand-build are in the box.
`await bot.store.kv("state")` is a `(key TEXT, value TEXT)` table with `get`, `set` and `advance(key, n)`, which only ever moves a cursor forward (ints compare as numbers, strings as text).
`await bot.store.ledger("announced")` is an "already handled" table with `has`, `add` (True when the key was new), `unseen(keys)` and `prune(older_than)`.
Both create the table if it is missing and reuse an existing one as is: `ledger(table, key="release_id", detail="tag", at="at")` names the columns of a table a bot already had, and `detail=None` is a ledger with no detail column, so an old database keeps working.
Each async call commits.
Inside a `run()` function or a migration, use `KeyValueTable` and `LedgerTable` directly: the same methods, connection first, and they never commit, so they sit inside a bot's own transaction.

A background sweep that already ran on its own thread (`bot-jellyfin`'s poster refresh used to reach for `asyncio.to_thread` by hand) can just call `bot.store.connection` directly instead, since it was never blocking the event loop in the first place.
It is the same connection `run()` uses: what a sweep writes that way while a `run()` is under way is undone if that one fails, so a sweep that writes should use `run()`.

## Migrating an existing table

`CREATE TABLE IF NOT EXISTS` only ever creates a table that does not exist yet - a bot's own DB file carried over from an older release keeps its old columns forever unless something adds the new ones.
`slimbots.migrations.ensure_columns(conn, table, columns)` is that something: `columns` is `{name: "TYPE [NOT NULL DEFAULT ...]"}`, and it adds whatever the table is actually missing, one `ALTER TABLE ... ADD COLUMN` per column, safe to call on every `init_db` (a column already there is left alone).
Call it after the `CREATE TABLE IF NOT EXISTS` for that table, inside the same `migrate` function passed to `Bot(store_migrate=...)`, the way `bot-reminders` and `bot-canvas-board` do for their own added columns.

`ensure_columns` cannot widen a `PRIMARY KEY` - SQLite's `ALTER TABLE` has no way to change one on an existing table, only add nullable-or-defaulted columns to it.
A column that needs to join the primary key (`bot-casino`'s `hands.hand_index`, added alongside real multi-hand support) needs the table rebuilt instead: rename the old table, create the new one, `INSERT INTO ... SELECT` the old rows across with a value for the new key column, drop the old table.
`bots/casino/blackjack.py`'s `_migrate_legacy_hands_table` is the worked example - it only runs when the table exists without `hand_index`, so it is a one-time rebuild, not something every `init_table` call redoes.

## Async HTTP

`slimbots.http.AsyncClient` is built on `httpx.AsyncClient` rather than `asyncio.to_thread` over `urllib`.
A bot's steady state is awaiting the websocket, and httpx gives real connection pooling and a timeout that composes with the rest of the event loop, instead of parking a thread-pool worker per in-flight request for something that is I/O-bound anyway.
httpx was already a transitive dependency in this environment, so it costs nothing new to vet.
`call()` retries a 5xx or a network failure with exponential backoff and never retries a 401/403/other 4xx - a certain outcome, not an uncertain one.
A 429 is retried after the wait it names (`Retry-After`, or `retry_after_seconds` in the body, which slow mode and the rate limiter both set) when that is within `max_retry_after` (15 seconds by default), and raised at once otherwise.
A 429 that names no wait, such as the limit of three private replies per message, is a quota that waiting does not lift, so it is raised without retrying; `ApiError.retry_after` carries the wait when there was one.
The private reply routes retry only a 429 that names a wait, which the server answers before it acts; a network failure or a 5xx is raised, since a repeated POST would be a second reply.
`str(err)` of an `ApiError` is one short line, `HTTP 403: missing permission (missing: KICK_MEMBERS)`, so it can go into a log as it is.
An answer that is a web page, which is what a proxy in front of a stopped server gives, is named as one and never quoted.
`is_not_found` in `slimbots.http` is True only for a 404 the server itself wrote, so a proxy's 404 page never makes a bot forget a message or a member.
`raw_body=` sends bytes as-is instead of JSON-encoding `body`, for an attachment upload (`bot-jellyfin`'s poster re-hosting is the worked example).
`await bot.client.download(path, max_bytes=)` is the matching read: the raw body of a `GET` (an attachment, say) with the same auth and base URL, never reading past `max_bytes` (10 MiB by default) and giving up after the client's 15 seconds; wrap the call in `asyncio.timeout(...)` for a tighter bound.
It raises `ApiError` for an HTTP error or a network failure and `ResponseTooLarge` (an `ApiError` with no status, `.limit` set) when the body is bigger; `FakeAsyncClient` answers it from `respond("GET", path, b"...")`.
New in 0.17.0: a bot that calls it needs that `slim-m` release.

## Outside services

A bot that calls another service (Jellyfin, Sonarr, a panel, a feed) uses `slimbots.JsonService`, not its own urllib client under `asyncio.to_thread`.
`JsonService("sonarr", "https://sonarr.example/api/v3", headers={"x-api-key": key}, user_agent="slimm-bot-sonarr/1.0")` builds it, and `await service.get(path, params)`, `post(path, body, params)`, `request(method, path, ...)` and `get_bytes(path)` call it.
JSON goes in and comes out; an empty body is `None`.
`await service.send(...)` returns any status as a `WebResponse` instead of raising, for a conditional GET that wants its 304.
Each call opens its own httpx client, so a service built in one event loop is safe to use in another.
A failure is one of these, and `str(err)` never carries a key or a URL.
`ServiceAuthError` is a rejected key (`auth_statuses`, default 401 and 403), `ServiceHTTPError` any other error status (`err.status`), and `ServiceUnreachable` a refused, reset or timed-out call (also an `OSError`).
`ServiceTooLarge` is a body past `max_bytes`, and `ServiceBlocked` is a destination the url policy refused.
A redirect is followed only to the same origin, so a key header is never replayed at another host.
`cross_origin_redirects=True` is for a service that holds no key, and `max_redirects=0` follows none.
`total_timeout` (default 60 seconds, `None` for no limit) bounds the whole call, every redirect hop and the whole body, where `timeout` bounds each phase on its own.
`ssl_context=` is the trust for a service with its own certificate authority, such as a Proxmox node.
`await service.peek(url, size=512)` follows the redirects of a GET and reads only the first `size` bytes of the final body, so a stream can be inspected without being downloaded; `WebResponse.url` is where it ended.
`async with service.stream(url) as answer:` follows the same redirects but leaves the body to you: `answer.status`, `answer.headers` and `answer.url` are there at once and `answer.chunks()` yields the body as it arrives, for as long as the block lasts.
It is how a bot hands a member's URL to a program such as ffmpeg through its stdin: the url policy decides every host contacted and the program never opens the URL itself (`bot-music` does this).
`total_timeout` covers reaching the answer only, `timeout` bounds each read, and `max_bytes` does not apply, since a radio stream has no end; a body cut mid-read raises `ServiceUnreachable` from `chunks()`.
New in 0.21.0.
`transport=httpx.MockTransport(handler)` answers in place of the network, which is how a bot's tests fake the service.

`slimbots.jellyfin` is the Jellyfin side that `bot-jellyfin` and `bot-music` used to each carry: `service(url, key, user_agent=...)`, `auth_header(key)` and `url_problem(url)`.

### The url policy

`slimbots.urlpolicy` is the one place a bot decides which URLs are acceptable.

`service_url_problem(setting, url, ...)` is the startup check for a URL that carries a key.
It returns a sentence, or `None`, and refuses a scheme other than http and https, credentials inside the URL, and plaintext http to anything but loopback.
`bare_hostnames=True` also allows a dotless docker service name, which `bot-sonarr`, `bot-radarr` and `bot-seerr` use.
`allow_http=True` is the operator's own opt-in for a trusted LAN, which is `bot-pelican`'s `PELICAN_ALLOW_HTTP`, and `loopback_http=False` turns the loopback allowance off.

`await destination_problem(url, allow_private=False, allow_hosts=())` is the check for a URL a member supplied.
It returns `urlpolicy.PRIVATE` or `urlpolicy.UNRESOLVABLE`, or `None` when every address the name resolves to is public.
Private, loopback, link-local, carrier-grade NAT, multicast, reserved and unspecified addresses all fail, in IPv4, IPv6 and IPv4-mapped IPv6 form, and so does a name with even one such answer.
`allow_private` is the operator opt-in (`bot-feeds`'s `FEEDS_ALLOW_PRIVATE`), and `allow_hosts` exempts a host the operator configured on purpose (`bot-music` passes its Jellyfin host only for a URL on the exact configured Jellyfin origin, with same-origin redirects, since `allow_hosts` matches the host and not the port).
`JsonService(public_only=True)` runs the same check before the request and again for every redirect hop.
It then connects to the addresses it checked, with the Host header and the TLS server name still the original host's, so a name that answers differently the second time cannot reach the LAN.
It also caps the body at 10 MiB unless `max_bytes` says otherwise.
`vet_destination(url, ...)` is the same check returning those addresses as well as the verdict.

## Typed REST wrappers

`AsyncClient.send()` returns a `Message` now, not a raw dict: `await msg.edit(content)`, `await msg.delete()`, `await msg.react(emoji)`/`remove_reaction(emoji)`, `await msg.pin()`/`unpin()`, `await msg.vote(option)`, `await msg.open_thread()` (returns a `Channel`).
`bot-roles`' listing-message edit and `bot-jellyfin`'s poster upload used to be a raw `bot.client.call("PATCH", ...)`/`call("POST", "/attachments?...", raw_body=...)` - both are the named wrapper now (`edit_message`/`upload_attachment`).
`AsyncClient.upload_attachment(data, filename=)` returns an `Attachment` whose `.id` is exactly what `send`'s `attachment_ids` takes, so there is no raw dict in between.
`AsyncClient.list_dms()`/`open_dm(user_id)`/`close_dm(user_id)` wrap the DM routes, each returning (or listing) a `DmConversation`; a DM's `channel_id` works with every ordinary channel route, `send` included.

`await bot.client.history(channel_id, limit=50)` reads older messages, the newest first; `before=` the last one's `seq` reads the page before it, and `around=` the page around one.
`await msg.reaction_users(emoji)` gives the ids of everybody who reacted with it, the first one first, and `await msg.clear_reactions(emoji=, user_id=)` takes reactions of others away, which needs Manage Messages.
`msg.edit`, `reaction_users` and the rest have a twin on the client that takes the ids, for a message the bot only knows by its id: `bot.client.reaction_users(message_id, emoji)`.

Every one of these is still a thin, hand-written wrapper over one REST call rather than a generated client - it is not route-shaped, it is "one class with the actions people actually reach for bound to it".

## Sending over the gateway

`typing`, `canvas.cursor` and `canvas.stroke_preview` are client->server frames, not REST calls - slim-m's own rate limits and authorization for them mirror the REST routes they stand in for, but there is no request/response, just a frame sent into the open socket.
`await bot.send_frame(frame)` sends one, raising a clear `RuntimeError` rather than hanging if nothing is connected yet; `await bot.start_typing(channel_id)` is the one-line form.
`async with ctx.typing():` is the one most commands want: it sends the initial frame on entry and refreshes every four seconds (slim-m's typing TTL is six) for as long as the block runs, so a slow command's typing indicator does not lapse partway through - `ctx.typing()`'s refresh loop is a plain, locally-scoped task cancelled on exit, not a `bot.background()` task, since nothing about it needs to outlive one command.
Typing is cosmetic, so a frame that cannot be sent (the gateway is reconnecting, say) is logged as a warning and never fails or masks the block.
`Canvas(client, channel_id, bot=bot)`'s `send_cursor(x, y)` and `send_stroke_preview(object_id, points, ended=)` need that `bot=` (a clear `RuntimeError` otherwise) since they go over the gateway, not REST - the REST-only methods (`place`/`move`/`remove`/`clear`/`restore`/`reorder`/`viewport`) never needed it and still do not.

## Waiting for a reply

`await bot.wait_for(event, check=, timeout=)` waits for the next dispatch of an `on_*` event (a typed one from the previous section included) where `check(*args)` is true, or raises `asyncio.TimeoutError`; it registers and removes a temporary listener under the hood, so it composes with a bot's real `@bot.event` handlers rather than replacing them.
`await ctx.confirm(prompt, timeout=30)` is the one most commands want: it replies with `prompt` plus `(yes/no)`, waits for the same author's next message in the same channel via `wait_for("on_raw_message", ...)`, and returns `True`/`False` - a timeout answers `False`, the safe default for anything a confirmation is guarding.
`bot-canvas-board`'s `!board clear` is the worked example: it used to require retyping `!board clear yes` to confirm; it now asks and waits for a real reply.

`_handle_frame` runs each `message.created` frame's `process_message` as its own `bot.background()` task rather than awaiting it inline, precisely so a command's own `wait_for`/`ctx.confirm` can be answered at all: the gateway loop is a single sequential `async for frame in gateway.frames(): await self._handle_frame(frame)`, so an inline await would block that loop inside the command, and the very reply frame a `wait_for` is waiting for would never be read until the wait's own timeout fired - a deadlock, not a race, for any command that waits on a later frame in the same connection. `process_message`'s own error handling (`_invoke` catches and replies to `CommandError`/`ApiError`/any other `Exception`, re-raising only a revoked-token `ApiError`) already narrows what can escape a message's task to the one case `bot.background()`'s fatal-on-exception policy should apply to, so no new exception handling was added - the fix is only where the coroutine is scheduled. Task *creation* order still matches frame arrival order (the loop spawns one task per frame before reading the next), but task *completion* order is not guaranteed - a slower command finishes after a faster later one. A per-channel queue was considered and rejected: serializing a channel's messages to completion before the next would reintroduce the same deadlock one level down, since a command's `wait_for` blocking its own channel's queue can never dequeue the very reply that would resolve it.

Every other frame handler follows the same rule: `on_raw_message`, `on_frame`, `on_member_join` and each typed event run as their own `bot.background()` task, so a handler that makes several REST calls (automod removing a flagged message, say) cannot hold up the frame loop until the server drops the socket as a slow subscriber.
Tasks start in frame arrival order and may finish in any order.
`Bot(ordered_events=True)` is for a bot whose handlers must also finish in that order (`bot-modlog` posting entries, `bot-starboard` recording a message before its edit): each handler task then waits for the one before it, still off the frame loop.
An ordered handler must not `wait_for` a later frame, since that frame's handlers queue behind it until the wait times out.
An event nobody listens for starts no task.
The library's own upkeep of `space` (channels, roles, members) still runs inline before a frame's handlers start, so a handler always sees the cache that frame produced.
A frame with an unexpected shape is logged with its traceback and skipped; only a revoked token ends the connection.

## The log

`bot.run_cli()` sets up what the program prints, to stderr, one line per event:

```text
2026-12-30 20:14:07+0100 INFO     reminders  connected to your.space as @reminders: 3 channels, 5 commands, slim-m bots library 0.32.0
2026-12-30 21:02:33+0100 WARNING  reminders  lost the connection to your.space, trying again until it works: ConnectionClosedError: ...
```

A bot writes its own lines with `bot.log.info("posted %d deals", count)`, or with any logger of its own; no `print`, and no set-up.
Write what the bot did and what went wrong, never what members wrote and never a key.

- `SLIMM_LOG_LEVEL` is `debug`, `info` (the default), `warning` or `error`.
- The name in the line is the folder the program is in, or the account's name when that folder is called something like `app`.
- The same line again and again is printed the 1st, 10th, 100th time and so on, with a count and since when; after a quiet day the count starts over.
  A lost connection and its return are held back only while they follow each other by the second.
- The value of any setting whose name holds `TOKEN`, `SECRET`, `PASSWORD`, `KEY` or `WEBHOOK` is printed as `[hidden]`, and so is anything shaped like a key in a URL.
  It is a safety net, not a reason to log them.
- Other packages are heard from `warning` up, whatever the level, since some of them print every address they call.

A lost connection is one line, and one more when it is back that says how long it took; an outage that lasts is mentioned again after 5 minutes, an hour and 6 hours.

A program that has set up logging itself keeps its own: `run_cli` touches nothing when the root logger already has a handler, prints no line that a handler on another logger prints already, and does none of it with `logs=False`, and neither `bot.run()` nor an import of `slimbots` ever sets anything up.
`slimbots.setup_logging()` is the same set-up for a program that wants it without `run_cli`.

## The health file

With `SLIMM_HEALTH_FILE=/data/health` set, a bot touches that file every 30 seconds while it is connected.
`python -m slimbots.health` answers whether it did so in the last 90 seconds, with a sentence and exit code 0 or 1, which is what a container's health check wants.
A bot that lost its server and a bot whose event loop hangs both show up there, neither of which ends the process.
Without the setting there is no file, and the check answers 0.

## Splitting a bot across files

`bot.load_extension(module)` imports `module` (a name, or an already-imported module object) and calls its `setup(bot)` once - loading the same extension twice is a no-op the second time, keyed by module name.
An extension is a plain module with a `setup(bot)` function that declares commands and events the same way `bot.py` itself does, just against the `bot` it is handed instead of a module-level global:

```python
# economy.py
def setup(bot):
    @bot.command(aliases=["bal"], help="See your balance")
    async def balance(ctx):
        ...
```

An extension module should never import the bot's own entry-point module (`bot.py`) - most of these bots are run as `python3 bot.py`, which makes `bot.py` `__main__`, not an importable module named `bot`; anything that then does `import bot` loads and re-executes a second, separate copy of it instead of reusing the running one.
Shared logic (constants, sqlite helpers, pure functions) that both the entry point and its extensions need belongs in its own small module that neither depends on the other to import - `bot-casino`'s `casino_core.py` and `blackjack.py` are the worked example.

## Safeguards, and how to opt out

All built in, rather than something a bot must remember to call:

| Safeguard | Default | Opt out |
| --- | --- | --- |
| Ignore other bots/webhooks | on | `Bot(ignore_bots=False)` |
| Never answer yourself | always on | not optional - see building-bots.md |
| Per-command cooldown | off | only set if `cooldown=` is passed |
| Permission gate | off | only set if `requires=` is passed |
| Input bounds/quotas | opt-in helpers | `slimbots.limits` - `require_len`, `require_range`, `require_int`, `Quota`; a `ValidationError` is a `BadArgument`, so a command that lets one escape replies with its text |
| 403 from the bot's own missing permission | caught, the reply names the permission | a command can catch `ApiError` itself for a bespoke message |
| 401 (revoked token) | terminal, stops the process with exit code 77 | not optional |
| Texts over 4000 characters | cut, and said in the log | split them yourself with `slimbots.text.pages` |
| 429 | exponential backoff, no crash | not optional |
| SIGTERM | clean shutdown, exit 0 | not optional - docker sends it on every redeploy |

Bot/webhook authorship (`slimbots/authors.py`) is resolved from the cached roster first and `GET /users/{id}` only as a fallback.
The one case that needs it is a webhook, which never appears in `GET /members` at all.

## Command registration

`@bot.command` registers itself with the server automatically, on every connect: `PUT /bots/commands` with `{prefix, commands: [{name, description, usage?, permission?, options?}]}` (`slimbots/registration.py`), a full bulk overwrite each time, per decision 0031 in slim-m.
Every alias is registered as its own composer entry alongside its command's name, each truncated to the server's caps (name 1-32 `[A-Za-z0-9_-]`, description 1-100 chars, usage at most 80, at most 50 entries total; the log names the ones past it, which still work when typed).
A `@bot.group()` still contributes exactly one entry, whatever it names, not one per `@group.command()` subcommand - its `usage` is the subcommand names joined by `|` instead, so a bot with several grouped shapes cannot blow past the cap the way registering every subcommand separately would.
A `requires=` permission becomes the entry's single-bit `permission`, which only hides the row in the composer for a caller who lacks it - it is never enforced against the message a bot receives, so the command's own `requires=` check still runs.
A command declared with `choices=` also sends `options: [{name, required, choices}]`, one per parameter in order, so the composer knows which argument is being typed (needs a server with migration 0135; an older one ignores the field).
A 404 or 405 is treated as "server too old" and skipped quietly; any other error (400 naming the violated cap, 403 if the token somehow isn't a bot's) is raised, so the framework works against today's production server exactly as it will against tomorrow's.

## Private replies

`await ctx.reply_ephemeral("you need Manage Server for that")` answers only the author of the message being handled: they see it marked "Only you can see this", on every device, and nobody else does, moderators and the bot's own socket included.
It calls `POST /channels/{channelId}/ephemeral-messages` (slim-m decision 0037), also available as `bot.client.send_ephemeral(channel_id, in_reply_to_id, content)`.
The recipient is the author of the message you answer, so it works for a command someone just typed and cannot reach anyone else. That message must be a person's, in that channel, no more than 15 minutes old, and addressed to your bot (it mentions you, replies to one of your messages, or starts with your registered prefix and one of your registered commands), or the server answers 403. You get three per message; the fourth is a 429.
Nothing is stored: it has no seq, never shows in history, search or sync, is gone on reload, and a member who is offline when it is sent never sees it. Use it for a refusal or a confirmation, not for anything they must not miss.
It may carry an `embed` and `attachment_ids`, but a private message cannot make a new file fetchable, so an attachment must already be visible to both the bot and the member (for example a file on a message in that channel) or the server answers 400. `content` may be empty when either is given, except on a server that predates this, which refuses an empty one.
A member who blocked the bot still gets a 200 back, so a bot cannot tell.
On a server that predates it the call is a 404 or 405 and raises `ApiError`; pass `public_fallback=True` to say the same words in the channel instead. Only do that for a refusal - never for anything private like a balance.
For something private pass a sentence, `public_fallback="i can't answer privately here; ask me again."`: it is said in the channel in place of the answer, also when the answer comes too late for a private one.
Nothing else ever falls back: an outage, a proxy's error page and a command message deleted before the answer all raise, so a private answer never lands in the channel by accident.
A private reply over 4000 characters is cut like any other.
`FakeAsyncClient` records each one in `client.ephemerals`, separate from `client.sent`.

## Buttons

A message can carry buttons (slim-m decision 0039): `await ctx.reply("Hit or stand?", components=rows([Button("Hit", "hit", style="primary"), Button("Stand", "stand")]))`, and the same with `ctx.send` and `client.send`.
`Button(label, custom_id, style=..., disabled=...)` takes a style of `primary`, `secondary` or `danger`; `Button.link(label, url)` opens a page and never reaches the bot.
The caps are the server's and Discord's: 5 rows of 5 buttons, an 80-character label, a 100-character `custom_id` unique within the message.
`Button` refuses an over-cap value before the send, and only a bot may send buttons at all.

`@bot.button("hit")` runs `async def hit(interaction)` when a member presses that `custom_id`; `@bot.button(prefix="vote:")` matches a family of them.
The interaction names who pressed (`user_id`, `user_display_name`), the pressed `message_id` and its own `id`.
A press with no matching handler still reaches any `on_interaction` listener.

Answer within 15 minutes, in any of three ways; the member's button waits until you do, and shows an error if nothing comes back in about five seconds.
`await interaction.reply_ephemeral(text)` answers only the presser, three times at most per press, through the private-reply route with `interaction_id` in place of `in_reply_to_id` (the two are separate fields and one of them is required).
`await interaction.edit_components(rows(...))` replaces the buttons on the pressed message, for example with `disabled=True` ones, and `[]` clears them.
`await interaction.ack()` says the press needs no visible answer.
A handler that returns without answering is acked for you, so a quiet handler does not look broken.
One that raises is logged with its traceback, and the presser gets a private line that it did not work, which names the permission when the bot's account lacks one.
A press carries no permissions of the member; `await interaction.author_can(Permissions.X)` asks the server what they may do in that channel, or in another one given as `channel_id`, and is False when it cannot be asked.

`AsyncClient.send(components=...)`, `edit_components(channel_id, message_id, layout, interaction_id=...)` and `ack_interaction(channel_id, interaction_id)` are the underlying calls.
A press is best effort like typing: a bot that was offline never sees it.
`FakeAsyncClient` records replacements in `client.component_edits` and acks in `client.acks`, and a test can feed a press through `await bot._handle_frame({"type": "interaction.created", ...})`.

### Choosers

`slimbots.Chooser(prefix, command, label, verb)` is a message of buttons that only the person who asked may press and that closes itself after five minutes.
Register it with `chooser.register(bot)`, then open one with `await chooser.open(bot, Pick(invoker_id, invoker_name, channel_id, items, query, on_choose), reply_to_id=)`.
`on_choose(item)` returns the text the message shows afterwards, and a second press on the same message does nothing.
The default `render` escapes mentions in the query and the invoker's name, and `chooser.button_label` drops hidden characters from each label, showing `Untitled` when none are left.
A press by someone else, or on a message that expired, is answered privately with a hint to run `command` again.
A chooser that pages or changes view subclasses it and overrides `render(pick)` and `handle(interaction, pick, action)`.
`guard`, `close`, `redraw` and `expire` are there to build on, and `bot-jellyfin`'s `!watch` picker is the worked example.
`components.grid(buttons, per_row)` splits buttons into rows.

## Menu entries and call controls

`@bot.message_menu("translate", "Translate")` adds a row to every message's context menu, and `@bot.call_control("pause", "Pause", icon="pause")` adds a button to the call dock while the bot is on the call (slim-m decision 0045).
Members see menu rows under the bot's name and a Bot badge, after the app's own rows, so an entry cannot pass for a built-in one.
At most 5 menu entries and 8 call controls, a 32-character label and a 64-character id of letters, digits and `-_.`; the decorator refuses anything over.
A label may not hold a control, a text-direction mark or a character that draws nothing (the set in `slimbots/hidden_chars.py`, the same one the server uses), and the decorator refuses those too.
If the server still answers a registration (`PUT /bots/ui` or `PUT /bots/commands`) with a 400, the run logs the server's reason and exits with status 1 instead of reconnecting, because the same body would be refused every time.
`permission=Permissions.X` hides the entry from members without that bit and the server refuses their use of it, so unlike a command's permission it is enforced.
`icon` is for call controls and one of `play`, `pause`, `stop`, `skip_next`, `skip_previous`, `volume`, `volume_off`, `repeat`, `shuffle`, `list`, `settings` or `captions`.
`options=[("low", "Low 480p"), ("high", "High 1080p")]` on a call control makes it open a choice (2 to 8 options, ids and labels held to the same rules) instead of firing, and the member's pick arrives as `interaction.option_id`.
A server older than slim-m migration 0100 ignores the options and shows a plain button, so a handler should treat an `option_id` of `None` as "no choice made".

The handler is the same as a button's: it gets an `Interaction` with `kind` (`message_menu` or `call_control`), the member (`user_id`, `user_display_name`) and, for a menu entry, the `message_id` it was used on.
A call control's `message_id` is `None` and `edit_components` raises on it.
A call control is used on a call, so it reaches the bot whatever `SLIMM_CHANNELS` says; only a message menu use and a button press are held to the channel scope.
Answer with `reply_ephemeral` or `ack`, within the same 15 minutes; a handler that returns quietly is acked for you.
The set is registered with `PUT /bots/ui` on every connect, only when the bot declares any, so a bot that removes its last entry keeps the old ones until it registers a set again.

## Sharing a watch position

`client.set_watch_session(channel_id, item_id=..., title=..., playing=..., position_ms=..., duration_ms=None, seeked=False, controller_user_id=None, player=None)`, `client.tick_watch_session(channel_id, playing=..., position_ms=...)`, `client.end_watch_session(channel_id)` and `client.get_watch_session(channel_id)` are the routes of slim-m decision 0050.
`player` is what the call shows for the title now playing: `{"seek_control_id": "seek", "hidden_control_ids": [...], "choices": [{"control_id", "selected_id", "options": [{"id", "label"}]}]}`, where a choice replaces that control's registered options for as long as the session lasts.
`@bot.seek_control("seek")` handles the seek bar, with the place in milliseconds as `interaction.option_id`.
The writes need the bot on the call (join with `bot.voice.join` first), a tick about every 5 seconds is the session's heartbeat, and `seeked=True` moves the epoch so viewers re-read; the server's contract is in its `docs/bots/building-bots.md`.
None of the three retries on its own, because a retried write only deepens a 429 (the server allows a burst of 4, then one per 2 seconds); a 409 means another bot holds the channel.
`FakeAsyncClient` accepts all three writes and records them in `client.calls`.

## Embeds

`ctx.send(content, embed=Embed(...))` and `ctx.reply(...)` send the real `RequestEmbed` wire shape decision 0030 defines (title/description/url/color/author/fields/footer/timestamp/image/thumbnail), capped to the same limits the server enforces (10 embeds/message elsewhere is a bot's own concern; per-embed caps live in `slimbots/embeds.py`).
`content` is never sent blank - slim-m refuses that - so a bare `embed=` with no `content` sends the embed's own `render_fallback()` text alongside the real embed, cut to 4000 characters.
An embed may hold 6000 characters in all; one with more loses its last fields first and then the end of its description, instead of being refused.
It has 25 fields at most, and a field past that is named in the log.
If the server rejects the request with `embeds` present (an older deployment), `AsyncClient.send` retries once, under the same message id, as plain fallback text - the one case `render_fallback()` is the whole reply rather than a companion to it.

## Official bot style

Every slim-bot shapes its output through `slimbots.style`, so the fleet reads as one product; `scripts/tests/test_bots_use_style.py` fails on a raw `Embed(` or `.to_wire()` in a bot.

- Colour comes from a fixed palette taken from the app's design tokens: `style.INFO` (accent), `SUCCESS` (online), `WARN` (away), `ERROR` (danger) and `NEUTRAL`. `style.card(kind, ...)`, or `style.info`, `success`, `warn` and `error`, build the embed; a status with its own meaning (game-status) passes `color=` from those same constants.
- A title is a short sentence-case label or the thing named (a game, a track). A description is lowercase-leading prose or a list, as bots already write replies. A field name is a lowercase noun (`position`, `state`).
- A footer holds lowercase facts joined by a middle dot through `style.footer(...)`: where it came from, a balance, a recurrence, when it was last checked. Never a bot name, since the author line already says that.
- A command that fails replies with plain text: lowercase, one sentence ending in a full stop, then at most one hint. `style.error_text(what, hint)` builds it, and `style.usage_text("!cmd a", "!cmd b")` builds the `try ...` reply for a command run without what it needs. Use `choices=` instead of a hand-written "must be one of" reply.
- A post a bot makes on its own (not a reply) goes out through `client.send(..., **style.send_kwargs(embed, fallback))`, which carries the plain text an older server shows when it refuses embeds. `fallback` defaults to the embed's own text.

## Polls

`await ctx.send_poll("what do we play?", ["chess", "go"], closes_in=3600)` posts a poll with 2 to 10 options; `client.send_poll(channel_id, ...)` does it anywhere.
`multiple=True` lets everybody pick several, `ranked=True` lets them put the options in order, and `content=` is a line above it.
Without `closes_in`, which is in seconds and at most 31 days, it stays open until `await msg.end_poll()`.
`msg.poll` is the poll with its `options`, each with its `label` and `votes` but never who picked it, and None on any other message.
`on_poll_voted` tells of every vote and of the end, where `event.ended_at` is set.

## Text helpers

`slimbots.text` has the small helpers bots kept rewriting.
`clip(text, limit, ellipsis="...")` cuts to a limit and never leaves a space before the ellipsis, and `one_line(text)` collapses all whitespace.
`pages(text, limit=4000)` splits a long text between lines, for a list that should arrive whole: `for page in pages(text): await ctx.send(page)`.
`escape_mentions(text)` puts a backslash before every `@` the server would read as a mention, using its own rule that an odd run of backslashes already escapes one, so escaping twice changes nothing.
`break_mentions(text)` puts a zero-width space after each `@` instead, for text inside a code span where a backslash would show.
`ctx.send`, `ctx.reply`, `client.send`, `client.edit_message` and `Message.edit` mention nobody on their own: whatever a member typed, a display name, a title or a link stays plain words.
A bot names what it does mean to mention, spelled as it stands in the text: `await ctx.reply(f"{member.mention()} can speak again.", mentions=[member.mention()])`, or `mentions=["@[Core Team]"]`.
`slimbots.mentions.written_mentions(template)` lists those in a message the operator wrote.
What the server reads as code on every release is left as it is; inside a link the `@` is sent as `%40`, and a login part (`user@`) is dropped.
A message the added backslashes would make longer than 4000 characters is cut.
A bot that posts by hand, past the library, has none of this.

## Posts that must not be lost

A bot that posts on its own, not as an answer, meets channels that are gone and channels it may no longer write in, and one of them must not stop the others.
There are two ways to send, by what happens to a post that fails:

- `client.try_send(channel_id, content, ...)` is for a post that may go missing, such as "a game is free".
  It returns False, with one log line, when the bot may not write there or the channel is gone, and raises anything else.
- `client.deliver(channel_id, content, message_id=delivery_id("my-bot:<what>"), ...)` is for one that must not, such as a reminder.
  It sends under a fixed id, so a second try never posts twice, and never raises except for a refused token.
  True means it is posted, or the server refuses the text itself (400, 413) and always will; mark the work done.
  False means try again later, which includes a channel the bot may not write in (403, 404), since somebody can put that right.

`strip_hidden(text)` drops the control and invisible characters a button label refuses.
`format_duration(seconds, style)` prints a count of seconds in the shape a bot always printed it.
The styles are `exact` (`1h`), `interval` (`5m`), `compact` (`1h5m`), `spaced` (`1h 5m`), `minutes` (`1 h 5 min`) and `uptime` (`2d 3h`).
`space.channel_label(channel_id, fallback)` is `#name` for a known channel, else the fallback, else the id.

## Testing

`slimbots.testing.FakeAsyncClient` never touches the network: pre-stubbed `/me`/`/channels`/`/members`/`/roles`, `respond(method, path, response_or_exception)` to stub anything else, and an unstubbed call fails loud rather than hanging.
Drive a `Bot` directly with `await bot.process_message({...})` to exercise argument conversion, cooldowns, permission gating, and the bot-ignore default with no deployment; `await bot._handle_frame({...})` reaches an `@bot.event` handler the same way.
A `wait_for`/`ctx.confirm` round trip needs `_handle_frame`, not `process_message` directly, since only `_handle_frame` schedules the command as its own background task the way the real gateway loop does; call it sequentially for each frame (command, then reply) with a short `await asyncio.sleep(0.01)` between them so the spawned task gets a turn to start and register its listener before the next frame arrives - `slimbots/tests/test_frame_loop_does_not_block_on_wait_for.py` and `bots/canvas-board/test_bot.py`'s `!board clear` tests are the worked examples.
`await slimbots.testing.feed_frame(bot, frame)` is `_handle_frame` plus a wait for the handler tasks that frame started, and `handle_frame(bot, frame)` is the same for a synchronous test.
A bare `await bot._handle_frame(frame)` returns once those tasks are started, not when they finish.
`slimbots.testing.FakeVoice`/`FakeVoiceSession` stand in for `bot.voice`: `bot.voice = FakeVoice()`, then `await bot.voice.join(...)` hands back a session that records `publish_screen_share`'s arguments and whether `leave()` was called - no LiveKit package or network involved, which is also why CI never installs `livekit` (`bot-jellyfin`'s `test_bot.py` and `slimbots/tests/test_voice.py` are the worked examples).
It is not a mock of slim-m's own validation or concurrency - `bots/casino/test_concurrency.py` is what proves money-safety, with a real sqlite connection and real threads.

## Types

`slimbots` ships `py.typed` - an editor or a type checker on a bot script sees real signatures, not `Any` everywhere.
Coverage is real but not exhaustive: `Bot`, `Context`, `Command`/`Group`, `Space`, `Member`/`Channel`/`Role`/`Message`, `Embed`, `Canvas`, `Store`, and every typed event payload are fully annotated; a handful of internal helpers still lean on inference.
`pyright` (config in `pyproject.toml`, `basic` mode) runs in CI over the whole package and is the gate for this - a signature that quietly goes wrong (an `Optional` nobody narrowed, a param that no longer matches its caller) fails the same PR that introduced it, instead of surfacing as a runtime `AttributeError` in whoever's bot happens to hit that path first.

## Removed in 0.3.0

Every template in this repo is on `Bot`.
`Client`, `Connection`, `run_forever`, `call_with_retry`, `cursor.bootstrap`/`sync`, and `testing.FakeClient` - the pre-0.3 sync primitives a bot built by hand on top of - are gone rather than kept unused: `bot.py` for a ported bot no longer has two different ways to do the same thing to choose between.
`cursor.get`/`set`/`init_table` (plain sqlite, no network) and `client.socket_url` stayed, since `Bot` itself still uses them internally.
`bot-ping` never used any of this - it is still the one file that shows the whole protocol by hand, on purpose.
