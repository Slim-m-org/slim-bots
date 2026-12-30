#!/usr/bin/env python3
"""Event tests against FakeAsyncClient; run directly: python3 test_bot.py."""

import asyncio
import os
import sqlite3
import tempfile
import time

os.environ["STARBOARD_CHANNEL"] = "hl"
import bot as starboard
from slimbots import Store
from slimbots.events import ReactionsChanged
from slimbots.http import ApiError, is_token_revoked
from slimbots.testing import FakeAsyncClient, handle_frame, run_module_tests, wire_bot


def member(user_id, name, **flags):
    return {"id": user_id, "username": name, "display_name": name.title(), "is_bot": False, "is_webhook": False, "role_ids": [], "roles": [], **flags}


MEMBERS = [member("u1", "nick"), member("b1", "helper", is_bot=True), member("w1", "hook", is_webhook=True)]
CHANNELS = [
    {"id": "c1", "name": "general", "kind": "text", "restricted": False},
    {"id": "hl", "name": "highlights", "kind": "text", "restricted": False},
    {"id": "priv", "name": "staff", "kind": "text", "restricted": True},
]
STAR = "\u2b50"


def setup():
    starboard.bot.store = Store(":memory:", migrate=starboard.init_db)
    asyncio.run(starboard.bot.store.open())
    starboard.bot.channels = {"c1", "priv"}
    starboard._locks.clear()
    client = FakeAsyncClient(me_id="bot-1", base="https://slim.example")
    client.respond("GET", "/members", MEMBERS)
    client.respond("GET", "/channels", CHANNELS)
    wire_bot(starboard.bot, client, me_id="bot-1")
    asyncio.run(starboard.bot.space.refresh_members())
    asyncio.run(starboard.bot.space.refresh_channels())
    return client


def frame(kind, **fields):
    handle_frame(starboard.bot, {"type": kind, **fields})


def created(msg_id="m1", content="hello world", channel_id="c1", author_id="u1", **extra):
    """A message posted: the server can be asked for it from now on, and the bot hears its frame."""
    message = {"id": msg_id, "author_id": author_id, "channel_id": channel_id, "content": content, "seq": 1, **extra}
    starboard.bot.client.respond("GET", f"/channels/{channel_id}/messages/{msg_id}", message)
    frame("message.created", channel_id=channel_id, message=message)


def gone(client, msg_id="m1", channel_id="c1"):
    client.respond("GET", f"/channels/{channel_id}/messages/{msg_id}", ApiError(404, {"error": "message not found"}))


def react(count, msg_id="m1", channel_id="c1", emoji=STAR):
    frame("reactions.changed", channel_id=channel_id, message_id=msg_id, reactions=[{"emoji": emoji, "count": count}])


def db(sql, *args):
    async def run():
        return await starboard.bot.store.run(lambda conn: conn.execute(sql, args).fetchall())

    return asyncio.run(run())


def test_below_threshold_posts_nothing():
    client = setup()
    created()
    react(2)
    assert client.sent == []


def test_a_highlight_names_the_member_it_quotes_so_their_blockers_do_not_see_it():
    client = setup()
    created(content="a good one")
    react(3)
    assert client.sent[0]["repost_of_author_id"] == "u1"


def test_reaching_threshold_posts_a_highlight_with_a_link():
    client = setup()
    created(content="a good one")
    react(3)
    assert len(client.sent) == 1
    sent = client.sent[0]
    assert sent["channel_id"] == "hl"
    assert "> a good one" in sent["content"]
    assert "Nick in #general" in sent["content"]
    assert APP_LINK in sent["content"]
    assert sent["content"].startswith(f"{STAR} 3")


def test_never_posted_twice():
    client = setup()
    created()
    react(3)
    react(3)
    react(3)
    assert len(client.sent) == 1
    assert len(db("SELECT * FROM starred")) == 1


