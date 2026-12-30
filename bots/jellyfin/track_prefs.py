"""Each member's last audio and subtitle choice, applied when they start their next stream; see README.md."""

from __future__ import annotations

import contextlib
import sqlite3

import tracks

TABLE_SQL = "CREATE TABLE IF NOT EXISTS user_track_prefs (slimm_user_id TEXT PRIMARY KEY, audio TEXT, captions TEXT)"
UNCHANGED = object()


def init(conn):
    conn.execute(TABLE_SQL)


def get(conn, slimm_user_id):
    """`(audio, captions)` language keys a member last chose; captions is `off` when they turned them off, each None when never chosen."""
    row = conn.execute("SELECT audio, captions FROM user_track_prefs WHERE slimm_user_id = ?", (slimm_user_id,)).fetchone()
    return (row[0], row[1]) if row else (None, None)


def remember(conn, slimm_user_id, *, audio=UNCHANGED, captions=UNCHANGED):
    """Stores what was given and keeps what was not."""
    before_audio, before_captions = get(conn, slimm_user_id)
    conn.execute(
        "INSERT OR REPLACE INTO user_track_prefs (slimm_user_id, audio, captions) VALUES (?, ?, ?)",
        (slimm_user_id, before_audio if audio is UNCHANGED else audio, before_captions if captions is UNCHANGED else captions),
    )
    conn.commit()


def forget(conn, slimm_user_id):
    conn.execute("DELETE FROM user_track_prefs WHERE slimm_user_id = ?", (slimm_user_id,))
    conn.commit()


def usable(item, audio, captions):
    """The remembered choices this title can honour; one it has no such track for is dropped so the media default plays."""
    audio = audio if audio is not None and tracks.audio_in(item, audio) else None
    captions = captions if captions == tracks.OFF or (captions is not None and tracks.subtitle_in(item, captions)) else None
    return audio, captions


async def load(bot, slimm_user_id):
    """The member's stored `(audio, captions)`; a storage failure means no preference, never a failed stream."""
    with contextlib.suppress(sqlite3.Error):
        return await bot.store.run(get, slimm_user_id)
    return None, None


async def save(bot, slimm_user_id, **choices):
    """Best-effort: remembering a choice must never interrupt playback."""
    with contextlib.suppress(sqlite3.Error):
        await bot.store.run(remember, slimm_user_id, **choices)
