#!/usr/bin/env python3
"""A month `!recap` refuses costs nobody a wait; run directly: python3 test_mistyped.py."""

import asyncio

from slimbots.testing import run_module_tests
from test_bot import memories, ms, msg, say, setup


def again(text):
    """Sends `text` without clearing the waits, as `say` would."""
    asyncio.run(memories.bot.process_message({"id": "m-2", "channel_id": "c-gen", "author_id": "u-ann", "content": text, "seq": 2}))


def rig():
    return setup({"c-gen": [msg(ms(2026, 10, 4), "we planned the trip properly this time")]})


def test_control_a_recap_that_was_given_starts_the_wait():
    client = rig()
    say("!recap 2026-10")
    again("!recap 2026-10")
    assert len(client.sent) == 1 and "try again" in client.ephemerals[-1]["content"]


def test_a_refused_month_does_not_start_the_wait():
    client = rig()
    say("!recap 2026-13")
    assert "give a past month" in client.ephemerals[-1]["content"]
    again("!recap 2026-10")
    assert len(client.sent) == 1, client.ephemerals[-1]["content"]


if __name__ == "__main__":
    run_module_tests(globals())
