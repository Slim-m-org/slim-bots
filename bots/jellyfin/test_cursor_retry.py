#!/usr/bin/env python3
"""A post that failed to send is retried even when newer posts landed first; run directly: python3 test_cursor_retry.py."""

import asyncio

import test_dedupe as d
from slimbots.testing import run_module_tests
from test_bot import asynced

jellyfin, core = d.jellyfin, d.core
ApiError = jellyfin.ApiError


def poll_twice_failing_first(feed, fails):
    """Cycle one fails the sends for which `fails(entry)` is true, cycle two sends everything; returns what landed."""
    state = {"failing": True}
    sent = []

    async def send_post(entry):
        if state["failing"] and fails(entry):
            raise ApiError(500, "boom")
        sent.append(entry["item_ids"])

    saved = (core.items_since, jellyfin.send_post, jellyfin.bot.store)
    core.items_since = asynced(lambda cursor: [i for i in feed.items if i["DateCreated"] >= cursor])
    jellyfin.send_post = send_post
    jellyfin.bot.store = d.FakeStore(feed.conn)
    try:
        asyncio.run(jellyfin.poll_once())
        state["failing"] = False
        asyncio.run(jellyfin.poll_once())
    finally:
        core.items_since, jellyfin.send_post, jellyfin.bot.store = saved
    return sent


def test_an_older_post_that_failed_is_retried_after_a_newer_series_post_landed():
    d.with_settings()
    feed = d.Feed()
    feed.items = [
        d.movie("m1", created="2024-01-01T00:00:00Z"),
        d.episode("e1", index=1, created="2024-01-02T00:00:00Z"),
        d.episode("e2", index=2, created="2024-01-02T00:00:01Z"),
    ]
    sent = poll_twice_failing_first(feed, lambda entry: entry["item_ids"] == ["m1"])
    assert ["m1"] in sent, f"movie never announced; sent={sent}"
    assert sent.count(["e1", "e2"]) == 1, f"series announced more than once; sent={sent}"


def test_a_failed_older_post_is_retried_after_a_newer_excluded_item_moved_the_cursor():
    d.with_settings()
    core.JELLYFIN_EXCLUDE_GENRES = {"horror"}
    try:
        feed = d.Feed()
        horror = d.movie("h1", created="2024-01-03T00:00:00Z", name="Hereditary", year=2018)
        horror["Genres"] = ["Horror"]
        feed.items = [d.movie("m1", created="2024-01-01T00:00:00Z"), horror]
        sent = poll_twice_failing_first(feed, lambda entry: entry["item_ids"] == ["m1"])
    finally:
        core.JELLYFIN_EXCLUDE_GENRES = set()
    assert ["m1"] in sent, f"movie never announced; sent={sent}"
    assert ["h1"] not in sent


def test_the_cursor_still_reaches_the_newest_item_once_every_post_landed():
    d.with_settings()
    feed = d.Feed()
    feed.items = [
        d.movie("m1", created="2024-01-01T00:00:00Z"),
        d.movie("m2", created="2024-01-05T00:00:00Z", name="Heat", year=1995),
    ]
    feed.poll()
    assert core.get_cursor(feed.conn) == "2024-01-05T00:00:00Z"


def test_a_post_slim_m_refuses_for_good_is_skipped_and_the_rest_still_go_out():
    d.with_settings()
    feed = d.Feed()
    feed.items = [
        d.movie("m1", created="2024-01-01T00:00:00Z"),
        d.movie("m2", created="2024-01-05T00:00:00Z", name="Heat", year=1995),
    ]
    refusals = []

    async def send_post(entry):
        if entry["item_ids"] == ["m1"]:
            refusals.append(entry["item_ids"])
            raise ApiError(400, {"error": "that message is not allowed"})
        feed.sent.append(entry["item_ids"])

    saved = (core.items_since, jellyfin.send_post, jellyfin.bot.store)
    core.items_since = asynced(lambda cursor: [i for i in feed.items if i["DateCreated"] >= cursor])
    jellyfin.send_post = send_post
    jellyfin.bot.store = d.FakeStore(feed.conn)
    try:
        asyncio.run(jellyfin.poll_once())
        asyncio.run(jellyfin.poll_once())
    finally:
        core.items_since, jellyfin.send_post, jellyfin.bot.store = saved
    assert feed.sent == [["m2"]] and refusals == [["m1"]]
    assert core.get_cursor(feed.conn) == "2024-01-05T00:00:00Z"


def poll_with_refused_channel(feed, status, reason, routes=None):
    """Cycle one refuses every post to `c-closed`, cycle two takes it; returns what landed after each cycle."""
    state = {"closed": True}

    async def send_post(entry):
        if state["closed"] and core.target_channel(jellyfin.bot, entry.get("library_id")) == "c-closed":
            raise ApiError(status, {"error": reason})
        feed.sent.append(entry["item_ids"])

    saved = (core.items_since, jellyfin.send_post, jellyfin.bot.store, core.JELLYFIN_LIBRARY_ROUTES)
    core.items_since = asynced(lambda cursor: [i for i in feed.items if i["DateCreated"] >= cursor])
    core.JELLYFIN_LIBRARY_ROUTES = routes or {}
    jellyfin.send_post = send_post
    jellyfin.bot.store = d.FakeStore(feed.conn)
    try:
        asyncio.run(jellyfin.poll_once())
        first = list(feed.sent)
        state["closed"] = False
        asyncio.run(jellyfin.poll_once())
    finally:
        core.items_since, jellyfin.send_post, jellyfin.bot.store, core.JELLYFIN_LIBRARY_ROUTES = saved
    return first, feed.sent


def test_films_added_while_the_bot_may_not_write_are_announced_once_it_may_again():
    d.with_settings()
    for status, reason in ((403, "missing permission"), (404, "channel not found")):
        feed = d.Feed()
        feed.items = [d.movie("m1", created="2024-01-01T00:00:00Z")]
        first, after = poll_with_refused_channel(feed, status, reason, routes={None: "c-closed"})
        assert first == [] and after == [["m1"]], (status, after)


def test_one_closed_library_channel_does_not_hold_up_the_others():
    d.with_settings()
    feed = d.Feed()
    feed.items = [
        {**d.movie("m1", created="2024-01-01T00:00:00Z"), "_library_id": "films"},
        {**d.movie("m2", created="2024-01-05T00:00:00Z", name="Heat", year=1995), "_library_id": "other"},
    ]
    first, after = poll_with_refused_channel(feed, 403, "missing permission", routes={"films": "c-closed", "other": "c-open"})
    assert first == [["m2"]] and after == [["m2"], ["m1"]]


def test_a_refusal_without_slim_ms_error_body_is_retried_next_cycle():
    d.with_settings()
    feed = d.Feed()
    feed.items = [d.movie("m1", created="2024-01-01T00:00:00Z")]
    state = {"failing": True}

    async def send_post(entry):
        if state["failing"]:
            raise ApiError(404, "404 page not found")
        feed.sent.append(entry["item_ids"])

    saved = (core.items_since, jellyfin.send_post, jellyfin.bot.store)
    core.items_since = asynced(lambda cursor: [i for i in feed.items if i["DateCreated"] >= cursor])
    jellyfin.send_post = send_post
    jellyfin.bot.store = d.FakeStore(feed.conn)
    try:
        asyncio.run(jellyfin.poll_once())
        state["failing"] = False
        asyncio.run(jellyfin.poll_once())
    finally:
        core.items_since, jellyfin.send_post, jellyfin.bot.store = saved
    assert feed.sent == [["m1"]]


if __name__ == "__main__":
    run_module_tests(globals())
