"""bot-game-status's settings, stored servers and boards, and the status text and embed; see README.md.
Never imports `bot` (the entry point) - see "Splitting a bot across files" in docs/framework.md for why."""

import datetime
import re
import sqlite3

from slimbots import style
from slimbots.text import clip, escape_mentions, one_line

from queries import KINDS

MAX_SERVERS = 25
MAX_NAME = 40
MAX_FIELD = 120
HOST_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,253}$")
COLORS = {"all_up": style.SUCCESS, "mixed": style.WARN, "all_down": style.ERROR}

GAMESTATUS_SERVERS = []
GAMESTATUS_CHANNELS = []
GAMESTATUS_INTERVAL = 60
GAMESTATUS_MIN_INTERVAL = 15
GAMESTATUS_TIMEOUT = 5.0
_config_errors = []


def configure(bot):
    global GAMESTATUS_SERVERS, GAMESTATUS_CHANNELS, GAMESTATUS_INTERVAL, GAMESTATUS_MIN_INTERVAL, GAMESTATUS_TIMEOUT
    GAMESTATUS_MIN_INTERVAL = bot.setting("GAMESTATUS_MIN_INTERVAL", 15, type=int, minimum=5)
    GAMESTATUS_INTERVAL = max(GAMESTATUS_MIN_INTERVAL, bot.setting("GAMESTATUS_INTERVAL", 60, type=int))
    GAMESTATUS_TIMEOUT = bot.setting("GAMESTATUS_TIMEOUT", 5.0, type=float, minimum=1)
    GAMESTATUS_CHANNELS = bot.setting("GAMESTATUS_CHANNELS", [], type=list)
    GAMESTATUS_SERVERS = []
    _config_errors.clear()
    for entry in bot.setting("GAMESTATUS_SERVERS", [], type=list):
        server, problem = parse_server_entry(entry)
        if server:
            GAMESTATUS_SERVERS.append(server)
        else:
            _config_errors.append(f"GAMESTATUS_SERVERS entry {entry!r}: {problem}")


def check_config():
    """A one-line reason the settings cannot run, or None."""
    return _config_errors[0] if _config_errors else None


def validate_server(name, kind, host, port):
    """Why these values cannot be a server, or None."""
    if not name or len(name) > MAX_NAME:
        return f"the name must be 1 to {MAX_NAME} characters."
    if kind not in KINDS:
        return f"the kind must be one of {', '.join(KINDS)}."
    if not HOST_PATTERN.match(host):
        return "the host must be a hostname or IP address."
    if not 1 <= port <= 65535:
        return "the port must be 1 to 65535."
    return None


def parse_server_entry(entry):
    """(server dict, None) for `name=kind:host:port`, else (None, why)."""
    name, _, rest = entry.partition("=")
    kind, _, address = rest.partition(":")
    host, _, port_text = address.rpartition(":")
    if not port_text.isdigit():
        return None, "expected name=kind:host:port"
    server = {"name": name.strip(), "kind": kind.strip().lower(), "host": host.strip(), "port": int(port_text)}
    problem = validate_server(server["name"], server["kind"], server["host"], server["port"])
    return (None, problem) if problem else (server, None)


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS servers (name TEXT PRIMARY KEY COLLATE NOCASE, kind TEXT NOT NULL, "
        "host TEXT NOT NULL, port INTEGER NOT NULL, position INTEGER NOT NULL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS boards (channel_id TEXT PRIMARY KEY, message_id TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS pending_boards (channel_id TEXT PRIMARY KEY, message_id TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS unboarded (channel_id TEXT PRIMARY KEY)")
    conn.commit()


def txn_upsert_server(conn, server):
    """Adds or replaces a server by name; False when a new one would pass MAX_SERVERS."""
    exists = conn.execute("SELECT 1 FROM servers WHERE name = ?", (server["name"],)).fetchone()
    count = conn.execute("SELECT COUNT(*) FROM servers").fetchone()[0]
    if not exists and count >= MAX_SERVERS:
        return False
    position = conn.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM servers").fetchone()[0]
    conn.execute(
        "INSERT INTO servers (name, kind, host, port, position) VALUES (?, ?, ?, ?, ?) ON CONFLICT(name) "
        "DO UPDATE SET kind = excluded.kind, host = excluded.host, port = excluded.port",
        (server["name"], server["kind"], server["host"], server["port"], position),
    )
    conn.commit()
    return True


def txn_remove_server(conn, name):
    removed = conn.execute("DELETE FROM servers WHERE name = ?", (name,)).rowcount
    conn.commit()
    return removed > 0


