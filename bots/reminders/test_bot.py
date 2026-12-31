#!/usr/bin/env python3
"""Command-layer tests against FakeAsyncClient; run directly: python3 test_bot.py."""

import asyncio
import time

import bot as reminders
from slimbots import ApiError, Permissions, Store
from slimbots.http import is_token_revoked
from slimbots.testing import FakeAsyncClient, feed_frame, human, run_module_tests, wire_bot

MEMBERS = [human("u1", "nick", "Nick", role_ids=[])]


def message(content, msg_id="m1"):
    return {"id": msg_id, "author_id": "u1", "channel_id": "c1", "content": content}


def setup():
    reminders.bot.store = Store(":memory:", migrate=reminders.init_db)
    asyncio.run(reminders.bot.store.open())
    reminders.bot.channels = {"c1"}
    reminders._command_limiter._hits.clear()
    reminders._listed.clear()
    client = FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/members", MEMBERS)
    wire_bot(reminders.bot, client, me_id="bot-1")
    asyncio.run(reminders.bot.space.refresh_members())
    return client


def process(client, *messages):
    async def run():
        for msg in messages:
            await reminders.bot.process_message(msg)

    asyncio.run(run())


def test_remind_in_creates_a_reminder_and_acks():
    client = setup()
    process(client, message("!remind in 2h water the plants"))
    assert "will remind you" in client.ephemerals[-1]["content"]
    rows = reminders.pending_for_user(reminders.bot.store.connection, "c1", "u1")
    assert len(rows) == 1
    assert rows[0][2] == "water the plants"


def test_a_reminder_typed_in_another_channel_is_set_and_delivered_in_the_private_chat():
    client = setup()
    client.respond("GET", "/dms", [])
    client.respond("POST", "/dms/u1", {"channel_id": "dm-u1"})
    client.respond("GET", "/members/u1/permissions?channel_id=c1", {"user_id": "u1", "permissions": 6, "channel_id": "c1"})
    client.respond("GET", "/channels/c9/thread-parent", {"parent_channel_id": None})

    async def run():
        await reminders.bot.places.command_elsewhere({**message("!remind in 2h tea"), "channel_id": "c9"}, "c9")
        due = reminders.bot.store.connection.execute(
            "SELECT id, channel_id, request_message_id, text, due_at, recur_kind, recur_interval_seconds, "
            "recur_weekday, recur_hour, recur_minute, recur_tz FROM reminders").fetchone()
        await reminders.deliver_reminder(tuple(due))

    asyncio.run(run())
    assert [(m["channel_id"], m.get("reply_to_id")) for m in client.sent] == [("dm-u1", None), ("dm-u1", None)]


def test_remind_in_bad_duration_is_refused_without_creating_one():
    client = setup()
    process(client, message("!remind in banana water the plants"))
    assert "duration" in client.ephemerals[-1]["content"]
    assert reminders.pending_for_user(reminders.bot.store.connection, "c1", "u1") == []


def test_remind_at_creates_a_reminder():
    client = setup()
    process(client, message("!remind at 09:00 standup"))
    assert "will remind you" in client.ephemerals[-1]["content"]


def test_remind_at_bad_time_is_refused():
    client = setup()
    process(client, message("!remind at 25:99 standup"))
    assert "time" in client.ephemerals[-1]["content"]
    assert reminders.pending_for_user(reminders.bot.store.connection, "c1", "u1") == []


def test_remind_every_weekday_recurs():
    client = setup()
    process(client, message("!remind every monday at 09:00 standup"))
    assert "every monday at 09:00" in client.ephemerals[-1]["content"]


def test_remind_every_reads_the_clock_across_a_newline_or_a_double_space():
    client = setup()
    process(client, message("!remind every monday at  09:30\nstand-up\n\nbring notes"))
    assert "every monday at 09:30" in client.ephemerals[-1]["content"]
    process(client, message("!remind every friday at\n17:00 water the plants", "m2"))
    assert "every friday at 17:00" in client.ephemerals[-1]["content"]
    texts = sorted(row[2] for row in reminders.pending_for_user(reminders.bot.store.connection, "c1", "u1"))
    assert texts == ["stand-up\n\nbring notes", "water the plants"]


