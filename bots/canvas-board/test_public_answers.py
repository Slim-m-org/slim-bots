#!/usr/bin/env python3
"""A note's text comes back in the bot's answers without waking anybody; run directly: python3 test_public_answers.py."""

from slimbots.testing import mentions_in, run_module_tests
from test_bot import message, process, setup

NAMED = "@everyone @sam @[Core Team] look"


def last_answer(*commands, text=NAMED):
    client = setup()
    client.respond("POST", "/channels/c1/canvas/objects", {"id": "o1", "seq": 5})
    client.respond("POST", "/channels/c1/canvas/ops", None)
    process(client, message(f"!board add {text}", "m0"), *(message(c, f"m{i}") for i, c in enumerate(commands, 1)))
    return client.sent[-1]["content"]


def test_control_a_note_without_a_name_wakes_nobody():
    assert last_answer(text="buy milk") == "added as #1: buy milk"


def test_adding_a_note_wakes_nobody():
    said = last_answer()
    assert said.startswith("added as #1") and mentions_in(said) == set(), said


def test_listing_the_board_wakes_nobody():
    said = last_answer("!board")
    assert "added by Nick" in said and mentions_in(said) == set(), said


def test_moving_a_note_wakes_nobody():
    said = last_answer("!board move 1 3")
    assert said.startswith("moved") and mentions_in(said) == set(), said


def test_finishing_a_note_wakes_nobody():
    said = last_answer("!board done 1")
    assert said.startswith("done") and mentions_in(said) == set(), said


if __name__ == "__main__":
    run_module_tests(globals())
