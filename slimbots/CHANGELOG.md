# Changelog

All notable changes to `slim-m` (the `slimbots` package) are recorded here.
This project does not yet follow strict semantic versioning - it is pre-1.0, and a minor version can carry a breaking change, called out below.

## 0.33.1

### The bots of this repo

- seerr: the "ready to watch" message is only the title and the link. How to turn the messages off is said once, when you link your account.

## 0.33.0

### Look at these before you update

- A bot limited by `SLIMM_CHANNELS` no longer stays silent when one of its own commands is typed elsewhere. In the private chat with the bot, and in a channel it can read but does not answer in, it says where to use the command, to that person only. A bare `!help` elsewhere still gets nothing, since every bot has one.
- Commands in a thread of one of the bot's channels now run.
- A bot that may not send in its channel answers the member privately.
- `ctx.author_can` and `ctx.author_permissions` ask about the bot's own channel when the command came from the private chat.

### New

- `@bot.command(dm=True)` marks a command that concerns only the caller. It runs in the private chat, and typed elsewhere it answers there. Only somebody who can write in one of the bot's channels may use it, and it cannot take `requires=`.
- `help` in the private chat lists those commands. `ctx.reply_ephemeral` is an ordinary message there.
- The bot tells the server where it answers, so the app lists its commands only there. An older server ignores this.
- `ctx.is_dm`, `ctx.reply_to_id` and `ctx.use_in_channel()`.

### The bots of this repo

- seerr: `!request` (search, `link`, `unlink`, `notify`, `account`) and `!requests` work in the private chat. The Quick Connect code is in a code block.
- seerr: the private message also comes for a new season of a show that was already there, and for a title requested again. The first poll after the update marks what is already complete, so nothing old is sent.
- reminders: `!remind`, `!reminders` and `!timezone` work in the private chat, and a reminder set there arrives there.
- casino: `!balance` and `!daily`; deals: `!pricewatch`.

## 0.32.1

### The bots of this repo

- seerr sends each linked requester a private message when a title is ready to watch, and one when a show is partly available; `!request notify off` turns it off. `SEERR_PUBLIC_URL` adds a link.
- seerr lets members link themselves with Jellyfin Quick Connect (`!request link`) when `JELLYFIN_URL` is set, and remove their own link with `!request unlink`. A Seerr account that can manage requests still needs an approver.

## 0.32.0

### Look at these before you update

- An optional text at the end, `text: str | None = None`, takes the rest of the line like any last `str`. It used to take one word.
- `setting(type=bool)` knows `1`, `true`, `yes`, `on` and `0`, `false`, `no`, `off`. Any other word now stops the bot with a message; it used to count as off.
- A parameter type that one typed word cannot become (`list[str]`, `int | str`, `date`) raises a `TypeError` when the command is declared. Such a parameter used to get the plain text.
- Any other class or function as a parameter's type is called with the word, so `where: Path` gets a `Path`. It used to get the plain text.
- `Store.run` is one transaction now, so a function that writes and then runs its own `BEGIN`, `VACUUM`, `PRAGMA wal_checkpoint` or `PRAGMA journal_mode` must call `commit()` in between. Without it these fail and the write is undone, or they do nothing. A `BEGIN` before the first write, and a `commit()` anywhere, work as before.
- `run_cli` sets up the log unless the root logger already has a handler. If you set logging up later, or only for a logger of your own, pass `run_cli(logs=False)`; otherwise a later `logging.basicConfig()` does nothing, and your logger shows its info lines without being asked to.
- `@bot.every(..., delay_first=True, before=...)` runs `before` after the first wait instead of ahead of it.
- `client.deliver` answers False, try again later, when the bot may not write in the channel or the channel is gone (403, 404), and gives up only on a text the server refuses (400, 413). A post for a channel that is gone for good is tried for as long as your bot asks.
- A 404 counts as "not found" only when the server itself wrote it, as `{"error": ...}`. A proxy's page is an outage. Tests that stub `ApiError(404, "not found")` need `ApiError(404, {"error": "not found"})`.
- `ctx.reply_ephemeral(..., public_fallback=True)` speaks in the channel only on a server that has no private replies. An outage raises.
- A button, menu entry or call control whose handler fails answers the member with a sentence. A handler that raised on purpose to show the app's own failure mark no longer does.
- A bot whose token is refused ends with exit code 77 instead of 1.

### New