def test_remind_every_weekday_defaults_to_the_default_hour():
    client = setup()
    process(client, message("!remind every monday standup"))
    assert f"every monday at {reminders.DEFAULT_RECUR_HOUR:02d}:00" in client.ephemerals[-1]["content"]


def test_remind_every_interval_below_the_floor_is_refused():
    client = setup()
    process(client, message("!remind every 10s spam"))
    assert "at least" in client.ephemerals[-1]["content"]


def test_remind_every_at_clock_on_a_plain_interval_is_refused():
    client = setup()
    process(client, message("!remind every 1d at 09:00 spam"))
    assert "only makes sense with a weekday" in client.ephemerals[-1]["content"]
    assert reminders.pending_for_user(reminders.bot.store.connection, "c1", "u1") == []


def test_remind_every_unrecognised_spec_is_refused():
    client = setup()
    process(client, message("!remind every someday spam"))
    assert "not a duration or weekday" in client.ephemerals[-1]["content"]


def test_remind_bare_shows_the_usage_hint():
    client = setup()
    process(client, message("!remind"))
    assert "try `!remind" in client.ephemerals[-1]["content"]


class prefixed:
    """Runs a block with the bot answering to `?`, the way `SLIMM_PREFIX` would set it."""

    def __enter__(self):
        self.original, reminders.bot.prefix = reminders.bot.prefix, "?"

    def __exit__(self, *_exc):
        reminders.bot.prefix = self.original


def test_usage_hints_name_the_configured_prefix():
    client = setup()
    with prefixed():
        process(client, message("?remind"), message("?reminders nonsense", "m2"))
    assert "try `?remind in 2h" in client.ephemerals[-2]["content"]
    assert "try `?reminders`" in client.ephemerals[-1]["content"]


def test_reminders_lists_pending():
    client = setup()
    process(client, message("!remind in 1h water the plants", "m1"))
    process(client, message("!reminders", "m2"))
    assert "water the plants" in client.ephemerals[-1]["content"]


def test_reminders_cancel_removes_it():
    client = setup()
    process(client, message("!remind in 1h water the plants", "m1"))
    process(client, message("!reminders cancel 1", "m2"))
    assert "cancelled reminder 1" in client.ephemerals[-1]["content"]
    assert reminders.pending_for_user(reminders.bot.store.connection, "c1", "u1") == []


def test_reminders_cancel_out_of_range_says_so():
    client = setup()
    process(client, message("!reminders cancel 5"))
    assert "no reminder 5" in client.ephemerals[-1]["content"]


def test_reminders_edit_changes_the_text():
    client = setup()
    process(client, message("!remind in 1h old text", "m1"))
    process(client, message("!reminders edit 1 new text", "m2"))
    assert "updated reminder 1" in client.ephemerals[-1]["content"]
    rows = reminders.pending_for_user(reminders.bot.store.connection, "c1", "u1")
    assert rows[0][2] == "new text"


def test_reminders_snooze_pushes_the_due_time():
    client = setup()
    process(client, message("!remind in 1h water the plants", "m1"))
    before = reminders.pending_for_user(reminders.bot.store.connection, "c1", "u1")[0][1]
    process(client, message("!reminders snooze 1 30m", "m2"))
    after = reminders.pending_for_user(reminders.bot.store.connection, "c1", "u1")[0][1]
    assert after == before + 1800


def test_reminders_unrecognised_subcommand_shows_the_usage_hint():
    client = setup()
    process(client, message("!reminders bogus"))
    assert "try `!reminders`" in client.ephemerals[-1]["content"]


def test_timezone_set_and_show():
    client = setup()
    process(client, message("!timezone America/New_York", "m1"))
    assert "timezone set" in client.ephemerals[-1]["content"]
    process(client, message("!timezone", "m2"))
    assert "America/New_York" in client.ephemerals[-1]["content"]


