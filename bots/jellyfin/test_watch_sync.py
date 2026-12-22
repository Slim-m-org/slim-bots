#!/usr/bin/env python3
"""The party tells the call where it is (slim-m decision 0050); run directly: python3 test_watch_sync.py."""

import asyncio

import session_registry
import stream_session
import watch_sync
from slimbots import ApiError
from slimbots.testing import FakeVoiceSession, run_module_tests
from test_bot import _fake_start_pipeline, jellyfin, movie_for_watch, setup_with_voice

TICK = 0.02
watch_sync.MIN_GAP_SECONDS = 0.0


def writes(client, method=None):
    found = [(m, p.rsplit("/channels/", 1)[1], b) for m, p, b, _ in client.calls if "/watch-session" in p]
    return [w for w in found if method is None or w[0] == method]


def kinds(client):
    return [(m, p.split("/watch-session")[1] or "/") for m, p, _ in writes(client)]


async def settle(seconds=TICK * 6):
    await asyncio.sleep(seconds)


async def until(condition):
    """Waits for what the worker is to do, however long a busy machine takes over it."""
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(TICK / 4)


async def written(client, count=1, method="PUT"):
    await until(lambda: len(writes(client, method)) >= count)


def scenario(body, *, stub=None, tick=TICK):
    """Runs `body(client, session)` against a started party with a fast tick, then tears it down."""
    client = setup_with_voice()
    if stub is not None:
        stub(client)
    saved_tick, saved_pipeline = watch_sync.TICK_SECONDS, stream_session.WatchSession._start_pipeline
    watch_sync.TICK_SECONDS = tick
    stream_session.WatchSession._start_pipeline = _fake_start_pipeline

    async def run():
        session = stream_session.WatchSession(jellyfin.bot, "c1", "c1", movie_for_watch(), "u1", FakeVoiceSession("c1"))
        await session.start(30.0)
        try:
            await body(client, session)
        finally:
            session.finished = True
            if session._monitor_task is not None:
                session._monitor_task.cancel()
            await session.sync.end()
            for task in list(jellyfin.bot._background_tasks):
                task.cancel()

    try:
        asyncio.run(run())
    finally:
        watch_sync.TICK_SECONDS, stream_session.WatchSession._start_pipeline = saved_tick, saved_pipeline
        session_registry.clear()
    return client


def test_the_session_carries_the_players_tracks_and_seek_bar():
    async def body(client, session):
        await written(client)
        player = writes(client)[0][2]["player"]
        assert player["seek_control_id"] == "jf-seek"
        assert [c["control_id"] for c in player["choices"]] == ["jf-quality"], "this film lists no tracks to choose from"
        assert {"jf-captions", "jf-audio", "jf-back", "jf-forward"} == set(player["hidden_control_ids"])

    scenario(body)


def test_a_server_that_refuses_the_player_still_gets_the_position():
    def stub(client):
        real = client.call

        async def call(method, path, body=None, **kwargs):
            result = await real(method, path, body, **kwargs)
            if method == "PUT" and path.endswith("/watch-session") and "player" in (body or {}):
                raise ApiError(413, "length limit exceeded")
            return result
        client.call = call

    async def body(client, session):
        await written(client, method="POST")
        sent = writes(client, "PUT")
        assert "player" in sent[0][2] and "player" not in sent[-1][2] and sent[-1][2]["controller_user_id"] == "u1"
        assert not session.sync.gave_up and writes(client, "POST"), "the position stopped being told"

    scenario(body, stub=stub)


def test_starting_states_the_session_with_title_duration_and_position():
    async def body(client, session):
        await written(client)
        method, path, put = writes(client)[0]
        assert (method, path) == ("PUT", "c1/watch-session")
        assert put["item_id"] == "m1" and put["title"] == "Inception" and put["playing"] is True
        assert put["duration_ms"] == 7_200_000 and 30_000 <= put["position_ms"] < 31_000
        assert put["controller_user_id"] == "u1" and "seeked" not in put

    scenario(body)


def test_ticks_keep_coming_while_paused_and_report_the_frozen_position():
    async def body(client, session):
        session.pause()
        await written(client, 2, "POST")
        ticks = writes(client, "POST")
        assert len(ticks) >= 2
        assert all(t[2]["playing"] is False and 30_000 <= t[2]["position_ms"] < 31_000 for t in ticks)

    scenario(body)


def test_pause_and_resume_are_each_one_put_without_seeked():
    async def body(client, session):
        await written(client)
        session.pause()
        await written(client, 2)
        session.resume()
        await written(client, 3)
        puts = [w[2] for w in writes(client, "PUT")]
        assert [p["playing"] for p in puts] == [True, False, True]
        assert all("seeked" not in p for p in puts)

    scenario(body)


def test_a_seek_puts_the_new_position_with_seeked_true():
    async def body(client, session):
        await written(client)
        await session.seek(600)
        await written(client, 2)
        put = writes(client, "PUT")[-1][2]
        assert put["seeked"] is True and 600_000 <= put["position_ms"] < 601_000

    scenario(body)


def test_a_burst_of_controls_is_folded_into_few_writes():
    async def body(client, session):
        await settle(TICK)
        before = len(writes(client, "PUT"))
        for _ in range(6):
            session.pause()
            session.resume()
        await settle(0.5)
        assert len(writes(client, "PUT")) - before <= 2

    watch_sync.MIN_GAP_SECONDS = 0.2
    try:
        scenario(body)
    finally:
        watch_sync.MIN_GAP_SECONDS = 0.0


