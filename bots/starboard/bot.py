#!/usr/bin/env python3
"""bot-starboard: reposts well-reacted messages to a highlights channel and posts a weekly digest; see README.md."""

import asyncio
import contextlib
import time
import urllib.parse
import uuid

from slimbots import Bot, KeyValueTable
from slimbots.http import ApiError, is_not_found
from slimbots.lifecycle import guard_dispatch
from slimbots.migrations import ensure_columns
from slimbots.text import clip, escape_mentions, one_line


META = KeyValueTable("meta")


def init_db(conn):
    """Keeps ids, counts and times only: a message's text is read from the server when it is needed."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS starred (
            message_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            author_id TEXT NOT NULL,
            content TEXT NOT NULL DEFAULT '',
            attachments INTEGER NOT NULL DEFAULT 0,
            highlight_id TEXT NOT NULL,
            count INTEGER NOT NULL,
            starred_at INTEGER NOT NULL
        );
        """
    )
    META.create(conn)
    conn.commit()
    ensure_columns(conn, "starred", {
        "attachment_ids": "TEXT NOT NULL DEFAULT ''", "pending_delete": "INTEGER NOT NULL DEFAULT 0",
        "edited_at": "INTEGER", "digest_id": "TEXT NOT NULL DEFAULT ''", "digest_line": "INTEGER NOT NULL DEFAULT 0",
    })
    _erase_stored_text(conn)


def _erase_stored_text(conn):
    """Earlier versions cached message text; it is dropped, and the file rewritten so no copy stays in free pages."""
    cached = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'seen'").fetchone()
    quoted = conn.execute("SELECT 1 FROM starred WHERE content != '' LIMIT 1").fetchone()
    if not cached and not quoted:
        return
    conn.execute("DROP TABLE IF EXISTS seen")
    conn.execute("UPDATE starred SET content = ''")
    conn.commit()
    conn.execute("VACUUM")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


bot = Bot(prefix="!", require_channels=True, default_data_path="starboard.db", store_migrate=init_db, ordered_events=True)

STARBOARD_CHANNEL = bot.setting("STARBOARD_CHANNEL", required=True)
EMOJI = bot.setting("STARBOARD_EMOJI", "\u2b50")
THRESHOLD = bot.setting("STARBOARD_THRESHOLD", 3, type=int)
DIGEST_DAYS = bot.setting("STARBOARD_DIGEST_DAYS", 7, type=int)
DIGEST_TOP = bot.setting("STARBOARD_DIGEST_TOP", 5, type=int)
LINK_TEMPLATE = bot.setting("STARBOARD_LINK_TEMPLATE", None)
SEEN_RETENTION_DAYS = bot.setting("STARBOARD_SEEN_RETENTION_DAYS", 14, type=int)

MAX_QUOTE_LEN = 1500
DIGEST_SNIPPET_LEN = 80
MAINTENANCE_SECONDS = 3600
RECHECK_LIMIT = 40
DAY = 86400


def normalize(emoji):
    """Drops the variation selector, so a client that appends one still matches the configured emoji."""
    return emoji.replace("\ufe0f", "")


def count_for(reactions):
    return sum(r["count"] for r in reactions if normalize(r["emoji"]) == normalize(EMOJI))


def highlight_id(message_id):
    """Derived from the original, so a retry after a crash reposts under the same id and the server drops the duplicate."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"slimm-starboard:{message_id}"))


def digest_id(period_start):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"slimm-starboard-digest:{period_start}"))


def link_for(channel_id, message_id):
    """The app's own link to one message, which opens it on every platform; `STARBOARD_LINK_TEMPLATE` replaces it."""
    if LINK_TEMPLATE:
        return LINK_TEMPLATE.format(channel_id=channel_id, message_id=message_id)
    if not bot.client:
        return None
    query = urllib.parse.urlencode({"server": bot.client.base, "channel": channel_id, "id": message_id})
    return f"slimm://message?{query}"


def channel_label(channel_id):
    return bot.space.channel_label(channel_id, "another channel") if bot.space else "another channel"


def author_label(author_id):
    member = bot.space.members.get(author_id) if bot.space else None
    return member.display_name if member else author_id


def split_ids(joined):
    return [i for i in joined.split(",") if i]