- `bot.run_cli()` prints a log: time, level, bot and message on one line, the same line over and over only as a count, and no keys. `SLIMM_LOG_LEVEL` sets how much, `bot.log` is the logger for your own lines. A line your own handler prints is not printed a second time.
- A lost connection is one line and its return another, with how long it took, and the first connection says who the bot is and how many channels it reads.
- `SLIMM_HEALTH_FILE` names a file a connected bot keeps touching, and `python -m slimbots.health` answers whether it still does, for a container's health check.
- Every wrong or missing setting is named in one message when the bot starts, with what your `check=` functions found. `bot.setting` takes `minimum=` and `maximum=`, and `Bot(one_channel=True)` refuses a list of channels.
- Commands take `Member | None`, `Optional[...]`, `bool`, an `Enum`, a `Literal`, `Channel`, `Role`, any function that takes the word, `*, reason: str` and `*names: Member`. `Duration` reads `1w`.
- `ctx.send` and `ctx.reply` take `components=` and `attachment_ids=`.
- Polls: `ctx.send_poll`, `client.send_poll`, `Message.poll` and `Message.end_poll`.
- `client.history` reads older messages, `Message.reaction_users` says who reacted, `Message.clear_reactions` takes reactions off, and `Canvas.edit` changes a note where it stands.
- Events: `on_voice_join`, `on_voice_leave`, `on_screen_share` and `on_canvas_object_edited`; `on_poll_voted` carries `ended_at`. A handler with a misspelled event name is named at start with the likely right one.
- `client.try_send` posts something that may go missing: False when the bot may not write there, instead of an error.
- `interaction.author_can(permission)` asks what the member who pressed may do, and `bot.connected` says whether the bot hears its server right now.
- `bot.background(..., name="poll", once=True)` keeps a running task of that name, for a loop started in `on_ready`.
- `slimbots.jellyfin.url_problem(url, allow_http=...)` is for a bot with a `JELLYFIN_ALLOW_HTTP` setting, which lets the key go over http in your own network.
- `slimbots.text.pages` splits a long text between lines. `!help` uses it, and `!help remind in` shows the subcommand.

### Fixed

- `watch_empty` counts people only, so two bots no longer keep each other in a call for good. Somebody who appears offline still counts.
- Joining a call the bot is already in returns the session it has. A second join used to throw out the first.
- `Store.run` saves all the function wrote when it returns, and nothing when it raises.
- Saving the place in the channels no longer holds up the bot while the disk is slow or the file is locked. Old state files go on working.
- A first start asks for the newest message of all channels in one request instead of one per channel.
- A text over 4000 characters is cut, with a line in the log, instead of failing. An embed over 6000 characters loses its last fields, and a long embed no longer fails over its own plain text copy.
- When the bot's own account lacks a permission, the reply names it.
- A web page in place of an answer is named in the log, never quoted.
- After a restart of the server, bots come back 1 to 10 seconds apart instead of all at once.
- `@bot.every(0)` waits a second between runs instead of none.
- A `before=` that fails is tried again on the next cycle. The loop used to stay off until the bot lost its connection, so a bot started before the service it reads never began.
- That another bot holds `help` is no longer a warning at every start, and no line of the log names a member by id.
- The examples on the PyPI page run; three of them did not.

### The bots of this repo

They need this version. Their data stays as it is and nothing is posted a second time.

- All of them write a log with time and level, without what members typed, film titles or member ids.
- A number outside its limits stops a bot at start with a sentence that names the setting; it used to be bent to the nearest one that works.
- automod refuses to start with a rule that could never match, such as a list entry that is no domain.
- starboard takes a highlight away when its message is deleted, and links to the message by itself.
- modlog no longer keeps members' names in its own file.
- seerr no longer needs the Manage roles permission to tell who may approve; you can take it away from its account.
- jellyfin and music take `JELLYFIN_ALLOW_HTTP=1` for a Jellyfin on plain http in your own network.
- sonarr, radarr, seerr, github-releases, modlog, roles and uptime-relay refuse more than one channel in `SLIMM_CHANNELS`. They used to start and post nowhere.

## 0.31.0