def test_a_new_title_is_a_put_with_the_new_item():
    async def body(client, session):
        await written(client)
        session._report_progress = lambda *a, **k: asyncio.sleep(0)
        await session.play_item(movie_for_watch("m2", "Heat"))
        await written(client, 2)
        put = writes(client, "PUT")[-1][2]
        assert put["item_id"] == "m2" and put["title"] == "Heat" and "seeked" not in put

    scenario(body)


def test_stopping_ends_the_session_and_the_ticks_stop():
    async def body(client, session):
        await settle(TICK * 3)
        session._report_progress = lambda *a, **k: asyncio.sleep(0)
        await session.stop(announce=False)
        assert kinds(client)[-1] == ("DELETE", "/")
        count = len(writes(client))
        await settle()
        assert len(writes(client)) == count

    scenario(body)


def test_a_conflict_stops_syncing_but_not_the_party():
    async def body(client, session):
        await settle(TICK * 6)
        assert kinds(client) == [("PUT", "/")]
        assert session.sync.gave_up and not session.finished

    def stub(client):
        client.respond("PUT", "/channels/c1/watch-session", ApiError(409, {"error": "another bot is playing here"}))

    client = scenario(body, stub=stub)
    assert ("DELETE", "/") not in kinds(client)


def test_a_refused_write_is_stated_again_at_once_not_a_tick_later():
    times = []

    def stub(client):
        real = client.call

        async def call(method, path, body=None, **kwargs):
            if method == "PUT" and path.endswith("/watch-session"):
                times.append((asyncio.get_running_loop().time(), "player" in (body or {})))
                if "player" in (body or {}):
                    raise ApiError(400, "unknown field `player`")
            return await real(method, path, body, **kwargs)
        client.call = call

    async def body(client, session):
        await until(lambda: any(not with_player for _, with_player in times))
        first, accepted = times[0][0], next(when for when, with_player in times if not with_player)
        assert accepted - first < watch_sync.TICK_SECONDS / 2, f"the session was stated without the player {accepted - first:.2f} s after the first try"

    scenario(body, stub=stub, tick=10.0)


def test_a_refused_player_is_not_blamed_on_the_controller():
    def stub(client):
        real = client.call

        async def call(method, path, body=None, **kwargs):
            if method == "PUT" and path.endswith("/watch-session") and "player" in (body or {}):
                raise ApiError(400, "unknown field `player`")
            return await real(method, path, body, **kwargs)
        client.call = call

    async def body(client, session):
        await until(lambda: writes(client, "PUT") and "player" not in writes(client, "PUT")[-1][2])
        assert session.sync._controller == "u1", "the controller was dropped for a refusal that named the player"
        assert "player" not in writes(client, "PUT")[-1][2] and writes(client, "PUT")[-1][2]["controller_user_id"] == "u1"

    scenario(body, stub=stub)


def test_a_put_refused_before_the_call_heartbeat_lands_is_retried():
    async def body(client, session):
        await written(client, method="POST")
        assert [k for k in kinds(client) if k[0] == "PUT"] == [("PUT", "/"), ("PUT", "/")]
        assert ("POST", "/tick") in kinds(client)

    def stub(client):
        answers = [ApiError(403, {"error": "not on the call"})]

        def answer():
            if answers:
                raise answers.pop()

        client.respond("PUT", "/channels/c1/watch-session", answer)

    scenario(body, stub=stub)


def test_a_tick_the_server_no_longer_knows_is_answered_with_a_fresh_put():
    async def body(client, session):
        await written(client, 2)
        assert [k for k in kinds(client) if k[0] == "PUT"] == [("PUT", "/"), ("PUT", "/")]

    def stub(client):
        answers = [ApiError(404, {"error": "not found"})]

        def answer():
            if answers:
                raise answers.pop()

        client.respond("POST", "/channels/c1/watch-session/tick", answer)

    scenario(body, stub=stub)


def test_a_controller_the_server_refuses_is_dropped_and_the_session_still_stated():
    async def body(client, session):
        await written(client, 2)
        puts = [w[2] for w in writes(client, "PUT")]
        assert "controller_user_id" in puts[0] and "controller_user_id" not in puts[1]
        assert not session.sync.gave_up

    def stub(client):
        answers = [ApiError(400, {"error": "controller_user_id cannot view this channel"})]

        def answer():
            if answers:
                raise answers.pop()

        client.respond("PUT", "/channels/c1/watch-session", answer)

    scenario(body, stub=stub)


def stated_title(title):
    """The title of the first PUT when the item is called `title`."""
    seen = []

    async def body(client, session):
        await written(client)
        seen.append(writes(client, "PUT")[0][2]["title"])

    def stub(client):
        client.respond("PUT", "/channels/c1/watch-session", lambda: None)

    jellyfin_item = stream_session.WatchSession.__init__

    def named(self, bot, text_channel_id, voice_channel_id, item, *args, **kwargs):
        jellyfin_item(self, bot, text_channel_id, voice_channel_id, {**item, "Name": title}, *args, **kwargs)

    stream_session.WatchSession.__init__ = named
    try:
        scenario(body, stub=stub)
    finally:
        stream_session.WatchSession.__init__ = jellyfin_item
    return seen[0]


def test_a_title_with_a_hidden_character_is_stated_without_it():
    assert stated_title("The Family\u200d Man") == "The Family Man"


def test_a_title_over_the_server_limit_is_truncated_to_it():
    assert stated_title("y" * 250) == "y" * watch_sync.MAX_TITLE_CHARS


def test_a_title_with_nothing_visible_falls_back_to_a_placeholder():
    assert stated_title("\u200b\u200d") == "Unknown title"


if __name__ == "__main__":
    run_module_tests(globals())
