#!/usr/bin/env python3
"""A member whose ticket channel is gone or half made can open another; run directly: python3 test_stuck_tickets.py."""

import asyncio

from slimbots.http import ApiError
from slimbots.testing import feed_frame, run_module_tests
from test_bot import open_one, press, rows_of, setup, tickets


def next_channel(client, channel_id):
    client.respond("POST", "/channels", {"id": channel_id, "name": channel_id})
    client.respond("PUT", f"/channels/{channel_id}/overwrites", {})


def created(client):
    return len([c for c in client.calls if c[:2] == ("POST", "/channels")])


def close_with_button(client, user_id="s-1"):
    client.respond("GET", "/channels/t-1/messages", [])
    press("ticket:close", user_id, channel_id="t-1")


def test_control_after_the_close_button_the_member_can_open_another():
    client = setup()
    open_one(client)
    close_with_button(client)
    next_channel(client, "t-2")
    press("ticket:open")
    assert created(client) == 2 and client.ephemerals[-1]["content"] == "Your ticket is open: <#t-2>"


def test_after_staff_delete_the_channel_by_hand_the_member_can_open_another():
    client = setup()
    open_one(client)
    client.respond("GET", "/channels", [])
    client.respond("GET", "/channels/t-1/messages", ApiError(403, {"error": "forbidden"}))
    asyncio.run(feed_frame(tickets.bot, {"type": "channel.deleted", "channel_id": "t-1"}))
    next_channel(client, "t-2")
    press("ticket:open")
    assert created(client) == 2, client.ephemerals[-1]["content"]


def test_a_first_message_that_could_not_be_sent_leaves_no_lock_and_an_answer():
    client = setup()
    client.respond("POST", "/channels/t-1/messages", ApiError(503))
    press("ticket:open")
    assert client.ephemerals, "the press got no answer"
    next_channel(client, "t-2")
    press("ticket:open")
    assert created(client) == 2, client.ephemerals[-1]["content"]


def test_a_channel_that_could_not_be_deleted_can_be_closed_again():
    client = setup()
    open_one(client)
    client.respond("DELETE", "/channels/t-1", ApiError(503))
    close_with_button(client)
    assert rows_of("SELECT status FROM tickets") == [("closed",)]
    client.respond("DELETE", "/channels/t-1", None)
    before = len([c for c in client.calls if c[:2] == ("DELETE", "/channels/t-1")])
    close_with_button(client)
    assert len([c for c in client.calls if c[:2] == ("DELETE", "/channels/t-1")]) == before + 1


if __name__ == "__main__":
    run_module_tests(globals())
