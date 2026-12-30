#!/usr/bin/env python3
"""Command-layer tests against FakeAsyncClient (test_concurrency.py covers money-safety); run directly: python3 test_bot.py."""

import asyncio
import os
import sys

os.environ.setdefault("SLIMM_CHANNELS", "c1")

import bot as casino
from slimbots import ApiError, Store
from slimbots.testing import FakeAsyncClient, handle_frame, human, mentions_in, run_module_tests, wire_bot

MEMBERS = [
    human("u1", "nick", "Nick", role_ids=[]),
    human("u2", "sam", "Sam", role_ids=[]),
    {"id": "bot-2", "username": "otherbot", "display_name": "OtherBot", "is_bot": True, "is_webhook": False, "role_ids": []},
]


def message(author_id, content, msg_id="m1"):
    return {"id": msg_id, "author_id": author_id, "channel_id": "c1", "content": content}


def setup():
    """Fresh in-memory db and a fresh FakeAsyncClient wired onto the module-level bot."""
    casino.bot.store = Store(":memory:", migrate=casino.init_db)
    asyncio.run(casino.bot.store.open())
    casino._command_limiter._hits.clear()
    sys.modules["economy"].give_ping._last.clear()
    client = FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/members", MEMBERS)
    wire_bot(casino.bot, client, me_id="bot-1")
    asyncio.run(casino.bot.space.refresh_members())
    return client


def script_cards(cards):
    remaining = list(cards)

    def fake_draw():
        return remaining.pop(0)

    casino.casino_core.draw_card = fake_draw


def restore_draw_card(original):
    casino.casino_core.draw_card = original


def process(client, *messages):
    async def run():
        for msg in messages:
            await casino.bot.process_message(msg)

    asyncio.run(run())


def test_balance_starts_at_zero():
    client = setup()
    process(client, message("u1", "!balance"))
    sent = client.sent[-1]
    assert sent["embeds"][0]["fields"] == [{"name": "chips", "value": "0", "inline": False}]


def test_daily_credits_and_then_cools_down():
    client = setup()
    process(client, message("u1", "!daily", "m1"))
    assert "claimed 500 chips" in client.sent[-1]["content"]
    assert casino.get_balance(casino.bot.store.connection, "u1") == 500
    process(client, message("u1", "!daily", "m2"))
    assert "already claimed" in client.sent[-1]["content"]
    assert casino.get_balance(casino.bot.store.connection, "u1") == 500


def test_give_moves_chips_between_accounts():
    client = setup()
    casino.credit(casino.bot.store.connection, "u1", 100)
    process(client, message("u1", "!give 30 sam", "m1"))
    assert "sent 30 chips to @sam" in client.sent[-1]["content"]
    assert casino.get_balance(casino.bot.store.connection, "u1") == 70
    assert casino.get_balance(casino.bot.store.connection, "u2") == 30


def roster_with(*extra):
    """`setup()`, then a roster with `extra` members ahead of the usual ones, so they are the older accounts."""
    client = setup()
    client.respond("GET", "/members", [*extra, *MEMBERS])
    asyncio.run(casino.bot.space.refresh_members())
    return client


def test_give_goes_to_the_username_not_an_older_member_whose_display_name_copies_it():
    client = roster_with(human("u0", "mallory", "sam", role_ids=[]))
    casino.credit(casino.bot.store.connection, "u1", 100)
    process(client, message("u1", "!give 30 sam", "m1"))
    assert "sent 30 chips to @sam" in client.sent[-1]["content"]
    assert casino.get_balance(casino.bot.store.connection, "u2") == 30
    assert casino.get_balance(casino.bot.store.connection, "u0") == 0


def test_give_to_a_display_name_two_members_share_asks_for_the_username():
    client = roster_with(human("u7", "twin1", "Twin", role_ids=[]), human("u8", "twin2", "twin", role_ids=[]))
    casino.credit(casino.bot.store.connection, "u1", 100)
    process(client, message("u1", "!give 30 twin", "m1"))
    assert "@username" in client.ephemerals[-1]["content"]
    assert casino.get_balance(casino.bot.store.connection, "u1") == 100


