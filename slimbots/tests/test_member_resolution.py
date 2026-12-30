"""A Member argument resolves by id, then username, and takes a display name only when exactly one member has it."""

import pytest

from slimbots import Bot, Member
from slimbots import BadArgument
from slimbots.arguments import _member
from slimbots.http import ApiError
from slimbots.space import Space
from slimbots.testing import FakeAsyncClient, human, wire_bot

# Roster order is id order, so the older impostor comes first, as it would from `GET /members`.
ROSTER = [
    human("u1", "mallory", "alice"),
    human("u2", "alice", "Alice Liddell"),
    human("u3", "sam1", "Sam"),
    human("u4", "sam2", "sam"),
    human("u5", "bob", "Bobby"),
]


async def a_space():
    client = FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/members", ROSTER)
    space = Space(client)
    await space.refresh_members()
    return space, client


def a_ctx(space):
    return type("Ctx", (), {"bot": type("B", (), {"space": space})()})()


async def test_a_username_beats_an_older_members_matching_display_name():
    space, _client = await a_space()
    assert (await space.get_member("alice")).id == "u2"
    assert (await space.get_member("ALICE")).id == "u2"


async def test_an_exact_id_still_resolves_first():
    space, _client = await a_space()
    assert (await space.get_member("u1")).id == "u1"


async def test_a_display_name_only_one_member_has_still_resolves():
    space, _client = await a_space()
    assert (await space.get_member("bobby")).id == "u5"


async def test_a_display_name_two_members_share_resolves_to_nobody():
    space, _client = await a_space()
    assert await space.get_member("sam") is None


async def test_the_converter_asks_for_the_username_when_a_display_name_is_shared():
    space, _client = await a_space()
    with pytest.raises(BadArgument, match="@username"):
        await _member(a_ctx(space), "sam", "who")


async def test_an_at_mention_matches_usernames_only():
    space, client = await a_space()
    assert (await _member(a_ctx(space), "@alice", "who")).id == "u2"
    client.respond("GET", "/users/bobby", ApiError(404, {"error": "not_found"}))
    with pytest.raises(BadArgument, match="no member called"):
        await _member(a_ctx(space), "@bobby", "who")


async def test_resolve_member_reads_a_stored_id_and_never_a_name():
    space, client = await a_space()
    client.respond("GET", "/users/alice", ApiError(404, {"error": "not_found"}))
    assert (await space.resolve_member("u2")).id == "u2"
    with pytest.raises(ApiError):
        await space.resolve_member("alice")


@pytest.mark.parametrize("failure, words", [
    (ApiError(400, "invalid uuid"), "no member called `ghost` here"),
    (ApiError(404, {"error": "no such user"}), "no member called `ghost` here"),
    (ApiError(502, "down"), "could not look up `ghost`; try again in a moment"),
    (ApiError(None, "connection reset"), "could not look up `ghost`; try again in a moment"),
    (ApiError(404, "404 page not found"), "could not look up `ghost`; try again in a moment"),
], ids=["not-an-id", "gone", "bad-gateway", "network", "a-proxys-404"])
async def test_a_failed_lookup_is_not_told_as_a_missing_member(failure, words):
    client, bot = FakeAsyncClient(), Bot(prefix="!")
    wire_bot(bot, client)
    client.respond("GET", "/members", [human("u1")])
    await bot.space.refresh_members()
    client.respond("GET", "/users/ghost", failure)

    @bot.command()
    async def who(ctx, member: Member):
        await ctx.reply(member.display_name)

    await bot.process_message({"id": "m1", "author_id": "u1", "channel_id": "c1", "content": "!who ghost"})
    assert client.ephemerals[-1]["content"] == words
