#!/usr/bin/env python3
"""`!yt` against FakeAsyncClient and FakeVoice, with the video lookup faked; run directly: python3 test_bot.py."""

import asyncio
import contextlib

import bot as yt
import party as parties
import youtube_core
from slimbots import ApiError, Permissions
from slimbots.limits import Cooldown
from slimbots.models import Channel
from slimbots.testing import FakeAsyncClient, FakeVoice, human, run_module_tests, wire_bot
from slimbots.voice import VoiceError

RICK = "https://youtu.be/dQw4w9WgXcQ?t=30"
ZOO = "https://www.youtube.com/watch?v=jNQXAC9IVRw&t=4"
MEMBERS = [human("u1", "nick", "Nick"), human("u2", "sam", "Sam"), human("u3", "mgr", "Mgr", role_ids=["role-mgr"])]
ROLES = [{"id": "role-mgr", "name": "Manager", "permissions": Permissions.MANAGE_CHANNELS, "is_everyone": False}]


class FakeLookup:
    def __init__(self):
        self.refuse = set()
        self.missing = set()

    async def video(self, video_id):
        if video_id in self.refuse:
            raise youtube_core.EmbedRefused(video_id)
        if video_id in self.missing:
            raise youtube_core.NoSuchVideo(video_id)
        titles = {"dQw4w9WgXcQ": ("Never Gonna Give You Up", 214), "jNQXAC9IVRw": ("Me at the zoo", 19)}
        title, seconds = titles.get(video_id, ("Something @everyone", None))
        return youtube_core.Video(video_id, title, "A Channel", seconds)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Rig:
    def __init__(self, member_channels=None, join_error=None):
        parties.clear()
        yt._start_locks.clear()
        parties.MIN_GAP_SECONDS = 0.01
        self.lookup = yt.lookup = FakeLookup()
        self.clock = Clock()
        yt.link_cooldown = Cooldown(5.0, clock=self.clock)
        self.client = FakeAsyncClient(me_id="bot-1")
        self.client.respond("GET", "/members", MEMBERS)
        self.client.respond("GET", "/roles", ROLES)
        self.client.respond("GET", "/channels/v1/voice/roster", {"participants": [{"user_id": "u1"}, {"user_id": "bot-1"}]})
        yt.bot.channels = {"c1"}
        wire_bot(yt.bot, self.client, me_id="bot-1")
        yt.bot.voice = FakeVoice(member_channels={"u1": "v1", "u2": "v1", "u3": "v1"} if member_channels is None else member_channels,
                                 join_error=join_error)
        yt.bot.space.channels["v1"] = Channel({"id": "v1", "name": "lounge", "kind": "voice"})

    async def boot(self):
        await yt.bot.space.refresh_roles()
        await yt.bot.space.refresh_members()

    async def say(self, text, user="u1", msg_id="m1"):
        await yt.bot.process_message({"id": msg_id, "author_id": user, "channel_id": "c1", "content": text})
        await asyncio.sleep(0)

    def replies(self):
        return [m.get("content") or "" for m in self.client.ephemerals]

    def session_writes(self):
        return [body for method, path, body, _ in self.client.calls if method == "PUT" and path == "/channels/v1/watch-session"]

    def party(self):
        return parties.party_in("v1")


def run(rig, scenario):
    async def body():
        await rig.boot()
        original = parties.Party.__init__

        def with_clock(self, *args, **kwargs):
            kwargs.setdefault("clock", rig.clock)
            original(self, *args, **kwargs)

        parties.Party.__init__ = with_clock
        try:
            await scenario()
        finally:
            parties.Party.__init__ = original
            for party in parties.live_parties().values():
                await party.stop(reason="test over")

    asyncio.run(body())


def test_a_link_starts_a_youtube_session_in_the_invokers_call_and_posts_the_link_there():
    rig = Rig()

    async def scenario():
        await rig.say(f"!yt {RICK}")
        await asyncio.sleep(0.05)
        (write,) = rig.session_writes()[:1]
        assert write["provider"] == "youtube" and write["item_id"] == "dQw4w9WgXcQ"
        assert write["position_ms"] == 30000 and write["duration_ms"] == 214000 and write["playing"] is True
        assert write["controller_user_id"] == "u1"
        assert any("watching **Never Gonna Give You Up**" in r and "lounge" in r for r in rig.replies())
        posted = [m for m in rig.client.sent if m.get("channel_id") == "v1" or "watch?v=dQw4w9WgXcQ" in (m.get("content") or "")]
        assert posted and "https://www.youtube.com/watch?v=dQw4w9WgXcQ" in posted[0]["content"]

    run(rig, scenario)


