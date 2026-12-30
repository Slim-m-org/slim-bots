#!/usr/bin/env python3
"""A post that failed to send is retried even when newer posts landed first; run directly: python3 test_cursor_retry.py."""

import asyncio

import test_dedupe as d
from slimbots import ApiError
from slimbots.testing import FakeAsyncClient, run_module_tests
from test_bot import asynced

jellyfin, core = d.jellyfin, d.core


class Space(FakeAsyncClient):
    """slim-m for one feed: `refusal(channel_id, text)` is the error a post meets, and what got through is in `posted`."""

    def __init__(self, refusal):
        super().__init__()
        self.refusal = refusal
        self.posted = []

    async def send(self, channel_id, content, **_options):
        error = self.refusal(channel_id, content)
        if error:
            raise error
        self.posted.append(content.split("\n")[0])


def poll_twice(feed, refusal, routes=None):
    """What got through after cycle one, where posts meet `refusal`, and after cycle two, where nothing is refused."""
    space = Space(refusal)
    saved = (core.items_since, jellyfin.upload_poster, jellyfin.bot.store, jellyfin.bot.client, jellyfin.bot.channels, core.JELLYFIN_LIBRARY_ROUTES)
    core.items_since = asynced(lambda cursor: [i for i in feed.items if i["DateCreated"] >= cursor])
    core.JELLYFIN_LIBRARY_ROUTES = routes or {}
    jellyfin.upload_poster = asynced(lambda _item_id: None)
    jellyfin.bot.store, jellyfin.bot.client, jellyfin.bot.channels = d.FakeStore(feed.conn), space, {"c1"}
    try:
        asyncio.run(jellyfin.poll_once())
        first = list(space.posted)
        space.refusal = lambda channel_id, text: None
        asyncio.run(jellyfin.poll_once())
    finally:
        (core.items_since, jellyfin.upload_poster, jellyfin.bot.store, jellyfin.bot.client, jellyfin.bot.channels, core.JELLYFIN_LIBRARY_ROUTES) = saved
    return first, space.posted


INCEPTION, HEAT = "Movie added: Inception (2010)", "Movie added: Heat (1995)"


def outage_for(title):
    return lambda channel_id, text: ApiError(500, "boom") if title in text else None


def closed(channel, error):
    return lambda channel_id, text: error if channel_id == channel else None


def test_an_older_post_that_failed_is_retried_after_a_newer_series_post_landed():
    d.with_settings()
    feed = d.Feed()
    feed.items = [
        {**d.movie("m1", created="2024-01-01T00:00:00Z"), "_library_id": "films"},
        d.episode("e1", index=1, created="2024-01-02T00:00:00Z"),
        d.episode("e2", index=2, created="2024-01-02T00:00:01Z"),
    ]
    first, after = poll_twice(feed, outage_for("Inception"), routes={"films": "c-films"})
    assert len(first) == 1 and "Show" in first[0], first
    assert after == [*first, INCEPTION], after


def test_a_failed_older_post_is_retried_after_a_newer_excluded_item_moved_the_cursor():
    d.with_settings()
    core.JELLYFIN_EXCLUDE_GENRES = {"horror"}
    try:
        feed = d.Feed()
        horror = d.movie("h1", created="2024-01-03T00:00:00Z", name="Hereditary", year=2018)
        horror["Genres"] = ["Horror"]
        feed.items = [d.movie("m1", created="2024-01-01T00:00:00Z"), horror]
        first, after = poll_twice(feed, outage_for("Inception"))
    finally:
        core.JELLYFIN_EXCLUDE_GENRES = set()
    assert first == [] and after == [INCEPTION]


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
    not_allowed = ApiError(400, {"error": "that message is not allowed"})
    first, after = poll_twice(feed, lambda channel_id, text: not_allowed if "Inception" in text else None)
    assert first == after == [HEAT]
    assert core.get_cursor(feed.conn) == "2024-01-05T00:00:00Z"


def test_films_added_while_the_bot_may_not_write_are_announced_once_it_may_again():
    d.with_settings()
    for status, reason in ((403, "missing permission"), (404, "channel not found")):
        feed = d.Feed()
        feed.items = [d.movie("m1", created="2024-01-01T00:00:00Z")]
        first, after = poll_twice(feed, closed("c1", ApiError(status, {"error": reason})))
        assert first == [] and after == [INCEPTION], (status, after)


def test_one_closed_library_channel_does_not_hold_up_the_others():
    d.with_settings()
    feed = d.Feed()
    feed.items = [
        {**d.movie("m1", created="2024-01-01T00:00:00Z"), "_library_id": "films"},
        {**d.movie("m2", created="2024-01-05T00:00:00Z", name="Heat", year=1995), "_library_id": "other"},
    ]
    refusal = closed("c-closed", ApiError(403, {"error": "missing permission"}))
    first, after = poll_twice(feed, refusal, routes={"films": "c-closed", "other": "c-open"})
    assert first == [HEAT] and after == [HEAT, INCEPTION]


def test_a_refusal_without_slim_ms_error_body_is_retried_next_cycle():
    d.with_settings()
    feed = d.Feed()
    feed.items = [d.movie("m1", created="2024-01-01T00:00:00Z")]
    first, after = poll_twice(feed, closed("c1", ApiError(404, "404 page not found")))
    assert first == [] and after == [INCEPTION]


def test_a_channel_that_takes_no_post_gets_the_poster_uploaded_once():
    d.with_settings()
    feed = d.Feed()
    feed.items = [d.movie("m1", created="2024-01-01T00:00:00Z")]
    uploads = []
    clock = [1000.0]
    refused = closed("c1", ApiError(403, {"error": "missing permission"}))

    async def upload(_item_id):
        uploads.append(1)
        return f"att-{len(uploads)}"

    saved = (core.items_since, jellyfin.upload_poster, jellyfin.time.time, jellyfin.bot.store, jellyfin.bot.client, jellyfin.bot.channels)
    space = Space(refused)
    core.items_since = asynced(lambda cursor: [i for i in feed.items if i["DateCreated"] >= cursor])
    jellyfin.upload_poster, jellyfin.time.time = upload, lambda: clock[0]
    jellyfin.bot.store, jellyfin.bot.client, jellyfin.bot.channels = d.FakeStore(feed.conn), space, {"c1"}
    try:
        for _ in range(3):
            asyncio.run(jellyfin.poll_once())
        assert len(uploads) == 1
        clock[0] += 24 * 3600
        asyncio.run(jellyfin.poll_once())
        assert len(uploads) == 2, "the server has removed the first one by now"
        space.refusal = lambda channel_id, text: None
        asyncio.run(jellyfin.poll_once())
        assert len(uploads) == 2 and len(space.posted) == 1
    finally:
        (core.items_since, jellyfin.upload_poster, jellyfin.time.time, jellyfin.bot.store, jellyfin.bot.client, jellyfin.bot.channels) = saved


if __name__ == "__main__":
    run_module_tests(globals())