def render_highlight(message_id, channel_id, author_id, content, attachments, attachment_ids, count):
    """One highlight's whole body: an edit replaces all of it, so the count and the quote live together."""
    header = f"{EMOJI} {count} - {escape_mentions(author_label(author_id))} in {escape_mentions(channel_label(channel_id))}"
    link = link_for(channel_id, message_id)
    if link:
        header += f" - {link}"
    quote = "\n".join(f"> {escape_mentions(line)}" for line in content[:MAX_QUOTE_LEN].splitlines()) if content else ""
    left_out = attachments - len(split_ids(attachment_ids))
    plural = "s" if left_out != 1 else ""
    extra = f"(+{left_out} attachment{plural} not shown)" if left_out > 0 else ""
    return "\n".join(part for part in (header, quote, extra) if part)


# --- durable state ---


STARRED_COLUMNS = "message_id, channel_id, author_id, attachments, attachment_ids, highlight_id, count, edited_at"


def starred_row(conn, message_id):
    """A highlight still standing; one whose original is deleted is only waiting for its own delete."""
    return conn.execute(
        f"SELECT {STARRED_COLUMNS} FROM starred WHERE message_id = ? AND pending_delete = 0", (message_id,)
    ).fetchone()


def recent_starred(conn, since, limit):
    return conn.execute(
        f"SELECT {STARRED_COLUMNS} FROM starred WHERE starred_at >= ? AND pending_delete = 0 "
        "ORDER BY starred_at DESC LIMIT ?",
        (since, limit),
    ).fetchall()


def is_pending_delete(conn, message_id):
    return conn.execute("SELECT 1 FROM starred WHERE message_id = ? AND pending_delete = 1", (message_id,)).fetchone() is not None


def pending_deletes(conn):
    return conn.execute("SELECT message_id, highlight_id FROM starred WHERE pending_delete = 1").fetchall()


def add_starred(conn, message_id, channel_id, author_id, attachments, attachment_ids, hl_id, count, edited_at):
    conn.execute(
        # `content` stays for databases made by an earlier version, always empty.
        f"INSERT OR IGNORE INTO starred ({STARRED_COLUMNS}, starred_at, content) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '')",
        (message_id, channel_id, author_id, attachments, attachment_ids, hl_id, count, edited_at, int(time.time())),
    )
    conn.commit()


def set_count(conn, message_id, count):
    conn.execute("UPDATE starred SET count = ? WHERE message_id = ?", (count, message_id))
    conn.commit()


def set_edited_at(conn, message_id, edited_at):
    conn.execute("UPDATE starred SET edited_at = ? WHERE message_id = ?", (edited_at, message_id))
    conn.commit()


def mark_deleted(conn, message_id):
    """Keeps only what taking the highlight down still needs, so a failed delete can be retried."""
    conn.execute("UPDATE starred SET pending_delete = 1, author_id = '' WHERE message_id = ?", (message_id,))
    conn.commit()


def forget_message(conn, message_id):
    conn.execute("DELETE FROM starred WHERE message_id = ?", (message_id,))
    conn.commit()


def starred_by(conn, author_id):
    return [row[0] for row in conn.execute("SELECT message_id FROM starred WHERE author_id = ? AND pending_delete = 0", (author_id,))]


def top_starred(conn, since):
    return conn.execute(
        "SELECT message_id, channel_id, author_id, count FROM starred WHERE starred_at >= ? AND pending_delete = 0 "
        "ORDER BY count DESC, starred_at ASC",
        (since,),
    ).fetchall()


def place_in_digest(conn, digest, message_ids):
    conn.executemany(
        "UPDATE starred SET digest_id = ?, digest_line = ? WHERE message_id = ?",
        [(digest, line, message_id) for line, message_id in enumerate(message_ids, 1)],
    )
    conn.commit()


def digest_place(conn, message_id):
    """(digest id, line number) of the digest that quotes this message; ("", 0) when none does."""
    row = conn.execute("SELECT digest_id, digest_line FROM starred WHERE message_id = ?", (message_id,)).fetchone()
    return row or ("", 0)


def meta_get(conn, key):
    value = META.get(conn, key)
    return int(value) if value is not None else None


def meta_set(conn, key, value):
    META.set(conn, key, value)
    conn.commit()


# --- events ---


class _Holder:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.users = 0


_locks = {}


@contextlib.asynccontextmanager
async def _lock_for(message_id):
    """Serializes the live handlers and the reconnect recheck per message, and drops the lock once nobody holds or awaits it."""
    holder = _locks.setdefault(message_id, _Holder())
    holder.users += 1
    try:
        async with holder.lock:
            yield
    finally:
        holder.users -= 1
        if holder.users == 0:
            del _locks[message_id]


def is_source(channel_id):
    """The highlights channel is never a source, or a highlight could be starred into its own highlight."""
    return channel_id != STARBOARD_CHANNEL