def test_timezone_rejects_an_unknown_name():
    client = setup()
    process(client, message("!timezone Mars/Nowhere"))
    assert "isn't a timezone" in client.ephemerals[-1]["content"]


def test_timezone_rejects_names_the_zoneinfo_loader_raises_other_errors_for():
    for name in ("../etc/passwd", "a" * 300, "America"):
        assert not reminders.recurrence.is_valid_timezone(name)
    assert reminders.recurrence.is_valid_timezone("America/New_York")


def test_pending_cap_refuses_a_new_reminder():
    client = setup()
    for i in range(reminders.MAX_PENDING_PER_USER):
        reminders.add_reminder(reminders.bot.store.connection, f"r{i}", "c1", "u1", "m0", int(time.time()) + 3600, "x")
    process(client, message("!remind in 1h one more"))
    assert "cancel one first" in client.ephemerals[-1]["content"]


def test_due_reminder_is_delivered_with_a_backtick_wrapped_and_embed():
    client = setup()
    reminders.add_reminder(reminders.bot.store.connection, "r1", "c1", "u1", "m1", int(time.time()) - 1, "check the oven")

    async def run_one_pass():
        due = reminders.due_reminders(reminders.bot.store.connection, int(time.time()))
        for row in due:
            (reminder_id, channel_id, request_message_id, text, due_at,
             recur_kind, interval_seconds, weekday, hour, minute, tz_name) = row
            embed_text = f"reminder: {reminders.render_reminder_text(text)}"
            await reminders.bot.client.send(channel_id, embed_text, message_id=reminders.firing_id(reminder_id, due_at), reply_to_id=request_message_id)
            reminders.mark_sent(reminders.bot.store.connection, reminder_id)

    asyncio.run(run_one_pass())
    assert client.sent[-1]["content"] == "reminder: `check the oven`"
    assert reminders.due_reminders(reminders.bot.store.connection, int(time.time())) == []


def test_another_bot_is_ignored_by_default():
    client = setup()
    client.respond(
        "GET", "/members",
        MEMBERS + [{"id": "bot-2", "username": "otherbot", "display_name": "OtherBot", "is_bot": True, "is_webhook": False, "role_ids": []}],
    )
    asyncio.run(reminders.bot.space.refresh_members())
    process(client, {"id": "m1", "author_id": "bot-2", "channel_id": "c1", "content": "!remind in 1h daily"})
    assert client.sent == []


def test_on_ready_starts_both_loops_as_supervised_background_tasks():
    setup()
    reminders.bot._periodic_started.clear()

    async def run():
        await reminders.bot._dispatch_event("on_ready")
        assert len(reminders.bot._background_tasks) == 2
        for task in list(reminders.bot._background_tasks):
            task.cancel()
        for task in list(reminders.bot._background_tasks):
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(run())


def run_due_checker_briefly():
    reminders.DUE_CHECK_SECONDS = 0.01
    reminders.bot._fatal_error = None
    reminders.bot._main_task = None

    async def run():
        task = reminders.bot.background(reminders.bot.periodic("reminders-due-checker"), name="due")
        await asyncio.sleep(0.3)
        died = task.done()
        task.cancel()
        return died

    return asyncio.run(run())


def test_due_checker_survives_a_reminder_whose_channel_is_gone_and_still_delivers_the_rest():
    client = setup()
    conn = reminders.bot.store.connection
    reminders.add_reminder(conn, "gone", "c-deleted", "u1", "m0", int(time.time()) - 1, "lost channel")
    reminders.add_reminder(conn, "ok", "c1", "u1", "m0", int(time.time()) - 1, "fine one")
    client.respond("POST", "/channels/c-deleted/messages", ApiError(404, {"error": "channel not found"}))
    died = run_due_checker_briefly()
    assert not died and reminders.bot._fatal_error is None, f"due_checker died: {reminders.bot._fatal_error!r}"
    assert any(s["channel_id"] == "c1" and "fine one" in s["content"] for s in client.sent)
    assert reminders.due_reminders(conn, int(time.time())) == [], "the undeliverable row is still due, so a restart hits it again"


