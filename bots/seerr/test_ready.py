#!/usr/bin/env python3
"""The private "ready to watch" message: who gets it, once, and what a failure does; run directly: python3 test_ready.py."""

import asyncio

from slimbots import ApiError
from slimbots.testing import run_module_tests
from test_bot import core, harness, request, seerr

import ready_dms
from arrkit.testkit import Patched

AMY, BOB = 9, 10


def requested(rid, seerr_user=AMY, media_status=5, status=2, **kwargs):
    made = request(rid, status=status, media_status=media_status, **kwargs)
    made["requestedBy"]["id"] = seerr_user
    return made


def started(*linked, fake=None):
    client = harness.setup()
    client.respond("POST", "/dms/u1", {"channel_id": "dm-u1"})
    client.respond("POST", "/dms/u2", {"channel_id": "dm-u2"})
    for member, seerr_id in linked:
        asyncio.run(seerr.bot.store.run(core.set_link, member, seerr_id, member))
    asyncio.run(seerr.bot.store.run(core.mark_announced, ["bootstrap|done"]))
    return client


def poll(*requests, before=()):
    async def fetch():
        return list(requests)

    async def everything():
        return list(before)

    async def details(media_type, tmdb_id):
        return {"title": f"Title {tmdb_id}", "year": "2021"}

    with Patched(core, "fetch_recent_requests", fetch), Patched(core, "all_requests", everything), Patched(core, "media_details", details):
        asyncio.run(seerr.poll_once())


def dms(client):
    return [(m["channel_id"], m["content"]) for m in client.sent if m["channel_id"].startswith("dm-")]


def posts(client):
    return [m["content"] for m in client.sent if m["channel_id"] == "c1"]


def test_each_linked_requester_is_told_once_and_the_channel_post_stays():
    client = started(("u1", AMY), ("u2", BOB))
    both = [requested(1), requested(2, BOB), requested(3, 77)]
    poll(*both)
    poll(*both)
    assert [channel for channel, _ in dms(client)] == ["dm-u1", "dm-u2"]
    assert dms(client)[0][1].startswith("**Title 100 (2021)** is ready to watch.\nTo stop")
    assert len([p for p in posts(client) if p.startswith("Available:")]) == 1


def first_lines(client):
    return [text.split("\n")[0] for _, text in dms(client)]


def test_a_show_partly_there_then_whole_is_told_once_for_each():
    client = started(("u1", AMY))
    for status in (4, 4, 5, 5):
        poll(requested(1, media_status=status, kind="tv"))
    assert first_lines(client) == ["**Title 100 (2021)** is partly available to watch.", "**Title 100 (2021)** is ready to watch."]
    assert len({m["id"] for m in client.sent if m["channel_id"] == "dm-u1"}) == 2


def test_a_show_whole_at_once_is_told_once_even_when_a_new_season_makes_it_partial():
    client = started(("u1", AMY))
    for status in (5, 4, 5):
        poll(requested(1, media_status=status, kind="tv"))
    assert first_lines(client) == ["**Title 100 (2021)** is ready to watch."]


def test_a_database_from_before_the_messages_sends_nothing_for_what_was_announced():
    client = started(("u1", AMY))

    def as_before(conn):
        core.mark_announced(conn, ["r|1|new", "r|1|approved", "m|tv|100|partial", "r|2|new", "r|2|approved", "m|movie|7|available"])
        conn.execute("DROP TABLE ready_messages")
        conn.execute("DROP TABLE messages_off")
        core.init_db(conn)

    asyncio.run(seerr.bot.store.run(as_before))
    poll(requested(1, media_status=4, kind="tv"), requested(2, tmdb=7))
    assert client.sent == []
    poll(requested(1, media_status=5, kind="tv"), requested(2, tmdb=7))
    assert first_lines(client) == ["**Title 100 (2021)** is ready to watch."]


def with_seasons(made, *numbers):
    made["seasons"] = [{"seasonNumber": n} for n in numbers]
    return made


def test_a_new_season_of_a_show_already_partly_there_is_told_to_who_asked_for_it():
    client = started(("u1", AMY), ("u2", BOB))
    poll(requested(1, media_status=4, kind="tv"))
    client.sent.clear()
    for status in (2, 5, 5):
        poll(requested(1, media_status=4, kind="tv"), with_seasons(requested(2, BOB, media_status=4, kind="tv", status=status), 3))
    assert [(channel, text.split("\n")[0]) for channel, text in dms(client)] == [("dm-u2", "**Title 100 (2021), season 3** is ready to watch.")]


