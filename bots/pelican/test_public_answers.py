#!/usr/bin/env python3
"""A name nobody has comes back in public without waking anybody; run directly: python3 test_public_answers.py."""

from slimbots.testing import mentions_in, run_module_tests
from test_bot import last, process, setup


def test_control_an_ordinary_wrong_name_wakes_nobody():
    client = setup()
    process(client, "u-plain", "!server @everyone")
    assert "no server matches `@everyone`" in last(client) and mentions_in(last(client)) == set()


def test_a_backtick_in_a_wrong_name_does_not_open_the_code_span():
    client = setup()
    process(client, "u-plain", "!server x` @everyone")
    assert "no server matches" in last(client) and mentions_in(last(client)) == set(), last(client)


if __name__ == "__main__":
    run_module_tests(globals())
