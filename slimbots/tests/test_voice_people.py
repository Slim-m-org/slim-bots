"""Who counts as somebody in a call: people do, also those who appear offline; bots and the server's own helpers do not."""

import asyncio

import pytest

from slimbots import Bot
from slimbots.testing import FakeAsyncClient, feed_frame, human, wire_bot
from slimbots.voice import VoiceSession, watch_empty
from test_voice_lifecycle import make_bot

HIDDEN = "0199d6c1-0000-7000-8000-000000000001"
OTHER_BOT = "0199d6c1-0000-7000-8000-000000000002"


class Room:
    def __init__(self, *identities):
        self.remote_participants = {identity: object() for identity in identities}


async def in_call(*roster, room=()):
    """A bot in the call `v1` whose roster lists `roster` and whose own connection sees `room`."""
    bot, client = Bot(prefix="!"), FakeAsyncClient(me_id="me")
    client.respond("GET", "/members", [human("me", is_bot=True), human("u1"), human("dj", is_bot=True), human(OTHER_BOT, is_bot=True), human(HIDDEN)])
    client.respond("GET", "/channels/v1/voice/roster", {"participants": [{"user_id": u} for u in roster]})
    wire_bot(bot, client, me_id="me")
    await bot.space.refresh_members()
    bot.voice._sessions.add(VoiceSession(bot, "v1", Room(*room), True, None))
    return bot


async def leaves(bot):
    left = asyncio.Event()

    async def on_empty():
        left.set()

    watching = asyncio.create_task(watch_empty(bot, "v1", asyncio.Event(), on_empty, poll=0.001))
    try:
        await asyncio.wait_for(left.wait(), 0.2)
        return True
    except TimeoutError:
        return False
    finally:
        watching.cancel()


async def test_two_bots_alone_do_not_play_to_each_other():
    assert await leaves(await in_call("me", "dj"))


async def test_one_person_beside_the_bots_keeps_the_bot():
    assert not await leaves(await in_call("me", "dj", "u1"))


async def test_a_listener_who_appears_offline_keeps_the_bot():
    assert not await leaves(await in_call("me", room=[HIDDEN]))


async def test_a_bot_and_the_servers_helpers_in_the_room_do_not():
    assert await leaves(await in_call("me", room=[OTHER_BOT, f"listener-{HIDDEN}", f"tts-{HIDDEN}"]))


async def test_an_account_nobody_can_look_up_counts_as_a_person():
    assert not await leaves(await in_call("me", "new-here"))


async def test_joining_a_call_twice_gives_back_the_same_session(monkeypatch):
    bot, client, _rooms = make_bot(monkeypatch)
    first, second = await asyncio.gather(bot.voice.join("c1"), bot.voice.join("c1"))
    assert first is second and await bot.voice.join("c1") is first and not first.lost
    assert len([c for c in client.calls if c[1].endswith("/voice/token")]) == 1
    await first.leave()


async def test_a_call_left_or_lost_can_be_joined_again(monkeypatch):
    bot, _client, _rooms = make_bot(monkeypatch, "c1", "c1", "c1")
    first = await bot.voice.join("c1")
    await first.leave()
    second = await bot.voice.join("c1")
    second._lose("kicked")
    third = await bot.voice.join("c1")
    assert len({first, second, third}) == 3
    await third.leave()


@pytest.mark.parametrize("name, frame, fields", [
    ("on_voice_join", {"type": "voice.participant_joined"}, {}),
    ("on_voice_leave", {"type": "voice.participant_left"}, {}),
    ("on_screen_share", {"type": "voice.screen_share_changed", "is_sharing_screen": True}, {"is_sharing_screen": True}),
])
async def test_coming_going_and_sharing_reach_a_handler(name, frame, fields):
    bot = Bot(channels={"v1"}, prefix="!")
    wire_bot(bot, FakeAsyncClient(), me_id="me")
    got = []

    async def handler(event):
        got.append(event)

    handler.__name__ = name
    bot.event(handler)
    await feed_frame(bot, {**frame, "channel_id": "v1", "user_id": "u1"})
    await feed_frame(bot, {**frame, "channel_id": "elsewhere", "user_id": "u1"})
    assert [(e.channel_id, e.user_id) for e in got] == [("v1", "u1")]
    assert all(getattr(got[0], key) == value for key, value in fields.items())


async def test_a_voice_frame_still_teaches_where_a_member_is_without_a_handler():
    bot = Bot(channels={"c1"}, prefix="!")
    wire_bot(bot, FakeAsyncClient(), me_id="me")
    await feed_frame(bot, {"type": "voice.participant_joined", "channel_id": "v1", "user_id": "u1"})
    assert await bot.voice.find_member("u1") == "v1"
