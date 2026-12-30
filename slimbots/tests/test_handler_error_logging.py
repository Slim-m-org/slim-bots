"""A bug in a handler or in the connection loop is logged with its traceback, an outside failure with one line."""

import asyncio
import logging

import pytest
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.http11 import Response

from slimbots import ApiError, ServiceHTTPError
from slimbots.bot import Bot
from slimbots.lifecycle import guard_dispatch
from slimbots.testing import FakeAsyncClient, human, wire_bot


def _only(caplog, text):
    return next(r for r in caplog.records if text in r.getMessage())


async def test_a_handler_bug_keeps_its_traceback_and_names_the_handler(caplog):
    async def on_member_join(member):
        return {}["missing"]

    assert await guard_dispatch(on_member_join, None) is None
    record = _only(caplog, "unhandled error in")
    assert "on_member_join" in record.getMessage()
    assert record.levelno == logging.ERROR and isinstance(record.exc_info[1], KeyError)


async def test_an_api_failure_in_a_handler_is_one_line_without_a_traceback(caplog):
    async def on_raw_message(message):
        raise ApiError(403, {"error": "insufficient permissions"})

    await guard_dispatch(on_raw_message, {})
    record = _only(caplog, "unhandled error in")
    assert record.levelno == logging.WARNING and record.exc_info is None
    assert "ApiError: HTTP 403" in record.getMessage()


async def test_a_revoked_token_still_stops_the_dispatch(caplog):
    async def handler():
        raise ApiError(401, {"error": "invalid credentials"})

    with pytest.raises(ApiError):
        await guard_dispatch(handler)
    assert caplog.records == []


async def test_a_button_handler_bug_keeps_its_traceback(caplog):
    bot = Bot(prefix="!")
    bot.client = FakeAsyncClient()

    @bot.button("hit")
    async def hit(interaction):
        raise RuntimeError("boom")

    frame = {
        "type": "interaction.created", "interaction_id": "i1", "channel_id": "c1", "message_id": "m1",
        "custom_id": "hit", "user_id": "u1", "user_display_name": "Alice", "created_at": 1,
    }
    await bot._handle_frame(frame)
    await asyncio.gather(*list(bot._background_tasks))
    record = _only(caplog, "unhandled error in button `hit`")
    assert record.exc_info and "boom" in str(record.exc_info[1])


async def test_a_connect_bug_is_logged_with_its_traceback_on_every_retry(monkeypatch, caplog):
    bot = Bot()
    wire_bot(bot, FakeAsyncClient())
    attempts = []

    async def connect_once(mark_ready):
        attempts.append(1)
        if len(attempts) < 3:
            raise KeyError("me_id")
        raise asyncio.CancelledError

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(bot, "_connect_once", connect_once)
    monkeypatch.setattr(asyncio, "sleep", no_wait)
    with pytest.raises(asyncio.CancelledError):
        await bot._run_forever()
    bugs = [r for r in caplog.records if "a bug in the bot" in r.getMessage()]
    assert [(r.levelno, type(r.exc_info[1])) for r in bugs] == [(logging.ERROR, KeyError)] * 2


@pytest.mark.parametrize("drop", [
    ConnectionClosedError(None, None),
    InvalidStatus(Response(502, "Bad Gateway", Headers(), b"")),
    asyncio.TimeoutError(),
], ids=["closed-without-a-close-frame", "proxy-502-on-upgrade", "timeout"])
async def test_a_dropped_socket_is_one_warning_line_not_a_bug(monkeypatch, caplog, drop):
    bot = Bot()
    wire_bot(bot, FakeAsyncClient())
    attempts = []

    async def connect_once(mark_ready):
        attempts.append(1)
        if len(attempts) == 1:
            raise drop
        raise asyncio.CancelledError

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(bot, "_connect_once", connect_once)
    monkeypatch.setattr(asyncio, "sleep", no_wait)
    with pytest.raises(asyncio.CancelledError):
        await bot._run_forever()
    (outage,) = [r for r in caplog.records if "cannot reach" in r.getMessage()]
    assert outage.levelno == logging.WARNING and outage.exc_info is None
    assert type(drop).__name__ in outage.getMessage()


@pytest.fixture
async def commanded():
    bot, client = Bot(prefix="!"), FakeAsyncClient()
    client.respond("GET", "/members", [human("u1")])
    wire_bot(bot, client, me_id="bot-1")
    await bot.space.refresh_members()
    client.respond("DELETE", "/members/u2/timeout", ApiError(403, {"error": "insufficient permissions", "missing": ["KICK_MEMBERS"]}))

    @bot.command()
    async def pardon(ctx):
        await ctx.bot.client.lift_member_timeout("u2")

    async def say(text):
        await bot.process_message({"id": "m1", "author_id": "u1", "channel_id": "c1", "content": text})

    return bot, client, say


async def test_a_command_the_server_refused_is_logged_with_the_missing_permission(commanded, caplog):
    _, client, say = commanded
    await say("!pardon")
    (line,) = [r for r in caplog.records if "`pardon`" in r.getMessage()]
    assert line.levelno == logging.WARNING and line.exc_info is None
    assert "channel c1" in line.getMessage() and "missing: KICK_MEMBERS" in line.getMessage()
    assert client.ephemerals[-1]["content"] == "I can't do that: my account is missing a permission (Kick members)."


async def test_a_command_stopped_by_the_network_is_logged_too(commanded, caplog):
    _, client, say = commanded
    client.respond("DELETE", "/members/u2/timeout", ApiError(None, "connection reset"))
    await say("!pardon")
    assert "`pardon` in channel c1 stopped: ApiError: network error: connection reset" in caplog.text


async def test_a_failure_of_another_service_is_one_line(caplog):
    async def poll():
        raise ServiceHTTPError("jellyfin answered HTTP 503", 503)

    await guard_dispatch(poll)
    record = _only(caplog, "unhandled error in")
    assert record.levelno == logging.WARNING and record.exc_info is None
