"""An outage is one story: gone, a reminder when it takes long, back; and the first connection says who this is."""

import asyncio
import logging

import pytest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from slimbots import ApiError, Bot
from slimbots.logs import Repeats
from slimbots.outage import Outage, lasted, server_restarted
from slimbots.testing import FakeAsyncClient, wire_bot

DOWN = ApiError(None, "connection refused")
RESTART = ConnectionClosedError(Close(1012, "service restart"), None)


@pytest.fixture
def story(caplog):
    caplog.set_level(logging.INFO)
    now = [0.0]
    outage = Outage(logging.getLogger("slimbots.bot"), "slim.example", lambda: now[0])
    return outage, now, lambda: [r.getMessage() for r in caplog.records]


def test_five_minutes_away_are_two_lines(story):
    outage, now, lines = story
    outage.over("@roles")
    for second in (0, 1, 3, 7, 60, 120, 240):
        now[0] = second
        outage.failed(DOWN)
    now[0] = 299
    outage.over("@roles")
    assert lines() == [
        "connected to slim.example as @roles",
        "lost the connection to slim.example, trying again until it works: ApiError: network error: connection refused",
        "connected to slim.example again after 4 min 59 s",
    ]


def test_a_long_outage_is_mentioned_after_5_minutes_1_hour_and_6_hours(story):
    outage, now, lines = story
    for second in range(0, 24 * 3600, 60):
        now[0] = second
        outage.failed(DOWN)
    assert [line.split(" and ")[0] for line in lines()[1:]] == [
        "still no connection to slim.example after 5 min 0 s",
        "still no connection to slim.example after 1 h 0 min",
        "still no connection to slim.example after 6 h 0 min",
    ]


def test_the_second_outage_of_a_day_is_printed_too(story, caplog):
    outage, now, _ = story
    repeats = Repeats()
    outage.over("@roles")
    for second in (600, 1200):
        now[0] = second
        outage.failed(DOWN)
        now[0] = second + 4
        outage.over("@roles")
    for record, second in zip(caplog.records, (0, 600, 604, 1200, 1204)):
        record.created = second
    assert [r.getMessage().split(" ")[0] for r in caplog.records if repeats.filter(r)] == ["connected", "lost", "connected", "lost", "connected"]


def test_a_server_never_reached_is_not_called_lost(story):
    outage, _, lines = story
    outage.failed(DOWN)
    outage.over("@roles: 2 channels")
    assert lines()[0].startswith("cannot reach slim.example") and lines()[1] == "connected to slim.example as @roles: 2 channels"


def test_a_bug_keeps_its_traceback_every_time(story, caplog):
    outage, _, _ = story
    outage.failed(KeyError("me_id"))
    outage.failed(KeyError("me_id"))
    assert [(r.levelno, type(r.exc_info[1])) for r in caplog.records] == [(logging.ERROR, KeyError)] * 2


@pytest.mark.parametrize("seconds, words", [(2.6, "3 s"), (303, "5 min 3 s"), (7620, "2 h 7 min")])
def test_durations_read_as_words(seconds, words):
    assert lasted(seconds) == words


def test_only_a_restart_of_the_server_counts_as_one():
    assert server_restarted(RESTART)
    assert not server_restarted(ConnectionClosedError(None, None)) and not server_restarted(DOWN)


async def waits_after(monkeypatch, err):
    bot, attempts, waits = Bot(base_delay=1.0), [], []
    wire_bot(bot, FakeAsyncClient())
    bot._jitter = lambda low, high: high

    async def connect_once(mark_ready):
        attempts.append(1)
        if len(attempts) > 1:
            raise asyncio.CancelledError
        raise err

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(bot, "_connect_once", connect_once)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await bot._run_forever()
    return waits


async def test_after_a_server_restart_the_first_try_is_spread_over_ten_seconds(monkeypatch):
    assert await waits_after(monkeypatch, RESTART) == [10.0]


async def test_any_other_drop_waits_as_before(monkeypatch):
    assert await waits_after(monkeypatch, DOWN) == [1.5]


async def test_the_first_connection_says_account_channels_commands_and_version(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    bot = Bot()
    wire_bot(bot, FakeAsyncClient(base="https://slim.example"))
    bot.username = "roles"

    @bot.command()
    async def pick(ctx):
        """Pick a role."""

    async def connect_once(mark_ready):
        mark_ready()
        raise asyncio.CancelledError

    monkeypatch.setattr(bot, "_connect_once", connect_once)
    with pytest.raises(asyncio.CancelledError):
        await bot._run_forever()
    (line,) = [r.getMessage() for r in caplog.records if "connected to" in r.getMessage()]
    assert line.startswith("connected to slim.example as @roles: 0 channels, 2 commands, slim-m bots library ")
