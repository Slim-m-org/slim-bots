"""The private "ready to watch" message to each linked requester, queued apart from the channel post so each retries alone."""

import uuid
from urllib.parse import urlsplit

from slimbots import ApiError
from slimbots.http import is_rate_limited, is_refusal, is_token_revoked
from slimbots.text import clip, one_line, strip_hidden

import seerr_core as core

PUBLIC_URL = ""
TITLE_MAX = 200
CAUGHT_UP = "bootstrap|completed"


def configure(bot):
    global PUBLIC_URL
    PUBLIC_URL = (bot.setting("SEERR_PUBLIC_URL", "") or "").rstrip("/")


def url_problem():
    parts = urlsplit(PUBLIC_URL)
    if not PUBLIC_URL or (parts.scheme in ("http", "https") and parts.hostname and not parts.username and not parts.password):
        return None
    return "SEERR_PUBLIC_URL must be an http(s) address members can open, without credentials"


async def catch_up(bot):
    """Marks every request completed before the bot watched for that, so an update sends nothing old."""
    if not await bot.store.run(core.is_announced, CAUGHT_UP):
        keys = [core.completed_key(request) for request in await core.all_requests()]
        await bot.store.run(core.mark_announced, [key for key in keys if key] + [CAUGHT_UP])


def enqueue(conn, requests, details):
    """Queues one message per linked requester for each new state; run before the post marks it."""
    for request in requests:
        kind = _new_state(conn, request)
        if kind is not None:
            member = core.owner_of(conn, (request.get("requestedBy") or {}).get("id"))
            if member is not None and wants_messages(conn, member):
                _queue(conn, member, request, kind, details)
        # Seerr completes a request shortly after its title turns available, which would be a second message.
        if core.is_newly_completed(conn, request) or kind == "available":
            core.mark_announced(conn, [f"r|{request['id']}|completed"])
    conn.commit()


def _new_state(conn, request):
    """What to tell the requester now: available, completed|<request>, partial or None."""
    states = {kind: key for kind, key in core.request_events(request) if kind in ("available", "partial")}
    if "available" in states and not core.is_announced(conn, states["available"]):
        return "available"
    if core.is_newly_completed(conn, request):
        return f"completed|{request['id']}"
    if "partial" not in states or core.is_announced(conn, states["partial"]):
        return None
    # A new season turns a whole show partly available again; its requesters already know it is there.
    return None if core.is_announced(conn, states["partial"].replace("|partial", "|available")) else "partial"


def _queue(conn, member, request, kind, details):
    media = request.get("media") or {}
    info = details(media.get("mediaType"), media.get("tmdbId"))
    year = f" ({info['year']})" if info["year"] else ""
    title = clip(strip_hidden(one_line(info["title"])), TITLE_MAX)
    seasons = _seasons(request) if kind.startswith("completed") else ""
    conn.execute(
        "INSERT OR IGNORE INTO ready_messages (slimm_user_id, media, kind, title) VALUES (?, ?, ?, ?)",
        (member, f"{media.get('mediaType')}/{media.get('tmdbId')}", kind, f"{title}{year}{seasons}"),
    )


def _seasons(request):
    """", season 3" or ", seasons 2 and 3"; a longer list is left out."""
    numbers = sorted({s.get("seasonNumber") for s in request.get("seasons") or [] if isinstance(s.get("seasonNumber"), int)})
    if not numbers or len(numbers) > 3:
        return ""
    if len(numbers) == 1:
        return f", season {numbers[0]}"
    return f", seasons {', '.join(map(str, numbers[:-1]))} and {numbers[-1]}"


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
    return f"**{title}** is {state}.{link}\nTo stop these messages, type `{prefix}request notify off` here."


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
