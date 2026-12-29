#!/usr/bin/env python3
"""A role nobody offers comes back in public without waking anybody; run directly: python3 test_public_answers.py."""

from slimbots.testing import mentions_in, run_module_tests
from test_bot import message, process, setup


def said(text):
    client = setup()
    process(client, message("u1", text))
    return client.sent[-1]["content"]


def test_control_an_ordinary_wrong_name_wakes_nobody():
    answer = said("!role @everyone")
    assert "no role called `@everyone`" in answer and mentions_in(answer) == set(), answer


def test_a_backtick_in_a_wrong_name_does_not_open_the_code_span():
    for text in ("!role x` @everyone", "!role remove x` @everyone"):
        answer = said(text)
        assert "no role called" in answer and mentions_in(answer) == set(), answer


if __name__ == "__main__":
    run_module_tests(globals())
