#!/usr/bin/env python3
"""Command-and-event tests against FakeAsyncClient; run directly: python3 test_bot.py."""

import asyncio

import bot as board
from slimbots import Store
from slimbots import Canvas
from slimbots.models import Channel
from slimbots.permissions import Permissions
from slimbots.http import ApiError
from slimbots.testing import FakeAsyncClient, human, run_module_tests, wire_bot

MEMBERS = [human("u1", "nick", "Nick", role_ids=[])]
VOICE_ROOM = {"id": "c1", "name": "voice-room", "kind": "voice"}
BOARD_TEXT = {"id": "c-text", "name": "board", "kind": "text", "restricted": False}


def message(content, msg_id="m1"):
    return {"id": msg_id, "author_id": "u1", "channel_id": "c1", "content": content}


def frame(content, msg_id="m1"):
    """A full message.created envelope - needed for anything going through ctx.confirm's on_raw_message wait."""
    return {"type": "message.created", "channel_id": "c1", "message": message(content, msg_id)}


def setup():
    board.bot.store = Store(":memory:", migrate=board.init_db)
    asyncio.run(board.bot.store.open())
    board.bot.channels = {"c1"}
    board._names.clear()
    board.board_lock = asyncio.Lock()
    client = FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/members", MEMBERS)
    wire_bot(board.bot, client, me_id="bot-1")
    board.canvas = Canvas(client, "c1")
    asyncio.run(board.bot.space.refresh_members())
    board.bot.space.channels = {c.id: c for c in (Channel(VOICE_ROOM), Channel(BOARD_TEXT))}
    grant_on_canvas(client, Permissions.VIEW_CHANNEL | Permissions.USE_CANVAS | Permissions.MANAGE_CANVAS)
    return client


def grant_on_canvas(client, bits, user_id="u1"):
    """What the server answers for `user_id`'s bits in the canvas channel c1."""
    body = {"user_id": user_id, "permissions": bits, "channel_id": "c1"}
    client.respond("GET", f"/members/{user_id}/permissions?channel_id=c1", body)


def process(client, *messages):
    async def run():
        for msg in messages:
            await board.bot.process_message(msg)

    asyncio.run(run())


def test_board_empty_says_so():
    client = setup()
    process(client, message("!board"))
    assert client.sent[-1]["content"] == "the board is empty (drawing on #voice-room)"


def test_add_places_a_note_and_acks():
    client = setup()
    client.respond("POST", "/channels/c1/canvas/objects", {"id": "o1", "seq": 5})
    process(client, message("!board add buy milk"))
    assert "added as #1: buy milk" in client.sent[-1]["content"]
    assert board.active_items(board.bot.store.connection)[0][2] == "buy milk"


def test_name_of_uses_the_roster_and_reads_a_missing_user_as_none():
    client = setup()
    client.respond("GET", "/users/gone", ApiError(404, {"error": "not found"}))
    calls_before = len(client.calls)
    assert asyncio.run(board.name_of("u1")) == "Nick"
    assert len(client.calls) == calls_before
    assert asyncio.run(board.name_of("gone")) is None


def test_name_of_reads_a_failed_lookup_as_none_and_tries_again_next_time():
    client = setup()
    client.respond("GET", "/users/flaky", ApiError(503, "unavailable"))
    assert asyncio.run(board.name_of("flaky")) is None
    client.respond("GET", "/users/flaky", human("flaky", "flaky", "Flaky"))
    assert asyncio.run(board.name_of("flaky")) == "Flaky"


def test_add_refuses_text_past_the_length_cap():
    client = setup()
    process(client, message("!board add " + "x" * (board.MAX_TEXT_LENGTH + 1)))
    assert "max" in client.sent[-1]["content"]
    assert board.active_items(board.bot.store.connection) == []


def test_add_refuses_when_the_board_is_full():
    client = setup()
    for i in range(board.MAX_SLOTS):
        board.bot.store.connection.execute(
            "INSERT INTO items (id, slot, text, seq, active, added_by) VALUES (?, ?, ?, ?, 1, ?)", (f"o{i}", i, "x", i, "u1")
        )
    board.bot.store.connection.commit()
    process(client, message("!board add one more"))
    assert "board is full" in client.sent[-1]["content"]