def test_someone_not_in_a_call_is_told_to_join_one():
    rig = Rig(member_channels={})

    async def scenario():
        await rig.say(f"!yt {RICK}")
        assert any("join a voice channel first" in r for r in rig.replies())
        assert not yt.bot.voice.sessions

    run(rig, scenario)


def test_not_a_link_gets_the_shape_of_one():
    rig = Rig()

    async def scenario():
        await rig.say("!yt never gonna give you up")
        assert any("give a YouTube link" in r for r in rig.replies())

    run(rig, scenario)


def test_a_video_that_refuses_embedding_or_does_not_exist_is_refused_before_joining():
    rig = Rig()
    rig.lookup.refuse.add("dQw4w9WgXcQ")
    rig.lookup.missing.add("jNQXAC9IVRw")

    async def scenario():
        await rig.say(f"!yt {RICK}")
        rig.clock.now += 10
        await rig.say(f"!yt {ZOO}", msg_id="m2")
        replies = rig.replies()
        assert any("does not allow it to play outside YouTube" in r for r in replies)
        assert any("private, removed, or does not exist" in r for r in replies)
        assert not yt.bot.voice.sessions

    run(rig, scenario)


def test_a_second_link_queues_and_skip_plays_it():
    rig = Rig()

    async def scenario():
        await rig.say(f"!yt {RICK}")
        await rig.say(f"!yt {ZOO}", user="u2", msg_id="m2")
        assert any("number 1 in line" in r for r in rig.replies())
        await rig.say("!yt queue", msg_id="m3")
        assert any("Me at the zoo" in r and "Sam" in r for r in rig.replies())
        await rig.say("!yt skip", msg_id="m4")
        assert rig.party().current.video_id == "jNQXAC9IVRw"
        assert rig.party().position_seconds == 4, "a queued link starts where its t= asked"
        await asyncio.sleep(2.2)
        assert rig.session_writes()[-1]["item_id"] == "jNQXAC9IVRw"
        assert len(yt.bot.voice.sessions) == 1

    run(rig, scenario)


def test_pause_seek_and_resume_move_the_room_clock():
    rig = Rig()

    async def scenario():
        await rig.say(f"!yt {RICK}")
        rig.clock.now += 10
        await rig.say("!yt pause", msg_id="m2")
        party = rig.party()
        assert party.paused and party.position_seconds == 40
        rig.clock.now += 100
        assert party.position_seconds == 40
        await rig.say("!yt seek 1:30", msg_id="m3")
        assert party.position_seconds == 90
        await rig.say("!yt resume", msg_id="m4")
        rig.clock.now += 5
        assert party.position_seconds == 95

    run(rig, scenario)


def test_the_dock_toggle_shows_what_pressing_it_does():
    assert yt.dock_look([True]) == ("play", "Play")
    assert yt.dock_look([False]) == ("pause", "Pause")
    assert yt.dock_look([True, False]) == ("pause", "Play/Pause")
    assert yt.dock_look([]) == ("pause", "Pause")
    rig = Rig()
    looks = []

    async def record(entry_id, *, icon=None, label=None):
        looks.append((entry_id, icon, label))
        return True

    yt.bot.update_call_control = record

    async def scenario():
        await rig.say(f"!yt {RICK}")
        await rig.say("!yt pause", msg_id="m2")
        await rig.say("!yt resume", msg_id="m3")
        assert looks[-2:] == [("yt-playpause", "play", "Play"), ("yt-playpause", "pause", "Pause")]

    try:
        run(rig, scenario)
    finally:
        del yt.bot.update_call_control


def test_only_the_starter_the_queuer_or_a_manager_may_steer():
    rig = Rig()

    async def scenario():
        await rig.say(f"!yt {RICK}")
        await rig.say("!yt pause", user="u2", msg_id="m2")
        assert not rig.party().paused
        assert any("only the person who started this party" in r for r in rig.replies())
        await rig.say("!yt pause", user="u3", msg_id="m3")
        assert rig.party().paused

    run(rig, scenario)


def permit(rig, user, bits, channel="v1"):
    rig.client.respond("GET", f"/members/{user}/permissions?channel_id={channel}", {"permissions": bits, "channel_id": channel})


