#!/usr/bin/env python3
"""A map nobody offers comes back in public without waking anybody; run directly: python3 test_public_answers.py."""

from slimbots.testing import mentions_in, run_module_tests
from test_bot import Rig


def test_control_an_ordinary_wrong_map_wakes_nobody():
    answer = Rig().say("!1v1 @everyone")
    assert "I don't have `@everyone`" in answer and mentions_in(answer) == set(), answer


def test_a_backtick_in_a_wrong_map_does_not_open_the_code_span():
    answer = Rig().say("!1v1 x` @everyone")
    assert "I don't have" in answer and mentions_in(answer) == set(), answer


if __name__ == "__main__":
    run_module_tests(globals())