def test_a_racing_pair_of_events_posts_once():
    client = setup()
    created()

    async def both():
        event = ReactionsChanged({"channel_id": "c1", "message_id": "m1", "reactions": [{"emoji": STAR, "count": 3}]})
        await asyncio.gather(starboard.on_reactions_changed(event), starboard.on_reactions_changed(event))

    asyncio.run(both())
    assert len(client.sent) == 1


def test_count_change_edits_the_highlight():
    client = setup()
    created()
    react(3)
    hl_id = client.sent[0]["id"]
    client.respond("PATCH", f"/channels/hl/messages/{hl_id}", {})
    react(5)
    patches = [c for c in client.calls if c[0] == "PATCH"]
    assert len(patches) == 1
    assert patches[0][2]["content"].startswith(f"{STAR} 5")
    assert len(client.sent) == 1


def test_only_the_configured_emoji_counts():
    client = setup()
    created()
    react(9, emoji="\U0001f44d")
    assert client.sent == []


def test_variation_selector_still_matches():
    client = setup()
    created()
    react(3, emoji=STAR + "\ufe0f")
    assert len(client.sent) == 1


def reads(client):
    return [c[1] for c in client.calls if c[0] == "GET" and "/messages/" in c[1]]


def test_a_message_is_read_only_once_it_reaches_the_threshold():
    client = setup()
    created()
    react(2)
    assert reads(client) == []
    react(3)
    assert reads(client) == ["/channels/c1/messages/m1"]


def test_an_unseen_message_is_fetched_by_id_and_mirrored():
    client = setup()
    client.respond("GET", "/channels/c1/messages/late", {"id": "late", "author_id": "u1", "content": "from before", "attachments": []})
    react(4, msg_id="late")
    assert [c[1] for c in client.calls if c[0] == "GET" and "/messages/" in c[1]] == ["/channels/c1/messages/late"]
    assert len(client.sent) == 1
    assert "> from before" in client.sent[0]["content"]
    assert len(db("SELECT * FROM starred")) == 1


def test_an_unseen_message_that_cannot_be_fetched_is_skipped():
    client = setup()
    client.respond("GET", "/channels/c1/messages/gone", ApiError(404, {"error": "message not found"}))
    react(4, msg_id="gone")
    assert client.sent == []
    assert db("SELECT * FROM starred") == []


def test_a_restricted_origin_is_not_mirrored_into_a_public_starboard():
    client = setup()
    created(channel_id="priv")
    react(5, channel_id="priv")
    assert client.sent == []
    assert db("SELECT * FROM starred") == []


def test_a_restricted_origin_is_mirrored_into_a_restricted_starboard():
    client = setup()
    starboard.bot.space.channels["hl"].restricted = True
    created(channel_id="priv")
    react(5, channel_id="priv")
    assert len(client.sent) == 1


def test_an_origin_of_unknown_visibility_fails_closed():
    client = setup()
    starboard.bot.space.channels["c1"].restricted = None
    created()
    react(3)
    assert client.sent == []


def test_a_bot_message_is_never_mirrored():
    client = setup()
    created(author_id="b1")
    react(9)
    assert client.sent == []
    assert db("SELECT * FROM starred") == []


def test_a_webhook_message_is_never_mirrored():
    client = setup()
    created(author_id="w1")
    react(9)
    assert client.sent == []


def test_original_edit_updates_the_highlight():
    client = setup()
    created(content="before")
    react(3)
    hl_id = client.sent[0]["id"]
    client.respond("PATCH", f"/channels/hl/messages/{hl_id}", {})
    frame("message.edited", channel_id="c1", seq=2, message={"id": "m1", "content": "after"})
    patch = [c for c in client.calls if c[0] == "PATCH"][-1]
    assert "> after" in patch[2]["content"]


def test_original_delete_removes_the_highlight():
    client = setup()
    created()
    react(3)
    hl_id = client.sent[0]["id"]
    client.respond("DELETE", f"/channels/hl/messages/{hl_id}", None)
    frame("message.deleted", channel_id="c1", message_id="m1")
    assert [c for c in client.calls if c[0] == "DELETE"]
    assert db("SELECT * FROM starred") == []


