#!/usr/bin/env python3
"""bot-feeds: follows RSS, Atom, YouTube, Reddit, Mastodon and Forgejo release feeds into channels; see README.md."""

import functools
import sys
import time
import urllib.parse
import uuid

import db
import parse as parsemod
import source
import youtube
from slimbots import ApiError, Bot, Duration, Permissions, style
from slimbots.http import is_forbidden, is_token_revoked
from slimbots.text import escape_mentions, format_duration

POST_NAMESPACE = uuid.UUID("b2f4e1a6-7c35-4d0e-8a19-6f3c9d2e5b47")
MAX_INTERVAL = 7 * 86400
SUMMARY_LIMIT = 300
LIST_BUDGET = 1800

bot = Bot(prefix="!", default_data_path="feeds.db", store_migrate=db.init_db)

MIN_INTERVAL = max(bot.setting("FEEDS_MIN_INTERVAL", 600, type=int), 60)
DEFAULT_INTERVAL = min(max(bot.setting("FEEDS_DEFAULT_INTERVAL", 1800, type=int), MIN_INTERVAL), MAX_INTERVAL)
SLID_IN_MS = 2 * 24 * 3600 * 1000
YOUTUBE_INTERVAL = max(MIN_INTERVAL, min(600, DEFAULT_INTERVAL))
MAX_FEEDS = bot.setting("FEEDS_MAX", 50, type=int)
MAX_POSTS_PER_POLL = max(bot.setting("FEEDS_MAX_POSTS_PER_POLL", 5, type=int), 0)
TICK_SECONDS = bot.setting("FEEDS_TICK_SECONDS", 60, type=int)
ALLOW_PRIVATE = bot.setting("FEEDS_ALLOW_PRIVATE", False, type=bool)

transport = functools.partial(source.web_transport, allow_private=ALLOW_PRIVATE)
resolve = functools.partial(source.resolve, allow_private=ALLOW_PRIVATE)


class PostFailed(Exception):
    """The channel refused a post; already-posted entries stay marked seen, the rest retry next poll."""


def host_of(url):
    return urllib.parse.urlsplit(url).hostname or "unknown host"


def build_embed(entry, source_name):
    return style.card(
        "info", title=entry.title, description=entry.summary[:SUMMARY_LIMIT] or None, footer_text=style.footer(source_name),
        url=entry.link if entry.link.startswith(("http://", "https://")) else None, timestamp=entry.published,
    )


async def post_entry(feed, entry, source_name, ping=""):
    """A video goes as its title and link; anything else as a card, with the escaped title alone as the body."""
    assert bot.client is not None, "post runs only once connected"
    text = youtube.video_text(entry, source_name)
    options = {}
    if text is None:
        text = escape_mentions(entry.title)
        options = style.send_kwargs(build_embed(entry, source_name), f"{text}\n{entry.link}".strip())
    mentions = []
    if ping:
        mentions.append(f"@[{ping}]")
        text = f"{mentions[0]} {text}"
        if "fallback_content" in options:
            options["fallback_content"] = f"{mentions[0]} {options['fallback_content']}"
    try:
        await bot.client.send(
            feed["channel_id"], text, message_id=str(uuid.uuid5(POST_NAMESPACE, f"{feed['id']}|{entry.key}")),
            mentions=mentions, **options,
        )
    except ApiError as err:
        if is_token_revoked(err):
            raise
        raise PostFailed(f"could not post (http {err.status})") from err


def oldest_first(entries):
    if all(e.published is not None for e in entries):
        return sorted(entries, key=lambda e: e.published)
    return list(reversed(entries))


def slid_in(entry, posted):
    """YouTube lists only the latest 15, so a deleted video lets an old one back into the list; that is no upload."""
    return entry.published is not None and any(p.published is not None and p.published - entry.published > SLID_IN_MS for p in posted)


async def deliver(feed, parsed, first):
    """Posts what is new and matches the filter; everything unseen is marked seen so overflow and filtered items never come back."""
    seen = await bot.store.run(db.seen_keys, feed["id"])
    fresh = oldest_first([e for e in parsed.entries if e.key not in seen])
    posted = [e for e in parsed.entries if e.key in seen] if youtube.is_feed(feed["url"]) else []
    wanted = [e for e in fresh if not slid_in(e, posted) and db.keyword_match(feed["keywords"], e.title, e.summary)]
    limit = 1 if first else MAX_POSTS_PER_POLL
    name = parsed.title or host_of(feed["url"])
    for index, entry in enumerate(wanted[max(len(wanted) - limit, 0):]):
        await post_entry(feed, entry, name, feed["ping"] if index == 0 else "")
        await bot.store.run(db.mark_seen, feed["id"], [entry.key])
    await bot.store.run(db.mark_seen, feed["id"], [e.key for e in fresh])
    if first:
        await bot.store.run(db.first_post_done, feed["id"])


