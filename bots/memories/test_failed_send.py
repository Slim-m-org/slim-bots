#!/usr/bin/env python3
"""A daily memory the server did not take is posted on a later round; run directly: python3 test_failed_send.py."""

import asyncio

from slimbots.http import ApiError
from slimbots.testing import run_module_tests
from test_bot import memories, ms, msg, setup

POSTS = ("POST", "/channels/c-post/messages")


def posted(first_answer=None):
    client = setup({"c-gen": [msg(ms(2025, 11, 4), "we should all watch that film again soon")]})
    memories.POST_CHANNEL, memories.POST_HOUR, memories.MONTHLY = "c-post", 9, False
    if first_answer:
        client.respond(*POSTS, first_answer)
    asyncio.run(memories.daily())
    client._responses.pop(POSTS, None)
    if first_answer:
        client.sent.clear()
    asyncio.run(memories.daily())
    return len(client.sent)


def test_control_a_memory_the_server_took_is_posted_once():
    assert posted() == 1


def test_a_memory_the_server_refused_is_posted_on_the_next_round():
    assert posted(ApiError(503)) == 1


if __name__ == "__main__":
    run_module_tests(globals())
