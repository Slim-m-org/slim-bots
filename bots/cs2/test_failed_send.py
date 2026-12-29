#!/usr/bin/env python3
"""A "just started CS2" the server did not take is posted on a later poll; run directly: python3 test_failed_send.py."""

import asyncio

import bot as cs2
from slimbots.http import ApiError
from slimbots.testing import run_module_tests
from test_bot import ID_ANN, Rig

POSTS = ("POST", "/channels/c-announce/messages")


def started(first_answer=None):
    rig = Rig()
    rig.link_all()
    rig.poll()
    rig.players[ID_ANN] = ("Ann", 1, "730")
    if first_answer:
        rig.client.respond(*POSTS, first_answer)
    rig.poll()
    rig.client._responses.pop(POSTS, None)
    if first_answer:
        rig.client.sent.clear()
    rig.poll()
    return [s["content"] for s in rig.client.sent]


def test_control_a_start_the_server_took_is_posted_once():
    assert started() == ["@ann just started CS2."]


def test_a_start_the_server_refused_is_posted_on_the_next_poll():
    assert started(ApiError(503)) == ["@ann just started CS2."]


def test_someone_who_unlinks_during_a_poll_is_not_announced():
    rig = Rig()
    rig.link_all()
    rig.poll()
    rig.players[ID_ANN] = ("Ann", 1, "730")
    players = asyncio.run(cs2.bot.store.run(cs2.all_players))
    found = asyncio.run(cs2.summaries(players))
    asyncio.run(cs2.bot.store.run(lambda c: c.execute("DELETE FROM players WHERE user_id = ?", ("u-ann",)) and c.commit()))
    asyncio.run(cs2.announce(players, found))
    assert rig.client.sent == []


if __name__ == "__main__":
    run_module_tests(globals())
