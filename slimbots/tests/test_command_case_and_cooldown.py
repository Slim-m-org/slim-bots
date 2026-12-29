"""Command names in another case, and what a mistyped command costs, through the real dispatch."""

import pytest

from slimbots import Bot
from slimbots.testing import FakeAsyncClient, human, wire_bot


@pytest.fixture
async def rig():
    client = FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/members", [human("u1", "nick"), human("u2", "amy")])
    bot = Bot(prefix="!")
    wire_bot(bot, client, me_id="bot-1")
    bot.username = "helper"
    await bot.space.refresh_members()

    async def say(text, who="u1"):
        await bot.process_message({"id": "m1", "author_id": who, "channel_id": "c1", "content": text})

    return bot, client, say


def add_ping(bot):
    @bot.command()
    async def ping(ctx):
        await ctx.reply("pong")


def add_remind(bot):
    @bot.group()
    async def remind(ctx, text: str = ""):
        await ctx.reply(f"usage, not {text}")

    @remind.command(name="list")
    async def list_(ctx):
        await ctx.reply("the list")


@pytest.mark.parametrize("text", ["!ping", "@helper ping", "@Helper ping"])
async def test_control_a_command_as_it_is_written_in_the_help_runs(rig, text):
    bot, client, say = rig
    add_ping(bot)
    await say(text)
    assert [s["content"] for s in client.sent] == ["pong"]


@pytest.mark.parametrize("text", ["!Ping", "!PING", "@helper Ping"])
async def test_a_command_runs_in_any_case(rig, text):
    bot, client, say = rig
    add_ping(bot)
    await say(text)
    assert [s["content"] for s in client.sent] == ["pong"]


async def test_control_a_subcommand_as_it_is_written_runs(rig):
    bot, client, say = rig
    add_remind(bot)
    await say("!remind list")
    assert client.sent[-1]["content"] == "the list"


async def test_a_subcommand_runs_in_any_case(rig):
    bot, client, say = rig
    add_remind(bot)
    await say("!remind List")
    assert client.sent[-1]["content"] == "the list"


def add_start(bot, bucket="user"):
    @bot.command(cooldown=100, cooldown_bucket=bucket)
    async def start(ctx, name: str):
        await ctx.reply(f"started {name}")


async def test_control_a_command_that_ran_starts_the_wait(rig):
    bot, client, say = rig
    add_start(bot)
    await say("!start web")
    await say("!start web")
    assert [s["content"] for s in client.sent] == ["started web"]


@pytest.mark.parametrize(("bucket", "second"), [("user", "u1"), ("deployment", "u2")])
async def test_a_command_without_its_argument_does_not_start_the_wait(rig, bucket, second):
    bot, client, say = rig
    add_start(bot, bucket)
    await say("!start")
    assert "missing a value" in client.ephemerals[-1]["content"]
    await say("!start web", second)
    assert [s["content"] for s in client.sent] == ["started web"]


async def test_a_subcommand_without_its_argument_starts_neither_wait(rig):
    bot, client, say = rig

    @bot.group(cooldown=100)
    async def remind(ctx):
        await ctx.reply("usage")

    @remind.command(cooldown=100)
    async def add(ctx, text: str):
        await ctx.reply(f"added {text}")

    await say("!remind add")
    assert "missing a value" in client.ephemerals[-1]["content"]
    await say("!remind ADD milk")
    assert [s["content"] for s in client.sent] == ["added milk"]


def test_two_subcommands_differing_only_in_case_are_refused():
    bot = Bot(prefix="!")

    @bot.group()
    async def remind(ctx):
        pass

    remind_group = bot.get_command("Remind")
    assert remind_group is not None

    async def noop(ctx):
        pass

    remind_group.command(name="list")(noop)
    with pytest.raises(ValueError, match="already registered"):
        remind_group.command(name="List")(noop)
