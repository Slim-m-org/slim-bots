# slimbots

A discord.py-shaped bot framework for [slim-m](https://github.com/Slim-m-org/slim-m): a `Bot()` constructor, `@bot.command`, `ctx`, and a live `Space`/`Canvas` model, plus the safeguards every bot needs (ignoring other bots, cooldowns, permission gates, clean start and stop, supervised background tasks).

```bash
pip install slim-m
```

The distribution is named `slim-m` on PyPI; the import stays `slimbots`.
The [slim-bots](https://github.com/Slim-m-org/slim-bots) repo holds about thirty bots built on it, `bots/_template` to copy, and `docs/framework.md`, the full reference for everything this page only shows the shape of.

## A minimal bot

```python
from slimbots import Bot

bot = Bot(prefix="!")


@bot.command(help="Answer pong")
async def ping(ctx):
    await ctx.reply("pong")


if __name__ == "__main__":
    bot.run_cli()
```

`Bot()` reads `SLIMM_URL`, `SLIMM_BOT_TOKEN` and `SLIMM_CHANNELS` (comma-separated channel ids, all channels the bot can see when unset) itself.
Save the code above as `bot.py` and run it with:

```bash
SLIMM_URL=https://your.space SLIMM_BOT_TOKEN=slimbot_... SLIMM_CHANNELS=<channel-uuid> python3 bot.py
```

An admin makes the bot and its token in the Bots section of Space settings.
The token is shown once; a lost one is replaced there with a new one, and the old one stops working at that moment.
A bot whose token is refused stops instead of trying again.

`bot.run_cli()` checks every setting first and names all that are wrong in one message, prints a log line for what happens, and stops cleanly on Ctrl-C.
`run_cli(check=...)` adds your own checks: a function that returns a sentence about what is wrong, or `None`.

`SLIMM_PREFIX` overrides the prefix a script passes, so bots sharing a channel can each answer their own; `@username <command>` also works for any bot.
`SLIMM_LISTEN_VOICE_CHATS=1` makes a channel-scoped bot read voice channels' chats too.
`SLIMM_LOG_LEVEL=debug` shows more in the log.

## Commands

`@bot.command` registers `async def name(ctx, *typed_args)`.
Arguments convert from the function's own annotations:

```python
from slimbots import Duration, Member


@bot.command(help="Say hi to someone")
async def greet(ctx, member: Member, text: str = "hello"):
    await ctx.reply(f"{text}, {member.display_name}!")


@bot.command(help="Keep someone quiet for a while")
async def quiet(ctx, member: Member, duration: Duration | None = None, *, reason: str = "no reason given"):
    await ctx.reply(f"{member.display_name}: {int(duration or 600)} seconds, {reason}")
```

- `int` and `float` convert one word, or reply with what was wrong instead of failing.
- `str` is one word, unless it is the *last* parameter, in which case it takes the rest of the message (`text` and `reason` above).
- `Member`, `Channel` and `Role` find what a member named; `Duration` (`10m`, `2h30m`) and `TimeOfDay` (`14:30`) read a time.
- `bool`, an `Enum`, a `Literal` and any function of your own that takes the word work too.
- A parameter with a default is optional, and so is the `| None` (or `Optional`) form; a missing required one is named in the reply.

`help` is generated from whatever gets registered, unless a bot defines its own `help` command first.

## Command groups

A group hands its first word to a registered subcommand, the shape `!remind in 10m <text>` needs:

```python
@bot.group(help="Schedule a reminder")
async def remind(ctx, rest: str = ""):
    await ctx.reply("try `!remind in <duration> <text>`")


@remind.command(name="in", usage="<duration> <text>")
async def remind_in(ctx, duration: Duration, text: str):
    await ctx.reply(f"in {int(duration)} seconds: {text}")
```

An unrecognised or bare call falls back to the group's own function.
`bots/reminders` is the worked example.

## Settings

`bot.setting(name, default=None, *, type=str, required=False, minimum=None, maximum=None)` reads one of a bot's *own* environment variables.
`type` is `int`, `float`, `bool`, `list` for a comma-separated one, or `dict` for comma-separated `key:value` pairs:

```python
WEATHER_URL = bot.setting("WEATHER_URL", required=True)
WEATHER_POLL_SECONDS = bot.setting("WEATHER_POLL_SECONDS", 300, type=int, minimum=10)
```

A missing or wrong value does not raise there; it is reported together with every other one when the bot starts.
`Bot(default_data_path="mybot.db")` gives `bot.data_path`, the place of a bot's own sqlite file, which `SLIMM_DB_PATH` can move.

## Background tasks

`@bot.every` runs a function again and again for as long as the bot runs:

```python
@bot.every(WEATHER_POLL_SECONDS, name="weather")
async def look_at_the_weather():
    bot.log.info("looked at the weather")
```

It starts once, not again after a lost connection, and a run that fails is logged and tried again next time.
`fatal=(ServiceAuthError,)` names errors that should stop the bot, `delay_first=True` waits one interval before the first run, and a number returned from the function is a minimum wait before the next one.

`bot.background(coro, name="...")` is for a task that is not a plain repeat.
It keeps hold of the task, which a bare `asyncio.create_task(...)` does not, and an error in it stops the bot, so that whatever runs the bot starts it again.
`on_ready` runs after every reconnect, so a loop started there needs `once=True`, or there are two of them after the first lost connection.

## Buttons, embeds and polls

```python
from slimbots import Button, Embed, rows


@bot.command(help="Ask who is in")
async def rsvp(ctx, question: str):
    await ctx.reply(question, components=rows([Button("I'm in", "rsvp:yes", style="primary"), Button("Not me", "rsvp:no")]))


@bot.button(prefix="rsvp:")
async def on_rsvp(interaction):
    await interaction.reply_ephemeral("got it, only you can see this.")


@bot.command(help="Show a card")
async def card(ctx):
    await ctx.reply(embed=Embed(title="Balance").add_field("chips", "120"))


@bot.command(help="Ask what to play")
async def poll(ctx):
    await ctx.send_poll("what do we play?", ["chess", "go"])
```

`ctx.reply_ephemeral(text)` answers a command so that only its author sees it.
What a bot sends pings nobody unless the bot names them with `mentions=[...]`.
A text over the 4000 characters a message may have is cut; `slimbots.text.pages(text)` splits it instead.

## The Space model

`bot.space` is `members`, `channels`, `roles` as live dicts, refreshed on connect:

```python
from slimbots import Permissions, Role


@bot.command(help="Give someone a role", requires=Permissions.MANAGE_ROLES)
async def promote(ctx, member: Member, role: Role):
    await bot.space.grant_role(member, role)
    await ctx.reply(f"{member.display_name} is {role.name} now.")
```

`requires=` looks at the member who typed the command, never at the bot, which can hold anything a member can.
The server still refuses what the bot itself may not do, and the reply then names the permission it lacks.

## Testing

`slimbots.testing` runs a bot without a server or a token:

```python
from slimbots.testing import FakeAsyncClient, handle_frame, human, wire_bot


def test_ping_answers():
    client = FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/users/u-1", human("u-1", "sam"))
    wire_bot(bot, client)
    message = {"id": "m1", "author_id": "u-1", "channel_id": "c1", "content": "!ping", "seq": 1}
    handle_frame(bot, {"type": "message.created", "channel_id": "c1", "message": message})
    assert client.sent[-1]["content"] == "pong"
```

The everyday routes (`/me`, `/channels`, `/members`, `/roles`, sending) answer out of the box; `client.respond(method, path, response_or_exception)` adds any other.
A call nobody stubbed raises at once, so a forgotten stub fails the test at the call it forgot.

## Where to go deeper

[`docs/getting-started.md`](https://github.com/Slim-m-org/slim-bots/blob/main/docs/getting-started.md) walks from "I want a bot" to "it is running".
[`docs/framework.md`](https://github.com/Slim-m-org/slim-bots/blob/main/docs/framework.md) covers the rest: storing data, calls and screen shares, the Voice Canvas, typed events, other services over the web, menu entries, the log and the health file, and the reasons behind each safeguard.

## Installing an unreleased version

```bash
pip install "slim-m @ git+https://github.com/Slim-m-org/slim-bots.git@main#subdirectory=slimbots"
```

## Licence

PolyForm Noncommercial 1.0.0 - see `LICENSE` in this package, or the [full text](https://polyformproject.org/licenses/noncommercial/1.0.0).
