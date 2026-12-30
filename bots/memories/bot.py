#!/usr/bin/env python3
"""bot-memories: `!onthisday` quotes a public message from months or years ago, `!recap` is a monthly "wrapped"; see README.md."""

import asyncio
from datetime import datetime, timezone

import history
from slimbots import Bot, delivery_id
from slimbots.text import escape_mentions

bot = Bot(prefix="!", default_data_path="memories.db")

POST_CHANNEL = bot.setting("MEMORIES_CHANNEL")
POST_HOUR = bot.setting("MEMORIES_HOUR", 15, type=int, minimum=0, maximum=23)
MONTHLY = bot.setting("MEMORIES_MONTHLY", False, type=bool)
AGES = [a for a in map(history.parse_age, bot.setting("MEMORIES_AGES", "1y,6m,3m,1m", type=list)) if a]
EXTRA_PUBLIC = bot.setting("MEMORIES_CHANNELS", [], type=list)
QUOTE_PAGES = bot.setting("MEMORIES_QUOTE_PAGES", 40, type=int)
RECAP_PAGES = bot.setting("MEMORIES_RECAP_PAGES", 150, type=int)

MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")


CHAT_KINDS = ("text", "canvas")
# A recap can read thousands of messages, so one runs at a time.
recapping = asyncio.Lock()
# What a post the channel did not take will say, by its key, so the history is not read again every round.
waiting = {}


def listed(channel):
    """MEMORIES_CHANNELS names a channel by id outright, or by name only when the server does not call it restricted."""
    return channel.id in EXTRA_PUBLIC or (channel.name in EXTRA_PUBLIC and channel.restricted is not True)


def public_channels():
    """Text channels everyone can read; a channel the server does not call public is skipped unless listed in MEMORIES_CHANNELS."""
    return [c for c in bot.space.channels.values() if c.kind in CHAT_KINDS and (c.restricted is False or listed(c))]


def channel_list_warnings():
    """A line per MEMORIES_CHANNELS name that matches several channels or a restricted one, which a name never unlocks."""
    chat_channels = [c for c in bot.space.channels.values() if c.kind in CHAT_KINDS]
    ids = {c.id for c in chat_channels}
    warnings = []
    for entry in EXTRA_PUBLIC:
        named = [c for c in chat_channels if c.name == entry]
        if entry in ids or not named:
            continue
        if len(named) > 1:
            warnings.append(f"MEMORIES_CHANNELS name {entry!r} matches {len(named)} channels; list ids to pick one")
        if any(c.restricted is True for c in named):
            warnings.append(f"MEMORIES_CHANNELS name {entry!r} matches a restricted channel, which is skipped; list its id to include it")
    return warnings


def age_label(months):
    years, rest = divmod(months, 12)
    if rest == 0:
        return "1 year" if years == 1 else f"{years} years"
    return "1 month" if months == 1 else f"{months} months"


async def from_people(messages):
    """The messages a person wrote: what bots and webhooks posted is neither quoted nor counted."""
    authors = {m["author_id"] for m in messages if m.get("author_id")}
    automated = {author for author in authors if await bot.authors.is_automated(author)}
    return [m for m in messages if m.get("author_id") not in automated]


def quote_block(text):
    return "\n".join("> " + escape_mentions(line) for line in text.splitlines() if line.strip())


async def find_memory(today):
    """((age in months, channel name, message) for the first age that has a quotable message, else None), and whether a busy channel was only partly read."""
    channels = public_channels()
    cut_short = False
    for months in AGES:
        start_ms, end_ms = history.day_window_ms(history.months_before(today, months))
        candidates = []
        for channel in channels:
            window = await history.fetch_window(bot.client, channel.id, start_ms, end_ms, QUOTE_PAGES)
            cut_short = cut_short or window.truncated
            usable = [m for m in window.messages if history.quotable(m, bot.me_id, bot.prefix)]
            candidates.extend({**m, "_channel": channel.name} for m in await from_people(usable))
        chosen = history.pick(candidates, f"{today.isoformat()}:{months}")
        if chosen:
            return (months, chosen["_channel"], chosen), cut_short
    return None, cut_short


def memory_text(found):
    months, channel, message = found
    return f"On this day {age_label(months)} ago, in #{channel}:\n{quote_block(message['content'])}"


NOTHING_TEXT = "I could not find a quotable message from that date in the public channels."
CUT_SHORT_TEXT = " Some channels had more messages on those days than I read, so I may have missed one."


def nothing_text(cut_short):
    return NOTHING_TEXT + (CUT_SHORT_TEXT if cut_short else "")


