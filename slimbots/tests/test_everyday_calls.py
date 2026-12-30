"""Buttons and files on a normal answer, polls, who reacted, older messages, and changing a canvas note."""

import time

import pytest

from slimbots import ApiError, Bot, Button, Canvas, Message, rows
from slimbots.testing import FakeAsyncClient, feed_frame, human, wire_bot


@pytest.fixture
async def bot():
    bot, client = Bot(prefix="!"), FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/members", [human("u1")])
    wire_bot(bot, client, me_id="bot-1")
    await bot.space.refresh_members()
    return bot


async def say(bot, content):
    await feed_frame(bot, {"type": "message.created", "channel_id": "c1", "message": {
        "id": "m1", "seq": 1, "channel_id": "c1", "author_id": "u1", "content": content,
    }})


@pytest.mark.parametrize("answer", ["send", "reply"])
async def test_an_answer_can_carry_buttons_and_files(bot, answer):
    @bot.command()
    async def menu(ctx):
        await getattr(ctx, answer)("pick one", components=rows([Button("Yes", "yes")]), attachment_ids=["a1"])

    await say(bot, "!menu")
    (sent,) = bot.client.sent
    assert sent["components"] == [{"buttons": [{"label": "Yes", "style": "secondary", "custom_id": "yes"}]}]
    assert sent["attachment_ids"] == ["a1"] and sent.get("reply_to_id") == ("m1" if answer == "reply" else None)


async def test_a_poll_is_a_message_that_can_be_read_voted_on_and_ended(bot):
    made = []

    @bot.command()
    async def pizza(ctx):
        made.append(await ctx.send_poll("Pizza friday?", ["yes", "no"], closes_in=3600))

    before = time.time()
    await say(bot, "!pizza")
    (body,) = bot.client.sent
    assert body["question"] == "Pizza friday?" and body["options"] == ["yes", "no"] and "content" not in body
    assert 3599_000 <= body["close_at"] - before * 1000 <= 3605_000
    message = made[0]
    assert [(o.position, o.label, o.votes) for o in message.poll.options] == [(0, "yes", 0), (1, "no", 0)]
    assert not message.poll.closed and message.poll.close_at == body["close_at"]
    await message.end_poll()
    assert bot.client.calls[-1][:2] == ("POST", f"/messages/{message.id}/polls/end")


async def test_a_poll_goes_out_with_every_option_and_its_texts_cut(bot):
    await bot.client.send_poll("c1", "q" * 400, ["a" * 200, "b"], multiple=True, content="hello @everyone", reply_to_id="m1")
    (body,) = bot.client.sent
    assert len(body["question"]) == 300 and len(body["options"][0]) == 100
    assert body["multiple"] is True and body["ranked"] is False and body["reply_to_id"] == "m1"
    assert "close_at" not in body and body["content"] == "hello \\@everyone"


def test_a_message_without_a_poll_has_none():
    assert Message({"id": "m1"}, client=FakeAsyncClient(), channel_id="c1").poll is None


async def test_who_reacted_is_read_page_by_page():
    client = FakeAsyncClient()
    path = "/messages/m1/reactions/%F0%9F%91%8D"
    client.respond("GET", f"{path}?limit=100", {"users": [{"user_id": "u1"}, {"user_id": "u2"}], "next_cursor": "n"})
    client.respond("GET", f"{path}?after=n&limit=100", {"users": [{"user_id": "u3"}], "next_cursor": None})
    message = Message({"id": "m1"}, client=client, channel_id="c1")
    assert await message.reaction_users("\U0001f44d") == ["u1", "u2", "u3"]


async def test_reactions_of_others_can_be_taken_off():
    client = FakeAsyncClient()
    message = Message({"id": "m1"}, client=client, channel_id="c1")
    await message.clear_reactions()
    await message.clear_reactions(emoji="x", user_id="u2")
    assert [(method, path, params) for method, path, _, params in client.calls] == [
        ("DELETE", "/messages/m1/reactions", None), ("DELETE", "/messages/m1/reactions", {"emoji": "x", "user_id": "u2"}),
    ]


async def test_older_messages_come_as_messages():
    client = FakeAsyncClient()
    client.respond("GET", "/channels/c1/messages?limit=50", [{"id": "m9", "seq": 9, "content": "new"}, {"id": "m8", "seq": 8}])
    client.respond("GET", "/channels/c1/messages?before=8&limit=2", [{"id": "m7", "seq": 7}])
    client.respond("GET", "/channels/c1/messages?around=5&limit=50", [])
    page = await client.history("c1")
    assert [m.seq for m in page] == [9, 8] and page[0].content == "new" and page[0].channel_id == "c1"
    assert [m.id for m in await client.history("c1", before=page[-1].seq, limit=2)] == ["m7"]
    assert await client.history("c1", around=5) == []


async def test_a_canvas_note_is_changed_in_place():
    client = FakeAsyncClient()
    client.respond("POST", "/channels/c1/canvas/ops", {"affected": 1})
    assert await Canvas(client, "c1").edit("o1", {"text": "new", "fill": None}, op_id="op1") == {"affected": 1}
    assert client.calls[-1][2] == {"id": "op1", "kind": "edit", "object_id": "o1", "props": {"text": "new", "fill": None}}


async def test_a_refused_poll_is_raised():
    client = FakeAsyncClient()
    client.respond("POST", "/channels/c1/messages/polls", ApiError(400, {"error": "a poll needs 2 to 10 options"}))
    with pytest.raises(ApiError, match="2 to 10"):
        await client.send_poll("c1", "q", ["only one"])
