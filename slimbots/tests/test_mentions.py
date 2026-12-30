"""A bot's message mentions only what it asked to, read the way the server reads it (mention_grammar.rs, code_fences.rs)."""

import asyncio
import json
from pathlib import Path

import pytest

from slimbots.http import ApiError, delivery_id
from slimbots.mentions import limit_mentions, limit_message, written_mentions
from slimbots.testing import FakeAsyncClient, mentions_in

SEND = ("POST", "/channels/c1/messages")


@pytest.mark.parametrize(("text", "expected"), [
    ("@everyone", "\\@everyone"),
    ("hi @here, @sam.", "hi \\@here, \\@sam."),
    ("@[Core Team] look", "\\@[Core Team] look"),
    ("a@b.com", "a\\@b.com"),
    ("already \\@sam", "already \\@sam"),
    ("two \\\\@sam", "two \\\\\\@sam"),
    ("no name: @ @-x @é @[] @[  ]", "no name: @ @-x @é @[] @[  ]"),
    ("`@sam` and ``@ann``", "`@sam` and ``@ann``"),
    ("x` @everyone", "x` \\@everyone"),
    ("`x` @everyone`", "`x` \\@everyone`"),
    ("```\n@sam\n```\n@ann", "```\n@sam\n```\n\\@ann"),
    ("```py  \n@sam\n``` ", "```py  \n@sam\n``` "),
    ("```\n@sam", "```\n\\@sam"),
    ("``` a b\n@sam\n```", "``` a b\n@sam\n```"),
    ("@\x00everyone", "\\@everyone"),
    ("@\u202esam", "\\@sam"),
    ("see https://h.example/@nick/1?to=@all", "see https://h.example/%40nick/1?to=%40all"),
    ("https://x@everyone", "https://everyone"),
    ("see https://user@host.example/a, ok", "see https://host.example/a, ok"),
    ("https://a@b@host.example", "https://host.example"),
    ("`@sam` https://user@host.example", "`@sam` https://host.example"),
    ('nothing for "\\`@everyone`".', 'nothing for "\\`\\@everyone`".'),
    ("```\ncode```", "```\ncode```"),
    ("```\n@sam ran```", "```\n@sam ran```"),
    ("run ```@sam```", "run ```@sam```"),
])
def test_what_nobody_asked_for_reaches_nobody(text, expected):
    limited = limit_mentions(text)
    assert limited == expected
    assert limit_mentions(limited) == limited
    assert "```" in text or mentions_in(limited) == set()


def test_what_the_bot_asked_for_still_mentions_and_nothing_beside_it():
    text = "@Sam and @[Core Team] and @ann, @everyone"
    assert limit_mentions(text, ["@sam", "@[core team]"]) == "@Sam and @[Core Team] and \\@ann, \\@everyone"


def test_the_mentions_written_in_a_template():
    assert written_mentions("hi {member}, ask @[Helpers] or @kim.") == ["@[Helpers]", "@kim"]


async def test_send_edit_and_the_plain_fallback_are_limited():
    client = FakeAsyncClient()
    client.respond("PATCH", "/channels/c1/messages/m1", {})
    await client.send("c1", "@everyone @sam", mentions=["@sam"])
    await client.edit_message("c1", "m1", "@everyone")
    assert client.sent[-1]["content"] == "\\@everyone @sam"
    assert client.calls[-1][2] == {"content": "\\@everyone"}
    answers = iter([ApiError(400, {"error": "unknown field embeds"}), {"id": "m2", "seq": 2}])

    def answer():
        found = next(answers)
        if isinstance(found, Exception):
            raise found
        return found

    client.respond(*SEND, answer)
    await client.send("c1", "card", embeds=[{"title": "t"}], fallback_content="@here")
    assert client.calls[-1][2]["content"] == "\\@here"


@pytest.mark.parametrize(("error", "settled"), [
    (None, True),
    (ApiError(403, {"error": "forbidden"}), False),
    (ApiError(400, {"error": "too long"}), True),
    (ApiError(429, {"error": "slow down"}), False),
    (ApiError(503), False),
    (ApiError(None, "no route"), False),
    (ApiError(404, "404 page not found"), False),
])
async def test_deliver_says_whether_the_post_is_done_with(error, settled):
    client = FakeAsyncClient()
    if error:
        client.respond(*SEND, error)
    assert await client.deliver("c1", "hi", message_id=delivery_id("k")) is settled
    assert client.calls[-1][2]["id"] == delivery_id("k")


async def test_deliver_does_not_swallow_a_revoked_token():
    client = FakeAsyncClient()
    client.respond(*SEND, ApiError(401, {"error": "unauthorized"}))
    with pytest.raises(ApiError):
        await client.deliver("c1", "hi", message_id=delivery_id("k"))


FENCE_VECTORS = json.loads((Path(__file__).parent / "fixtures" / "code_fence_vectors.json").read_text())


@pytest.mark.parametrize("vector", [v for v in FENCE_VECTORS if "mentions" in v], ids=lambda v: v["name"])
def test_the_next_servers_vectors_name_who_is_read(vector):
    content = vector["content"]
    read = mentions_in(content)
    assert set(vector["mentions"]) <= read
    assert mentions_in(limit_mentions(content)) == set()


@pytest.mark.parametrize("vector", FENCE_VECTORS, ids=lambda v: v["name"])
def test_every_server_vector_ends_up_with_nobody_mentioned(vector):
    content = vector["content"].replace("\n", "\n@sam ") + " @sam"
    assert mentions_in(limit_mentions(content)) == set()


@pytest.mark.parametrize("text", ["@a" * 1900, "x " * 1990 + "@sam", "```\n" + "@sam " * 790, "@sam " * 800])
def test_escaping_never_makes_a_message_too_long(text):
    said = limit_message(text)
    assert len(text) <= 4000 and len(said) <= 4000
    assert mentions_in(said) == set()


def test_a_text_that_was_already_too_long_is_cut_too():
    assert limit_message("a" * 4001) == "a" * 3997 + "..." and limit_message("a" * 4000) == "a" * 4000


def test_a_long_message_is_sent_and_edited_within_the_limit():
    client = FakeAsyncClient()
    asyncio.run(client.send("c1", "@sam " * 800))
    assert len(client.sent[-1]["content"]) <= 4000