def test_someone_outside_a_call_they_cannot_see_is_told_nothing_of_its_party():
    rig = Rig(member_channels={"u1": "v1"})
    permit(rig, "u2", 0)

    async def scenario():
        await rig.say(f"!yt {RICK}")
        for command in ("!yt np", "!yt queue", "!yt pause"):
            await rig.say(command, user="u2", msg_id=command)
            assert rig.replies()[-1] == "nothing is playing.", rig.replies()[-1]
        assert not rig.party().paused

    run(rig, scenario)


def test_someone_outside_a_call_they_can_see_still_reads_what_plays():
    rig = Rig(member_channels={"u1": "v1"})
    permit(rig, "u2", Permissions.VIEW_CHANNEL)

    async def scenario():
        await rig.say(f"!yt {RICK}")
        await rig.say("!yt np", user="u2", msg_id="m2")
        assert "Never Gonna Give You Up" in rig.replies()[-1]

    run(rig, scenario)


def test_an_answer_to_a_deleted_command_is_not_posted_in_the_channel():
    rig = Rig()
    rig.client.respond("POST", "/channels/c1/ephemeral-messages", ApiError(404, {"error": "message not found"}))

    async def scenario():
        await rig.say("!yt np")
        assert [m for m in rig.client.sent if m.get("channel_id") == "c1"] == []

    run(rig, scenario)


def test_a_channel_manager_may_press_the_buttons_when_the_bot_cannot_read_roles():
    rig = Rig()
    rig.client.respond("GET", "/roles", ApiError(403, {"error": "missing permission"}))
    rig.client.respond("GET", "/members/u3/permissions", {"permissions": Permissions.MANAGE_CHANNELS})

    async def body():
        with contextlib.suppress(ApiError):
            await yt.bot.space.refresh_roles()
        await yt.bot.space.refresh_members()
        await rig.say(f"!yt {RICK}")
        press = {"type": "interaction.created", "interaction_id": "i1", "channel_id": "v1", "kind": "call_control",
                 "custom_id": "yt-playpause", "user_id": "u3"}
        await yt.bot._handle_frame(press)
        await asyncio.gather(*[t for t in yt.bot._background_tasks if not t.get_name().startswith("youtube-")])
        paused = rig.party().paused
        for party in parties.live_parties().values():
            await party.stop(reason="test over")
        assert paused, rig.replies()

    asyncio.run(body())


def test_a_video_that_ends_plays_the_next_and_the_last_one_ends_the_party():
    rig = Rig()

    async def scenario():
        await rig.say(f"!yt {ZOO}")
        rig.clock.now += 10
        await rig.say(f"!yt {RICK}", msg_id="m2")
        party = rig.party()
        rig.clock.now += 20
        await party._advance_if_ended()
        assert party.current.video_id == "dQw4w9WgXcQ"
        assert "watch?v=dQw4w9WgXcQ" in rig.client.sent[-1]["content"], "the next video's link is posted for older apps"
        rig.clock.now += 215
        await party._advance_if_ended()
        assert party.finished and yt.bot.voice.sessions[0].left
        assert ("DELETE", "/channels/v1/watch-session") in [(m, p) for m, p, _, _ in rig.client.calls]

    run(rig, scenario)


def test_everyone_leaving_ends_the_party():
    rig = Rig()

    async def scenario():
        await rig.say(f"!yt {RICK}")
        rig.client.respond("GET", "/channels/v1/voice/roster", {"participants": [{"user_id": "bot-1"}]})
        party = rig.party()
        party.wake_monitor()
        for _ in range(20):
            await asyncio.sleep(0.01)
        assert party.finished

    run(rig, scenario)


def test_a_join_failure_says_why():
    rig = Rig(join_error=VoiceError("needs VIEW_CHANNEL and CONNECT in that channel"))

    async def scenario():
        await rig.say(f"!yt {RICK}")
        assert any("can't join #lounge" in r for r in rig.replies())
        assert rig.party() is None

    run(rig, scenario)


def test_two_starts_at_once_make_one_party_and_a_queue():
    rig = Rig()

    async def scenario():
        await asyncio.gather(rig.say(f"!yt {RICK}"), rig.say(f"!yt {ZOO}", user="u2", msg_id="m2"))
        assert len(yt.bot.voice.sessions) == 1
        assert len(rig.party().queue) == 1

    run(rig, scenario)


def test_titles_cannot_mention_or_format():
    rig = Rig()

    async def scenario():
        await rig.say("!yt https://youtu.be/aaaaaaaaaaa")
        assert any("Something \\@everyone" in r for r in rig.replies())

    run(rig, scenario)


