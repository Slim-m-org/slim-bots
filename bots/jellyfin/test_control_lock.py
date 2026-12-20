#!/usr/bin/env python3
"""A typed command and a panel press serialise on the session's control lock; run directly: python3 test_control_lock.py."""

import asyncio

import controls
import test_seek as ts
import watch_cog
from slimbots.testing import run_module_tests


class Author:
    id = "u1"
    display_name = "Nick"

    def has_permission(self, _permission):
        return True


class Ctx:
    def __init__(self):
        self.bot = ts.jellyfin.bot
        self.author = Author()
        self.replies = []
        self.channel_id = "c1"
        self.message = {"id": "m1"}

    async def reply(self, text=None, **_kwargs):
        self.replies.append(text)

    async def reply_ephemeral(self, text="", **_kwargs):
        self.replies.append(text)


def slow_launch(original):
    async def launch(self, *args, **kwargs):
        await asyncio.sleep(0.01)
        return await original(self, *args, **kwargs)

    return launch


def live_pipeline(rig):
    processes = [p for p in rig.jf.processes if p.returncode is None]
    pumps = [t for t in asyncio.all_tasks() if t.get_name() in ("jellyfin-video-pump", "jellyfin-audio-pump") and not t.done()]
    return len(processes), len(pumps)


class Interaction:
    user_id = "u1"
    user_display_name = "Nick"

    def __init__(self, session):
        self.bot = ts.jellyfin.bot
        self.session = session
        self.asked_before_ack = None
        self.acked = False

    async def ack(self):
        self.asked_before_ack = self.session._pending_skip_target
        self.acked = True


@ts.with_rig
def test_a_seek_is_asked_for_before_the_ack_can_yield(rig):
    interaction = Interaction(rig.session)

    async def scenario():
        await rig.start()
        ts.jellyfin.bot.voice.find_member = lambda _user_id: asyncio.sleep(0, rig.session.voice_channel_id)
        await controls.run_control(interaction, rig.session, "seek:600000")
    rig.run(scenario())
    assert interaction.acked
    assert interaction.asked_before_ack == 600.0


def race_a_press_against(typed_command):
    original = ts.FakeJellyfin.create_subprocess_exec
    ts.FakeJellyfin.create_subprocess_exec = slow_launch(original)
    live = []

    @ts.with_rig
    def run(rig):
        async def scenario():
            await rig.start()
            ts.jellyfin.bot.voice.find_member = lambda _user_id: asyncio.sleep(0, rig.session.voice_channel_id)
            await asyncio.gather(typed_command(Ctx()), rig.press("fwd"))
            live = live_pipeline(rig)
            await rig.session._teardown_pipeline()
            return live

        live.append(rig.run(scenario()))

    try:
        run()
    finally:
        ts.FakeJellyfin.create_subprocess_exec = original
    return live[0]


def clean_pipeline():
    live = []

    @ts.with_rig
    def run(rig):
        async def scenario():
            await rig.start()
            shape = live_pipeline(rig)
            await rig.session._teardown_pipeline()
            return shape

        live.append(rig.run(scenario()))

    run()
    return live[0]


def test_a_typed_seek_racing_a_panel_press_leaves_one_pipeline():
    raced = race_a_press_against(lambda ctx: watch_cog.run_seek(ctx, "1:00"))
    assert raced == clean_pipeline()


if __name__ == "__main__":
    run_module_tests(globals())
