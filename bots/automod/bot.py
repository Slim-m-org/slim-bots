#!/usr/bin/env python3
"""bot-automod: moderator-written rules (flood, links, words, mention spam) that act and log; see README.md."""

import contextlib
import sqlite3
import time
import uuid
from collections import defaultdict, deque

from slimbots import ApiError, Bot, Member, Permissions, style
from slimbots.http import is_not_found
from slimbots.server_reading import mentions_read
from slimbots.text import escape_mentions

from link_rules import host_of, link_domains
from word_rules import find_word, words_of

def init_db(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS actions (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, rule TEXT NOT NULL)")
    conn.commit()


bot = Bot(prefix="!", default_data_path="automod.db", store_migrate=init_db)

FLOOD_MESSAGES = bot.setting("AUTOMOD_FLOOD_MESSAGES", 0, type=int)
FLOOD_SECONDS = bot.setting("AUTOMOD_FLOOD_SECONDS", 10, type=int)
FLOOD_TIMEOUT = bot.setting("AUTOMOD_FLOOD_TIMEOUT", 300, type=int)
MENTION_LIMIT = bot.setting("AUTOMOD_MENTION_LIMIT", 0, type=int)
MENTION_TIMEOUT = bot.setting("AUTOMOD_MENTION_TIMEOUT", 300, type=int)
LINK_POLICY = bot.setting("AUTOMOD_LINK_POLICY", "off").lower()
LINK_DOMAINS = bot.setting("AUTOMOD_LINK_DOMAINS", [], type=list)
NEW_MEMBER_HOURS = bot.setting("AUTOMOD_NEW_MEMBER_LINK_HOURS", 0, type=int)
WORDS = [w.lower() for w in bot.setting("AUTOMOD_WORDS", [], type=list)]
WORD_CHANNELS = [c.lower() for c in bot.setting("AUTOMOD_WORD_CHANNELS", [], type=list)]
LOG_CHANNEL = bot.setting("AUTOMOD_LOG_CHANNEL", "")

EXEMPT_PERMISSIONS = Permissions.MANAGE_MESSAGES
LONGEST_TIMEOUT = 28 * 86400
# A backlog message older than this is history people have long read, so it is left alone.
CATCH_UP_SECONDS = 86400

# user_id -> send times inside the flood window; memory only, a restart forgives everyone.
_recent = defaultdict(deque)
_log_channel_id = None
# user_id -> (read at, exempt) from the permissions route, used only while the bot cannot read the role table.
_exempt_cache = {}
EXEMPT_CACHE_SECONDS = 60
# Ids of the latest messages checked as they arrived, so a replay of one is not judged twice.
_checked_live = deque(maxlen=500)
# channel id -> the name of the channel a thread hangs off, "" for anything that is no thread.
_thread_parents = {}


def listed_host(entry):
    """The host an entry of the domain list means, however it was written; "" when it names none."""
    host = host_of(entry).removeprefix("*.")
    return "" if "*" in host or " " in host else host


def domain_listed(host, listed):
    return any((d := listed_host(entry)) and (host == d or host.endswith("." + d)) for entry in listed)


def mention_count(text):
    return len({at for at, _ in mentions_read(text)})


def word_channels():
    """The names in `AUTOMOD_WORD_CHANNELS`; `#chat` and `category/chat` both mean `chat`."""
    return [entry.rsplit("/", 1)[-1].lstrip("#") for entry in WORD_CHANNELS]


def settings_problem():
    """Why a setting would leave a rule off or wrong, or None; checked at start so it is never silent."""
    if LINK_POLICY not in ("off", "allow", "deny"):
        return f"AUTOMOD_LINK_POLICY must be off, allow or deny, not {LINK_POLICY!r}"
    if LINK_POLICY == "deny" and not LINK_DOMAINS:
        return "AUTOMOD_LINK_POLICY is deny, so AUTOMOD_LINK_DOMAINS must name what to block"
    if bad := [d for d in LINK_DOMAINS if not listed_host(d)]:
        return f"AUTOMOD_LINK_DOMAINS has entries that are not domains: {', '.join(bad)}"
    if FLOOD_MESSAGES > 0 and FLOOD_SECONDS < 1:
        return "AUTOMOD_FLOOD_SECONDS must be at least 1"
    counts = {"AUTOMOD_FLOOD_MESSAGES": FLOOD_MESSAGES, "AUTOMOD_MENTION_LIMIT": MENTION_LIMIT, "AUTOMOD_NEW_MEMBER_LINK_HOURS": NEW_MEMBER_HOURS}
    if negative := [name for name, value in counts.items() if value < 0]:
        return f"{', '.join(negative)} cannot be below 0"
    timeouts = {"AUTOMOD_FLOOD_TIMEOUT": FLOOD_TIMEOUT, "AUTOMOD_MENTION_TIMEOUT": MENTION_TIMEOUT}
    if wrong := [name for name, value in timeouts.items() if not 0 <= value <= LONGEST_TIMEOUT]:
        return f"{', '.join(wrong)} must be between 0 and {LONGEST_TIMEOUT} seconds"
    if unmatchable := [word for word in WORDS if not words_of(word).strip()]:
        return f"AUTOMOD_WORDS has entries with no letters, digits or emoji: {', '.join(unmatchable)}"
    return None


def blocked_link(host):
    if LINK_POLICY == "deny":
        return domain_listed(host, LINK_DOMAINS)
    if LINK_POLICY == "allow":
        return not domain_listed(host, LINK_DOMAINS)
    return False


def flood_tripped(user_id, now):
    if FLOOD_MESSAGES <= 0:
        return False
    times = _recent[user_id]
    times.append(now)
    while times and now - times[0] > FLOOD_SECONDS:
        times.popleft()
    return len(times) > FLOOD_MESSAGES


def is_new_member(member, now):
    """Whether the server says `member` joined less than `NEW_MEMBER_HOURS` ago; a restart does not change that."""
    joined_ms = member.joined_at
    return NEW_MEMBER_HOURS > 0 and joined_ms is not None and now - joined_ms / 1000 < NEW_MEMBER_HOURS * 3600


def verdict(message, member, channel_name, now):
    """`(rule, reason, timeout_seconds)` for the first rule a new message breaks, or None; checked cheapest first."""
    user_id = message["author_id"]
    if flood_tripped(user_id, now):
        _recent[user_id].clear()
        return "flood", f"more than {FLOOD_MESSAGES} messages in {FLOOD_SECONDS}s", FLOOD_TIMEOUT
    return content_verdict(message.get("content") or "", member, channel_name, now)


def content_verdict(text, member, channel_name, now):
    """The rules that read the text, so an edit is held to them too; flood counts sends, not edits."""
    if MENTION_LIMIT > 0 and mention_count(text) > MENTION_LIMIT:
        return "mention-spam", f"more than {MENTION_LIMIT} mentions in one message", MENTION_TIMEOUT
    hosts = link_domains(text)
    if hosts and is_new_member(member, now):
        return "new-member-link", f"a link within {NEW_MEMBER_HOURS}h of joining", None
    bad = next((h for h in hosts if blocked_link(h)), None)
    if bad:
        return "link", f"{bad} is not allowed by the {LINK_POLICY} list", None
    word = find_word(text, WORDS) if not WORD_CHANNELS or channel_name in word_channels() else None
    if word:
        return "word", "a listed word", None
    return None


def _log_action(conn, rule):
    conn.execute("INSERT INTO actions (ts, rule) VALUES (?, ?)", (int(time.time()), rule))
    conn.commit()


async def write_modlog(text, *members):
    """Posts to `AUTOMOD_LOG_CHANNEL` when set; a bad path is reported on stdout once per call, never fatal."""
    global _log_channel_id
    if not LOG_CHANNEL:
        return
    mentions = [member.mention() for member in members]
    message_id = str(uuid.uuid4())
    for _ in range(2):
        if _log_channel_id is None:
            _log_channel_id = await bot.space.find_channel_by_path(LOG_CHANNEL)
        if _log_channel_id is None:
            print(f"no log channel: nothing matches AUTOMOD_LOG_CHANNEL={LOG_CHANNEL!r}", flush=True)
            return
        try:
            await bot.client.send(_log_channel_id, text, message_id=message_id, mentions=mentions)
            return
        except ApiError as err:
            if not is_not_found(err):
                raise
            # Deleted, perhaps made again under the same name: look it up once more.
            _log_channel_id = None


def _describe(member, channel_name, rule, reason, outcomes):
    where = f" in #{channel_name}" if channel_name else ""
    done = [label for label, status in outcomes if status is None] or ["no action taken"]
    text = f"automod [{rule}] {member.mention()}{where}: {reason} - {', '.join(done)}"
    failed = [f"{label} refused ({status})" for label, status in outcomes if status is not None]
    if failed:
        text += f". could not: {', '.join(failed)} - the bot needs MANAGE_MESSAGES and KICK_MEMBERS"
    return text + f". undo a timeout with `{bot.prefix}automod lift {member.mention()}`"


async def _attempt(label, call):
    """`(label, None)` when the call went through, `(label, http_status)` when the server refused it."""
    try:
        await call
    except ApiError as err:
        return label, err.status
    return label, None


async def enforce(message, member, channel_name, rule, reason, timeout_seconds):
    """Deletes the message, times the member out when the rule asks, and logs what actually happened."""
    outcomes = [await _attempt("message deleted", bot.client.delete_message(message["channel_id"], message["id"]))]
    if timeout_seconds:
        timeout_call = bot.client.time_out_member(member.id, timeout_seconds, reason=f"automod: {rule}")
        outcomes.append(await _attempt(f"timed out {timeout_seconds}s", timeout_call))
    elif outcomes[0][1] is None:
        with contextlib.suppress(ApiError):
            await bot.client.send(
                message["channel_id"], f"{member.mention()}, that message was removed by automod ({rule}).",
                message_id=str(uuid.uuid4()), mentions=[member.mention()],
            )
    await bot.store.run(_log_action, rule)
    await write_modlog(_describe(member, channel_name, rule, reason, outcomes), member)


async def is_exempt(member, now):
    """Whether `member` holds Manage Messages; without the role table that is read from the permissions route, cached briefly."""
    if bot.space.roles_readable is not False:
        return member.has_permission(EXEMPT_PERMISSIONS)
    cached = _exempt_cache.get(member.id)
    if cached is not None and now - cached[0] < EXEMPT_CACHE_SECONDS:
        return cached[1]
    try:
        read = await bot.space.refresh_permissions(member)
    except ApiError:
        read = False
    if not read:
        return cached[1] if cached is not None else member.has_permission(EXEMPT_PERMISSIONS)
    exempt = member.has_permission(EXEMPT_PERMISSIONS)
    _exempt_cache[member.id] = (now, exempt)
    return exempt


@bot.event
async def on_member_role_changed(frame):
    _exempt_cache.pop(frame.get("user_id"), None)


@bot.event
async def on_role_changed(_frame):
    _exempt_cache.clear()


async def _subject(message):
    """`(member, channel_name)` when the rules apply to this message's author, else None."""
    author_id = message.get("author_id")
    if not author_id or author_id == bot.me_id or not message.get("id"):
        return None
    if await bot.authors.is_automated(author_id):
        return None
    member = await bot.space.find_member(author_id)
    if member is None or await is_exempt(member, time.monotonic()):
        return None
    return member, await _channel_name(message.get("channel_id"))


async def _channel_name(channel_id):
    """The channel's name in lower case; a thread goes by the channel it hangs off."""
    channel = bot.space.channels.get(channel_id)
    if channel is not None and not channel.is_thread:
        return channel.name.lower()
    if channel_id not in _thread_parents:
        try:
            parent = await bot.client.call("GET", f"/channels/{channel_id}/thread-parent")
        except ApiError:
            return ""
        _thread_parents[channel_id] = (parent.get("parent_channel_name") or "").lower()
    return _thread_parents[channel_id]


@bot.event
async def on_raw_message(message):
    _checked_live.append(message.get("id"))
    subject = await _subject(message)
    found = subject and verdict(message, *subject, time.time())
    if found:
        await enforce(message, *subject, *found)


@bot.event
async def on_message_edited(event):
    message = event.message
    subject = await _subject(message)
    found = subject and content_verdict(message.get("content") or "", *subject, time.time())
    if found:
        await enforce(message, *subject, *found)


@bot.event
async def on_message(message):
    """Holds what was posted while the bot was away to the content rules; it removes, and times nobody out after the fact."""
    if not bot.is_replay(message) or message.get("id") in _checked_live:
        return
    posted_at = (message.get("created_at") or 0) / 1000
    if time.time() - posted_at > CATCH_UP_SECONDS:
        return
    subject = await _subject(message)
    found = subject and content_verdict(message.get("content") or "", *subject, posted_at)
    if found:
        rule, reason, _timeout = found
        await enforce(message, *subject, rule, f"{reason}, posted while I was away", None)


def _count_actions(conn):
    return conn.execute("SELECT rule, COUNT(*) FROM actions GROUP BY rule ORDER BY rule").fetchall()


def rules_summary():
    lines = []
    if FLOOD_MESSAGES > 0:
        lines.append(f"- flood: more than {FLOOD_MESSAGES} messages in {FLOOD_SECONDS}s, timeout {FLOOD_TIMEOUT}s")
    if MENTION_LIMIT > 0:
        lines.append(f"- mention spam: more than {MENTION_LIMIT} mentions, timeout {MENTION_TIMEOUT}s")
    if LINK_POLICY in ("allow", "deny"):
        lines.append(f"- links: {LINK_POLICY} list of {len(LINK_DOMAINS)} domain(s)")
    if NEW_MEMBER_HOURS > 0:
        lines.append(f"- links from members who joined in the last {NEW_MEMBER_HOURS}h")
    if WORDS:
        scope = f" in {', '.join(word_channels())}" if WORD_CHANNELS else ""
        lines.append(f"- words: {len(WORDS)} listed{scope}")
        lines.extend(f"- there is no channel called {name}, so the word list does nothing there" for name in unknown_word_channels())
    return lines


def unknown_word_channels():
    known = {channel.name.lower() for channel in bot.space.channels.values()}
    return [name for name in word_channels() if name not in known]


@bot.event
async def on_ready():
    if WORDS and (unknown := unknown_word_channels()):
        print(f"AUTOMOD_WORD_CHANNELS: no channel called {', '.join(unknown)}", flush=True)


async def lift_refusal(invoker, target):
    """Why the role ladder keeps `invoker` from lifting `target`'s timeout, read fresh from the server; None when it does not."""
    reach = await bot.space.ladder_reach(invoker, target)
    name = escape_mentions(target.display_name)
    if reach is None:
        return f"I cannot read where {name} stands on the role ladder to check you may lift their timeout."
    return None if reach else f"{name} ranks at or above you; ask someone who outranks them to lift it."


@bot.command(name="automod", help="Show the rules that are on, what they did, or lift a timeout", usage="<rules|stats|lift @member>", choices={"sub": ("rules", "stats", "lift")})
async def automod_cmd(ctx, sub: str, member: Member = None):
    sub = sub.lower()
    if sub == "rules":
        lines = rules_summary()
        await ctx.reply("\n".join(["active rules:", *lines]) if lines else "no rules are on; every one is off by default.")
    elif sub == "stats":
        rows = await bot.store.run(_count_actions)
        await ctx.reply("\n".join(f"- {rule}: {count}" for rule, count in rows) if rows else "nothing has fired yet.")
    elif sub == "lift" and member is not None:
        if not ctx.author.has_permission(Permissions.KICK_MEMBERS):
            await ctx.reply("only someone with Kick Members can lift a timeout.")
            return
        refusal = await lift_refusal(ctx.author, member)
        if refusal:
            await ctx.reply(refusal)
            return
        await bot.client.lift_member_timeout(member.id)
        await ctx.reply(f"{member.mention()} can speak again.", mentions=[member.mention()])
        await write_modlog(f"automod: {ctx.author.mention()} lifted {member.mention()}'s timeout", ctx.author, member)
    else:
        p = bot.prefix
        await ctx.reply(style.usage_text(f"{p}automod lift @member"))


if __name__ == "__main__":
    bot.run_cli(check=settings_problem)