async def poll_feed(feed, first=False):
    """One fetch and delivery for one feed; returns an error string or None, and never raises except a revoked token."""
    result = await source.fetch(feed["url"], feed["etag"], feed["last_modified"], transport)
    if result.status == "error":
        await bot.store.run(db.record_failure, feed["id"], result.detail, feed["interval"])
        return result.detail
    if result.status == "ok":
        try:
            await deliver(feed, result.parsed, first or bool(feed["first_due"]))
        except PostFailed as err:
            await bot.store.run(db.record_failure, feed["id"], str(err), feed["interval"])
            return str(err)
    await bot.store.run(db.record_success, feed["id"], result.etag or feed["etag"], result.last_modified or feed["last_modified"], feed["interval"])
    return None


@bot.event
async def on_channel_deleted(event):
    await bot.store.run(db.remove_channel_feeds, event.channel_id)


@bot.every(lambda: TICK_SECONDS, name="feeds-poll")
async def poll_due():
    for feed in await bot.store.run(db.due_feeds, int(time.time())):
        try:
            await poll_feed(feed)
        except ApiError as err:
            if is_token_revoked(err):
                print("slimm bot token rejected - exiting", file=sys.stderr)
                raise
            await note_unexpected(feed, err)
        except Exception as err:
            await note_unexpected(feed, err)


async def note_unexpected(feed, err):
    print(f"feed {feed['id']} failed: {type(err).__name__}, retrying later", file=sys.stderr)
    await bot.store.run(db.record_failure, feed["id"], f"internal error ({type(err).__name__})", feed["interval"])


MANAGE_DENIED = "only someone with Manage Server can change feeds."


@bot.group(name="feed", help="`add <url> [keywords]`, `list [all]`, `remove <id>`, `filter <id> <keywords|off>`, `interval <id> <duration>`, `ping <id> <role|off>`")
async def feed_group(ctx, rest: str = ""):
    p = bot.prefix
    await ctx.reply(style.usage_text(f"{p}feed add <url>", f"{p}feed list [all]", f"{p}feed remove <id>", f"{p}feed filter <id> <keywords|off>", f"{p}feed interval <id> <10m|2h|1d>", f"{p}feed ping <id> <role|off>"))


@feed_group.command(name="add", help="Follow a feed or a YouTube channel here", usage="<url|@youtube-name> [keywords]", requires=Permissions.MANAGE_SERVER, requires_message=MANAGE_DENIED)
async def feed_add(ctx, url: str, keywords: str = ""):
    try:
        feed_url = await resolve(url)
    except source.SourceError as err:
        await ctx.reply(str(err))
        return
    if len(await bot.store.run(db.list_feeds)) >= MAX_FEEDS:
        await ctx.reply(f"this bot follows at most {MAX_FEEDS} feeds; remove one first.")
        return
    result = await source.fetch(feed_url, None, None, transport)
    if result.status != "ok":
        await ctx.reply(f"could not read that feed: {result.detail}")
        return
    name = result.parsed.title or host_of(feed_url)
    interval = YOUTUBE_INTERVAL if youtube.is_feed(feed_url) else DEFAULT_INTERVAL
    feed_id = await bot.store.run(db.add_feed, ctx.channel_id, feed_url, name, keywords.strip(), interval, ctx.author.id)
    if feed_id is None:
        await ctx.reply("this channel already follows that feed.")
        return
    feed = await bot.store.run(db.get_feed, feed_id)
    problem = await finish_add(feed, result)
    tail = f" Posting the latest item failed ({problem}); it retries on the next poll." if problem else ""
    await ctx.reply(f"following **{escape_mentions(name)}** here as feed `{feed_id}`, checked every {format_duration(interval, 'interval')}. Only the latest item is posted now, then new ones as they appear.{tail}")


async def finish_add(feed, result):
    try:
        await deliver(feed, result.parsed, True)
    except PostFailed as err:
        await bot.store.run(db.record_failure, feed["id"], str(err), feed["interval"])
        return str(err)
    await bot.store.run(db.record_success, feed["id"], result.etag, result.last_modified, feed["interval"])
    return None


def describe(feed):
    bits = [f"`{feed['id']}` {escape_mentions(feed['name'])}", f"{host_of(feed['url'])}", bot.space.channel_label(feed["channel_id"], "unknown channel") if bot.space else "unknown channel", f"every {format_duration(feed['interval'], 'interval')}"]
    if feed["keywords"]:
        bits.append(f"filter: {feed['keywords']}")
    if feed["ping"]:
        bits.append(f"pings {escape_mentions(feed['ping'])}")
    if feed["failures"] >= db.FAILING_AFTER:
        bits.append(f"FAILING since {feed['failures']} checks: {feed['last_error']}")
    elif feed["failures"]:
        bits.append(f"last check failed: {feed['last_error']}")
    return " - ".join(bits)


def list_text(feeds, empty):
    if not feeds:
        return empty
    lines, used = [], 0
    for index, feed in enumerate(feeds):
        line = describe(feed)
        if used + len(line) > LIST_BUDGET:
            lines.append(f"and {len(feeds) - index} more")
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