def txn_list_servers(conn):
    rows = conn.execute("SELECT name, kind, host, port FROM servers ORDER BY position").fetchall()
    return [{"name": n, "kind": k, "host": h, "port": p} for n, k, h, p in rows]


def txn_pending_board(conn, channel_id, fresh_id):
    """The id the channel's next status message is posted under: the same again until a post is known to have gone through."""
    conn.execute("INSERT OR IGNORE INTO pending_boards (channel_id, message_id) VALUES (?, ?)", (channel_id, fresh_id))
    conn.commit()
    return conn.execute("SELECT message_id FROM pending_boards WHERE channel_id = ?", (channel_id,)).fetchone()[0]


def txn_drop_pending(conn, channel_id):
    conn.execute("DELETE FROM pending_boards WHERE channel_id = ?", (channel_id,))
    conn.commit()


def txn_set_board(conn, channel_id, message_id):
    conn.execute(
        "INSERT INTO boards (channel_id, message_id) VALUES (?, ?) ON CONFLICT(channel_id) DO UPDATE SET message_id = excluded.message_id",
        (channel_id, message_id),
    )
    txn_drop_pending(conn, channel_id)


def txn_unboard(conn, channel_id):
    """Forgets the channel's status message and keeps GAMESTATUS_CHANNELS from bringing it back; returns its message id or None."""
    row = conn.execute("SELECT message_id FROM boards WHERE channel_id = ?", (channel_id,)).fetchone()
    conn.execute("DELETE FROM boards WHERE channel_id = ?", (channel_id,))
    conn.execute("INSERT OR IGNORE INTO unboarded (channel_id) VALUES (?)", (channel_id,))
    txn_drop_pending(conn, channel_id)
    return row[0] if row else None


def txn_allow_board(conn, channel_id):
    conn.execute("DELETE FROM unboarded WHERE channel_id = ?", (channel_id,))
    conn.commit()


def txn_board_channels(conn, pinned):
    """{channel id: message id or None} for every channel that gets a status message."""
    boards = dict(conn.execute("SELECT channel_id, message_id FROM boards").fetchall())
    removed = {row[0] for row in conn.execute("SELECT channel_id FROM unboarded")}
    return {channel_id: boards.get(channel_id) for channel_id in [*pinned, *boards] if channel_id not in removed}


def txn_list_boards(conn):
    return dict(conn.execute("SELECT channel_id, message_id FROM boards").fetchall())


def whole_number(value):
    """`value` when it is a plain non-negative int, else None: a game server can answer a count with any JSON."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10**9 else None


def server_text(value):
    """A game-server-supplied string as one short line; `status_text` escapes its mentions, an embed field shows it as typed."""
    return clip(one_line(value), MAX_FIELD) if value else ""


def players_text(status):
    players, max_players = whole_number(status.players), whole_number(status.max_players)
    if players is None:
        return None
    return f"{players}/{max_players}" if max_players is not None else str(players)


def server_line(status):
    """The value half of one server's row: players, map and detail when known, or why it is down."""
    if not status.up:
        return f"no answer ({status.error})" if status.error else "no answer"
    parts = []
    players, map_name, detail = players_text(status), server_text(status.map), server_text(status.detail)
    if players:
        parts.append(f"{players} players")
    if map_name:
        parts.append(f"map {map_name}")
    if detail:
        parts.append(detail)
    return " - ".join(parts) or "reachable"


def server_title(server, status):
    return f"[{'up' if status.up else 'down'}] {server['name']}"


def checked_at(now):
    return now.astimezone(datetime.timezone.utc).strftime("%H:%M:%S UTC")


def status_text(rows, now):
    """Plain-text rendering, used for the on-demand reply and as the fallback when embeds are refused."""
    if not rows:
        return "**Game servers**\nno servers are configured."
    lines = [escape_mentions(f"{server_title(server, status)} - {server_line(status)}") for server, status in rows]
    return "**Game servers**\n" + "\n".join(lines) + f"\nlast checked {checked_at(now)}"


def status_embed(rows, now):
    ups = sum(1 for _, status in rows if status.up)
    color = COLORS["all_up" if ups == len(rows) else "all_down" if ups == 0 else "mixed"]
    embed = style.card("info", title="Game servers", color=color, footer_text=f"last checked {checked_at(now)}", timestamp=now)
    embed.description = f"{ups} of {len(rows)} up" if rows else "no servers are configured."
    for server, status in rows:
        embed.add_field(server_title(server, status), server_line(status))
    return embed
