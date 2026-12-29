#!/usr/bin/env python3
"""The leaderboard names people without waking anybody; run directly: python3 test_public_answers.py."""

from slimbots.testing import mentions_in, run_module_tests
from test_bot import casino, message, process, setup


def leaderboard(display_name):
    client = setup()
    casino.bot.space.members["u1"].display_name = display_name
    process(client, message("u1", "!daily", "m1"), message("u2", "!leaderboard", "m2"))
    return client.sent[-1]["content"]


def test_control_an_ordinary_name_is_listed_as_it_is():
    assert "1. Nick - " in leaderboard("Nick")


def test_a_display_name_that_reads_as_a_mention_wakes_nobody():
    answer = leaderboard("@everyone")
    assert "chip leaderboard" in answer and mentions_in(answer) == set(), answer


if __name__ == "__main__":
    run_module_tests(globals())
