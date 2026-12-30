#!/usr/bin/env python3
"""A daily memory the server did not take is posted on a later round; run directly: python3 test_failed_send.py."""

import asyncio

from slimbots.http import ApiError
from slimbots.testing import feed_frame, run_module_tests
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


def refused_round(client):
    """How many history pages one more refused round reads."""
    before = len(client.pages)
    asyncio.run(memories.daily())
    return len(client.pages) - before


def test_a_channel_that_takes_no_post_does_not_have_the_history_read_again_each_round():
    client = setup({"c-gen": [msg(ms(2025, 11, 4), "we should all watch that film again soon")]})
    memories.POST_CHANNEL, memories.POST_HOUR, memories.MONTHLY = "c-post", 9, False
    client.respond(*POSTS, ApiError(403, {"error": "missing permission"}))
    assert refused_round(client) > 0
    assert [refused_round(client) for _ in range(3)] == [0, 0, 0]
    client._responses.pop(POSTS, None)
    client.sent.clear()
    assert refused_round(client) == 0
    assert len(client.sent) == 1 and "watch that film" in client.sent[0]["content"]


def test_a_message_deleted_while_the_post_waits_is_not_quoted():
    store = {"c-gen": [msg(ms(2025, 11, 4), "we should all watch that film again soon")]}
    client = setup(store)
    memories.POST_CHANNEL, memories.POST_HOUR, memories.MONTHLY = "c-post", 9, False
    client.respond(*POSTS, ApiError(403, {"error": "missing permission"}))
    asyncio.run(memories.daily())
    gone = store["c-gen"].pop()
    asyncio.run(feed_frame(memories.bot, {"type": "message.deleted", "channel_id": "c-gen", "message_id": gone["id"], "seq": 9}))
    client._responses.pop(POSTS, None)
    client.sent.clear()
    asyncio.run(memories.daily())
    assert client.sent == []


if __name__ == "__main__":
    run_module_tests(globals())