@feed_group.command(name="list", help="Show this channel's feeds, or `all` of them privately (Manage Server)", usage="[here|all]", choices={"scope": ("here", "all")})
async def feed_list(ctx, scope: str = "here"):
    feeds = await bot.store.run(db.list_feeds)
    if scope == "all":
        if not ctx.author.has_permission(Permissions.MANAGE_SERVER):
            await ctx.reply_ephemeral("only someone with Manage Server can list every channel's feeds.")
            return
        await ctx.reply_ephemeral(list_text(feeds, f"no feeds yet - try `{bot.prefix}feed add <url>`."))
        return
    here = [feed for feed in feeds if feed["channel_id"] == ctx.channel_id]
    await ctx.reply(list_text(here, f"no feeds yet in this channel - try `{bot.prefix}feed add <url>`."))


@feed_group.command(name="remove", help="Stop following a feed", usage="<id>", requires=Permissions.MANAGE_SERVER, requires_message=MANAGE_DENIED)
async def feed_remove(ctx, feed_id: int):
    removed = await bot.store.run(db.remove_feed, feed_id)
    await ctx.reply(f"removed feed `{feed_id}`." if removed else f"no feed `{feed_id}`.")


@feed_group.command(name="filter", help="Only post items matching a keyword; `-word` excludes, `off` clears", usage="<id> <keywords|off>", requires=Permissions.MANAGE_SERVER, requires_message=MANAGE_DENIED)
async def feed_filter(ctx, feed_id: int, keywords: str):
    value = "" if keywords.strip().lower() == "off" else keywords.strip()
    if not await bot.store.run(db.set_field, feed_id, "keywords", value):
        await ctx.reply(f"no feed `{feed_id}`.")
        return
    await ctx.reply(f"feed `{feed_id}` filter: {value}." if value else f"feed `{feed_id}` filter cleared.")


@feed_group.command(name="interval", help="How often to check a feed", usage="<id> <duration>", requires=Permissions.MANAGE_SERVER, requires_message=MANAGE_DENIED)
async def feed_interval(ctx, feed_id: int, duration: Duration):
    seconds = int(duration)
    if not MIN_INTERVAL <= seconds <= MAX_INTERVAL:
        await ctx.reply(f"pick between {format_duration(MIN_INTERVAL, 'interval')} and {format_duration(MAX_INTERVAL, 'interval')}.")
        return
    if not await bot.store.run(db.set_interval, feed_id, seconds):
        await ctx.reply(f"no feed `{feed_id}`.")
        return
    await ctx.reply(f"feed `{feed_id}` is checked every {format_duration(seconds, 'interval')}.")


async def readable_roles():
    """Every role as the server lists it, or None when this bot may not read them."""
    assert bot.client is not None
    try:
        return await bot.client.list_roles()
    except ApiError as err:
        if not is_forbidden(err):
            raise
        return None


@feed_group.command(name="ping", help="Mention one role when a feed posts something new", usage="<id> <role|off>", requires=Permissions.MANAGE_SERVER, requires_message=MANAGE_DENIED)
async def feed_ping(ctx, feed_id: int, role: str):
    feed = await bot.store.run(db.get_feed, feed_id)
    if feed is None:
        await ctx.reply(f"no feed `{feed_id}`.")
        return
    name = role.strip().removeprefix("@").removeprefix("[").removesuffix("]").strip()
    if name.lower() == "off":
        await bot.store.run(db.set_field, feed_id, "ping", "")
        await ctx.reply(f"feed `{feed_id}` pings no one.")
        return
    if not name or name.lower() in ("everyone", "here") or "]" in name or "\n" in name:
        await ctx.reply("name one role, or `off`; a feed never pings everyone.")
        return
    name, note = await pingable_role(ctx, feed["channel_id"], name)
    if name is None:
        await ctx.reply(note)
        return
    await bot.store.run(db.set_field, feed_id, "ping", name)
    await ctx.reply(f"feed `{feed_id}` pings {escape_mentions(name)} when something new appears.{note}")


async def pingable_role(ctx, channel_id, name):
    """(role name, note to add) when the author may make a feed mention `name`, else (None, why not)."""
    mass = await ctx.author_can(Permissions.MENTION_EVERYONE, channel_id=channel_id)
    roles = await readable_roles()
    if roles is None:
        if not mass:
            return None, "I cannot read the role list, so only someone with Mention Everyone can set a ping."
        return name, " It only notifies if the role is mentionable or I hold Mention Everyone."
    found = next((r for r in roles if r["name"].lower() == name.lower() and not r.get("is_everyone")), None)
    if found is None:
        return None, f"no role called {escape_mentions(name)}."
    if found.get("mentionable"):
        return found["name"], ""
    if not mass:
        return None, f"you cannot mention {escape_mentions(found['name'])} yourself: it is not mentionable."
    return found["name"], " That role is not mentionable, so I need Mention Everyone for it to notify."


if __name__ == "__main__":
    bot.run_cli()
