"""A text longer than slim-m takes is cut or cut into pages; it never fails with "something went wrong"."""

import logging

import pytest

from slimbots import ApiError, Bot, Embed
from slimbots.embeds import MAX_TOTAL
from slimbots.mentions import MAX_MESSAGE_CHARS
from slimbots.testing import FakeAsyncClient, feed_frame, human, wire_bot
from slimbots.text import pages


class Server(FakeAsyncClient):
    """Refuses what the real server refuses: a message over 4000 characters, and an embed over 6000 in all."""

    async def call(self, method, path, body=None, **kw):
        if method == "POST" and path.endswith(("/messages", "/ephemeral-messages")):
            if len(body["content"]) > MAX_MESSAGE_CHARS or any(length(e) > MAX_TOTAL for e in body.get("embeds", [])):
                self.calls.append((method, path, body, None))
                raise ApiError(400, {"error": "too long"})
        return await super().call(method, path, body, **kw)


def length(embed):
    texts = [embed.get("title"), embed.get("description"), embed.get("author", {}).get("name"), embed.get("footer", {}).get("text")]
    texts += [text for field in embed.get("fields", []) for text in (field["name"], field["value"])]
    return sum(len(text or "") for text in texts)


@pytest.fixture
async def bot():
    bot, client = Bot(prefix="!"), Server(me_id="bot-1")
    client.respond("GET", "/members", [human("u1")])
    wire_bot(bot, client, me_id="bot-1")
    await bot.space.refresh_members()
    return bot


async def say(bot, content):
    await feed_frame(bot, {"type": "message.created", "channel_id": "c1", "message": {
        "id": "m1", "seq": 1, "channel_id": "c1", "author_id": "u1", "content": content,
    }})


@pytest.mark.parametrize("answer", ["send", "reply", "reply_ephemeral"])
async def test_an_answer_that_is_too_long_is_cut_and_said_in_the_log(bot, answer, caplog):
    @bot.command()
    async def long(ctx):
        await getattr(ctx, answer)("word " * 2000)

    await say(bot, "!long")
    sent = bot.client.ephemerals if answer == "reply_ephemeral" else bot.client.sent
    assert len(sent) == 1 and len(sent[0]["content"]) <= 4000 and sent[0]["content"].endswith("...")
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
        "a message of 10000 characters was cut to 4000; slimbots.text.pages makes several of one",
    ]


async def test_a_long_embed_is_sent_as_an_embed(bot, caplog):
    @bot.command()
    async def notes(ctx):
        embed = Embed(title="0.32", description="d" * 3000)
        for n in range(5):
            embed.add_field(f"part {n}", "v" * 400)
        await ctx.send(embed=embed)

    await say(bot, "!notes")
    assert len(bot.client.sent) == 1 and len(bot.client.sent[0]["embeds"][0]["fields"]) == 5
    assert len(bot.client.sent[0]["content"]) <= 4000 and caplog.records == []


async def test_an_embed_over_the_total_loses_its_last_fields_not_the_message(bot, caplog):
    embed = Embed(description="d" * 4096)
    for n in range(4):
        embed.add_field(f"part {n}", "v" * 900)
    wire = embed.to_wire()
    assert length(wire) <= MAX_TOTAL and [f["name"] for f in wire["fields"]] == ["part 0", "part 1"]
    assert "2 fields" in caplog.text
    assert length(Embed(title="t" * 300, description="d" * 5000, footer="f" * 3000).set_author("a" * 300).to_wire()) <= MAX_TOTAL


def test_the_twenty_sixth_field_is_named_in_the_log(caplog):
    embed = Embed()
    for n in range(26):
        embed.add_field(f"row {n}", "x")
    assert len(embed.fields) == 25
    assert [r.getMessage() for r in caplog.records] == ["an embed holds 25 fields; `row 25` was left out"]


def test_pages_break_between_lines_and_lose_nothing():
    text = "\n".join(f"line {n} " + "x" * 90 for n in range(100))
    cut = pages(text)
    assert len(cut) == 3 and all(len(page) <= 4000 for page in cut) and "\n".join(cut) == text


def test_pages_cut_a_line_that_is_too_long_for_one_page():
    assert pages("a" * 25, limit=10) == ["a" * 10, "a" * 10, "a" * 5]
    assert pages("short") == ["short"] and pages("") == [""]
    assert pages("head\n" + "b" * 12, limit=10) == ["head", "b" * 10, "bb"]


async def test_the_help_of_a_bot_with_many_commands_comes_in_pages(bot):
    async def handler(ctx):
        pass

    for n in range(60):
        bot.command(name=f"command{n}", help="does something useful for the person who typed it, every time")(handler)
    await say(bot, "!help")
    said = [e["content"] for e in bot.client.ephemerals]
    assert len(said) == 2 and "command0`" in said[0] and "command59`" in said[1]


async def test_help_never_sends_more_private_answers_than_one_message_may_get(bot):
    async def handler(ctx):
        pass

    for n in range(400):
        bot.command(name=f"command{n}", help="does something useful for the person who typed it, every time")(handler)
    await say(bot, "!help")
    said = [e["content"] for e in bot.client.ephemerals]
    assert len(said) == 3 and said[-1].endswith("`!help <command>` tells you about one that is not in this list.")
    assert all(len(page) <= 4000 for page in said)
