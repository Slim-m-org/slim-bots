#!/usr/bin/env python3
"""Event-layer tests against FakeAsyncClient; run directly: python3 test_bot.py."""

import asyncio

import bot as greeter
from slimbots.permissions import Permissions
from slimbots.testing import FakeAsyncClient, handle_frame, human, run_module_tests, wire_bot

NEWBIE = human("u-new", "newbie", "Newbie")
CHANNELS = [
    {"id": "c-chat", "name": "chat", "kind": "text", "category_id": "cat-general", "created_at": 0},
    {"id": "c-chat-dev", "name": "chat", "kind": "text", "category_id": "cat-dev", "created_at": 0},
    {"id": "c-backlog", "name": "backlog", "kind": "text", "category_id": "cat-dev", "created_at": 0},
]
CATEGORIES = [{"id": "cat-general", "name": "general"}, {"id": "cat-dev", "name": "dev"}]


def setup(pinned=None, channel="general/chat"):
    """A fresh store per test, so `!welcome here` from one test never leaks into the next."""
    greeter.GREETER_CHANNEL = channel
    client = FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/channels", CHANNELS)
    client.respond("GET", "/categories", CATEGORIES)
    greeter.bot.channels = {pinned} if pinned else None
    wire_bot(greeter.bot, client, db_name="greeter.db")
    asyncio.run(greeter.bot.space.refresh_members())
    asyncio.run(greeter.bot.space.refresh_channels())
    asyncio.run(greeter.bot.open_store(migrate=greeter.init_db))
    return client


def handle(frame):
    handle_frame(greeter.bot, frame)


def join(client):
    client.respond("GET", "/users/u-new", NEWBIE)
    handle({"type": "member.joined", "user_id": "u-new"})


def command(client, text, *, author_permissions):
    author = human("u-admin", "admin", "Admin")
    client.respond("GET", "/users/u-admin", author)
    greeter.bot.space.members.pop("u-admin", None)
    member = greeter.bot.space._make_member({**author, "role_ids": []})
    member._base_permissions = author_permissions
    greeter.bot.space.members["u-admin"] = member
    asyncio.run(greeter.bot.process_message(
        {"id": "m1", "channel_id": "c-backlog", "author_id": "u-admin", "content": text, "seq": 1},
    ))


def test_greeter_channel_picks_chat_in_general_not_a_chat_elsewhere():
    client = setup(channel="general/chat")
    join(client)
    assert client.sent[-1]["channel_id"] == "c-chat"
    assert "@newbie" in client.sent[-1]["content"]
    assert not client.sent[-1].get("embeds"), "one welcome: the content already carries the mention that pings"


def test_an_admin_can_move_the_welcome_here_and_it_sticks():
    client = setup()
    command(client, "!welcome here", author_permissions=Permissions.MANAGE_SERVER)
    assert "welcomed here" in client.sent[-1]["content"]
    join(client)
    assert client.sent[-1]["channel_id"] == "c-backlog"
    greeter.bot.store = None
    asyncio.run(greeter.bot.open_store(migrate=greeter.init_db))
    join(client)
    assert client.sent[-1]["channel_id"] == "c-backlog", "the choice survives a restart"


def test_a_member_without_manage_server_cannot_move_it():
    client = setup()
    command(client, "!welcome here", author_permissions=0)
    assert "Manage Server" in client.ephemerals[-1]["content"]
    assert client.ephemerals[-1]["in_reply_to_id"] == "m1"
    assert not client.sent, "the refusal is private, so nothing is posted to the channel"
    join(client)
    assert client.sent[-1]["channel_id"] == "c-chat"


def test_slimm_channels_still_pins_the_channel_outright():
    client = setup(pinned="c-backlog")
    join(client)
    assert client.sent[-1]["channel_id"] == "c-backlog"


def test_no_matching_channel_posts_nothing_rather_than_guessing():
    client = setup(channel="nowhere/lobby")
    join(client)
    assert client.sent == []


def test_with_nothing_configured_it_posts_nothing_rather_than_guessing():
    client = setup(channel="")
    join(client)
    assert client.sent == []


def test_a_custom_message_template_is_honoured():
    greeter.GREETER_MESSAGE = "Say hi to {member}!"
    try:
        client = setup()
        join(client)
        assert client.sent[-1]["content"] == "Say hi to @newbie!"
    finally:
        greeter.GREETER_MESSAGE = "Welcome, {member}! Make yourself at home."


def test_an_unresolvable_join_posts_nothing():
    from slimbots.http import ApiError

    client = setup()
    client.respond("GET", "/users/ghost", ApiError(404, {"error": "not found"}))
    handle({"type": "member.joined", "user_id": "ghost"})
    assert client.sent == []


def serve_chat_as(client, *, restricted):
    client.respond("GET", "/channels", [{**c, "restricted": restricted and c["id"] == "c-chat"} for c in CHANNELS])
    asyncio.run(greeter.bot.space.refresh_channels())


def test_welcome_names_a_public_welcome_channel():
    client = setup()
    serve_chat_as(client, restricted=False)
    command(client, "!welcome", author_permissions=0)
    assert client.sent[-1]["content"] == "welcomes go to #chat."


def test_welcome_does_not_name_a_restricted_channel_to_a_member():
    client = setup()
    serve_chat_as(client, restricted=True)
    client.respond("GET", "/members/u-admin/permissions", {"permissions": 0, "channel_id": "c-chat"})
    command(client, "!welcome", author_permissions=Permissions.MANAGE_SERVER)
    assert "#chat" not in client.sent[-1]["content"]
    assert "a channel you cannot see" in client.sent[-1]["content"]


def test_welcome_names_a_restricted_channel_to_a_member_who_can_view_it():
    client = setup()
    serve_chat_as(client, restricted=True)
    client.respond("GET", "/members/u-admin/permissions", {"permissions": Permissions.VIEW_CHANNEL, "channel_id": "c-chat"})
    command(client, "!welcome", author_permissions=0)
    assert client.sent[-1]["content"] == "welcomes go to #chat."


def test_a_typo_in_the_welcome_text_still_welcomes():
    greeter.GREETER_MESSAGE = "Hi {member}, read the {rules} {"
    try:
        client = setup()
        join(client)
        assert client.sent[-1]["content"] == "Hi @newbie, read the {rules} {"
    finally:
        greeter.GREETER_MESSAGE = "Welcome, {member}! Make yourself at home."


def test_welcome_here_is_understood_with_a_capital():
    client = setup()
    command(client, "!welcome Here", author_permissions=Permissions.MANAGE_SERVER)
    join(client)
    assert client.sent[-1]["channel_id"] == "c-backlog"


def test_a_stored_channel_that_is_gone_falls_back_to_the_setting():
    client = setup()
    command(client, "!welcome here", author_permissions=Permissions.MANAGE_SERVER)
    handle({"type": "channel.deleted", "channel_id": "c-backlog"})
    join(client)
    assert client.sent[-1]["channel_id"] == "c-chat"

if __name__ == "__main__":
    run_module_tests(globals())
