"""A bot limited by its channels: what it does with its own commands typed in a private chat or another channel."""

import asyncio

from slimbots import ApiError, Bot, Permissions
from slimbots.authors import AuthorFilter
from slimbots.models import Channel
from slimbots.registration import registration_body
from slimbots.space import Space
from slimbots.testing import FakeAsyncClient, feed_frame

MEMBER = {"id": "u1", "username": "nick", "display_name": "Nick", "is_bot": False, "is_webhook": False, "role_ids": []}
SEES = Permissions.VIEW_CHANNEL | Permissions.SEND_MESSAGES


async def make_bot(monkeypatch, *, channels=("home",), visible=True):
    monkeypatch.delenv("SLIMM_PREFIX", raising=False)
    monkeypatch.delenv("SLIMM_LISTEN_VOICE_CHATS", raising=False)
    client = FakeAsyncClient()
    bot = Bot(channels=set(channels) if channels else None)
    bot.client, bot.space, bot.me_id, bot.username = client, Space(client), "bot-1", "seerr"
    bot.authors = AuthorFilter(client, space=bot.space)
    client.respond("GET", "/members", [MEMBER])
    await bot.space.refresh_members()
    bot.space.channels = {
        "home": Channel({"id": "home", "name": "requests"}),
        "other": Channel({"id": "other", "name": "general"}),
    }
    for channel in bot.space.channels:
        bits = SEES if visible else 0
        client.respond("GET", f"/members/u1/permissions?channel_id={channel}", {"permissions": bits, "channel_id": channel})
    client.respond("GET", "/dms", [{"channel_id": "dm1", "user": MEMBER}, {"channel_id": "group", "group": {}}])
    client.respond("POST", "/dms/u1", {"channel_id": "dm1"})
    client.respond("GET", "/channels/thread/thread-parent", {"parent_channel_id": "home"})
    for channel in ("other", "group"):
        client.respond("GET", f"/channels/{channel}/thread-parent", {"parent_channel_id": None})
    ran = []

    @bot.command(name="mine", dm=True)
    async def mine(ctx):
        ran.append(ctx.channel_id)
        await ctx.reply("yours")

    @bot.command(name="shared")
    async def shared(ctx):
        ran.append(ctx.channel_id)

    return bot, client, ran


async def say(bot, content, channel, message_id="m1"):
    message = {"id": message_id, "author_id": "u1", "channel_id": channel, "content": content}
    await feed_frame(bot, {"type": "message.created", "channel_id": channel, "message": message})


def said(client):
    return [(m["channel_id"], m["content"]) for m in client.sent]


def whispered(client):
    return [(m["channel_id"], m["content"]) for m in client.ephemerals]


async def test_a_private_command_runs_in_the_private_chat(monkeypatch):
    bot, client, ran = await make_bot(monkeypatch)
    await say(bot, "!mine", "dm1")
    assert ran == ["dm1"] and said(client) == [("dm1", "yours")]


async def test_any_other_own_command_in_the_private_chat_says_where_it_goes(monkeypatch):
    bot, client, ran = await make_bot(monkeypatch)
    await say(bot, "!shared", "dm1")
    await say(bot, "!shared", "dm1", "m2")
    assert ran == [] and said(client) == [("dm1", "Use this in #requests.")] * 2


async def test_an_unknown_command_gets_nothing_and_a_group_is_not_a_private_chat(monkeypatch):
    bot, client, ran = await make_bot(monkeypatch)
    await say(bot, "!nothing", "dm1")
    assert ran == [] and said(client) == [] and whispered(client) == []
    await say(bot, "!shared", "group")
    assert ran == [] and whispered(client) == [("group", "I answer in #requests.")]


async def test_somebody_who_cannot_see_the_bots_channel_gets_nothing_run(monkeypatch):
    bot, client, ran = await make_bot(monkeypatch, visible=False)
    await say(bot, "!mine", "dm1")
    await say(bot, "!mine", "other")
    assert ran == []
    assert said(client) == [("dm1", "This command only works in a channel.")]
    assert whispered(client) == [("other", "I don't answer in this channel.")]


async def test_help_in_the_private_chat_lists_what_works_there(monkeypatch):
    bot, client, _ = await make_bot(monkeypatch)
    await say(bot, "!help", "dm1")
    ((_, text),) = said(client)
    assert "`!mine`" in text and "!shared" not in text
    assert text.endswith("The other commands work in #requests.")


async def test_a_private_command_typed_elsewhere_answers_in_the_private_chat(monkeypatch):
    bot, client, ran = await make_bot(monkeypatch)
    await say(bot, "!mine", "other")
    assert ran == ["dm1"] and said(client) == [("dm1", "yours")]
    assert client.sent[0].get("reply_to_id") is None
    assert whispered(client) == [("other", "I answered in a private message.")]


async def test_the_pointer_is_said_once_a_minute_and_goes_by_private_message_when_refused(monkeypatch):
    bot, client, ran = await make_bot(monkeypatch)
    client.respond("POST", "/channels/other/ephemeral-messages", ApiError(403, {"error": "missing permission"}))
    await say(bot, "!shared", "other")
    await say(bot, "!shared", "other", "m2")
    assert ran == [] and said(client) == [("dm1", "I answer in #requests.")]


