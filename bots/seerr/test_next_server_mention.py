#!/usr/bin/env python3
"""The 0.173 server reads an escaped backtick as text, so what follows it is no code; run directly: python3 test_next_server_mention.py."""

from slimbots.testing import run_module_tests
from test_public_answers import answers, seerr_api


def test_a_search_behind_an_escaped_backtick_wakes_nobody():
    (said,) = answers("!request \\`@everyone`", seerr_api())
    assert "@everyone" not in said.replace("\\@everyone", ""), said


if __name__ == "__main__":
    run_module_tests(globals())