def test_a_title_and_its_request_completed_one_poll_apart_are_one_message():
    client = started(("u1", AMY))
    for status in (2, 5, 5):
        poll(with_seasons(requested(1, status=status, kind="tv"), 1))
    assert first_lines(client) == ["**Title 100 (2021)** is ready to watch."]


def test_an_update_sends_nothing_for_requests_completed_before_it():
    client = started(("u1", AMY))
    asyncio.run(seerr.bot.store.run(core.mark_announced, ["m|movie|7|available", "r|1|new", "r|2|new"]))
    old, new = requested(1, tmdb=7, status=5), requested(2, tmdb=7, status=2)
    poll(old, new, before=[old, new])
    assert dms(client) == []
    poll(old, requested(2, tmdb=7, status=5), before=[])
    assert first_lines(client) == ["**Title 7 (2021)** is ready to watch."]


def test_a_title_stays_on_one_line():
    started(("u1", AMY))
    store = seerr.bot.store
    asyncio.run(store.run(ready_dms.enqueue, [requested(1)], lambda *_: {"title": "a\n\n# b" + "c" * 900, "year": ""}))
    ((_, _, kind, title),) = asyncio.run(store.run(ready_dms.pending))
    assert kind == "available" and title.startswith("a # b") and len(title) == ready_dms.TITLE_MAX


def test_a_public_address_is_linked_and_the_internal_one_never():
    client = started(("u1", AMY))
    with Patched(ready_dms, "PUBLIC_URL", "https://seerr.example.com"):
        poll(requested(1, kind="tv"))
    said = dms(client)[0][1]
    assert "https://seerr.example.com/tv/100" in said and "jellyseerr" not in said


def test_an_outage_retries_the_message_without_repeating_the_post():
    client = started(("u1", AMY))
    client.respond("POST", "/dms/u1", ApiError(502, "bad gateway"))
    poll(requested(1))
    assert dms(client) == []
    client.respond("POST", "/dms/u1", {"channel_id": "dm-u1"})
    poll(requested(1))
    assert len(dms(client)) == 1 and len(posts(client)) == 2


def test_a_refused_message_is_dropped_and_blocks_nobody():
    for status in (403, 404):
        client = started(("u1", AMY), ("u2", BOB))
        client.respond("POST", "/dms/u1", ApiError(status, {"error": "no"}))
        poll(requested(1), requested(2, BOB))
        client.respond("POST", "/dms/u1", {"channel_id": "dm-u1"})
        poll(requested(1), requested(2, BOB))
        assert [channel for channel, _ in dms(client)] == ["dm-u2"]


def test_a_rate_limit_leaves_everything_for_the_next_poll():
    client = started(("u1", AMY), ("u2", BOB))
    client.respond("POST", "/dms/u1", ApiError(429, {"error": "slow down"}, retry_after=600))
    poll(requested(1), requested(2, BOB))
    assert dms(client) == []
    client.respond("POST", "/dms/u1", {"channel_id": "dm-u1"})
    poll(requested(1), requested(2, BOB))
    assert [channel for channel, _ in dms(client)] == ["dm-u1", "dm-u2"]


def test_a_channel_that_takes_no_post_does_not_hold_the_message_back():
    client = started(("u1", AMY))
    client.respond("POST", "/channels/c1/messages", ApiError(403, {"error": "no"}))
    poll(requested(1))
    poll(requested(1))
    assert [channel for channel, _ in dms(client) if channel == "dm-u1"] == ["dm-u1"]


def test_a_cold_start_and_the_old_backlog_send_nothing():
    client = harness.setup()
    asyncio.run(seerr.bot.store.run(core.set_link, "u1", AMY, "amy"))
    poll(requested(1))
    poll(requested(1))
    assert client.sent == []


def test_notify_off_silences_and_account_says_so():
    client = started(("u1", AMY))
    harness.process(harness.message("!request notify off"))
    harness.process(harness.message("!request account", msg_id="m2"))
    poll(requested(1))
    assert dms(client) == []
    assert "are off" in client.ephemerals[-1]["content"]
    harness.process(harness.message("!request notify on", msg_id="m3"))
    poll(requested(1))
    assert dms(client) == []


if __name__ == "__main__":
    run_module_tests(globals())