def test_done_removes_an_item():
    client = setup()
    client.respond("POST", "/channels/c1/canvas/objects", {"id": "o1", "seq": 5})
    client.respond("POST", "/channels/c1/canvas/ops", None)
    process(client, message("!board add buy milk", "m1"))
    process(client, message("!board done 1", "m2"))
    assert "done: buy milk" in client.sent[-1]["content"]
    assert board.active_items(board.bot.store.connection) == []


def test_done_out_of_range_says_so():
    client = setup()
    process(client, message("!board done 5"))
    assert "no item #5" in client.sent[-1]["content"]


def test_move_relocates_an_item():
    client = setup()
    client.respond("POST", "/channels/c1/canvas/objects", {"id": "o1", "seq": 5})
    client.respond("POST", "/channels/c1/canvas/ops", None)
    process(client, message("!board add buy milk", "m1"))
    process(client, message("!board move 1 3", "m2"))
    assert "moved #1 to #3" in client.sent[-1]["content"]
    assert board.active_items(board.bot.store.connection)[0][1] == 2  # 0-indexed slot


def test_move_refuses_a_taken_slot():
    client = setup()
    board.bot.store.connection.execute("INSERT INTO items (id, slot, text, seq, active, added_by) VALUES ('o1', 0, 'a', 1, 1, 'u1')")
    board.bot.store.connection.execute("INSERT INTO items (id, slot, text, seq, active, added_by) VALUES ('o2', 1, 'b', 2, 1, 'u1')")
    board.bot.store.connection.commit()
    process(client, message("!board move 1 2"))
    assert "already taken" in client.sent[-1]["content"]


def test_clear_asks_for_confirmation_and_a_no_reply_cancels():
    """process_message runs as its own task now, so plain sequential _handle_frame calls work here -
    no more manual task-wrapping to dodge the wait_for/confirm deadlock a blocking frame loop used to have."""
    client = setup()
    board.bot.store.connection.execute("INSERT INTO items (id, slot, text, seq, active, added_by) VALUES ('o1', 0, 'a', 1, 1, 'u1')")
    board.bot.store.connection.commit()

    async def run():
        await board.bot._handle_frame(frame("!board clear", "m1"))
        await asyncio.sleep(0.01)
        await board.bot._handle_frame(frame("no", "m2"))
        await asyncio.sleep(0.01)

    asyncio.run(run())
    assert "This removes all 1 item(s)" in client.sent[-2]["content"]
    assert client.sent[-1]["content"] == "cancelled"
    assert len(board.active_items(board.bot.store.connection)) == 1


def test_clear_yes_reply_removes_everything():
    client = setup()
    client.respond("POST", "/channels/c1/canvas/ops", None)
    board.bot.store.connection.execute("INSERT INTO items (id, slot, text, seq, active, added_by) VALUES ('o1', 0, 'a', 1, 1, 'u1')")
    board.bot.store.connection.commit()

    async def run():
        await board.bot._handle_frame(frame("!board clear", "m1"))
        await asyncio.sleep(0.01)
        await board.bot._handle_frame(frame("yes", "m2"))
        await asyncio.sleep(0.01)

    asyncio.run(run())
    assert "cleared 1 item(s)" in client.sent[-1]["content"]
    assert board.active_items(board.bot.store.connection) == []


class prefixed:
    """Runs a block with the bot answering to `?`, the way `SLIMM_PREFIX` would set it."""

    def __enter__(self):
        self.original, board.bot.prefix = board.bot.prefix, "?"

    def __exit__(self, *_exc):
        board.bot.prefix = self.original


def test_board_help_names_the_configured_prefix():
    client = setup()
    with prefixed():
        process(client, message("?board nonsense"))
    assert "`?board add <text>`" in client.sent[-1]["content"]


def test_unrecognised_board_command_shows_help():
    client = setup()
    process(client, message("!board nonsense"))
    assert "commands:" in client.sent[-1]["content"]


def test_canvas_objects_removed_event_deactivates_the_item():
    setup()
    board.bot.store.connection.execute("INSERT INTO items (id, slot, text, seq, active, added_by) VALUES ('o1', 0, 'a', 1, 1, 'u1')")
    board.bot.store.connection.commit()
    asyncio.run(board.on_canvas_objects_removed({"object_ids": ["o1"]}))
    assert board.active_items(board.bot.store.connection) == []