def test_an_account_deletion_takes_down_its_highlights():
    client = setup()
    created()
    react(3)
    hl_id = client.sent[0]["id"]
    client.respond("DELETE", f"/channels/hl/messages/{hl_id}", None)
    frame("member.removed", user_id="u1")
    assert db("SELECT message_id FROM starred") == [("m1",)], "a removal can be undone, so it keeps the rows"
    frame("member.removed", user_id="u1", deleted=True)
    assert ("DELETE", f"/channels/hl/messages/{hl_id}", None, None) in client.calls
    assert db("SELECT * FROM starred") == []


def test_the_highlight_channel_is_never_a_source():
    client = setup()
    starboard.bot.channels = {"c1", "hl"}
    created(channel_id="hl")
    react(9, channel_id="hl")
    assert client.sent == []
    assert db("SELECT * FROM starred") == []


def test_attachments_ride_along_by_id():
    client = setup()
    created(content="", attachments=[{"id": "a"}, {"id": "b"}])
    react(3)
    assert client.sent[0]["attachment_ids"] == ["a", "b"]
    assert "attachment" not in client.sent[0]["content"]


def test_a_fetched_message_carries_its_attachments_too():
    client = setup()
    client.respond("GET", "/channels/c1/messages/late", {"id": "late", "author_id": "u1", "content": "", "attachments": [{"id": "z"}]})
    react(3, msg_id="late")
    assert client.sent[0]["attachment_ids"] == ["z"]


def test_a_rejected_attachment_send_falls_back_to_text():
    client = setup()
    created(content="pic", attachments=[{"id": "a"}])
    real_call = client.call
    calls = []

    async def call(method, path, body=None, **kw):
        if method == "POST" and body and body.get("attachment_ids"):
            calls.append(body)
            raise ApiError(403, {"error": "missing ATTACH_FILES"})
        return await real_call(method, path, body, **kw)

    client.call = call
    react(3)
    assert len(calls) == 1
    assert len(client.sent) == 1
    assert "attachment_ids" not in client.sent[0]
    assert client.sent[0]["repost_of_author_id"] == "u1"


def test_an_old_row_without_ids_still_notes_its_attachments():
    body = starboard.render_highlight("m1", "c1", "u1", "hi", 2, "", 3)
    assert "(+2 attachments not shown)" in body


APP_LINK = "slimm://message?server=https%3A%2F%2Fslim.example&channel=c1&id=m1"


def test_the_link_is_the_apps_own_link_to_the_message():
    client = setup()
    created()
    react(3)
    assert APP_LINK in client.sent[0]["content"]


def test_a_link_template_replaces_the_app_link():
    client = setup()
    saved, starboard.LINK_TEMPLATE = starboard.LINK_TEMPLATE, "https://web.example/#/channels/{channel_id}/m/{message_id}"
    try:
        created()
        react(3)
    finally:
        starboard.LINK_TEMPLATE = saved
    assert "https://web.example/#/channels/c1/m/m1" in client.sent[0]["content"]


def test_an_existing_database_gains_the_attachment_ids_column():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE seen (message_id TEXT PRIMARY KEY, channel_id TEXT, author_id TEXT, content TEXT, attachments INTEGER, seen_at INTEGER)")
    conn.execute("CREATE TABLE starred (message_id TEXT PRIMARY KEY, channel_id TEXT, author_id TEXT, content TEXT, attachments INTEGER, highlight_id TEXT, count INTEGER, starred_at INTEGER)")
    starboard.init_db(conn)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(starred)")}
    assert {"attachment_ids", "edited_at", "digest_id", "digest_line"} <= columns


