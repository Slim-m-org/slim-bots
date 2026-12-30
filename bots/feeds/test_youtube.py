#!/usr/bin/env python3
"""YouTube channels by name, how a video posts, role pings and an older database; run directly: python3 test_youtube.py."""

import asyncio
import functools
import sqlite3

import httpx

import bot as feeds
import db
import fixtures
import source
import youtube
from slimbots.http import ApiError
from slimbots.permissions import Permissions
from slimbots.testing import run_module_tests
from test_bot import URL, Rig

CID = "UC" + "a" * 22
FEED_URL = youtube.FEED + CID
CANONICAL = f'<html><head><link rel="canonical" href="https://www.youtube.com/channel/{CID}">'.encode()
MODS = {"id": "r1", "name": "Video Fans", "permissions": 0, "is_everyone": False, "mentionable": True}
QUIET = {"id": "r2", "name": "Quiet", "permissions": 0, "is_everyone": False, "mentionable": False}


def video(vid, title, published, updated=None):
    return (
        f"<entry><id>yt:video:{vid}</id><title>{title}</title><link rel='alternate' href='https://www.youtube.com/watch?v={vid}'/>"
        f"<published>{published}</published><updated>{updated or published}</updated></entry>"
    )


def channel(*videos, name="Acerola"):
    return f"<feed xmlns='http://www.w3.org/2005/Atom'><title>{name}</title>{''.join(videos)}</feed>".encode()


OLD = video("old", "Older", "2026-01-01T00:00:00+00:00", updated="2026-12-30T00:00:00+00:00")
NEW = video("new", "Newest", "2026-12-01T00:00:00+00:00")


async def public(host):
    return ["93.184.216.34"]


class Pages:
    """A pretend youtube.com that records what was asked for."""

    def __init__(self, status=200, body=CANONICAL, headers=None):
        self.asked = []
        self.answer = (status, headers or {}, body)

    def __call__(self, request):
        self.asked.append(f"{request.headers['host']}{request.url.path}")
        status, headers, body = self.answer
        return httpx.Response(status, headers=headers, content=body)


def holds(rig, permissions):
    rig.client.respond("GET", "/members/u-admin/permissions", {"permissions": permissions, "channel_id": "c1"})


def rig_with(pages=None, roles=None):
    rig = Rig()
    feeds.resolve = functools.partial(source.resolve, transport=httpx.MockTransport(pages or Pages()), resolver=public)
    rig.client.respond("GET", "/roles", roles if roles is not None else [MODS, QUIET])
    holds(rig, 0)
    rig.serve(channel(NEW, OLD), url=FEED_URL)
    return rig


def test_every_usual_way_of_naming_a_channel_reads_its_page():
    cases = {
        "@Acerola_t": "/@Acerola_t",
        "youtube.com/@Acerola_t/videos": "/@Acerola_t",
        "https://m.youtube.com/@Acerola_t/streams/": "/@Acerola_t",
        "https://www.youtube.com/@Acerola_t?si=x": "/@Acerola_t",
        "www.youtube.com/c/Acerola": "/c/Acerola",
        "https://youtube.com/user/EthosLab/featured": "/user/EthosLab",
    }
    for given, path in cases.items():
        pages = Pages()
        rig = rig_with(pages)
        rig.say(f"!feed add {given}")
        assert pages.asked == [f"www.youtube.com{path}"], (given, pages.asked)
        assert rig.sql(db.get_feed, 1)["url"] == FEED_URL, given


def test_a_channel_id_address_needs_no_page_and_another_sites_handle_is_not_youtube():
    pages = Pages()
    rig = rig_with(pages)
    rig.say(f"!feed add youtube.com/channel/{CID}/videos")
    assert rig.sql(db.get_feed, 1)["url"] == FEED_URL and pages.asked == []
    assert source.normalize("https://mastodon.social/@gargron") == "https://mastodon.social/@gargron.rss"
    assert youtube.channel_page("https://mastodon.social/@gargron") is None