async def is_automated(author_id):
    """A bot's or webhook's own post is never mirrored, and neither is one of this bot's."""
    return author_id == bot.me_id or await bot.authors.is_automated(author_id)


def leaks(origin_id):
    """True unless the origin is known public or the highlights channel is known restricted; the @everyone-wide flag only.
    Checked on every write, not just the first post, so a channel that turns private stops feeding its highlights and the digest."""
    channels = bot.space.channels
    origin, target = channels.get(origin_id), channels.get(STARBOARD_CHANNEL)
    origin_public = origin is not None and origin.restricted is False
    target_restricted = target is not None and target.restricted is True
    return not (origin_public or target_restricted)


def is_gone(err):
    """slim-m said the message is not there; a proxy's bare 404 while the server restarts says nothing about it."""
    return is_not_found(err) and err.reason is not None


async def read_message(channel_id, message_id):
    """The message as the server has it now, or None when it is gone."""
    try:
        return await bot.client.call("GET", f"/channels/{channel_id}/messages/{message_id}")
    except ApiError as err:
        if not is_gone(err):
            raise
        return None


@bot.event
async def on_reactions_changed(event):
    if not is_source(event.channel_id):
        return
    count = count_for(event.reactions)
    async with _lock_for(event.message_id):
        existing = await bot.store.run(starred_row, event.message_id)
        if existing is not None:
            await refresh_highlight(existing, count)
        elif count >= THRESHOLD and not await bot.store.run(is_pending_delete, event.message_id):
            await post_highlight(event.channel_id, event.message_id, count)


async def send_highlight(message_id, body, hl_id, ids, author_id):
    """Carries the original's attachments by id; without ATTACH_FILES the highlight goes out as text alone."""
    try:
        await bot.client.send(STARBOARD_CHANNEL, body, message_id=hl_id, attachment_ids=ids or None, repost_of_author_id=author_id)
    except ApiError as err:
        if not ids:
            raise
        print(f"starboard: sending {message_id} with its attachments failed ({err}); sending text only", flush=True)
        await bot.client.send(STARBOARD_CHANNEL, body, message_id=hl_id, repost_of_author_id=author_id)


async def post_highlight(channel_id, message_id, count):
    if leaks(channel_id):
        print(f"starboard: {message_id} is in a channel that may be restricted, and the highlights channel is not, so it is not mirrored", flush=True)
        return
    try:
        message = await bot.client.call("GET", f"/channels/{channel_id}/messages/{message_id}")
    except ApiError as err:
        print(f"starboard: {message_id} reached the threshold but could not be fetched: {err}", flush=True)
        return
    author_id = message.get("author_id")
    if not author_id or await is_automated(author_id):
        return
    attachments = message.get("attachments") or []
    ids = [a["id"] for a in attachments if a.get("id")]
    hl_id = highlight_id(message_id)
    body = render_highlight(message_id, channel_id, author_id, message.get("content") or "", len(attachments), ",".join(ids), count)
    await send_highlight(message_id, body, hl_id, ids, author_id)
    await bot.store.run(
        add_starred, message_id, channel_id, author_id, len(attachments), ",".join(ids), hl_id, count, message.get("edited_at")
    )


async def rewrite_highlight(row, content, count):
    message_id, channel_id, author_id, attachments, attachment_ids, hl_id, _, _ = row
    body = render_highlight(message_id, channel_id, author_id, content, attachments, attachment_ids, count)
    await bot.client.edit_message(STARBOARD_CHANNEL, hl_id, body)


async def refresh_highlight(row, count):
    message_id, channel_id, old_count = row[0], row[1], row[6]
    if count == old_count or leaks(channel_id):
        return
    message = await read_message(channel_id, message_id)
    if message is None:
        await apply_delete(message_id)
        return
    await rewrite_highlight(row, message.get("content") or "", count)
    await bot.store.run(set_count, message_id, count)


@bot.event
async def on_message_edited(event):
    if not is_source(event.channel_id):
        return
    message_id = event.message["id"]
    async with _lock_for(message_id):
        await apply_edit(message_id, event.message)


async def apply_edit(message_id, message):
    row = await bot.store.run(starred_row, message_id)
    if row is None or leaks(row[1]):
        return
    await rewrite_highlight(row, message.get("content") or "", row[6])
    await bot.store.run(set_edited_at, message_id, message.get("edited_at"))


@bot.event
async def on_message_deleted(event):
    if not is_source(event.channel_id):
        return
    async with _lock_for(event.message_id):
        await apply_delete(event.message_id)