def test_a_weekly_reminder_that_missed_several_weeks_is_delivered_once():
    client = setup()
    conn = reminders.bot.store.connection
    now = int(time.time())
    due = reminders.recurrence.next_weekly(now - 21 * 86400, 0, 9, 0, "UTC")
    reminders.add_reminder(
        conn, "w", "c1", "u1", "m0", due, "weekly thing", recur={"kind": "weekly", "weekday": 0, "hour": 9, "minute": 0, "tz": "UTC"},
    )
    run_due_checker_briefly()
    sent = [s for s in client.sent if s["content"].startswith("reminder:")]
    assert len(sent) == 1, f"{len(sent)} messages for one missed schedule"
    assert reminders.due_reminders(conn, now) == []


def test_a_number_from_the_listing_still_means_the_reminder_it_showed():
    client = setup()
    now = int(time.time())
    conn = reminders.bot.store.connection
    for rid, due, text in (("a", now + 10, "A soon"), ("b", now + 3600, "B"), ("c", now + 7200, "C")):
        reminders.add_reminder(conn, rid, "c1", "u1", "m0", due, text)
    process(client, message("!reminders", "m1"))
    assert client.ephemerals[-1]["content"].splitlines()[1].endswith("- B")
    reminders.mark_sent(conn, "a")
    process(client, message("!reminders cancel 2", "m2"))
    assert [row[2] for row in reminders.pending_for_user(conn, "c1", "u1")] == ["C"], "cancelled the wrong reminder"


def test_a_listed_number_whose_reminder_already_fired_is_refused_not_redirected():
    client = setup()
    now = int(time.time())
    conn = reminders.bot.store.connection
    for rid, due, text in (("a", now + 10, "A soon"), ("b", now + 3600, "B")):
        reminders.add_reminder(conn, rid, "c1", "u1", "m0", due, text)
    process(client, message("!reminders", "m1"))
    reminders.mark_sent(conn, "a")
    process(client, message("!reminders cancel 1", "m2"))
    assert client.ephemerals[-1]["content"] == "no reminder 1"
    assert [row[2] for row in reminders.pending_for_user(conn, "c1", "u1")] == ["B"]


def test_due_checker_keeps_a_reminder_it_could_not_send_for_a_transient_reason():
    client = setup()
    conn = reminders.bot.store.connection
    reminders.add_reminder(conn, "flaky", "c1", "u1", "m0", int(time.time()) - 1, "later")
    client.respond("POST", "/channels/c1/messages", ApiError(500, {"error": "boom"}))
    died = run_due_checker_briefly()
    assert not died and reminders.bot._fatal_error is None, f"due_checker died: {reminders.bot._fatal_error!r}"
    assert [row[0] for row in reminders.due_reminders(conn, int(time.time()))] == ["flaky"]


def test_due_checker_closes_a_reminder_the_server_refuses_instead_of_retrying_it_for_ever():
    client = setup()
    conn = reminders.bot.store.connection
    reminders.add_reminder(conn, "bad", "c1", "u1", "m0", int(time.time()) - 1, "rejected")
    client.respond("POST", "/channels/c1/messages", ApiError(400, {"error": "content rejected"}))
    died = run_due_checker_briefly()
    assert not died and reminders.bot._fatal_error is None, f"due_checker died: {reminders.bot._fatal_error!r}"
    assert reminders.due_reminders(conn, int(time.time())) == [], "a refused row stays due and is resent every pass"