async def recap_text(year, month):
    start_ms, end_ms = history.month_bounds(year, month)
    async with recapping:
        windows = {c.name: await history.fetch_window(bot.client, c.id, start_ms, end_ms, RECAP_PAGES) for c in public_channels()}
        stats = history.summarise({name: await from_people(window.messages) for name, window in windows.items()})
    title = f"{MONTH_NAMES[month - 1]} {year}"
    if not stats["total"]:
        return f"{title}: nothing was said in the public channels."
    lines = [f"{title} in the public channels", f"- {stats['total']} messages"]
    lines.append(f"- busiest channel: #{stats['busiest']} ({stats['busiest_count']})")
    if stats["busy_day"]:
        lines.append(f"- busiest day: {stats['busy_day'][0]:%B} {stats['busy_day'][0].day} ({stats['busy_day'][1]} messages)")
    if stats["emoji"]:
        lines.append("- most used reactions: " + " ".join(f"{e} x{n}" for e, n in stats["emoji"]))
    if stats["best"]:
        count, channel, message = stats["best"]
        text = (message.get("content") or "").strip()
        if text:
            lines.append(f"- most reacted message ({count} reactions, #{channel}):\n{quote_block(text[:history.MAX_QUOTE])}")
    cut_short = [f"#{name}" for name, window in windows.items() if window.truncated]
    if cut_short:
        lines.append(f"- partial: {', '.join(cut_short)} had more messages than I read, so these numbers undercount.")
    return "\n".join(lines)


def previous_month(today):
    return (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)


def parse_month(text, today):
    if not text:
        return previous_month(today)
    year_text, _, month_text = text.partition("-")
    if year_text.isdigit() and month_text.isdigit() and len(year_text) == 4 and 1 <= int(month_text) <= 12:
        return int(year_text), int(month_text)
    return None


@bot.command(name="onthisday", help="Quote a public message from months or years ago on this date", cooldown=30, cooldown_bucket="deployment")
async def onthisday(ctx):
    async with ctx.typing():
        found, cut_short = await find_memory(datetime.now(timezone.utc).date())
    if found:
        await ctx.reply(memory_text(found), repost_of_author_id=found[2]["author_id"])
    else:
        await ctx.reply(nothing_text(cut_short))


@bot.command(name="recap", help="A month in the public channels, with no ranking of people: defaults to last month", usage="[YYYY-MM]", cooldown=20, cooldown_bucket="deployment")
async def recap(ctx, month: str = ""):
    today = datetime.now(timezone.utc).date()
    picked = parse_month(month.strip(), today)
    if picked is None or (picked[0], picked[1]) > (today.year, today.month):
        ctx.command.reset_cooldown(ctx)
        await ctx.reply_ephemeral(f"give a past month like `{bot.prefix}recap {previous_month(today)[0]}-{previous_month(today)[1]:02d}`.", public_fallback=True)
        return
    async with ctx.typing():
        text = await recap_text(*picked)
    await ctx.reply(text)


async def post_once(kv, key, text_for):
    """Posts to the configured channel at most once per `key`, even when nothing was found; `text_for` returns the text, or the text and the member it quotes.
    A post the server did not take stays open for the next round, under the same message id."""
    if await kv.get(key):
        return
    if key not in waiting:
        waiting[key] = await text_for()
    text = waiting[key]
    text, quoted = text if isinstance(text, tuple) else (text, None)
    message_id = delivery_id(f"slimm-memories:{POST_CHANNEL}:{key}")
    options = {"repost_of_author_id": quoted} if quoted else {}
    if not text or await bot.client.deliver(POST_CHANNEL, text, message_id=message_id, **options):
        await kv.set(key, "1")
        waiting.pop(key, None)


@bot.every(300, name="memories", on="ready", enabled=lambda: bool(POST_CHANNEL))
async def daily():
    now = datetime.now(timezone.utc)
    if now.hour < POST_HOUR:
        return
    kv = await (await bot.open_store()).kv("posted")
    today = now.date()

    async def memory():
        found, _ = await find_memory(today)
        return (memory_text(found), found[2]["author_id"]) if found else ""

    await post_once(kv, f"day:{today.isoformat()}", memory)
    if MONTHLY and today.day == 1:
        year, month = previous_month(today)
        await post_once(kv, f"month:{year}-{month}", lambda: recap_text(year, month))


@bot.event
async def on_message_deleted(event):
    """A text that waits may quote the message, so it is put together again."""
    waiting.clear()


@bot.event
async def on_connect():
    waiting.clear()
    for warning in channel_list_warnings():
        bot.log.warning(warning)


if __name__ == "__main__":
    bot.run_cli()