def test_canvas_cleared_event_deactivates_older_items():
    setup()
    board.bot.store.connection.execute("INSERT INTO items (id, slot, text, seq, active, added_by) VALUES ('o1', 0, 'a', 5, 1, 'u1')")
    board.bot.store.connection.execute("INSERT INTO items (id, slot, text, seq, active, added_by) VALUES ('o2', 1, 'b', 20, 1, 'u1')")
    board.bot.store.connection.commit()
    asyncio.run(board.on_canvas_cleared({"before_seq": 10}))
    remaining = [row[0] for row in board.active_items(board.bot.store.connection)]
    assert remaining == ["o2"]


def seed_items(*rows):
    board.bot.store.connection.executemany("INSERT INTO items (id, slot, text, seq, active, added_by) VALUES (?, ?, ?, ?, ?, ?)", rows)
    board.bot.store.connection.commit()


def test_clearing_another_canvas_leaves_this_board_alone():
    setup()
    seed_items(("o1", 0, "a", 5, 1, "u1"))
    asyncio.run(board.on_canvas_cleared({"channel_id": "c-other", "before_seq": 10}))
    asyncio.run(board.on_canvas_objects_removed({"channel_id": "c-other", "object_ids": ["o1"]}))
    assert [row[0] for row in board.active_items(board.bot.store.connection)] == ["o1"]