def test_due_checker_keeps_a_reminder_that_was_rate_limited():
    client = setup()
    conn = reminders.bot.store.connection
    reminders.add_reminder(conn, "busy", "c1", "u1", "m0", int(time.time()) - 1, "later")
    client.respond("POST", "/channels/c1/messages", ApiError(429, {"error": "slow down"}))
    died = run_due_checker_briefly()
    assert not died and reminders.bot._fatal_error is None, f"due_checker died: {reminders.bot._fatal_error!r}"
    assert [row[0] for row in reminders.due_reminders(conn, int(time.time()))] == ["busy"]


def test_a_reminder_due_during_a_proxys_bodiless_404_is_delivered_after_recovery():
    client = setup()
    conn = reminders.bot.store.connection
    reminders.add_reminder(conn, "r", "c1", "u1", "m0", int(time.time()) - 1, "later")
    client.respond("POST", "/channels/c1/messages", ApiError(404, "404 page not found"))
    died = run_due_checker_briefly()
    assert not died and reminders.bot._fatal_error is None
    assert [row[0] for row in reminders.due_reminders(conn, int(time.time()))] == ["r"], "a proxy's 404 closed the reminder"


def test_a_reminder_due_during_a_bodiless_502_is_kept():
    client = setup()
    conn = reminders.bot.store.connection
    reminders.add_reminder(conn, "r", "c1", "u1", "m0", int(time.time()) - 1, "later")
    client.respond("POST", "/channels/c1/messages", ApiError(502, "bad gateway"))
    run_due_checker_briefly()
    assert [row[0] for row in reminders.due_reminders(conn, int(time.time()))] == ["r"]


def test_a_network_failure_leaves_the_rest_of_the_due_reminders_to_be_delivered():
    client = setup()
    conn = reminders.bot.store.connection
    reminders.add_reminder(conn, "a", "c-down", "u1", "m0", int(time.time()) - 2, "first")
    reminders.add_reminder(conn, "b", "c1", "u1", "m0", int(time.time()) - 1, "second")
    client.respond("POST", "/channels/c-down/messages", ApiError(None, "connection refused"))
    died = run_due_checker_briefly()
    assert not died and reminders.bot._fatal_error is None
    assert any("second" in s["content"] for s in client.sent), "one network failure stopped the pass"
    assert [row[0] for row in reminders.due_reminders(conn, int(time.time()))] == ["a"]


def test_a_refused_recurring_reminder_skips_that_firing_and_stays_open():
    client = setup()
    conn = reminders.bot.store.connection
    due = int(time.time()) - 5
    reminders.add_reminder(
        conn, "iv", "c1", "u1", "m0", due, "standup", recur={"kind": "interval", "interval_seconds": 3600},
    )
    client.respond("POST", "/channels/c1/messages", ApiError(403, {"error": "missing permission"}))
    run_due_checker_briefly()
    row = conn.execute("SELECT sent, due_at FROM reminders WHERE id = 'iv'").fetchone()
    assert row[0] == 0, "a refusal closed the recurring row for good"
    assert row[1] > int(time.time()), "the refused firing was not skipped"


def open_count(user_id):
    return reminders.bot.store.connection.execute(
        "SELECT COUNT(*) FROM reminders WHERE user_id = ? AND sent = 0 AND cancelled = 0", (user_id,),
    ).fetchone()[0]


def every_hour(reminder_id, user_id, channel_id="c1"):
    reminders.add_reminder(
        reminders.bot.store.connection, reminder_id, channel_id, user_id, "m0", int(time.time()) - 5, "spam",
        recur={"kind": "interval", "interval_seconds": 3600},
    )


def delivered(client):
    return [s for s in client.sent if s["content"].startswith("reminder:")]


def test_a_removed_members_reminders_are_cancelled_everywhere():
    setup()
    every_hour("a", "u1")
    every_hour("b", "u1", channel_id="c2")
    every_hour("c", "u2")
    asyncio.run(feed_frame(reminders.bot, {"type": "member.removed", "user_id": "u1"}))
    assert open_count("u1") == 0 and open_count("u2") == 1