def test_give_refuses_yourself():
    client = setup()
    casino.credit(casino.bot.store.connection, "u1", 100)
    process(client, message("u1", "!give 10 nick", "m1"))
    assert "yourself" in client.sent[-1]["content"]


def test_give_refuses_a_bot_recipient():
    client = setup()
    casino.credit(casino.bot.store.connection, "u1", 100)
    process(client, message("u1", "!give 10 otherbot", "m1"))
    assert "bots don't play" in client.sent[-1]["content"]


def test_give_refuses_insufficient_funds():
    client = setup()
    process(client, message("u1", "!give 10 sam", "m1"))
    assert "don't have that many chips" in client.sent[-1]["content"]


def test_give_refuses_over_max_amount():
    client = setup()
    process(client, message("u1", f"!give {casino.MAX_AMOUNT + 1} sam", "m1"))
    assert "keep a single transfer under" in client.sent[-1]["content"]


def test_flip_rejects_a_bad_guess():
    client = setup()
    casino.credit(casino.bot.store.connection, "u1", 100)
    process(client, message("u1", "!flip 10 maybe", "m1"))
    assert "call `heads`" in client.ephemerals[-1]["content"]
    assert casino.get_balance(casino.bot.store.connection, "u1") == 100


def test_flip_rejects_a_bad_amount():
    client = setup()
    process(client, message("u1", "!flip five heads", "m1"))
    assert "whole number" in client.ephemerals[-1]["content"]


def test_flip_wins():
    client = setup()
    casino.credit(casino.bot.store.connection, "u1", 100)
    original = casino.secrets.choice
    casino.secrets.choice = lambda seq: "heads"
    try:
        process(client, message("u1", "!flip 10 heads", "m1"))
    finally:
        casino.secrets.choice = original
    assert "you called it" in client.sent[-1]["content"]
    assert casino.get_balance(casino.bot.store.connection, "u1") == 109


def test_flip_loses():
    client = setup()
    casino.credit(casino.bot.store.connection, "u1", 100)
    original = casino.secrets.choice
    casino.secrets.choice = lambda seq: "tails"
    try:
        process(client, message("u1", "!flip 10 heads", "m1"))
    finally:
        casino.secrets.choice = original
    assert "-10 chips" in client.sent[-1]["content"]
    assert casino.get_balance(casino.bot.store.connection, "u1") == 90


def test_blackjack_natural_win_pays_three_to_two():
    client = setup()
    casino.credit(casino.bot.store.connection, "u1", 100)
    original = casino.casino_core.draw_card
    script_cards(["AH", "KH", "2C", "5D"])
    try:
        process(client, message("u1", "!blackjack 10", "m1"))
    finally:
        restore_draw_card(original)
    assert "blackjack!" in client.sent[-1]["content"]
    assert casino.get_balance(casino.bot.store.connection, "u1") == 115


def test_blackjack_hit_then_bust():
    client = setup()
    casino.credit(casino.bot.store.connection, "u1", 100)
    original = casino.casino_core.draw_card
    script_cards(["7H", "8H", "2C", "5D", "KC"])
    try:
        process(client, message("u1", "!blackjack 10", "m1"), message("u1", "!hit", "m2"))
    finally:
        restore_draw_card(original)
    assert "bust" in client.sent[-1]["content"]
    assert casino.get_balance(casino.bot.store.connection, "u1") == 90


def test_blackjack_double_doubles_the_stake():
    client = setup()
    casino.credit(casino.bot.store.connection, "u1", 100)
    original = casino.casino_core.draw_card
    script_cards(["5H", "6H", "2C", "5D", "KC", "QC"])
    try:
        process(client, message("u1", "!blackjack 10", "m1"), message("u1", "!double", "m2"))
    finally:
        restore_draw_card(original)
    assert "balance" in client.sent[-1]["content"]
    assert casino.get_balance(casino.bot.store.connection, "u1") == 120


