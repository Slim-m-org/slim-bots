#!/usr/bin/env python3
"""A search comes back in public without waking anybody; run directly: python3 test_public_answers.py."""

import jellyfin_core
from slimbots.testing import mentions_in, run_module_tests
from test_bot import asynced, message, process, setup
from test_panel import client_in_call
from test_picker import matches, searching
from test_resume import Patched

NAMED = "@everyone @sam @[Core Team]"


def test_control_an_ordinary_search_wakes_nobody():
    client = client_in_call()
    with searching(matches(3)):
        process(client, message("!watch show"))
    assert client.sent[-1]["content"] == '3 matches for "show" - Nick is choosing.'


def test_a_search_that_finds_nothing_wakes_nobody():
    client = setup()
    with Patched((jellyfin_core, "search_items", asynced(lambda *_args: []))):
        process(client, message(f"!jellyfin search {NAMED}"))
    said = client.sent[-1]["content"]
    assert "nothing found" in said and mentions_in(said) == set(), said


def test_the_chooser_wakes_nobody():
    client = client_in_call()
    with searching(matches(3)):
        process(client, message(f"!watch {NAMED}"))
    said = client.sent[-1]["content"]
    assert "3 matches" in said and mentions_in(said) == set(), said


if __name__ == "__main__":
    run_module_tests(globals())
