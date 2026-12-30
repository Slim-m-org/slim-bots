#!/usr/bin/env python3
"""CANVAS_CHANNEL resolution: the new mode and the backward-compatible fallback; run directly: python3 test_canvas_channel.py."""

import asyncio

import bot as board
from slimbots.models import Channel
from slimbots.space import Space
from slimbots.testing import FakeAsyncClient, run_module_tests
from test_bot import setup as connected_setup


def voice_channel(channel_id, name):
    return Channel({"id": channel_id, "name": name, "kind": "voice"})


def text_channel(channel_id, name):
    return Channel({"id": channel_id, "name": name, "kind": "text"})


def setup(*, channels, watched_channel_ids, canvas_channel_setting):
    client = FakeAsyncClient(me_id="bot-1")
    board.bot.client = client
    board.bot.space = Space(client)
    board.bot.space.channels = {c.id: c for c in channels}
    board.bot.channels = set(watched_channel_ids)
    board.CANVAS_CHANNEL = canvas_channel_setting


def expect_runtime_error(needle):
    try:
        board.resolve_canvas_channel()
    except RuntimeError as err:
        assert needle in str(err), str(err)
        return
    raise AssertionError("expected a RuntimeError")


def test_canvas_channel_resolves_by_id():
    setup(
        channels=[voice_channel("v1", "voice-room"), text_channel("t1", "general")],
        watched_channel_ids={"t1", "v1"}, canvas_channel_setting="v1",
    )
    assert board.resolve_canvas_channel().id == "v1"


def test_canvas_channel_resolves_by_name():
    setup(
        channels=[voice_channel("v1", "voice-room"), text_channel("t1", "general")],
        watched_channel_ids={"t1", "v1"}, canvas_channel_setting="voice-room",
    )
    assert board.resolve_canvas_channel().id == "v1"


def test_canvas_channel_refuses_a_text_channel():
    setup(channels=[text_channel("t1", "general")], watched_channel_ids={"t1"}, canvas_channel_setting="t1")
    expect_runtime_error("voice channel")


def test_canvas_channel_refuses_an_unknown_name():
    setup(channels=[], watched_channel_ids=set(), canvas_channel_setting="nope")
    expect_runtime_error("does not name a channel")


def test_canvas_channel_must_also_be_in_slimm_channels():
    setup(channels=[voice_channel("v1", "voice-room")], watched_channel_ids={"t1"}, canvas_channel_setting="v1")
    expect_runtime_error("SLIMM_CHANNELS")


def test_falls_back_to_the_single_configured_channel_when_unset():
    setup(channels=[voice_channel("v1", "voice-room")], watched_channel_ids={"v1"}, canvas_channel_setting=None)
    assert board.resolve_canvas_channel().id == "v1"


def test_fallback_refuses_when_more_than_one_channel_is_configured():
    setup(
        channels=[voice_channel("v1", "voice-room"), text_channel("t1", "general")],
        watched_channel_ids={"v1", "t1"}, canvas_channel_setting=None,
    )
    expect_runtime_error("CANVAS_CHANNEL")


def test_a_bad_canvas_channel_is_fatal_at_connect_not_swallowed():
    setup(channels=[text_channel("t1", "general")], watched_channel_ids={"t1"}, canvas_channel_setting="t1")
    board.bot._fatal_error = None
    board.canvas = None

    async def connect():
        await board.bot._dispatch_event("on_connect")
        await asyncio.gather(*board.bot._background_tasks, return_exceptions=True)

    asyncio.run(connect())
    assert isinstance(board.bot._fatal_error, RuntimeError) and "voice channel" in str(board.bot._fatal_error)


def kinded(kind, **flags):
    return Channel({"id": "c1", "name": "design", "kind": kind, **flags})


def resolves(channel):
    setup(channels=[channel], watched_channel_ids={"c1"}, canvas_channel_setting="c1")
    return board.resolve_canvas_channel().id == "c1"


def test_a_canvas_channel_is_accepted_with_and_without_a_call():
    assert resolves(kinded("canvas", canvas_enabled=True, voice_enabled=False))
    assert resolves(kinded("canvas", canvas_enabled=True, voice_enabled=True))


def test_a_voice_channel_is_accepted_with_the_canvas_on_or_the_flags_absent():
    assert resolves(kinded("voice", canvas_enabled=True, voice_enabled=True))
    assert resolves(kinded("voice"))


def test_a_voice_channel_with_the_canvas_off_is_refused_naming_the_setting():
    setup(channels=[kinded("voice", canvas_enabled=False, voice_enabled=True)], watched_channel_ids={"c1"}, canvas_channel_setting="c1")
    expect_runtime_error("The canvas is off in design; turn it on in that channel's settings.")


def test_a_canvas_that_is_off_or_gone_keeps_the_bot_up_and_is_picked_up_again():
    off = kinded("voice", canvas_enabled=False, voice_enabled=True)
    for channels in ([off], []):
        client = connected_setup()
        board.CANVAS_CHANNEL = "c1"
        board.bot.space.channels = {c.id: c for c in channels}
        client.respond("GET", "/channels/c1/canvas/objects", {"objects": [], "has_more": False})
        board.bot._fatal_error = None
        board.canvas = None

        async def run():
            await board.bot._dispatch_event("on_connect")
            await asyncio.gather(*board.bot._background_tasks, return_exceptions=True)
            await board.bot.process_message({"id": "m1", "author_id": "u1", "channel_id": "c1", "content": "!board"})
            assert "not available" in client.sent[-1]["content"], client.sent
            board.bot.space.channels = {"c1": kinded("voice", canvas_enabled=True, voice_enabled=True)}
            await board.bot._dispatch_event("on_channel_updated", None)

        asyncio.run(run())
        assert board.bot._fatal_error is None
        assert board.canvas is not None and board.canvas.channel_id == "c1"


def test_a_thread_and_an_unknown_kind_are_refused():
    setup(channels=[kinded("voice", parent_message_id="m1")], watched_channel_ids={"c1"}, canvas_channel_setting="c1")
    expect_runtime_error("voice channel")
    setup(channels=[kinded("stage")], watched_channel_ids={"c1"}, canvas_channel_setting="c1")
    expect_runtime_error("voice channel")


if __name__ == "__main__":
    run_module_tests(globals())