def test_a_deleted_accounts_name_and_removed_notes_are_not_kept():
    setup()
    seed_items(("o1", 0, "still on the canvas", 1, 1, "u1"), ("o2", 1, "removed", 2, 0, "u1"), ("o3", 2, "other", 3, 0, "u2"))
    board._names["u1"] = "Nick"
    asyncio.run(board.bot._listeners["on_member_deleted"][0]({"user_id": "u1"}))
    rows = board.bot.store.connection.execute("SELECT id, added_by FROM items ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [("o1", None), ("o3", "u2")] and "u1" not in board._names


def test_another_bot_is_ignored_by_default():
    client = setup()
    client.respond(
        "GET", "/members",
        MEMBERS + [{"id": "bot-2", "username": "otherbot", "display_name": "OtherBot", "is_bot": True, "is_webhook": False, "role_ids": []}],
    )
    asyncio.run(board.bot.space.refresh_members())
    process(client, {"id": "m1", "author_id": "bot-2", "channel_id": "c1", "content": "!board add spam"})
    assert client.sent == []


def canvas_note(object_id, slot, author_id, seq):
    return {"id": object_id, "kind": "note", "author_id": author_id, "x": 0.0, "y": slot * 160.0, "seq": seq, "props": {"text": object_id}}


def seed_three_own_notes():
    conn = board.bot.store.connection
    for i in range(3):
        board._insert_item(conn, f"mine{i}", i, f"n{i}", i + 1, "u1")
    return conn


def test_reconcile_keeps_the_notes_it_could_not_see_when_the_read_was_truncated():
    client = setup()
    conn = seed_three_own_notes()
    others = [canvas_note(f"o{i}", 3 + (i % 17), "someone-else", 100 + i) for i in range(25)]
    client.respond("GET", "/channels/c1/canvas/objects", {"objects": others, "has_more": True, "latest_seq": 200})
    asyncio.run(board.reconcile())
    assert {row[0] for row in board.active_items(conn)} == {"mine0", "mine1", "mine2"}


def test_a_truncated_reconcile_still_records_the_notes_it_did_see():
    client = setup()
    conn = board.bot.store.connection
    client.respond("GET", "/channels/c1/canvas/objects", {"objects": [canvas_note("seen", 4, "bot-1", 9)], "has_more": True, "latest_seq": 9})
    asyncio.run(board.reconcile())
    assert {row[0] for row in board.active_items(conn)} == {"seen"}


def test_a_complete_reconcile_still_drops_a_note_that_is_gone():
    client = setup()
    conn = seed_three_own_notes()
    kept = canvas_note("mine1", 1, "bot-1", 2)
    client.respond("GET", "/channels/c1/canvas/objects", {"objects": [kept], "has_more": False, "latest_seq": 9})
    asyncio.run(board.reconcile())
    assert {row[0] for row in board.active_items(conn)} == {"mine1"}


def test_reconcile_asks_the_server_for_its_largest_page():
    client = setup()
    client.respond("GET", "/channels/c1/canvas/objects", {"objects": [], "has_more": False, "latest_seq": 1})
    asyncio.run(board.reconcile())
    assert client.calls[-1][3]["limit"] == 2000


def slow_canvas(client):
    """Makes each canvas call suspend like its http round trip, so two commands can interleave."""
    orig = client.call
    placed = iter(range(1, 100))

    async def call(method, path, body=None, **kwargs):
        if "/canvas/" not in path:
            return await orig(method, path, body, **kwargs)
        await asyncio.sleep(0.02)
        n = next(placed)
        return {"id": f"o{n}", "seq": n} if path.endswith("/objects") else {"seq": n}

    client.call = call


def test_two_adds_in_flight_get_distinct_slots():
    client = setup()
    slow_canvas(client)
    first, second = message("!board add one", "m1"), message("!board add two", "m2")

    async def both():
        await asyncio.gather(board.bot.process_message(first), board.bot.process_message(second))

    asyncio.run(both())
    slots = sorted(row[1] for row in board.active_items(board.bot.store.connection))
    assert slots == [0, 1], slots


def test_two_moves_to_one_target_in_flight_do_not_collide():
    client = setup()
    slow_canvas(client)
    conn = board.bot.store.connection
    board._insert_item(conn, "s0", 0, "a", 1, "u1")
    board._insert_item(conn, "s1", 1, "b", 2, "u1")
    first, second = message("!board move 1 4", "m1"), message("!board move 2 4", "m2")

    async def both():
        await asyncio.gather(board.bot.process_message(first), board.bot.process_message(second))

    asyncio.run(both())
    slots = sorted(row[1] for row in board.active_items(conn))
    assert slots == [1, 3], slots


def from_board_text(content, msg_id="m-text"):
    return {"id": msg_id, "author_id": "u1", "channel_id": "c-text", "content": content}


def with_restricted_canvas(client, *, restricted):
    board.bot.channels = {"c1", "c-text"}
    board.bot.space.channels["c1"].restricted = restricted
    client.respond("POST", "/channels/c1/canvas/objects", {"id": "o1", "seq": 5})
    process(client, message("!board add secret plan"))
    if restricted:
        grant_on_canvas(client, 0)


def test_a_public_canvas_is_listed_from_another_channel():
    client = setup()
    with_restricted_canvas(client, restricted=False)
    process(client, from_board_text("!board"))
    assert client.sent[-1]["content"] == "drawing on #voice-room:\n#1: secret plan (added by Nick)"


def test_a_restricted_canvas_is_neither_named_nor_shown_to_a_member_elsewhere():
    client = setup()
    with_restricted_canvas(client, restricted=True)
    for n, command in enumerate(("!board", "!board done 1", "!board move 1 2")):
        process(client, from_board_text(command, f"m-text-{n}"))
        reply = client.sent[-1]["content"]
        assert "voice-room" not in reply and "secret plan" not in reply, reply
        assert reply == "the board is on a channel you cannot see.", reply
    assert board.active_items(board.bot.store.connection)[0][1:3] == (0, "secret plan"), "a refused command changes nothing"


def test_a_restricted_canvas_is_shown_to_an_administrator_elsewhere():
    client = setup()
    with_restricted_canvas(client, restricted=True)
    grant_on_canvas(client, Permissions.ADMINISTRATOR | Permissions.VIEW_CHANNEL)
    process(client, from_board_text("!board"))
    assert client.sent[-1]["content"].startswith("drawing on #voice-room:")


def test_a_long_board_is_listed_in_messages_under_the_server_cap():
    client = setup()
    for slot in range(board.MAX_SLOTS):
        asyncio.run(board.bot.store.run(board._insert_item, f"o{slot}", slot, "n" * board.MAX_TEXT_LENGTH, slot + 1, None))
    process(client, message("!board"))
    replies = [m["content"] for m in client.sent]
    assert len(replies) > 1 and all(len(r) <= 4000 for r in replies), [len(r) for r in replies]
    assert "#1:" in replies[0] and f"#{board.MAX_SLOTS}:" in replies[-1]


if __name__ == "__main__":
    run_module_tests(globals())