async def test_a_thread_of_the_bots_channel_is_that_channel(monkeypatch):
    bot, _, ran = await make_bot(monkeypatch)
    await say(bot, "!shared", "thread")
    assert ran == ["thread"]


async def test_a_bot_that_may_not_send_in_its_channel_answers_privately(monkeypatch):
    bot, client, _ = await make_bot(monkeypatch)
    client.respond("POST", "/channels/home/messages", ApiError(403, {"error": "missing permission"}))
    client.respond("GET", "/channels/home/permissions", {"permissions": Permissions.VIEW_CHANNEL})
    await say(bot, "!mine", "home")
    assert said(client)[-1] == ("dm1", "yours")


async def test_the_channels_and_the_private_flag_are_published_only_by_a_limited_bot(monkeypatch):
    bot, client, _ = await make_bot(monkeypatch)
    await bot._register_commands()
    body = next(body for method, path, body, _ in client.calls if path == "/bots/commands")
    assert body["channels"] == ["home"]
    assert {c["name"] for c in body["commands"] if c.get("dm", True)} == {"help", "mine"}
    open_body = registration_body("!", bot.unique_commands())
    assert "channels" not in open_body and all("dm" not in c for c in open_body["commands"])


async def test_a_server_that_refuses_the_channel_list_still_gets_the_commands(monkeypatch):
    bot, client, _ = await make_bot(monkeypatch)
    bodies = []

    def refuse_channels():
        bodies.append(client.calls[-1][2])
        if "channels" in bodies[-1]:
            raise ApiError(400, {"error": "bad channel"})

    client.respond("PUT", "/bots/commands", refuse_channels)
    await bot._register_commands()
    assert ["channels" in body for body in bodies] == [True, False]


async def test_a_change_of_channels_publishes_again(monkeypatch):
    bot, client, _ = await make_bot(monkeypatch)
    await bot._register_commands()
    bot._gateway = object()
    bot.channels.add("other")
    await feed_frame(bot, {"type": "presence.changed", "user_id": "u1"})
    bodies = [body for method, path, body, _ in client.calls if path == "/bots/commands"]
    assert [body["channels"] for body in bodies] == [["home"], ["home", "other"]]


def test_a_private_command_cannot_ask_for_a_permission():
    bot = Bot()
    try:
        bot.command(name="x", dm=True, requires=Permissions.MANAGE_SERVER)(_nothing)
    except ValueError:
        return
    raise AssertionError("accepted a private command that needs a permission")


async def _nothing(ctx):
    return None


async def test_help_is_answered_in_the_private_chat_even_when_another_bot_holds_the_name(monkeypatch):
    bot, client, _ = await make_bot(monkeypatch)
    bot._note_dropped_commands(["help", "mine"])
    await say(bot, "!help", "dm1")
    assert [channel for channel, _ in said(client)] == ["dm1"]
    await say(bot, "!mine", "other", "m2")
    assert whispered(client) == [] and len(said(client)) == 1


async def test_a_bare_help_in_another_channel_is_left_alone(monkeypatch):
    bot, client, _ = await make_bot(monkeypatch)
    await say(bot, "!help", "other")
    assert said(client) == [] and whispered(client) == []
    await say(bot, "@seerr help", "other", "m2")
    assert [channel for channel, _ in said(client)] == ["dm1"]


async def test_somebody_who_may_only_read_the_bots_channel_gets_nothing_run(monkeypatch):
    bot, client, ran = await make_bot(monkeypatch)
    client.respond("GET", "/members/u1/permissions?channel_id=home", {"permissions": Permissions.VIEW_CHANNEL, "channel_id": "home"})
    await say(bot, "!mine", "dm1")
    await say(bot, "!mine", "other")
    assert ran == []


async def test_rights_in_a_private_chat_are_those_of_a_channel_of_the_bot(monkeypatch):
    bot, client, _ = await make_bot(monkeypatch, channels=("home", "second"))
    client.respond("GET", "/members/u1/permissions?channel_id=second", {"permissions": 0, "channel_id": "second"})
    asked = []

    @bot.command(name="may", dm=True)
    async def may(ctx):
        asked.append((ctx.permission_channel, await ctx.author_can(Permissions.SEND_MESSAGES)))

    await say(bot, "!may", "dm1")
    assert asked == [("home", True)]


async def test_a_question_is_heard_and_a_button_works_in_a_thread_and_a_private_chat(monkeypatch):
    bot, client, _ = await make_bot(monkeypatch)
    answers = []

    @bot.command(name="sure", dm=True)
    async def sure(ctx):
        answers.append(await ctx.confirm("Sure?", timeout=1))

    for number, channel in enumerate(("thread", "dm1")):
        asked = asyncio.create_task(say(bot, "!sure", channel, f"ask{number}"))
        while len(client.sent) <= number:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        await say(bot, "yes", channel, f"yes{number}")
        await asked
    assert answers == [True, True]
    assert await bot._accepts_press("thread", "x") and await bot._accepts_press("dm1", "x")
    assert not await bot._accepts_press("other", "x")


async def test_a_failed_registration_keeps_what_is_known_of_other_bots_names(monkeypatch):
    bot, client, _ = await make_bot(monkeypatch)
    bot._note_dropped_commands(["mine"])
    client.respond("PUT", "/bots/commands", ApiError(500, {"error": "internal"}))
    try:
        await bot._register_commands()
    except ApiError:
        pass
    assert bot._dropped_commands == {"mine"}
