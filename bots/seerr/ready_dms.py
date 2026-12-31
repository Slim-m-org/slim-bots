"""The private "ready to watch" message to each linked requester, queued apart from the channel post so each retries alone."""

import uuid
from urllib.parse import urlsplit

from slimbots import ApiError
from slimbots.http import is_rate_limited, is_refusal, is_token_revoked
from slimbots.text import clip, one_line, strip_hidden

import seerr_core as core

PUBLIC_URL = ""
TITLE_MAX = 200


def configure(bot):
    global PUBLIC_URL
    PUBLIC_URL = (bot.setting("SEERR_PUBLIC_URL", "") or "").rstrip("/")


def url_problem():
    parts = urlsplit(PUBLIC_URL)
    if not PUBLIC_URL or (parts.scheme in ("http", "https") and parts.hostname and not parts.username and not parts.password):
        return None
    return "SEERR_PUBLIC_URL must be an http(s) address members can open, without credentials"


def enqueue(conn, requests, details):
    """Queues one message per linked requester for each new state, partly or fully available; run before the post marks it."""
    for request in requests:
        media = request.get("media") or {}
        ready = [(kind, key) for kind, key in core.request_events(request) if kind in ("available", "partial")]
        if not ready or core.is_announced(conn, ready[0][1]):
            continue
        kind, key = ready[0]
        # A new season turns a whole show partly available again; its requesters already know it is there.
        if kind == "partial" and core.is_announced(conn, key.replace("|partial", "|available")):
            continue
        member = core.owner_of(conn, (request.get("requestedBy") or {}).get("id"))
        if member is None or not wants_messages(conn, member):
            continue
        info = details(media.get("mediaType"), media.get("tmdbId"))
        year = f" ({info['year']})" if info["year"] else ""
        title = clip(strip_hidden(one_line(info["title"])), TITLE_MAX)
        conn.execute(
            "INSERT OR IGNORE INTO ready_messages (slimm_user_id, media, kind, title) VALUES (?, ?, ?, ?)",
            (member, f"{media.get('mediaType')}/{media.get('tmdbId')}", kind, f"{title}{year}"),
        )
    conn.commit()


def pending(conn):
    return conn.execute("SELECT slimm_user_id, media, kind, title FROM ready_messages WHERE done = 0 ORDER BY rowid").fetchall()


def finish(conn, member, media, kind):
    conn.execute("UPDATE ready_messages SET done = 1 WHERE slimm_user_id = ? AND media = ? AND kind = ?", (member, media, kind))
    conn.commit()


def wants_messages(conn, member):
    return conn.execute("SELECT 1 FROM messages_off WHERE slimm_user_id = ?", (member,)).fetchone() is None


def set_wanted(conn, member, wanted):
    if wanted:
        conn.execute("DELETE FROM messages_off WHERE slimm_user_id = ?", (member,))
    else:
        conn.execute("INSERT OR IGNORE INTO messages_off (slimm_user_id) VALUES (?)", (member,))
    conn.commit()


def forget(conn, member):
    conn.execute("DELETE FROM ready_messages WHERE slimm_user_id = ?", (member,))
    conn.execute("DELETE FROM messages_off WHERE slimm_user_id = ?", (member,))
    conn.commit()


def text_for(prefix, title, media, kind):
    link = f"\n{PUBLIC_URL}/{media}" if PUBLIC_URL else ""
    state = "partly available to watch" if kind == "partial" else "ready to watch"
    return f"**{title}** is {state}.{link}\nTo stop these messages, type `{prefix}request notify off` in the request channel."


async def flush(bot):
    """Sends what is queued; a rate limit leaves the rest for the next poll, a refusal drops that one message."""
    for member, media, kind, title in await bot.store.run(pending):
        linked = await bot.store.run(core.get_link, member)
        if linked and await bot.store.run(wants_messages, member):
            try:
                dm = await bot.client.open_dm(member)
                message_id = str(uuid.uuid5(core.NAMESPACE, f"ready|{member}|{media}|{kind}"))
                await bot.client.send(dm.channel_id, text_for(bot.prefix, title, media, kind), message_id=message_id)
            except ApiError as err:
                if is_token_revoked(err):
                    raise
                if is_rate_limited(err):
                    bot.log.warning("the server limits private messages; the rest follow at the next poll")
                    return
                if not is_refusal(err):
                    bot.log.warning("could not message %s, trying again at the next poll: %s", member, err)
                    continue
                bot.log.warning("the server refused a private message to %s, giving up on it: %s", member, err)
        await bot.store.run(finish, member, media, kind)