def refuse_session_writes(rig, *, when):
    """Makes every watch-session PUT for which `when(body)` holds answer with `error`; returns the list of errors to set."""
    real = rig.client.call
    state = {"error": None}

    async def call(method, path, body=None, **kwargs):
        if method == "PUT" and path == "/channels/v1/watch-session" and state["error"] and when(body):
            rig.client.calls.append((method, path, body, None))
            raise state["error"]
        return await real(method, path, body, **kwargs)

    rig.client.call = call
    return state


def test_a_400_on_the_controller_retries_without_it_and_keeps_the_party():
    rig = Rig()
    state = refuse_session_writes(rig, when=lambda body: body.get("controller_user_id"))

    async def scenario():
        state["error"] = ApiError(400, {"error": "controller cannot view the channel"})
        await rig.say(f"!yt {RICK}")
        await asyncio.sleep(0.2)
        writes = rig.session_writes()
        assert writes[0]["controller_user_id"] == "u1"
        assert any(not w.get("controller_user_id") for w in writes[1:])
        assert not rig.party().finished

    run(rig, scenario)


def test_a_refused_session_write_ends_the_party_and_says_why():
    rig = Rig()
    state = refuse_session_writes(rig, when=lambda body: True)

    async def scenario():
        state["error"] = ApiError(409, {"error": "another bot is running a watch session here"})
        await rig.say(f"!yt {RICK}")
        await asyncio.sleep(0.2)
        assert rig.party() is None
        assert yt.bot.voice.sessions[0].left
        said = [m.get("content") or "" for m in rig.client.sent]
        assert any("the watch party ended" in c and "another bot is running a watch session here" in c for c in said)

    run(rig, scenario)


def test_a_persistent_400_ends_the_party_too():
    rig = Rig()
    state = refuse_session_writes(rig, when=lambda body: True)

    async def scenario():
        state["error"] = ApiError(400, {"error": "bad position"})
        await rig.say(f"!yt {RICK}")
        await asyncio.sleep(0.3)
        assert rig.party() is None
        assert any("the watch party ended" in (m.get("content") or "") for m in rig.client.sent)

    run(rig, scenario)


def test_a_seek_past_seven_days_is_clamped_to_what_the_server_accepts():
    rig = Rig()

    async def scenario():
        await rig.say("!yt https://youtu.be/aaaaaaaaaaa")
        await rig.say("!yt seek 999:00:00", msg_id="m2")
        await asyncio.sleep(0.2)
        assert max(w["position_ms"] for w in rig.session_writes()) <= 7 * 24 * 3600 * 1000

    run(rig, scenario)


def test_a_video_queued_while_the_party_ends_starts_a_new_party():
    rig = Rig()

    async def scenario():
        await rig.say(f"!yt {RICK}")
        first = rig.party()
        real = rig.lookup.video

        async def video_then_end(video_id):
            result = await real(video_id)
            async with first.lock:
                await first.stop(reason="the queue is empty")
            return result

        rig.lookup.video = video_then_end
        rig.clock.now += 10
        await rig.say(f"!yt {ZOO}", user="u2", msg_id="m2")
        second = rig.party()
        assert second is not None and second is not first and second.current.video_id == "jNQXAC9IVRw"
        assert not any("number 1 in line" in r for r in rig.replies())

    run(rig, scenario)


def test_a_full_queue_refuses_before_any_lookup():
    rig = Rig()

    async def scenario():
        await rig.say(f"!yt {RICK}")
        party = rig.party()
        party.queue.extend([youtube_core.Video("aaaaaaaaaaa", "x")] * parties.MAX_QUEUE)
        looked = []
        real = rig.lookup.video

        async def counting(video_id):
            looked.append(video_id)
            return await real(video_id)

        rig.lookup.video = counting
        rig.clock.now += 10
        await rig.say(f"!yt {ZOO}", user="u2", msg_id="m2")
        assert looked == []
        assert any("the queue is full" in r for r in rig.replies())

    run(rig, scenario)


def test_a_member_repeating_yt_is_slowed_down_but_other_members_and_controls_are_not():
    rig = Rig()

    async def scenario():
        await rig.say(f"!yt {RICK}")
        await rig.say(f"!yt {ZOO}", msg_id="m2")
        assert any("slow down" in r for r in rig.replies())
        assert rig.party().queue == []
        await rig.say(f"!yt {ZOO}", user="u2", msg_id="m3")
        assert len(rig.party().queue) == 1
        await rig.say("!yt pause", msg_id="m4")
        assert rig.party().paused

    run(rig, scenario)


if __name__ == "__main__":
    run_module_tests(globals())