def test_blackjack_split_creates_two_hands():
    client = setup()
    casino.credit(casino.bot.store.connection, "u1", 100)
    original = casino.casino_core.draw_card
    script_cards(["8H", "8D", "2C", "5D", "3H", "4H"])
    try:
        process(client, message("u1", "!blackjack 10", "m1"), message("u1", "!split", "m2"))
    finally:
        restore_draw_card(original)
    assert "split into two hands" in client.sent[-1]["content"]
    assert casino.blackjack.has_round(casino.bot.store.connection, "c1", "u1")
    assert len(casino.blackjack.round_hands(casino.bot.store.connection, "c1", "u1")) == 2


def _play(client, cards, *texts, chips=100):
    casino.credit(casino.bot.store.connection, "u1", chips)
    original = casino.casino_core.draw_card
    script_cards(cards)
    try:
        process(client, *(message("u1", text, f"m{i}") for i, text in enumerate(texts)))
    finally:
        restore_draw_card(original)
    return casino.get_balance(casino.bot.store.connection, "u1")


def test_a_split_debits_the_second_stake():
    client = setup()
    assert _play(client, ["8H", "8D", "2C", "5D", "3H", "4H"], "!blackjack 10", "!split") == 80


def test_a_split_without_chips_for_the_second_stake_changes_nothing():
    client = setup()
    assert _play(client, ["8H", "8D", "2C", "5D", "3H", "4H"], "!blackjack 10", "!split", chips=15) == 5
    assert "don't have that many chips" in client.sent[-1]["content"]
    assert len(casino.blackjack.round_hands(casino.bot.store.connection, "c1", "u1")) == 1


def test_a_split_of_two_different_cards_is_refused_and_costs_nothing():
    client = setup()
    assert _play(client, ["9H", "6H", "2C", "5D"], "!blackjack 10", "!split") == 90
    assert "can't be split" in client.sent[-1]["content"]


def test_a_double_after_a_hit_is_refused_and_costs_nothing():
    client = setup()
    assert _play(client, ["5H", "6H", "2C", "5D", "2D"], "!blackjack 10", "!hit", "!double") == 90
    assert "first two cards" in client.sent[-1]["content"]


def test_hints_use_the_prefix_the_server_gave_this_bot():
    client = setup()
    saved, casino.bot.prefix = casino.bot.prefix, "?"
    try:
        process(client, message("u1", "?flip all heads", "m1"), message("u1", "?hit", "m2"), message("u1", "?leaderboard", "m3"))
    finally:
        casino.bot.prefix = saved
    said = [m["content"] for m in client.sent]
    assert "`?daily`" in said[0] and "`?blackjack <amount>`" in said[1] and "`?daily`" in said[2], said


def test_the_second_split_hand_is_not_offered_surrender():
    client = setup()
    casino.casino_core.credit(casino.bot.store.connection, "u1", 100)
    original = casino.casino_core.draw_card
    script_cards(["8H", "8D", "9S", "7C", "2H", "3D"])
    try:
        process(client, message("u1", "!blackjack 10", "m1"), message("u1", "!split", "m2"), message("u1", "!stand", "m3"))
    finally:
        restore_draw_card(original)
    assert "hand 2" in client.sent[-1]["content"] and "surrender" not in client.sent[-1]["content"]


def test_the_leaderboard_leaves_out_people_it_cannot_find():
    client = setup()
    casino.casino_core.credit(casino.bot.store.connection, "u1", 10)
    casino.casino_core.credit(casino.bot.store.connection, "gone-0123456789", 500)
    client.respond("GET", "/users/gone-0123456789", ApiError(404, {"error": "no such user"}))
    process(client, message("u1", "!leaderboard"))
    assert client.sent[-1]["content"] == "chip leaderboard:\n1. Nick - 10"