def test_highlight_id_is_stable_for_idempotent_retries():
    first, again = starboard.highlight_id("m1"), starboard.highlight_id("m1")
    assert first == again
    assert starboard.highlight_id("m1") != starboard.highlight_id("m2")


def test_digest_first_run_only_starts_the_clock():
    client = setup()
    asyncio.run(starboard.post_digest_if_due(1000))
    assert client.sent == []
    assert db("SELECT value FROM meta WHERE key = 'last_digest'") == [("1000",)]


def test_digest_posts_top_highlights_once_due():
    client = setup()
    created("m1", "first")
    created("m2", "second")
    react(3, "m1")
    react(7, "m2")
    client.sent.clear()
    asyncio.run(starboard.bot.store.run(starboard.meta_set, "last_digest", int(time.time()) - 8 * 86400))
    asyncio.run(starboard.post_digest_if_due(int(time.time())))
    assert len(client.sent) == 1
    body = client.sent[0]["content"]
    assert body.index("second") < body.index("first")


def test_digest_not_due_before_the_interval():
    client = setup()
    created()
    react(3)
    client.sent.clear()
    asyncio.run(starboard.bot.store.run(starboard.meta_set, "last_digest", int(time.time()) - 86400))
    asyncio.run(starboard.post_digest_if_due(int(time.time())))
    assert client.sent == []


def test_digest_with_nothing_starred_posts_nothing_and_resets_the_clock():
    client = setup()
    asyncio.run(starboard.bot.store.run(starboard.meta_set, "last_digest", 0))
    asyncio.run(starboard.post_digest_if_due(10 * 86400))
    assert client.sent == []
    assert db("SELECT value FROM meta WHERE key = 'last_digest'") == [(str(10 * 86400),)]


def quotes_due(client):
    """Two highlights, the digest now due; returns what the digest posts."""
    created("m1", "first words")
    created("m2", "second words")
    react(7, "m1")
    react(3, "m2")
    client.sent.clear()
    asyncio.run(starboard.bot.store.run(starboard.meta_set, "last_digest", int(time.time()) - 8 * 86400))
    asyncio.run(starboard.post_digest_if_due(int(time.time())))
    return client.sent


def serve_digest(client, sent):
    """The server's copy of the digest, which an edit changes."""
    path = f"/channels/hl/messages/{sent['id']}"
    client.respond("GET", path, {"id": sent["id"], "content": sent["content"]})
    real_call = client.call

    async def call(method, target, body=None, **kw):
        if (method, target) == ("PATCH", path):
            client.respond("GET", path, {"id": sent["id"], "content": body["content"]})
            client.respond("PATCH", path, {})
        return await real_call(method, target, body, **kw)

    client.call = call


def digest_edits(client, sent):
    return [c[2]["content"] for c in client.calls if c[:2] == ("PATCH", f"/channels/hl/messages/{sent['id']}")]


def test_a_message_deleted_before_the_digest_is_not_quoted():
    client = setup()
    created("m1", "first words")
    created("m2", "second words")
    react(7, "m1")
    react(3, "m2")
    gone(client, "m1")
    client.sent.clear()
    asyncio.run(starboard.bot.store.run(starboard.meta_set, "last_digest", int(time.time()) - 8 * 86400))
    asyncio.run(starboard.post_digest_if_due(int(time.time())))
    [digest] = client.sent
    assert "second words" in digest["content"] and "first words" not in digest["content"]


def test_a_message_deleted_after_the_digest_is_struck_from_it():
    client = setup()
    [digest] = quotes_due(client)
    serve_digest(client, digest)
    client.respond("DELETE", f"/channels/hl/messages/{starboard.highlight_id('m1')}", None)
    frame("message.deleted", channel_id="c1", message_id="m1")
    [text] = digest_edits(client, digest)
    assert "first words" not in text and "1. (removed)" in text and "second words" in text


