#!/usr/bin/env python3
"""A post the server did not take is made later, once; run directly: python3 test_failed_send.py."""

import asyncio

from slimbots.http import ApiError
from slimbots.testing import run_module_tests
from test_bot import events, move_start, plan, press, say, setup

POSTS = ("POST", "/channels/c1/messages")


def tick():
    try:
        asyncio.run(events.tick())
    except ApiError:
        pass


def due(client, minutes):
    plan(client)
    press("event:1:yes", "u-bob")
    move_start(minutes)
    client.sent.clear()


def taken(client, word):
    return [s for s in client.sent if word in s["content"]]


def test_control_a_reminder_the_server_took_is_posted_once():
    client = setup()
    due(client, 10)
    tick()
    tick()
    assert len(taken(client, "starts at")) == 1


def after_a_failure(minutes, word):
    client = setup()
    due(client, minutes)
    client.respond(*POSTS, ApiError(503))
    tick()
    del client._responses[POSTS]
    client.sent.clear()
    tick()
    tick()
    return taken(client, word)


def test_a_reminder_the_server_refused_is_posted_on_a_later_tick():
    assert len(after_a_failure(10, "starts at")) == 1


def test_a_start_the_server_refused_is_posted_on_a_later_tick():
    assert len(after_a_failure(-1, "starting now")) == 1


def test_a_start_told_long_after_says_when_it_was():
    (said,) = after_a_failure(-30, "start")
    assert "started at " in said["content"] and "starting now" not in said["content"]


def test_an_event_whose_post_failed_does_not_stay_on_the_list():
    client = setup()
    client.respond(*POSTS, ApiError(503))
    say('!event "movie night" fri 8pm')
    del client._responses[POSTS]
    say("!event list")
    assert client.ephemerals[-1]["content"] == "no events are planned."


if __name__ == "__main__":
    run_module_tests(globals())