def test_a_repeated_gift_names_the_receiver_without_pinging_again():
    client = setup()
    casino.casino_core.credit(casino.bot.store.connection, "u1", 100)
    process(client, message("u1", "!give 1 sam", "m1"), message("u1", "!give 1 sam", "m2"))
    first, second = client.sent[-2]["content"], client.sent[-1]["content"]
    assert mentions_in(first) == {"sam"} and mentions_in(second) == set(), (first, second)
    assert "to sam" in second


def test_blackjack_surrender_refunds_half():
    client = setup()
    casino.credit(casino.bot.store.connection, "u1", 100)
    original = casino.casino_core.draw_card
    script_cards(["9H", "6H", "2C", "5D"])
    try:
        process(client, message("u1", "!blackjack 10", "m1"), message("u1", "!surrender", "m2"))
    finally:
        restore_draw_card(original)
    assert "surrendered" in client.sent[-1]["content"]
    assert casino.get_balance(casino.bot.store.connection, "u1") == 95


def test_rate_limiter_kicks_in_after_a_burst():
    client = setup()
    casino.credit(casino.bot.store.connection, "u1", 1000)
    messages = [message("u1", "!balance", f"m{i}") for i in range(casino.COMMANDS_PER_WINDOW)]
    messages.append(message("u1", "!balance", "m-over"))
    process(client, *messages)
    assert "slow down" in client.ephemerals[-1]["content"]


def test_a_duplicate_request_id_is_a_no_op():
    client = setup()
    casino.credit(casino.bot.store.connection, "u1", 100)
    process(client, message("u1", "!give 10 sam", "dupe-1"), message("u1", "!give 10 sam", "dupe-1"))
    assert casino.get_balance(casino.bot.store.connection, "u1") == 90
    assert casino.get_balance(casino.bot.store.connection, "u2") == 10


def test_another_bot_is_ignored_by_default():
    client = setup()
    process(client, message("bot-2", "!daily", "m1"))
    assert client.sent == []


def test_on_ready_starts_maintenance_as_a_supervised_background_task():
    setup()
    casino.bot._periodic_started.clear()

    async def run():
        await casino.bot._dispatch_event("on_ready")
        assert len(casino.bot._background_tasks) == 1
        task = next(iter(casino.bot._background_tasks))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())


def test_a_non_ascii_digit_amount_is_refused_and_later_commands_still_work():
    client = setup()
    process(client, message("u1", "!flip \u00b2 heads", "m1"))
    assert "whole number" in client.ephemerals[-1]["content"]
    assert not casino.bot.store.connection.in_transaction
    process(client, message("u1", "!daily", "m2"))
    assert "claimed 500 chips" in client.sent[-1]["content"], client.sent[-1]


def test_an_absurdly_long_amount_is_refused_and_later_commands_still_work():
    client = setup()
    process(client, message("u1", "!flip " + "9" * 5000 + " heads", "m1"))
    assert "under" in client.ephemerals[-1]["content"]
    assert not casino.bot.store.connection.in_transaction
    process(client, message("u1", "!daily", "m2"))
    assert "claimed 500 chips" in client.sent[-1]["content"], client.sent[-1]



def rows_for(user_id):
    conn = casino.bot.store.connection
    return [conn.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id = ?", (user_id,)).fetchone()[0] for table in ("accounts", "hands")]


def test_an_account_deletion_drops_its_balance_and_hands():
    setup()
    conn = casino.bot.store.connection
    casino.credit(conn, "u-gone", 50)
    conn.execute("INSERT INTO hands (channel_id, user_id, hand_index, stake, player_cards, dealer_cards, started_at) VALUES ('c1', 'u-gone', 0, 5, '', '', 0)")
    conn.commit()
    handle_frame(casino.bot, {"type": "member.removed", "user_id": "u-gone"})
    assert rows_for("u-gone") == [1, 1], "a removal can be undone, so it keeps the rows"
    handle_frame(casino.bot, {"type": "member.removed", "user_id": "u-gone", "deleted": True})
    assert rows_for("u-gone") == [0, 0]


if __name__ == "__main__":
    run_module_tests(globals())
