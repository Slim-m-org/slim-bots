#!/usr/bin/env python3
"""`!request` in the private chat with the bot; run directly: python3 test_private_chat.py."""

import asyncio

from slimbots.testing import run_module_tests
from test_bot import core, harness, seerr

import seerr_cog


def typed(text):
    client = harness.setup()
    client.respond("GET", "/dms", [{"channel_id": "dm-u1"}])
    client.respond("GET", "/members/u1/permissions?channel_id=c1", {"user_id": "u1", "permissions": 1, "channel_id": "c1"})
    seerr_cog.GUARD.cooldown._last.clear()
    message = {**harness.message(text), "channel_id": "dm-u1"}

    async def run():
        await seerr.bot.places.command_elsewhere(message, "dm-u1")

    asyncio.run(run())
    return [m["content"] for m in client.sent if m["channel_id"] == "dm-u1"]


def test_notify_is_changed_from_the_private_chat():
    assert typed("!request notify off") == ["private messages about your ready requests are off."]
    assert not asyncio.run(seerr.bot.store.run(seerr.ready_dms.wants_messages, "u1"))


def test_an_account_is_unlinked_from_the_private_chat():
    client_said = typed("!request unlink")
    assert client_said == ["you were not linked to a seerr user."] and asyncio.run(seerr.bot.store.run(core.get_link, "u1")) is None


def test_linking_somebody_else_stays_in_the_channel():
    assert typed("!request link @amy amy") == ["This command only works in a channel."]


if __name__ == "__main__":
    run_module_tests(globals())
