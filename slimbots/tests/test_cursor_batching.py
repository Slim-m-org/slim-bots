"""The place in each channel is noted in memory and saved from a thread: a locked or full disk never holds the bot up."""

import asyncio
import logging
import sqlite3
import time

import pytest

from slimbots import Bot, cursor, position
from slimbots.position import Position
from slimbots.testing import FakeAsyncClient, human, wire_bot


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "cursor.db")


def opened(path):
    conn = sqlite3.connect(path, isolation_level=None, timeout=0.05)
    cursor.init_table(conn)
    return conn


def saved(path):
    conn = opened(path)
    try:
        return cursor.load(conn)
    finally:
        conn.close()


def locked(path):
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    return holder


def release(holder):
    holder.rollback()
    holder.close()


async def until(condition, seconds=5):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.005)


async def test_a_burst_of_messages_is_written_once_shortly_after(path, monkeypatch):
    writes = []
    real = cursor.save
    monkeypatch.setattr(cursor, "save", lambda conn, seqs: writes.append(dict(seqs)) or real(conn, seqs))
    place = Position(opened(path))
    for number in range(1, 41):
        place.note("c1" if number % 2 else "c2", number)
    assert writes == [], "a message wrote to sqlite on the spot"
    await until(lambda: writes)
    await place.close()
    assert writes == [{"c1": 39, "c2": 40}] and saved(path) == {"c1": 39, "c2": 40}


async def test_a_place_never_moves_backwards(path):
    conn = opened(path)
    cursor.set(conn, "c1", 10)
    place = Position(conn)
    place.note("c1", 4)
    place.note("c2", 0)
    assert place.get("c1") == 10 and place.get("c2") == 0 and place.get("c3") is None
    await place.close()
    assert saved(path) == {"c1": 10, "c2": 0}


async def test_a_locked_file_never_blocks_the_loop(path, monkeypatch):
    place = Position(opened(path))
    holder = locked(path)
    try:
        place.note("c1", 1)
        await asyncio.sleep(position.SAVE_SECONDS + 0.05)
        longest = 0.0
        for _ in range(20):
            before = time.monotonic()
            await asyncio.sleep(0.01)
            longest = max(longest, time.monotonic() - before)
        assert longest < 0.5, f"the loop stood still for {longest:.2f} s while the file was locked"
    finally:
        release(holder)
    await place.close()
    assert saved(path) == {"c1": 1}


async def test_a_save_that_failed_is_tried_again_with_growing_waits_and_two_lines(path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    waits, tries = [], []
    real_sleep = asyncio.sleep

    async def sleep(seconds):
        waits.append(seconds)
        await real_sleep(0)

    async def save(self):
        tries.append(1)
        if len(tries) < 9:
            return sqlite3.OperationalError("database or disk is full")
        self._unsaved.clear()
        return None

    place = Position(opened(path))
    monkeypatch.setattr(Position, "save", save)
    monkeypatch.setattr(position.asyncio, "sleep", sleep)
    place.note("c1", 1)
    await place._saver
    assert waits == [position.SAVE_SECONDS, 1, 2, 4, 8, 16, 32, 60, 60]
    assert [r.getMessage() for r in caplog.records] == [
        "could not save the place in the channels (database or disk is full); trying again until it works",
        "saved the place in the channels again after 9 tries",
    ]


async def test_what_is_noted_during_a_save_is_saved_next(path, monkeypatch):
    place = Position(opened(path))
    real = position._save_file

    def slow(file, seqs):
        time.sleep(0.05)
        real(file, seqs)

    monkeypatch.setattr(position, "_save_file", slow)
    place.note("c1", 1)
    saving = asyncio.create_task(place.save())
    await asyncio.sleep(0.01)
    place.note("c1", 2)
    await saving
    assert saved(path) == {"c1": 1}
    await place.close()
    assert saved(path) == {"c1": 2}


async def test_a_live_message_runs_its_command_while_the_file_is_locked(path):
    bot, client = Bot(channels={"c1"}, prefix="!"), FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/members", [human("u1")])
    wire_bot(bot, client, me_id="bot-1")
    await bot.space.refresh_members()
    bot._position = Position(opened(path))
    ran = []

    @bot.command()
    async def ping(ctx):
        ran.append(ctx.message["seq"])

    holder = locked(path)
    message = {"id": "m1", "author_id": "u1", "channel_id": "c1", "content": "!ping", "seq": 1}
    try:
        await asyncio.wait_for(bot._handle_frame({"type": "message.created", "channel_id": "c1", "message": message}), 1)
        await asyncio.gather(*list(bot._background_tasks))
    finally:
        release(holder)
    await bot._position.close()
    assert ran == [1] and saved(path) == {"c1": 1}


async def test_an_old_bots_file_keeps_its_places(path):
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE cursors (channel_id TEXT PRIMARY KEY, after_seq INTEGER NOT NULL);"
        "INSERT INTO cursors VALUES ('c1', 812), ('c2', 0);"
    )
    old.close()
    bot = Bot(cursor_path=path)
    bot._open_cursor()
    assert bot._position.get("c1") == 812 and bot._position.get("c2") == 0
    await bot._position.close()