- A bot uploads an `icon.png` that lies beside the script you start, when its account has no picture. **If you already keep an `icon.png` there for something else** (a website's own, say, or in a folder two scripts share), it becomes the bot's picture: move the file, or set `SLIMM_BOT_AVATAR=off`.
- A picture somebody else set or removed is left alone, and so is one your own code set. A newer `icon.png` replaces only the one the bot put there itself.
- It needs the bot's state file (the one with its cursor). Where that cannot be written nothing is uploaded, and where it is lost between restarts a removed picture comes back once.

## 0.30.0

- What a bot sends mentions nobody by itself: a name, a title or whatever a member typed stays plain words. Name whom you mean with `mentions=[member.mention()]` on `ctx.send`, `ctx.reply`, `client.send` and `edit_message`.
- `client.deliver`, `delivery_id` and `is_refusal` carry a post over an outage without posting it twice.
- Command names match in any case, and a mistyped command starts no waiting time; `ctx.command.reset_cooldown(ctx)` gives it back.
- From 0.29.0: `bot.set_avatar`, `set_banner`, `clear_avatar` and `clear_banner`, and `SLIMM_BOT_AVATAR` and `SLIMM_BOT_BANNER`, which upload a picture when the bot connects.

## 0.28.0

- `client.set_watch_session(player=...)` states what the call's player shows for the title now playing: `seek_control_id` gives it a seek bar, `choices` replaces a control's options with this title's own (with `selected_id` marking the current one), and `hidden_control_ids` leaves out controls the player draws itself. An older server ignores it.
- `@bot.seek_control("id")` handles that seek bar. The place arrives as `interaction.option_id` in milliseconds. It is not registered as a button.
- `publish_screen_share` publishes with `MAINTAIN_FRAMERATE_AND_RESOLUTION`. A share resumed after a pause of a minute or more could come back at about 2 frames a second on a busy machine, because the encoder took its limit from the 2 Hz still it had been sent.

## 0.27.0

- `Channel` reads the server's two new flags, `canvas_enabled` (the channel has a board now) and `voice_enabled` (the channel has a call), and `parent_message_id`. A server that does not send them leaves each `None`.
- `Channel.has_canvas` and `Channel.hosts_call` answer "is there a board here" and "can there be a call here" for every kind: threads have neither, a DM has a board but its call is separate, and when a flag is absent the older rule applies (voice and DM have a board, voice has a call). A bot should ask these instead of comparing `kind`; an unknown kind has neither.
- `bot.voice.find_member` finds a member's call in every channel that `hosts_call`, so it includes a canvas channel with its call on. `listen_voice_chats` hears the chat of every such channel.
- Works unchanged against a server that sends neither flag.

## 0.23.0

- A bot can run as a slim-m connector (add-on API level 7): `Bot(connector=True)`, or `SLIMM_CONNECTOR=1`. Its settings are read once from the Dock (`GET /connectors/me`, `PELICAN_URL` reads `pelican_url`) before the environment, and it publishes no `PUT /bots/commands` since its manifest declares the commands. Needs a slim-m server at add-on level 7.
- `@bot.manifest_command("name")` answers a manifest command or panel the host forwards as `connector.run`: the handler gets a `Run` and returns text, a `scene(...)` or `None`, and `RunError("why")` answers the member with that text. Each run is answered once with `POST /connectors/me/runs/{run_id}`, a handler still running half a second before the host's 6 second deadline is answered as too slow, and an answer past the host's 1 MiB cap is answered as too large. New exports: `Run`, `Caller`, `RunError`, `scene`.
- A host-run connector, started by the operator's connector supervisor, works as is: the library reads `SLIMM_URL` and `SLIMM_BOT_TOKEN`, accepts plain http to the host's own `SLIMM_API_URL` when `SLIMM_CONNECTOR=1` and an `HTTP_PROXY` or `HTTPS_PROXY` is set (it is refused everywhere else, as before), and sends REST and the websocket through that proxy. A refusal that names the connector's approval is printed with its reason.
- Requires `websockets` 15 or later, the first release that connects through an HTTP proxy.
- A connector's token is held to its own route table (decision 0090): a connector reads directories, which need `view_channel`, and the bot routes `/bots/{id}/token`, `/revoke` and `/permissions` answer 404 for it. The library calls none of them in connector mode.

## 0.22.0

- `AsyncClient.set_watch_session` takes `provider="youtube"`, for a watch party of a YouTube video id that each viewer plays in YouTube's own embed. Needs a slim-m server with the watch session `provider` field; an older server ignores it and treats the session as Jellyfin's.
- `Permissions` names the server's two newer bits, `VIEW_TRANSCRIPTS` and `USE_SOUNDBOARD`.

## 0.19.0

- A command typed while the bot was offline is no longer run when it reconnects. A replayed command older than `max_replay_age` (default 300 seconds) is skipped with one log line and the cursor still moves past it; plain messages still reach `on_message`. Pass `Bot(max_replay_age=None)` to replay every command.
- A bot without `channels=` now catches up the same way as a scoped one, over every channel it can see, so an outage no longer drops its commands or its `on_message` backlog silently.

## 0.18.0

- `@bot.command`, `@bot.group` and `@group.command` take `suggest={"param": ("a", "b")}`: the composer shows the values as a pick list after the keyword, exactly like `choices=`, but a value outside the list is delivered and runs, so a free-text first argument still works. Needs the server's command options (slim-m 0.135 or later); an older server ignores them.
- `Canvas.place_many(objects)` places up to 200 objects in one request to `canvas/objects/batch` and returns their ids; `BatchUnavailable` is raised when the server lacks the route. Needs a server with the batch route.

## 0.17.0

- Requires Python 3.11 or later (was 3.9), because `download` bounds its read with `asyncio.timeout`. The bots and CI already ran on 3.12.
- `AsyncClient.download(path, max_bytes=)` reads the raw body of a `GET`, such as an attachment, with the client's auth and base URL, a size bound and a 15 second limit (wrap in `asyncio.timeout` for less); `ResponseTooLarge` is raised past the bound. `FakeAsyncClient.download` answers it from a stubbed bytes response. Needs the next `slim-m` release (0.17.0).

## 0.16.0

- `AsyncClient.set_watch_session` takes an optional `direct_play` body, the offer that lets each viewer play the title on their own device (slim-m decision 0050). Leaving it out withdraws the offer. Needs slim-m 0.120 or later; an older server ignores the field.

## 0.15.0

- `@bot.command(choices={"param": ("a", "b")})` fixes the values a parameter takes. The composer shows them as a pick list after the command, a value is matched ignoring case, and any other is a `BadArgument` naming the choices. A command with choices registers `options` with the server, which needs slim-m 0.114 or later; an older server ignores the field.
- `slimbots.style` is the shared look of a bot's output: a palette from the app's design tokens, `card`, `info`, `success`, `warn` and `error` embeds, `footer`, `error_text`, `usage_text` and `send_kwargs`. The bots in this repo use it, and a test fails on a raw `Embed(` in one.

## 0.14.0

- A command that raises an unexpected exception now answers with one generic line ("something went wrong running that command; try again in a moment."), privately and publicly only on a server without private replies, and logs the traceback. Before, it logged to stderr and said nothing in chat. The exception text is never sent to chat, and `on_command_error` still fires. A command that failed with an `ApiError` other than a permission refusal gets the same line.

## 0.13.0

- A bot takes the prefix the server assigned it when it was added (the `bot_prefix` on `/me`) and logs a warning when that differs from the configured one. A command the server refuses because another bot already answers to it under the same prefix is logged and skipped instead of retried.
- When a bot cannot read roles it falls back to `GET /members/{id}/permissions`, which needs no role permission, and says once in the log that it is doing so. `space.refresh_permissions(member)` does that lookup on demand.
- `ValidationError` is a `BadArgument`, so a command that lets a `require_*` check raise replies with its text instead of each command catching it.
- `requires=` is typed as the permission bit it holds, and `requires_message=` sets the reply a member without it gets. That reply (`MissingPermissions`) now goes only to them, falling back to a public reply on a server without ephemeral messages.
- `bot.run_cli(check=...)` is the `__main__` entry point: it runs pre-flight checks, turns a config `RuntimeError` into an exit message, and exits with `run()`'s code.
- `@bot.every(seconds, name=..., fatal=...)` runs a coroutine on an interval as a supervised background task, started once per process. A failed cycle is logged and retried, a revoked token or a `fatal` type stops the bot, and a returned number is a minimum wait before the next cycle.
- `await store.kv(table)` and `await store.ledger(table)` give a key/value table (with a forward-only `advance`) and an "already handled" ledger. Both reuse an existing table's rows, with `KeyValueTable` and `LedgerTable` as the connection-first versions for use inside `run()` or a migration.

## 0.12.0

- `bot.update_call_control(entry_id, icon=..., label=...)` changes a registered call control's icon or label and re-sends the set, so a play button can turn into a pause button. Returns False when nothing changed, and raises `KeyError` for an id that was never registered.
- `edit_message(..., embeds=[...])` and `Message.edit(content, embeds=[...])` replace a message's embeds; an empty list clears them and leaving it out keeps them. It needs a slim-m server that takes embeds on an edit; an older one ignores the field.

## 0.11.0

- `@bot.call_control(..., options=[(id, label), ...])` registers a call control that opens a choice instead of firing, 2 to 8 options, and the pick arrives as `interaction.option_id`. It needs a slim-m server with migration 0100; an older one shows a plain button and `option_id` is `None`.
- `settings` (a gear) is one of the call control icons.
- `call_control` builds its entry when it is called, so a bad option set fails at the call rather than at the decorator.

## 0.10.0

- Breaking: `AuthorFilter` no longer takes `ignore_bots`. It was never read. `Bot(ignore_bots=...)` is unchanged.
- The catch-up after a restart opens the gateway first and holds live frames until the replay ends, so nothing that arrives during the replay is lost or applied out of order.
- `Store` runs on one worker thread and honours its timeout.
- Embeds and components are checked before they are sent, so a bad one fails in the bot with a clear error instead of as a 400 from the server.
- `Permissions.VIEW_MODERATION_HISTORY` is the server's bit, and `UiEntry` checks the permission it names.
- A failed audio publish takes the video track back down instead of leaving a silent share.
- The publish workflow pins its actions by sha and builds from a hash-locked requirements file.

## 0.9.7

- `publish_screen_share` takes `audio_queue_ms`, `video_codec` and `video_encoder`, each keeping the library default when left out. A short audio queue keeps the sound with the picture after a seek or pause; `video_codec="h264"` with `video_encoder="nvenc"` encodes on an nvidia gpu when the container has one.
- `FakeAudioSource.clear_queue()` matches the real source, so a bot that clears its audio on a restart can be tested.
- `bot-jellyfin` needs `slim-m>=0.9.7` for the above; `scripts/check_bot_pr.py` enforces it. Its own fixes ride along in the template: a seek or stop no longer hangs on python 3.12, the picture no longer runs ahead of the sound, films play at their own frame rate, Jellyfin sends stereo instead of 5.1, and one ffmpeg feeds both tracks.

## 0.9.6

- The catch-up after a restart pages through `/sync` instead of stopping at one page, so a bot that was down through a busy stretch replays everything it missed, and a scope the server resets jumps to the latest message instead of replaying old history.
- `role.changed` and `member.role_changed` frames refresh a bot's cached permissions (`Space.reapply_roles`), so a role change no longer needs a restart to take effect.
- `Store.run` rolls back a transaction left open when the function it runs raises, so the next run does not fail on a dangling transaction.

## 0.9.5

- `publish_screen_share` publishes without simulcast by default, with `simulcast=True` to ask for it. livekit defaulted it on, and a screen share's low layer runs at 3 fps, so a small tile at 1080p got a slideshow.
- `bot-jellyfin` publishes 1080p class sizes at 1920x1072, under libwebrtc's 8 thread vp8 cutoff, which takes one 1080p stream from about 1.8 cores to about 0.7.

## 0.9.4

- `AsyncClient.get_watch_session`, `set_watch_session`, `tick_watch_session` and `end_watch_session` talk to the server's durable watch session. The writes do not retry on their own: the server allows a burst of 4 then one write per 2 seconds, and a retried write only deepens a 429.
- Call controls reach a channel-scoped bot whatever `SLIMM_CHANNELS` and `SLIMM_LISTEN_VOICE_CHATS` say; message menu uses and button presses are still held to the channel scope.
- `UiEntry` refuses a label made of or containing invisible or direction-changing characters, using the same set as the server, and a 400 from `PUT /bots/ui` or `PUT /bots/commands` ends the run with the server's reason instead of retrying for ever.
- `bot-jellyfin` posts the watch session and its ticks. Bots that use any of this need `slim-m>=0.9.4`; `scripts/check_bot_pr.py` enforces it.

## 0.9.3

- `ctx.reply_ephemeral` and `interaction.reply_ephemeral` take `embed=` and `attachment_ids=`, and `AsyncClient.send_ephemeral` and `send_ephemeral_to_press` take `embeds=` and `attachment_ids=`.
  An attachment must already be fetchable by the bot and the member.
- Bots that use them need `slim-m>=0.9.3`; `scripts/check_bot_pr.py` enforces it.

## 0.9.2

- `Bot.moderation_head` is the `moderation_seq` the server's `hello` carried on the current connection, or `None` when the server sent none. It is set before `on_ready`.
- `Gateway.hello` keeps the whole hello frame.
- Bots that use it need `slim-m>=0.9.2`; `scripts/check_bot_pr.py` enforces it.
- `bot-modlog` persists the largest moderation `seq` it has seen, compares it with the head on each reconnect, and logs a gap marker when the head is still ahead after a short wait, attributed to a server restart when `/version` changed since its last connect.

## 0.9.1

- `Member.joined_at` is the server's account creation time in Unix milliseconds, or `None` when the payload has none. Since one deployment is one community, it is the join time.
- Bots that use it need `slim-m>=0.9.1`; `scripts/check_bot_pr.py` enforces it.

## 0.9.0

- `AsyncClient.get_message(channel_id, message_id)` and `Message.fetch(client, channel_id, message_id)` read one message by id, even one the bot never saw live.
  A channel the bot cannot view answers the same 404 as a missing message.
- `Message.attachments` is a list of `Attachment`, so a bot can pass their ids to `send(attachment_ids=...)`.
- `Channel.restricted` is `True` when `@everyone` cannot view the channel, and `None` when the server did not send it.
- Bots that use these need `slim-m>=0.9.0`; `scripts/check_bot_pr.py` enforces it.
- `bot-starboard` fetches a message it never saw, mirrors attachments, never mirrors a bot's or webhook's message, and will not mirror a possibly restricted channel into a public highlights channel.

## 0.8.0

- `space.find_member(user_id)` returns the cached member, else fetches it once, else `None`. `Bot._resolve_author` uses it.
- `bot.setting(name, type=bool)` and `type=dict` (`"a:1,b:2"`, order kept). A malformed dict entry is reported at `start()` with the missing-setting errors.
- `VoiceSession.leave` logs a warning when forgetting the heartbeat fails, instead of swallowing it.
- Bots that use these need `slim-m>=0.8.0`; `scripts/check_bot_pr.py` enforces it.
- Fix: `bot-jellyfin` announced the same episode or movie again when Sonarr or a manual replace swapped the file, since the new Jellyfin item has a new id and `DateCreated`. Announcements are now deduped in the bot's sqlite by series/season/episode, and by tmdb/imdb id or name and year for movies, within `JELLYFIN_DEDUPE_DAYS` (default 7, `0` is off). `JELLYFIN_REANNOUNCE_REPLACED=true` restores the old behaviour. The new `posted_media` table is added in place to an existing database.

## 0.7.1

- Fix: a bot with `listen_voice_chats` never heard a voice channel created, or made visible to it, after it connected. `space.channels` was only loaded on connect.
- `space.channels` now follows `channel.created`, `channel.updated` and `channel.deleted`, and is reloaded on `overwrite.changed`, `role.changed` and the bot's own `member.role_changed`, since those can make a channel newly visible.
- A frame for a channel id the space does not know triggers one channel reload, at most once per id per 30 seconds, as a backstop.
- A frame dropped because the bot does not listen in its channel is logged at debug level on the `slimbots.bot` logger.
- `Space.apply_channel_frame(frame)` is new.

## 0.7.0

Menu entries and call controls expect a slim-m server with bot-contributed UI (decision 0045, which stacks on decision 0039).

- New `@bot.message_menu(id, label, permission=None)`: adds a row to every message's context menu, under the bot's name and badge. The handler gets the same `Interaction` as a button, with `kind == "message_menu"` and the `message_id` it was used on.
- New `@bot.call_control(id, label, icon=None, permission=None)`: adds a button to the call dock while the bot is on the call. `icon` is one of `play`, `pause`, `stop`, `skip_next`, `skip_previous`, `volume`, `volume_off`, `repeat`, `shuffle`, `list`. The `Interaction` has `kind == "call_control"` and a `message_id` of `None`.
- The caps are the server's: 5 menu entries, 8 call controls, a 32-character label and a 64-character id. They are checked when the decorator runs.
- Both are registered with `PUT /bots/ui` on connect, only when the bot declares any, and quietly skipped on a server that predates it.
- `Interaction.kind` is new (`button` on a server that does not send it). `reply_ephemeral` and `ack` answer a use as they do a press; `edit_components` raises on a call control.
- `FakeAsyncClient` answers `PUT /bots/ui`, and `client.calls` records it.

## 0.6.0

Ephemeral replies expect a slim-m server with ephemeral messages (decision 0036).

- New `AsyncClient.time_out_member(user_id, duration_seconds, reason=None)` and `lift_member_timeout(user_id)`: put a member in timeout, or take them out of it. The bot needs the moderation permission; a missing one surfaces as the server's error.
- `FakeClient` records both calls, so a bot's tests can assert on them.
- `bot-automod` uses them.
- New `ctx.reply_ephemeral(text)` and `AsyncClient.send_ephemeral(channel_id, in_reply_to_id, text)`: answer only the author of a message, marked "Only you can see this". Never stored, so it is gone on reload and never reaches an offline member.
- `reply_ephemeral(..., public_fallback=True)` replies in the channel instead on a server that predates it (404/405). A 403 always raises.
- `FakeAsyncClient` records private answers in `client.ephemerals`, apart from `client.sent`.
- `bot-greeter` refuses `!welcome here` privately.
- New buttons on messages: `Button`, `rows()` and `send(components=...)`, with `@bot.button(custom_id)` / `@bot.button(prefix=...)` handlers that receive an `Interaction` naming who pressed. Expects the server's buttons support (decision 0039, which stacks on decision 0037).
- `Interaction.reply_ephemeral`, `.edit_components` and `.ack` answer a press; a handler that returns quietly is acked for it. `AsyncClient` gains `edit_components`, `ack_interaction` and `send_ephemeral_to_press`.
- `FakeAsyncClient` records `component_edits` and `acks`.

## 0.5.1

- New `VoiceSession.unpublish_screen_share()`: takes down the pair `publish_screen_share` published, so a bot can republish at another resolution or ceiling (a `VideoSource`'s size is fixed at construction). Safe to call twice.
- `FakeVoiceSession` gains `publish_count`/`unpublish_count` and the matching `unpublish_screen_share()`.
- `bot-jellyfin` uses it for `!quality <low|medium|high>`.

## 0.5.0

Two ways to scope where and how a bot answers, from one owner report: `!watch` typed in a voice channel's chat went unanswered, and every bot answering `!help` in a shared channel is a mess.

- Cause of the unanswered voice chat: a voice channel's chat is an ordinary channel of its own, and the server delivers its `message.created` to any bot that can view it. `Bot._handle_frame` then dropped the frame because the channel id was not in `channels` (`SLIMM_CHANNELS`, which names the text channel). Nothing on the server was wrong.
- New `Bot(listen_voice_chats=True)`, or `SLIMM_LISTEN_VOICE_CHATS=1`: a scoped bot also accepts messages (and channel events) from any voice channel's chat. Off by default, so existing bots are unchanged. `bot-jellyfin` turns it on.
- New `SLIMM_PREFIX`: overrides the `prefix=` a script passes, so an operator can give each bot in a shared channel its own without a code change. The default is still whatever the script passes (`!` in every template).
- New `Bot(mention_commands=True)` (the default): `@username <command>` runs a command exactly like the prefix does, case-insensitively, and only for this bot's own name. Pass `False` to keep the old prefix-only behaviour.
- `help` now opens with the bot's name and both ways to call it, for example `**jellyfin commands** (prefix `!`, or `@jellyfin <command>`)`, so several bots answering one channel can be told apart. `Bot.username` is set from `/me` on connect; before that the old header is used.
- A voice channel created after the bot connects is only recognised after its next reconnect, because `Space.channels` is refreshed on connect.

## 0.4.4

A prod bug: `!watch` failed with `module 'livekit.rtc' has no attribute 'AudioEncoding'`. 0.4.3's audio-bitrate ceiling called `rtc.AudioEncoding(...)`, but real livekit (1.1.20) re-exports `VideoEncoding` on `rtc` and not `AudioEncoding` - it lives only in the proto. The test fake had defined an `AudioEncoding` the real library does not, so the suite was green while every watch party threw.

- `publish_screen_share` now resolves `AudioEncoding` via the public name when present and falls back to `livekit.rtc._proto.room_pb2.AudioEncoding` otherwise; video was already correct.
- The `fake_rtc_module` no longer provides `AudioEncoding`, matching the real surface, and a new test drives the fallback branch so the old `rtc.AudioEncoding` shape cannot come back green.

## 0.4.3

`VoiceSession.publish_screen_share` now takes optional encoding ceilings, so a bot that publishes video is no longer stuck with the library default's ~1200 kbps floor and no ceiling.

- New `video_max_bitrate`, `video_max_framerate` and `audio_max_bitrate` kwargs, each `None` by default so existing callers are unchanged; when set they reach the LiveKit track as `VideoEncoding` / `AudioEncoding`.
- `bot-jellyfin`'s watch party uses them to match the WebRTC ceiling to Jellyfin's own transcode rather than letting the decent transcode be re-encoded back down, and to give continuous movie audio a 128 kbps stereo default instead of the unset speech-call tuning.
- `FakeVoiceSession` records the new kwargs, so a bot's tests can assert what it asked for.

## 0.4.2

A prod bug: `!watch iron man` gave the numbered picker, a reply within seconds still timed out 60s later with "timed out - `!watch` again to retry".

- `Bot._handle_frame` used to await `process_message` inline, so the single sequential gateway loop (`async for frame in gateway.frames(): await self._handle_frame(frame)`) was blocked for as long as a command ran - including inside a command's own `bot.wait_for`/`ctx.confirm`. The reply frame that would resolve the wait could never be read until the wait's own timeout fired: a deadlock, not a race, for every command that waits on a later message.
- `_handle_frame` now runs `process_message` as its own `bot.background()` task instead, so the frame loop keeps reading while a command is still in progress. Task creation order still matches frame arrival order; completion order does not (a slower command can finish after a faster later one) - a per-channel queue was considered and rejected, since serializing to completion would reintroduce the same deadlock one level down for a reply in the same channel.
- Confirmed `ctx.confirm` and `bot-canvas-board`'s `!board clear` hit the identical deadlock and are fixed by the same change; both had test-level workarounds that existed only to dodge it.
- Confirmed the picker's `same_place` check (`message.get("channel_id")`/`message.get("author_id")`) against the real wire `MessageDto` - both are genuine top-level fields, no fix needed there.
- New regression test drives `_handle_frame` sequentially, the way the real gateway does, instead of calling `process_message` directly - the old tests could not have caught this since they never exercised the frame loop itself.

## 0.4.1

`!watch` required the invoker to be in the *command channel's* own voice call - a check that could never pass once `!watch` was typed in an ordinary text channel, since a text channel has no voice call of its own. The bot always replied "join this channel's voice call first," regardless of which real voice channel the person was actually in.

- `bot.voice.find_member(user_id)`: the voice channel a member is actually connected to, or None - live `voice.participant_joined`/`voice.participant_left` events (decision 0032) update an in-memory cache, a cache miss falls back to a concurrent roster scan of every voice channel the bot can see.
- `bot-jellyfin`'s `!watch` now joins the invoker's real voice channel, wherever the command was typed; refuses with "join a voice channel first, then run `!watch` again" only if they are in no call, and names the missing `CONNECT`/`SPEAK` permission if the bot can't join or can't speak there. The confirmation names the voice channel, e.g. "streaming Iron Man into #voice".
- Audited every other bot for the same "the command's channel is where the action happens" assumption; `bot-canvas-board` already has an explicit `CANVAS_CHANNEL` (0.4.0), and the rest (`bot-casino`, `bot-reminders`, `bot-modlog`, `bot-roles`) legitimately act on the channel a command came from - no other bot needed a change.

## 0.4.0

A 0.2.0 database carried over into 0.3.0 could crash on a column that only 0.3.0's schema added - `bot-canvas-board`'s `items.added_by` was the one that actually broke in production (`OperationalError: no such column: added_by`).

- `slimbots.migrations.ensure_columns(conn, table, columns)`: a small library helper that adds a missing column to an existing table, idempotently, so a bot's `init_db` does not have to hand-roll it.
- `bot-canvas-board` now migrates `items.added_by` for a database carried over from 0.2.0.
- `bot-casino` now migrates its `hands` table's `hand_index`/`status` columns *and* rebuilds the table to widen its primary key, which a plain `ALTER TABLE` cannot do - a 0.2.0 database's in-progress hand is carried over as `hand_index = 0`.
- `bot-reminders`' existing hand-rolled `_ensure_column` is now `ensure_columns`, the shared helper, instead of a bot-local copy.
- Audited every other bot's schema against what 0.2.0 created; `bot-jellyfin` and `bot-modlog` had no drift to migrate.
- `bot.canvas(channel_id)`: a `Canvas` wired with the bot's own client and gateway, for a bot that draws on a channel other than the one a command came from.
- `bot-canvas-board` takes `!board` commands from an ordinary text channel and draws on a separately configured voice channel's canvas, via a new `CANVAS_CHANNEL` setting - backward compatible with the old single-channel setup, which now logs a startup warning instead of silently staying implicit.
- `bot.voice.join(channel_id)`: joins a voice call over LiveKit, keeping a heartbeat running in the background so the server's 40s heartbeat timeout doesn't evict it; `VoiceSession.publish_screen_share()` publishes a video+audio pair tagged as a screen share, rendered by a client with no bot-specific code on that end. `livekit.rtc` loads through `importlib` rather than a normal import, so a bot that never touches voice - and CI - never needs the package installed.
- `bot-jellyfin` gets a watch party: `!watch <title>`, `!pause`, `!resume`, `!seek <h:mm:ss>`, `!np`, `!subs <lang|off>`, `!stop` - jellyfin transcodes server-side, a local ffmpeg decodes that into raw frames pushed into the source `bot.voice` hands back.
- `slimbots.testing.FakeVoice`/`FakeVoiceSession` stand in for the real LiveKit connection so a bot's voice-touching tests never need `livekit`/`ffmpeg` installed.

## 0.3.0

The framework rewrite: `Bot()`, `@bot.command`/`@bot.group()`, typed argument conversion, `ctx`, a live `Space`/`Canvas` model, `bot.setting()`, `bot.background()`, and real embeds.
Every bot template in [slim-bots](https://github.com/NC1107/slim-bots) is on it now.
See `docs/framework.md` for the full shape.

### Removed

The pre-0.3 sync primitives every template used to hand-roll around are gone, not deprecated - a bot on 0.2.0 needs to move onto `Bot` to upgrade, not just bump a pin.

| 0.2.0 | 0.3.0 |
| --- | --- |
| `Client` (sync, urllib-based REST + auth) | `Bot` owns auth and connection; use `bot.client` (an `AsyncClient`, httpx-based) for a raw call |
| `Connection` (sync websocket handshake) | `Bot` owns the connection; `@bot.event`/`@bot.command` replace reading frames by hand |
| `run_forever` (the reconnect loop) | `bot.run()` / `await bot.start()` |
| `call_with_retry` | `AsyncClient.call`'s own built-in retry (a network error, a 5xx, or a 429; never a rejected 4xx) |
| `cursor.bootstrap` / `cursor.sync` (sync) | `catchup.bootstrap` / `catchup.sync` (async), or nothing - `Bot(channels=...)` catches up automatically on connect |
| `testing.FakeClient` | `testing.FakeAsyncClient` |

`cursor.get`/`set`/`init_table` (plain sqlite, no network) and `client.socket_url` are unchanged - `Bot` still uses both internally.

### Added

- `Bot()`, `@bot.command`, `@bot.group()`/`@group.command()`, `ctx.reply`/`ctx.send`
- Typed argument conversion: `int`, `float`, `Member`, `Duration`, `TimeOfDay`
- `bot.space` (members/channels/roles) and `bot.space.grant_role`/`revoke_role`
- `Canvas` for a channel's Voice Canvas (`place`/`move`/`remove`/`viewport`)
- `bot.setting()` for a bot's own env vars, reported alongside a missing `SLIMM_URL`/token/channels
- `bot.data_path`, `bot.background()` for a supervised task that outlives one command
- Real embeds (`Embed`), with a markdown fallback for a server that does not know the field yet
- Command registration with the server (`PUT /bots/commands`), a no-op against a server too old to have the route
- Built-in safeguards: bot/webhook ignore, per-command cooldowns (per user, per channel, or per deployment via `cooldown_bucket=`), permission gates against the caller's real permissions, 429 backoff, 401 as terminal, clean SIGTERM shutdown
- Typed `on_*` dispatch for every websocket frame kind, not just the original eight (`slimbots.events`)
- Typed REST wrappers: `Message.edit`/`.delete`/`.react`, reactions, pins, threads, polls, attachment upload, DMs
- `Canvas.clear`/`.restore`/`.reorder`, alongside the existing `place`/`move`/`remove`/`viewport`
- A gateway send path: `ctx.typing()`, `canvas.send_cursor()`, `canvas.send_stroke_preview()`
- `bot.wait_for(event, check=, timeout=)` and `ctx.confirm(prompt)`
- `on_command_not_found(ctx, error)`, dispatched only when a bot actually listens for it
- `bot.load_extension(module)` to split a bot across files
- `py.typed` and real type hints on the public surface, checked by `pyright` in CI

## 0.2.0 and earlier

Pre-framework: `Client`, `Connection`, `run_forever`, `cursor`, `testing.FakeClient`. Each bot template implemented its own command parsing, member lookup, and reconnect handling on top of these.
