#!/usr/bin/env python3
"""Tests against FakeAsyncClient, no server needed; run directly: python3 test_bot.py."""

import asyncio

import bot as template
from slimbots import Permissions
from slimbots.testing import FakeAsyncClient, handle_frame, human, run_module_tests, wire_bot

MODERATOR = {"id": "r-mod", "name": "Moderator", "permissions": Permissions.MANAGE_MESSAGES}


def setup(*, role_ids=()):
    """A fresh store, member and cooldown per test, so nothing leaks from one test into the next."""
    client = FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/members", [human("u-1", "sam", "Sam", role_ids=list(role_ids))])
    client.respond("GET", "/roles", [MODERATOR])
    wire_bot(template.bot, client, me_id="bot-1", db_name="template.db")
    template.bot.get_command("vote").cooldown.reset("u-1")

    async def connect():
        await template.bot.space.refresh_roles()
        await template.bot.space.refresh_members()
        await template.bot.open_store(migrate=template.init_db)

    asyncio.run(connect())
    return client


def say(text):
    message = {"id": "m1", "channel_id": "c1", "author_id": "u-1", "content": text, "seq": 1}
    handle_frame(template.bot, {"type": "message.created", "channel_id": "c1", "message": message})


def press(custom_id):
    handle_frame(template.bot, {
        "type": "interaction.created", "interaction_id": "i1", "channel_id": "c1", "message_id": "m-poll",
        "custom_id": custom_id, "user_id": "u-1", "user_display_name": "Sam", "created_at": 1,
    })


def test_vote_posts_the_question_with_two_buttons():
    client = setup()
    say("!vote pizza friday?")
    sent = client.sent[-1]
    assert sent["content"] == "pizza friday?" and sent["reply_to_id"] == "m1"
    assert [b["custom_id"] for b in sent["components"][0]["buttons"]] == ["vote:yes", "vote:no"]


def test_a_mention_in_the_question_pings_nobody():
    client = setup()
    say("!vote @everyone and @sam, pizza?")
    assert client.sent[-1]["content"] == "\\@everyone and \\@sam, pizza?"


def test_an_overlong_question_is_refused_privately():
    client = setup()
    say("!vote " + "x" * 300)
    assert "under 200" in client.ephemerals[-1]["content"]
    assert not client.sent


def test_a_press_is_counted_once_per_member_and_can_change():
    client = setup(role_ids=["r-mod"])
    press("vote:yes")
    assert "counted: yes" in client.ephemerals[-1]["content"]
    press("vote:no")
    say("!tally m-poll")
    assert client.sent[-1]["content"] == "yes: 0, no: 1"


def test_a_tally_needs_manage_messages():
    client = setup()
    say("!tally m-poll")
    assert "Manage Messages" in client.ephemerals[-1]["content"]
    assert not client.sent


def test_a_press_with_an_unknown_choice_is_acked_not_counted():
    client = setup()
    press("vote:maybe")
    assert client.acks == ["i1"]
    assert not client.ephemerals


def test_a_deleted_accounts_votes_are_forgotten():
    client = setup(role_ids=["r-mod"])
    press("vote:yes")
    handle_frame(template.bot, {"type": "member.removed", "user_id": "u-2", "deleted": True})
    say("!tally m-poll")
    assert client.sent[-1]["content"] == "yes: 1, no: 0"
    handle_frame(template.bot, {"type": "member.removed", "user_id": "u-1", "deleted": True})
    assert asyncio.run(template.bot.store.run(template.counts_of, "m-poll")) == {}


if __name__ == "__main__":
    run_module_tests(globals())