def test_the_id_is_read_without_taking_the_rest_of_the_page():
    taken = []

    async def chunks():
        for chunk in (b"<html>" + b"x" * 100, CANONICAL[:40], CANONICAL[40:], b"y" * 100):
            taken.append(chunk)
            yield chunk

    assert asyncio.run(youtube._find_id(chunks())) == CID
    assert len(taken) == 3
    later = Pages(body=b"x" * 2_000_000 + f'"externalId":"{CID}"'.encode())
    assert asyncio.run(youtube.channel_id("https://www.youtube.com/@a", transport=httpx.MockTransport(later), resolver=public)) == CID


def test_reading_stops_at_the_cap():
    async def chunks():
        yield b"x" * (youtube.PAGE_CAP + 1)
        yield CANONICAL

    assert asyncio.run(youtube._find_id(chunks())) is None


def test_a_consent_page_a_changed_page_and_a_missing_channel_are_refused_with_the_way_round():
    consent = Pages(302, b"", {"location": "https://consent.youtube.com/m?continue=x"})
    changed = Pages(body=b"<html>nothing here</html>")
    for pages in (consent, changed):
        rig = rig_with(pages)
        rig.say("!feed add @Acerola_t")
        assert "youtube.com/channel/UC..." in rig.last_reply(), rig.last_reply()
        assert rig.sql(db.list_feeds) == []
    assert consent.asked == ["www.youtube.com/@Acerola_t"], "the redirect off youtube.com is not followed"
    rig = rig_with(Pages(404))
    rig.say("!feed add @nobody")
    assert "no channel by that name" in rig.last_reply()
    rig.say("!feed add youtu.be/abc")
    assert "names no channel" in rig.last_reply()


def test_a_video_posts_as_its_title_and_link_so_the_app_shows_its_own_card():
    rig = rig_with()
    rig.say("!feed add @Acerola_t")
    sent = rig.client.sent[0]
    assert sent["content"] == "new from Acerola: Newest\nhttps://www.youtube.com/watch?v=new", sent["content"]
    assert "embeds" not in sent


def test_the_latest_upload_is_the_newest_published_not_the_last_touched():
    rig = rig_with()
    rig.say("!feed add @Acerola_t")
    assert "v=new" in rig.client.sent[0]["content"]


def test_youtube_is_checked_every_ten_minutes_and_an_edited_title_is_not_posted_again():
    rig = rig_with()
    rig.say("!feed add @Acerola_t")
    assert rig.sql(db.get_feed, 1)["interval"] == 600 and "every 10m" in rig.last_reply()
    rig.serve(channel(video("new", "Renamed", "2026-12-01T00:00:00+00:00", updated="2026-12-31T00:00:00+00:00"), OLD), url=FEED_URL)
    rig.poll()
    assert sum("watch?v=" in m.get("content", "") for m in rig.client.sent) == 1
    rig.serve(fixtures.RSS)
    rig.say(f"!feed add {URL}")
    assert rig.sql(db.get_feed, 2)["interval"] == feeds.DEFAULT_INTERVAL == 1800


def test_an_old_video_that_slides_in_after_a_deletion_is_not_posted_as_new():
    rig = rig_with()
    rig.say("!feed add @Acerola_t")
    ancient = video("ancient", "From long ago", "2020-05-01T00:00:00+00:00")
    rig.serve(channel(NEW, ancient), url=FEED_URL)
    rig.poll()
    assert not any("v=ancient" in m.get("content", "") for m in rig.client.sent)
    assert "yt:video:ancient" in rig.sql(db.seen_keys, 1)
    assert "v=late" in upload(rig, "late")[0]


def test_a_title_with_a_mention_or_a_link_stays_plain_words():
    rig = rig_with()
    rig.serve(channel(video("v", "hi @everyone see https://evil.example/x", "2026-12-01T00:00:00+00:00")), url=FEED_URL)
    rig.say("!feed add @Acerola_t")
    text = rig.client.sent[0]["content"]
    assert "\\@everyone" in text and "https://evil.example" not in text


def upload(rig, *ids):
    entries = [video(i, f"Video {i}", f"2026-12-{10 + n:02d}T00:00:00+00:00") for n, i in enumerate(ids)]
    rig.serve(channel(*reversed(entries), NEW, OLD), url=FEED_URL)
    before = len(rig.client.sent)
    rig.poll()
    return [m["content"] for m in rig.client.sent[before:]]