def test_a_deleted_account_is_struck_from_the_digest():
    client = setup()
    [digest] = quotes_due(client)
    serve_digest(client, digest)
    for message_id in ("m1", "m2"):
        client.respond("DELETE", f"/channels/hl/messages/{starboard.highlight_id(message_id)}", None)
    frame("member.removed", user_id="u1", deleted=True)
    assert "Nick" not in digest_edits(client, digest)[-1]


def old_database(path):
    """The tables and rows an earlier version left behind."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE seen (message_id TEXT PRIMARY KEY, channel_id TEXT NOT NULL, author_id TEXT NOT NULL, content TEXT NOT NULL, attachments INTEGER NOT NULL DEFAULT 0, seen_at INTEGER NOT NULL)")
    conn.execute("CREATE TABLE starred (message_id TEXT PRIMARY KEY, channel_id TEXT NOT NULL, author_id TEXT NOT NULL, content TEXT NOT NULL, attachments INTEGER NOT NULL DEFAULT 0, highlight_id TEXT NOT NULL, count INTEGER NOT NULL, starred_at INTEGER NOT NULL)")
    conn.execute("INSERT INTO seen VALUES ('m9', 'c1', 'u1', 'kept-only-in-the-cache', 0, 1)")
    conn.execute("INSERT INTO starred VALUES ('m8', 'c1', 'u1', 'kept-with-the-highlight', 0, 'h8', 3, 1)")
    conn.commit()
    conn.close()


def bytes_on_disk(path):
    return b"".join(open(name, "rb").read() for name in (path, path + "-wal") if os.path.exists(name))


def test_text_an_earlier_version_stored_is_gone_from_the_file_and_highlights_still_work():
    client = setup()
    path = os.path.join(tempfile.mkdtemp(), "starboard.db")
    old_database(path)
    starboard.bot.store = Store(path, migrate=starboard.init_db)
    asyncio.run(starboard.bot.store.open())
    assert b"kept-only" not in bytes_on_disk(path) and b"kept-with" not in bytes_on_disk(path)
    assert db("SELECT message_id, content FROM starred") == [("m8", "")]
    created(content="fresh words")
    react(3)
    assert len(client.sent) == 1
    assert db("SELECT content FROM starred WHERE message_id = 'm1'") == [("",)]
    assert b"fresh words" not in bytes_on_disk(path)


def run_maintenance_briefly():
    saved = starboard.MAINTENANCE_SECONDS
    starboard.MAINTENANCE_SECONDS = 0.02
    starboard.bot._fatal_error = None
    starboard.bot._main_task = None

    async def go():
        task = starboard.bot.background(starboard.bot.periodic("starboard-maintenance"), name="starboard-maintenance")
        await asyncio.sleep(0.3)
        died = task.done()
        task.cancel()
        return died

    try:
        return asyncio.run(go())
    finally:
        starboard.MAINTENANCE_SECONDS = saved


def arm_a_due_digest(client, failure):
    created("m1", "first")
    react(3, "m1")
    asyncio.run(starboard.bot.store.run(starboard.meta_set, "last_digest", int(time.time()) - 8 * 86400))
    client.respond("POST", "/channels/hl/messages", failure)


def test_maintenance_survives_a_digest_send_that_fails():
    client = setup()
    arm_a_due_digest(client, ApiError(403, {"error": "forbidden"}))
    died = run_maintenance_briefly()
    assert not died and starboard.bot._fatal_error is None, f"maintenance died: {starboard.bot._fatal_error!r}"
    assert db("SELECT value FROM meta WHERE key = 'last_digest'") != [], "a failed digest must stay due, not be marked sent"
    assert int(db("SELECT value FROM meta WHERE key = 'last_digest'")[0][0]) < time.time() - 7 * 86400


def test_maintenance_still_stops_on_a_revoked_token():
    client = setup()
    arm_a_due_digest(client, ApiError(401, {"error": "unauthorized"}))
    died = run_maintenance_briefly()
    assert died and is_token_revoked(starboard.bot._fatal_error)


if __name__ == "__main__":
    run_module_tests(globals())