async def apply_delete(message_id):
    row = await bot.store.run(starred_row, message_id)
    if row is None:
        return
    await bot.store.run(mark_deleted, message_id)
    await remove_highlight(message_id, row[5])


@bot.event
async def on_member_deleted(frame):
    """A deleted account's highlights and digest lines go, as if each starred original were deleted."""
    for message_id in await bot.store.run(starred_by, frame["user_id"]):
        async with _lock_for(message_id):
            await guard_dispatch(apply_delete, message_id)


async def remove_highlight(message_id, hl_id):
    """Forgets the original only once its highlight and its digest line are gone."""
    try:
        await bot.client.delete_message(STARBOARD_CHANNEL, hl_id)
    except ApiError as err:
        if not is_gone(err):
            raise
    await strike_from_digest(message_id)
    await bot.store.run(forget_message, message_id)


async def strike_from_digest(message_id):
    digest, line = await bot.store.run(digest_place, message_id)
    if not digest:
        return
    # Two deletions in one digest must not overwrite each other's edit.
    async with _lock_for(digest):
        message = await read_message(STARBOARD_CHANNEL, digest)
        if message is None:
            return
        prefix = f"{line}. "
        lines = (message.get("content") or "").split("\n")
        struck = [f"{prefix}(removed)" if text.startswith(prefix) else text for text in lines]
        if struck != lines:
            await bot.client.edit_message(STARBOARD_CHANNEL, digest, "\n".join(struck))


async def retry_pending_deletes():
    for message_id, hl_id in await bot.store.run(pending_deletes):
        async with _lock_for(message_id):
            await guard_dispatch(remove_highlight, message_id, hl_id)


# --- reconnect ---


async def recheck_one(row):
    message_id, channel_id, edited_at = row[0], row[1], row[7]
    async with _lock_for(message_id):
        message = await read_message(channel_id, message_id)
        if message is None:
            await apply_delete(message_id)
        elif message.get("edited_at") != edited_at:
            await apply_edit(message_id, message)


@bot.event
async def on_ready():
    """Edits and deletes are not replayed after a disconnect, so recent highlights are compared with their originals."""
    await recheck_starred()


async def recheck_starred():
    since = int(time.time()) - SEEN_RETENTION_DAYS * DAY
    for row in await bot.store.run(recent_starred, since, RECHECK_LIMIT):
        await guard_dispatch(recheck_one, row)


# --- weekly digest ---


def render_digest(rows, days):
    lines = [f"Top highlights from the last {days} day{'s' if days != 1 else ''}:"]
    for i, (message_id, channel_id, author_id, count, content) in enumerate(rows, 1):
        text = escape_mentions(clip(one_line(content), DIGEST_SNIPPET_LEN)) or "(no text)"
        author, channel = escape_mentions(author_label(author_id)), escape_mentions(channel_label(channel_id))
        line = f"{i}. {EMOJI} {count} - {author} in {channel}: {text}"
        link = link_for(channel_id, message_id)
        lines.append(f"{line} - {link}" if link else line)
    return "\n".join(lines)


async def digest_rows(since):
    """The top highlights with their text read now, so one deleted or hidden meanwhile is left out."""
    rows = []
    for message_id, channel_id, author_id, count in await bot.store.run(top_starred, since):
        if len(rows) == DIGEST_TOP:
            break
        if leaks(channel_id):
            continue
        message = await read_message(channel_id, message_id)
        if message is not None:
            rows.append((message_id, channel_id, author_id, count, message.get("content") or ""))
    return rows


async def post_digest_if_due(now):
    """The first run only starts the clock; a digest never fires on a fresh install."""
    if DIGEST_DAYS <= 0:
        return
    last = await bot.store.run(meta_get, "last_digest")
    if last is None:
        await bot.store.run(meta_set, "last_digest", now)
        return
    if now - last < DIGEST_DAYS * DAY:
        return
    rows = await digest_rows(last)
    if rows:
        await bot.client.send(STARBOARD_CHANNEL, render_digest(rows, DIGEST_DAYS), message_id=digest_id(last))
        await bot.store.run(place_in_digest, digest_id(last), [row[0] for row in rows])
    await bot.store.run(meta_set, "last_digest", now)


@bot.every(lambda: MAINTENANCE_SECONDS, name="starboard-maintenance", on="ready")
async def maintenance():
    now = int(time.time())
    await guard_dispatch(retry_pending_deletes)
    await guard_dispatch(post_digest_if_due, now)


if __name__ == "__main__":
    bot.run_cli()