def test_a_ping_mentions_only_that_role_once_per_check():
    rig = rig_with()
    rig.say("!feed add @Acerola_t")
    rig.say("!feed ping 1 @[video fans]")
    assert rig.sql(db.get_feed, 1)["ping"] == "Video Fans"
    first, second = upload(rig, "a", "b")
    assert first.startswith("@[Video Fans] new from Acerola: Video a\n"), first
    assert "Video Fans" not in second
    rig.say("!feed list")
    assert "pings Video Fans" in rig.last_reply()
    rig.say("!feed ping 1 off")
    assert upload(rig, "c")[0].startswith("new from ")


def test_a_ping_on_a_card_feed_keeps_the_mention_in_the_body_only():
    rig = rig_with()
    rig.serve(fixtures.rss_with(("g-1", "One", "x")))
    rig.say(f"!feed add {URL}")
    rig.say("!feed ping 1 Video Fans")
    rig.serve(fixtures.rss_with(("g-2", "Two @everyone", "x"), ("g-1", "One", "x")))
    rig.poll()
    sent = rig.client.sent[-1]
    assert sent["content"] == "@[Video Fans] Two \\@everyone" and sent["embeds"][0]["title"] == "Two @everyone"


def test_a_ping_is_refused_for_a_role_the_person_could_not_mention():
    rig = rig_with()
    rig.say("!feed add @Acerola_t")
    for typed, why in (("Quiet", "not mentionable"), ("Nobody", "no role called"), ("everyone", "never pings everyone"), ("@here", "never pings everyone")):
        rig.say(f"!feed ping 1 {typed}")
        assert why in rig.last_reply(), (typed, rig.last_reply())
    rig.say("!feed ping 1 Video Fans", permissions=0)
    assert "Manage Server" in rig.client.ephemerals[-1]["content"]
    assert rig.sql(db.get_feed, 1)["ping"] == ""
    rig.say("!feed ping 9 off")
    assert "no feed" in rig.last_reply()


def test_someone_who_may_mention_everyone_can_ping_a_quiet_role_and_is_told_what_the_bot_needs():
    rig = rig_with()
    rig.say("!feed add @Acerola_t")
    holds(rig, Permissions.MENTION_EVERYONE)
    rig.say("!feed ping 1 Quiet")
    assert rig.sql(db.get_feed, 1)["ping"] == "Quiet" and "I need Mention Everyone" in rig.last_reply()


def test_without_the_role_list_only_mention_everyone_can_set_a_ping():
    rig = rig_with(roles=ApiError(403, {"error": "forbidden"}))
    rig.say("!feed add @Acerola_t")
    rig.say("!feed ping 1 Video Fans")
    assert "cannot read the role list" in rig.last_reply() and rig.sql(db.get_feed, 1)["ping"] == ""
    holds(rig, Permissions.MENTION_EVERYONE)
    rig.say("!feed ping 1 Video Fans")
    assert rig.sql(db.get_feed, 1)["ping"] == "Video Fans"


def test_a_database_from_before_pings_gains_the_column_and_keeps_its_feeds():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE feeds (id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id TEXT NOT NULL, url TEXT NOT NULL, name TEXT NOT NULL,"
        " keywords TEXT NOT NULL DEFAULT '', interval INTEGER NOT NULL, etag TEXT, last_modified TEXT, next_due INTEGER NOT NULL DEFAULT 0,"
        " failures INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL, created_at INTEGER NOT NULL,"
        " UNIQUE (channel_id, url))"
    )
    conn.execute(f"INSERT INTO feeds (channel_id, url, name, interval, created_by, created_at) VALUES ('c1', '{FEED_URL}', 'Acerola', 1800, 'u', 1)")
    db.init_db(conn)
    db.init_db(conn)
    assert [(f["url"], f["interval"], f["ping"]) for f in db.list_feeds(conn)] == [(FEED_URL, 1800, "")]


if __name__ == "__main__":
    run_module_tests(globals())