def test_a_deleted_accounts_recurring_reminder_is_closed_at_delivery_not_posted():
    client = setup()
    client.respond("GET", "/users/u-gone", ApiError(404, {"error": "no such user"}))
    every_hour("g", "u-gone")
    run_due_checker_briefly()
    assert delivered(client) == [] and open_count("u-gone") == 0


def test_a_timed_out_members_recurring_reminder_skips_its_firing_and_resumes_later():
    client = setup()
    reminders.bot.space.members["u1"].timed_out_until = int(time.time() * 1000) + 3_600_000
    every_hour("t", "u1")
    reminders.add_reminder(reminders.bot.store.connection, "once", "c1", "u1", "m0", int(time.time()) - 5, "one-off")
    run_due_checker_briefly()
    assert delivered(client) == []
    row = reminders.bot.store.connection.execute("SELECT sent, cancelled, due_at FROM reminders WHERE id = 't'").fetchone()
    assert row[0] == 0 and row[1] == 0 and row[2] > int(time.time()), "the recurring row stays open for after the timeout"
    assert open_count("u1") == 1, "the one-off is closed unposted"


def moderator_says(client, text, permissions):
    member = reminders.bot.space._make_member({**human("u-mod", "mod", "Mod"), "role_ids": []})
    member._base_permissions = permissions
    reminders.bot.space.members["u-mod"] = member
    process(client, {"id": "m9", "author_id": "u-mod", "channel_id": "c1", "content": text})
    return client.ephemerals[-1]["content"]


def test_a_moderator_can_clear_a_members_reminders_and_nobody_else_can():
    client = setup()
    every_hour("a", "u1")
    every_hour("b", "u1", channel_id="c2")
    assert "Manage Messages" in moderator_says(client, "!reminders clear @nick", 0)
    assert open_count("u1") == 2
    assert "cleared 2" in moderator_says(client, "!reminders clear @nick", Permissions.MANAGE_MESSAGES)
    assert open_count("u1") == 0


def test_due_checker_still_stops_on_a_revoked_token():
    client = setup()
    conn = reminders.bot.store.connection
    reminders.add_reminder(conn, "r", "c1", "u1", "m0", int(time.time()) - 1, "x")
    client.respond("POST", "/channels/c1/messages", ApiError(401, {"error": "unauthorized"}))
    died = run_due_checker_briefly()
    assert died and is_token_revoked(reminders.bot._fatal_error)


def test_a_full_list_of_long_reminders_still_fits_in_one_message():
    client = setup()
    conn = reminders.bot.store.connection
    weekly = {"kind": "weekly", "weekday": 2, "hour": 9, "minute": 0, "tz": "America/Argentina/Buenos_Aires"}
    for n in range(reminders.MAX_PENDING_PER_USER):
        reminders.add_reminder(conn, f"r{n}", "c1", "u1", "m0", int(time.time()) + 3600 + n, "word\n" * 100, recur=weekly)
    process(client, message("!reminders"))
    reply = client.ephemerals[-1]["content"]
    assert len(reply) <= 4000 and len(reply.splitlines()) == reminders.MAX_PENDING_PER_USER and "25. " in reply


def test_a_deleted_accounts_reminders_and_timezone_are_removed():
    setup()
    every_hour("a", "u1")
    every_hour("c", "u2")
    reminders.set_timezone(reminders.bot.store.connection, "u1", "Europe/Berlin")
    asyncio.run(feed_frame(reminders.bot, {"type": "member.removed", "user_id": "u1", "deleted": True}))
    conn = reminders.bot.store.connection
    assert [r[0] for r in conn.execute("SELECT id FROM reminders")] == ["c"]
    assert conn.execute("SELECT COUNT(*) FROM user_prefs").fetchone()[0] == 0


def test_a_deleted_channels_reminders_are_cancelled():
    setup()
    every_hour("a", "u1")
    every_hour("b", "u1", channel_id="c2")
    asyncio.run(feed_frame(reminders.bot, {"type": "channel.deleted", "channel_id": "c2"}))
    assert open_count("u1") == 1


if __name__ == "__main__":
    run_module_tests(globals())
