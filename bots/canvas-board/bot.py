#!/usr/bin/env python3
"""bot-canvas-board: a todo board on a channel's Voice Canvas - `!board add/done/move/clear/list`; see README.md."""

import asyncio
import sys

from slimbots import ApiError, Bot, Permissions, limit_mentions
from slimbots.migrations import ensure_columns
from slimbots.text import clip

# A note's box is 220x140, the app's own quick-placement default, so a note this bot places renders identically to a hand-drawn one.
BOARD_X = 0.0
BOARD_Y = 0.0
NOTE_W = 220.0
NOTE_H = 140.0
GAP = 20.0
MAX_SLOTS = 20
VIEWPORT_LIMIT = 2000  # the server's ceiling; a busier rectangle answers has_more, which reconcile treats as incomplete
# A note is a fixed 220x140 box; text past this overflows it regardless of what the canvas itself allows.
MAX_TEXT_LENGTH = 240
REPLY_BUDGET = 3900
EDITS = ("add", "done", "move", "clear")

def help_text():
    p = bot.prefix
    return (
        f"commands: `{p}board` to list, `{p}board add <text>`, `{p}board done <n>`, "
        f"`{p}board move <n> <slot>`, `{p}board clear` (removes everything - asks to confirm)."
    )

# user_id -> display_name, resolved once per author and reused; a later rename keeps the old name.
_names = {}

