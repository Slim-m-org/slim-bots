#!/usr/bin/env python3
"""bot-homelab: keeps Proxmox, Docker and Jellyfin status tiles up to date on a voice or canvas channel's canvas; see README.md."""

import asyncio
import functools
import sys
import time
import uuid

import sources
from slimbots import ApiError, Bot, Permissions
from slimbots.http import is_unexplained_refusal
from slimbots.urlpolicy import service_url_problem

TILE_W = 260.0
TILE_H = 150.0
GAP = 20.0


def init_db(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS tiles (name TEXT PRIMARY KEY, object_id TEXT NOT NULL, text TEXT NOT NULL)")
    conn.commit()


bot = Bot(prefix="!", default_data_path="homelab.db", store_migrate=init_db)

CANVAS_CHANNEL = bot.setting("HOMELAB_CHANNEL")
INTERVAL = max(bot.setting("HOMELAB_INTERVAL", 30, type=int), 10)
ORIGIN_X = bot.setting("HOMELAB_X", 400.0, type=float)
ORIGIN_Y = bot.setting("HOMELAB_Y", 0.0, type=float)
PROXMOX_URL = bot.setting("HOMELAB_PROXMOX_URL")
PROXMOX_TOKEN = bot.setting("HOMELAB_PROXMOX_TOKEN")
PROXMOX_CA_FILE = bot.setting("HOMELAB_PROXMOX_CA_FILE")
DOCKER_SOCKET = bot.setting("HOMELAB_DOCKER_SOCKET")
JELLYFIN_URL = bot.setting("HOMELAB_JELLYFIN_URL")
JELLYFIN_KEY = bot.setting("HOMELAB_JELLYFIN_KEY")
ALLOW_HTTP = bot.setting("HOMELAB_ALLOW_HTTP", False, type=bool)

get_url = sources.http_get
get_docker = sources.docker_get
canvas = None
# Why there is no canvas to draw on, as a sentence for `!homelab`, or None.
problem = None
# One drawing at a time, or a redraw during a poll places a second tile nobody remembers.
drawing = asyncio.Lock()
# tile name -> "ok" or the sentence for the last problem, for `!homelab`.
status = {}
last_poll = [0.0]


def check_config():
    """A startup problem in the settings as a message, or None: a token or key may not travel in plaintext to a LAN host unless allowed."""
    for url, url_setting, key_setting in (
        (PROXMOX_URL, "HOMELAB_PROXMOX_URL", "HOMELAB_PROXMOX_TOKEN"), (JELLYFIN_URL, "HOMELAB_JELLYFIN_URL", "HOMELAB_JELLYFIN_KEY"),
    ):
        problem = url and service_url_problem(
            url_setting, url, allow_http=ALLOW_HTTP, bare_hostnames=True, opt_in="HOMELAB_ALLOW_HTTP", key_setting=key_setting,
        )
        if problem:
            return problem
    if DOCKER_SOCKET and "://" in DOCKER_SOCKET and not sources.is_docker_proxy_url(DOCKER_SOCKET):
        return "HOMELAB_DOCKER_SOCKET must be a unix socket path or the http(s) URL of a filtering socket proxy"
    return None


def tile_names():
    """The tiles this configuration can draw, in canvas order."""
    names = []
    if PROXMOX_URL and PROXMOX_TOKEN:
        names.append("proxmox")
    if DOCKER_SOCKET:
        names.append("docker")
    if JELLYFIN_URL and JELLYFIN_KEY:
        names.append("jellyfin")
    return names


def reader_for(name):
    """(title, a sync reader returning the tile lines) for one tile."""
    if name == "proxmox":
        get = functools.partial(get_url, cafile=PROXMOX_CA_FILE)
        return "Proxmox", lambda: sources.proxmox_tile(sources.read_proxmox(get, PROXMOX_URL, PROXMOX_TOKEN))
    if name == "docker":
        return "Containers", lambda: sources.docker_tile(sources.read_docker(get_docker, DOCKER_SOCKET))
    return "Jellyfin", lambda: sources.jellyfin_tile(sources.read_jellyfin(get_url, JELLYFIN_URL, JELLYFIN_KEY))


async def read_tile(name):
    title, read = reader_for(name)
    try:
        return sources.tile_text(await asyncio.to_thread(read)), "ok"
    except sources.SourceError as err:
        return sources.tile_text(sources.unreachable_tile(title, err)), f"{title} is unreachable: {err}"


def get_tile(conn, name):
    return conn.execute("SELECT object_id, text FROM tiles WHERE name = ?", (name,)).fetchone()


def save_tile(conn, name, object_id, text):
    conn.execute(
        "INSERT INTO tiles (name, object_id, text) VALUES (?, ?, ?) "
        "ON CONFLICT (name) DO UPDATE SET object_id = excluded.object_id, text = excluded.text",
        (name, object_id, text),
    )
    conn.commit()


def forget_tiles(conn, object_ids=None):
    if object_ids is None:
        conn.execute("DELETE FROM tiles")
    else:
        conn.executemany("DELETE FROM tiles WHERE object_id = ?", [(i,) for i in object_ids])
    conn.commit()


def all_tiles(conn):
    return [r[0] for r in conn.execute("SELECT object_id FROM tiles")]


async def edit_text(object_id, text):
    """Replaces a note's text in place; the canvas has no Canvas.edit yet, so this posts the op itself."""
    body = {"id": str(uuid.uuid4()), "kind": "edit", "object_id": object_id, "props": {"text": text}}
    return await bot.client.call("POST", f"/channels/{canvas.channel_id}/canvas/ops", body)


async def draw(name, text):
    """Updates the tile in place, or places it when it was never drawn or someone removed it."""
    row = await bot.store.run(get_tile, name)
    if row and row[1] == text:
        return
    if row:
        try:
            done = await edit_text(row[0], text)
        except ApiError as err:
            if err.status != 404 or is_unexplained_refusal(err):
                raise
            done = {"affected": 0}
        if (done or {}).get("affected", 1) != 0:
            await bot.store.run(save_tile, name, row[0], text)
            return
    x = ORIGIN_X + tile_names().index(name) * (TILE_W + GAP)
    placed = await canvas.place("note", x=x, y=ORIGIN_Y, w=TILE_W, h=TILE_H, props={"text": text})
    await bot.store.run(save_tile, name, placed["id"], text)


async def refresh():
    async with drawing:
        await draw_all()


async def draw_all():
    if canvas is None:
        return
    for name in tile_names():
        text, state = await read_tile(name)
        status[name] = state
        try:
            await draw(name, text)
        except ApiError as err:
            status[name] = f"the canvas refused the update (http {err.status}); check that I can use the canvas"
    last_poll[0] = time.time()


@bot.every(INTERVAL, name="homelab", on="ready", delay_first=False)
async def poll():
    await refresh()


@bot.event
async def on_canvas_objects_removed(frame):
    await bot.store.run(forget_tiles, list(frame.get("object_ids") or []))


@bot.event
async def on_canvas_cleared(frame):
    if canvas is None or frame.get("channel_id") != canvas.channel_id:
        return
    await bot.store.run(forget_tiles)


def resolve_channel():
    wanted = CANVAS_CHANNEL or bot.channel
    channel = bot.space.get_channel(wanted) if wanted else None
    if channel is None:
        raise RuntimeError("set HOMELAB_CHANNEL to the voice or canvas channel whose canvas shows the tiles")
    if channel.kind not in ("voice", "canvas") or channel.is_thread:
        raise RuntimeError(f"{wanted!r} is a {channel.kind} channel - the canvas belongs to a voice channel or a canvas channel")
    if not channel.has_canvas:
        raise RuntimeError(f"The canvas is off in {channel.name}; turn it on in that channel's settings.")
    return channel


def use_channel():
    """Picks the canvas to draw on; without one the bot stays up, says why, and looks again when a channel changes."""
    global canvas, problem
    try:
        canvas, problem = bot.canvas(resolve_channel().id), None
    except RuntimeError as err:
        if str(err) != problem:
            print(f"homelab: {err}", file=sys.stderr, flush=True)
        canvas, problem = None, str(err)


@bot.event
async def on_connect():
    use_channel()


@bot.event
async def on_channel_created(event):
    use_channel()


@bot.event
async def on_channel_updated(event):
    use_channel()


@bot.event
async def on_channel_deleted(event):
    use_channel()


def missing_sources_text():
    p = bot.prefix
    return (
        f"no source is set up, so there is nothing to draw. Set HOMELAB_PROXMOX_URL and HOMELAB_PROXMOX_TOKEN, "
        f"HOMELAB_DOCKER_SOCKET, or HOMELAB_JELLYFIN_URL and HOMELAB_JELLYFIN_KEY, then restart. `{p}homelab` shows this again."
    )


async def invoker_can_view(ctx, channel):
    if channel.restricted is False or channel.id == ctx.channel_id:
        return True
    return await ctx.author_can(Permissions.VIEW_CHANNEL, channel.id)


async def where_text(ctx):
    channel = bot.space.channels.get(canvas.channel_id) if canvas is not None else None
    if channel is None:
        return "the canvas channel is not resolved yet"
    if not await invoker_can_view(ctx, channel):
        return "drawing on a channel you cannot see"
    return f"drawing on #{channel.name}"


def unwatched_note():
    if canvas is None or not bot.channels or canvas.channel_id in bot.channels:
        return []
    return ["SLIMM_CHANNELS does not name that channel, so a tile someone removes comes back only when its text changes."]


async def status_text(ctx):
    names = tile_names()
    if not names:
        return missing_sources_text()
    if problem:
        return problem
    lines = [f"{await where_text(ctx)}, every {INTERVAL}s", *unwatched_note()]
    lines += [f"- {name}: {status.get(name, 'not polled yet')}" for name in names]
    return "\n".join(lines)


@bot.command(name="homelab", help="Show what is drawn and any problem, or `redraw` the tiles", usage="[redraw]", choices={"sub": ("status", "redraw")})
async def homelab(ctx, sub: str = "status"):
    if sub.lower() == "redraw":
        if not ctx.author.has_permission(Permissions.MANAGE_SERVER):
            await ctx.reply_ephemeral("only someone with Manage Server can redraw the tiles.", public_fallback=True)
            return
        async with drawing:
            ids = await bot.store.run(all_tiles)
            if ids and canvas is not None:
                await canvas.remove(ids)
                await bot.store.run(forget_tiles)
            await draw_all()
    await ctx.reply_ephemeral(await status_text(ctx), public_fallback=True)


if __name__ == "__main__":
    bot.run_cli(check=check_config)