def init_db(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS items (
            id TEXT PRIMARY KEY,
            slot INTEGER NOT NULL,
            text TEXT NOT NULL,
            seq INTEGER NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            added_by TEXT
        );
        """
    )
    ensure_columns(conn, "items", {"added_by": "TEXT"})
    conn.commit()


bot = Bot(prefix="!", require_channels=True, default_data_path="board.db", store_migrate=init_db)
CANVAS_CHANNEL = bot.setting("CANVAS_CHANNEL")

canvas = None  # set once the canvas channel is resolved, in on_connect


class CanvasUnavailable(RuntimeError):
    """The canvas is off or its channel is gone, which can change while the bot runs, unlike a wrong setting."""


def _validated_canvas_channel(id_or_name, *, source):
    channel = bot.space.get_channel(id_or_name)
    if channel is None:
        raise CanvasUnavailable(f"{source}={id_or_name!r} does not name a channel this bot can see")
    if channel.kind not in ("voice", "canvas") or channel.is_thread:
        raise RuntimeError(f"{source}={id_or_name!r} names a {channel.kind} channel - the canvas needs a voice channel or a canvas channel")
    if not channel.has_canvas:
        raise CanvasUnavailable(f"The canvas is off in {channel.name}; turn it on in that channel's settings.")
    if bot.channels is not None and channel.id not in bot.channels:
        raise RuntimeError(f"{source}={id_or_name!r} must also be in SLIMM_CHANNELS so its canvas events reach this bot")
    return channel


def resolve_canvas_channel():
    """CANVAS_CHANNEL is the normal path; an unset one falls back to the single-channel 0.3.0 behaviour."""
    if CANVAS_CHANNEL:
        return _validated_canvas_channel(CANVAS_CHANNEL, source="CANVAS_CHANNEL")
    fallback = bot.channel
    if fallback is None:
        raise RuntimeError(
            "set CANVAS_CHANNEL to the voice or canvas channel this board draws on - SLIMM_CHANNELS names more "
            "than one channel here, so there is no single one to fall back to"
        )
    print(
        "warning: CANVAS_CHANNEL is not set - drawing on the one SLIMM_CHANNELS channel like before 0.3.1; "
        "set CANVAS_CHANNEL to take commands from a separate text channel instead",
        file=sys.stderr,
    )
    return _validated_canvas_channel(fallback, source="SLIMM_CHANNELS")


async def name_of(author_id):
    """A display name for crediting who added an item; None if the lookup fails - never worth blocking the note."""
    if author_id not in _names:
        try:
            member = await bot.space.find_member(author_id)
        except ApiError:
            return None
        if member is None:
            return None
        _names[author_id] = member.display_name
    return _names[author_id]


def slot_y(slot):
    return BOARD_Y + slot * (NOTE_H + GAP)


def active_items(conn):
    return conn.execute("SELECT id, slot, text, seq, added_by FROM items WHERE active = 1 ORDER BY slot").fetchall()


def active_by_slot(conn, slot):
    return conn.execute("SELECT id, text, seq, added_by FROM items WHERE active = 1 AND slot = ?", (slot,)).fetchone()


def free_slot(conn):
    taken = {row[0] for row in conn.execute("SELECT slot FROM items WHERE active = 1")}
    for slot in range(MAX_SLOTS):
        if slot not in taken:
            return slot
    return None


def _txn_reconcile(conn, objects, me_id, complete=True):
    seen_ids = set()
    for obj in objects:
        if obj["kind"] != "note" or obj.get("author_id") != me_id:
            continue
        slot = round((obj["y"] - BOARD_Y) / (NOTE_H + GAP))
        text = obj["props"].get("text", "")
        seen_ids.add(obj["id"])
        conn.execute(
            "INSERT INTO items (id, slot, text, seq, active, added_by) VALUES (?, ?, ?, ?, 1, NULL) "
            "ON CONFLICT(id) DO UPDATE SET slot = excluded.slot, seq = excluded.seq, active = 1",
            (obj["id"], slot, text, obj["seq"]),
        )
    stale = [row[0] for row in active_items(conn) if row[0] not in seen_ids] if complete else []
    for item_id in stale:
        conn.execute("UPDATE items SET active = 0 WHERE id = ?", (item_id,))
    conn.commit()


async def reconcile():
    """Re-reads the board's rectangle and makes it ground truth; see README.md."""
    viewport = await canvas.viewport(min_x=BOARD_X - 1, min_y=BOARD_Y - 1, max_x=BOARD_X + NOTE_W + 1, max_y=slot_y(MAX_SLOTS) + 1, limit=VIEWPORT_LIMIT)
    await bot.store.run(_txn_reconcile, viewport["objects"], bot.me_id, not viewport.get("has_more"))


def _insert_item(conn, item_id, slot, text, seq, added_by):
    conn.execute(
        "INSERT INTO items (id, slot, text, seq, active, added_by) VALUES (?, ?, ?, ?, 1, ?)",
        (item_id, slot, text, seq, added_by),
    )
    conn.commit()


board_lock = asyncio.Lock()


async def add_item(ctx, text):
    if len(text) > MAX_TEXT_LENGTH:
        await ctx.reply(f"that's {len(text)} characters, {MAX_TEXT_LENGTH} max - a note is a fixed-size box.")
        return
    async with board_lock:
        slot = await bot.store.run(free_slot)
        if slot is None:
            await ctx.reply(f"board is full ({MAX_SLOTS} items)")
            return
        placed = await canvas.place("note", x=BOARD_X, y=slot_y(slot), w=NOTE_W, h=NOTE_H, props={"text": text})
        await bot.store.run(_insert_item, placed["id"], slot, text, placed["seq"], ctx.author.id)
    await ctx.reply(f"added as #{slot + 1}: {text}")


def _deactivate_item(conn, item_id):
    conn.execute("UPDATE items SET active = 0 WHERE id = ?", (item_id,))
    conn.commit()


async def done_item(ctx, n, bits):
    row = await bot.store.run(active_by_slot, n - 1)
    if row is None:
        await ctx.reply(f"no item #{n}")
        return
    item_id, text, _, added_by = row
    if added_by != ctx.author.id and not Permissions.contains(bits, Permissions.MANAGE_CANVAS):
        await ctx.reply(f"only whoever added #{n}, or someone with Manage Canvas there, can remove it.")
        return
    await canvas.remove([item_id])
    await bot.store.run(_deactivate_item, item_id)
    await ctx.reply(f"done: {text}")


def _deactivate_items(conn, item_ids):
    conn.executemany("UPDATE items SET active = 0 WHERE id = ?", [(item_id,) for item_id in item_ids])
    conn.commit()


async def clear_board(ctx, bits):
    rows = await bot.store.run(active_items)
    if not rows:
        await ctx.reply("the board is already empty")
        return
    others = any(row[4] != ctx.author.id for row in rows)
    if others and not Permissions.contains(bits, Permissions.MANAGE_CANVAS):
        await ctx.reply("the board has notes other members added; only someone with Manage Canvas there can clear it.")
        return
    if not await ctx.confirm(f"This removes all {len(rows)} item(s) on the board."):
        await ctx.reply("cancelled")
        return
    item_ids = [row[0] for row in rows]
    await canvas.remove(item_ids)
    await bot.store.run(_deactivate_items, item_ids)
    await ctx.reply(f"cleared {len(item_ids)} item(s).")


def _check_move(conn, n, to):
    """Both checks in one store call, so nothing else can slip in between "the target is free" and the move itself."""
    row = active_by_slot(conn, n - 1)
    if row is None:
        return f"no item #{n}"
    if active_by_slot(conn, to - 1) is not None:
        return f"#{to} is already taken"
    item_id, text = row[0], row[1]
    return item_id, text


def _set_slot(conn, item_id, slot):
    conn.execute("UPDATE items SET slot = ? WHERE id = ?", (slot, item_id))
    conn.commit()


async def move_item(ctx, n, to):
    if not (1 <= to <= MAX_SLOTS):
        await ctx.reply(f"slot must be 1-{MAX_SLOTS}")
        return
    async with board_lock:
        result = await bot.store.run(_check_move, n, to)
        if isinstance(result, str):
            await ctx.reply(result)
            return
        item_id, text = result
        await canvas.move(item_id, x=BOARD_X, y=slot_y(to - 1), w=NOTE_W, h=NOTE_H)
        await bot.store.run(_set_slot, item_id, to - 1)
    await ctx.reply(f"moved #{n} to #{to}: {text}")


def canvas_channel():
    return bot.space.channels.get(canvas.channel_id) if canvas is not None else None


async def list_items(ctx, channel):
    rows = await bot.store.run(active_items)
    if not rows:
        await ctx.reply(f"the board is empty (drawing on #{channel.name})")
        return
    lines = [f"drawing on #{channel.name}:"]
    for _, slot, text, _, added_by in rows:
        name = await name_of(added_by) if added_by else None
        line = f"#{slot + 1}: {text} (added by {clip(name, 40)})" if name else f"#{slot + 1}: {text}"
        lines.append(clip(limit_mentions(line), REPLY_BUDGET))
    for chunk in _chunks(lines):
        await ctx.reply(chunk)


def _chunks(lines):
    """Lines packed into messages that each stay under the server's message cap."""
    chunk = []
    for line in lines:
        if chunk and len("\n".join([*chunk, line])) > REPLY_BUDGET:
            yield "\n".join(chunk)
            chunk = []
        chunk.append(line)
    yield "\n".join(chunk)


@bot.command(name="board", help="List, `add <text>`, `done <n>`, `move <n> <slot>`, or `clear` (asks to confirm)", usage="[add|done|move|clear|list ...]")
async def board_cmd(ctx, sub: str = None, rest: str = None):
    channel = canvas_channel()
    if channel is None or not channel.has_canvas:
        await ctx.reply("the board is not available right now: its canvas is off, or its channel is gone.")
        return
    bits = await ctx.author_permissions(channel.id)
    if not Permissions.contains(bits, Permissions.VIEW_CHANNEL):
        await ctx.reply("the board is on a channel you cannot see.")
        return
    sub = (sub or "list").lower()
    if sub in EDITS and not Permissions.contains(bits, Permissions.USE_CANVAS):
        await ctx.reply(f"you need Use the canvas in #{channel.name} to change the board.")
        return
    await _run_board_subcommand(ctx, channel, sub, rest, bits)


async def _move_args(ctx, rest):
    parts = (rest or "").split()
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        await move_item(ctx, int(parts[0]), int(parts[1]))
    else:
        await ctx.reply(help_text())


async def _run_board_subcommand(ctx, channel, sub, rest, bits):
    if sub == "list":
        await list_items(ctx, channel)
    elif sub == "add" and rest:
        await add_item(ctx, rest)
    elif sub == "done" and rest and rest.isdigit():
        await done_item(ctx, int(rest), bits)
    elif sub == "move":
        await _move_args(ctx, rest)
    elif sub == "clear":
        await clear_board(ctx, bits)
    else:
        await ctx.reply(help_text())


def _txn_deactivate_matching(conn, ids):
    for item_id, _, _, _, _ in active_items(conn):
        if item_id in ids:
            conn.execute("UPDATE items SET active = 0 WHERE id = ?", (item_id,))
    conn.commit()


def _other_canvas(frame):
    """True for an event of another channel's canvas, which says nothing about this board."""
    return canvas is not None and frame.get("channel_id") not in (None, canvas.channel_id)


@bot.event
async def on_canvas_objects_removed(frame):
    if _other_canvas(frame):
        return
    await bot.store.run(_txn_deactivate_matching, set(frame.get("object_ids") or []))


def _txn_deactivate_before_seq(conn, before_seq):
    for item_id, _, _, seq, _ in active_items(conn):
        if before_seq is not None and seq <= before_seq:
            conn.execute("UPDATE items SET active = 0 WHERE id = ?", (item_id,))
    conn.commit()


@bot.event
async def on_canvas_cleared(frame):
    if _other_canvas(frame):
        return
    await bot.store.run(_txn_deactivate_before_seq, frame.get("before_seq"))


def _forget_member(conn, user_id):
    """Removed notes of a deleted account go; a note still on the canvas stays, credited to nobody."""
    conn.execute("DELETE FROM items WHERE added_by = ? AND active = 0", (user_id,))
    conn.execute("UPDATE items SET added_by = NULL WHERE added_by = ?", (user_id,))
    conn.commit()


@bot.event
async def on_member_deleted(frame):
    _names.pop(frame["user_id"], None)
    await bot.store.run(_forget_member, frame["user_id"])


async def _refuse_to_start(err):
    """A handler's own exception is swallowed; one out of a background task stops the bot."""
    raise err


async def attach_canvas():
    global canvas
    try:
        channel = resolve_canvas_channel()
    except CanvasUnavailable as err:
        print(f"{err} Staying up; the board comes back when the channel does.", file=sys.stderr)
        return
    except RuntimeError as err:
        bot.background(_refuse_to_start(err), name="canvas-board-config")
        return
    canvas = bot.canvas(channel.id)
    await reconcile()


@bot.event
async def on_connect():
    await attach_canvas()


@bot.event
async def on_channel_updated(_event):
    if canvas_channel() is None:
        await attach_canvas()


@bot.event
async def on_channel_created(_event):
    if canvas_channel() is None:
        await attach_canvas()


if __name__ == "__main__":
    bot.run_cli()
