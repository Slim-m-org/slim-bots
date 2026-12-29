#!/usr/bin/env python3
"""A full board whose notes hold many names still lists; run directly: python3 test_long_board.py."""

from slimbots.testing import run_module_tests
from test_bot import message, process, setup

SERVER_LIMIT = 4000


def longest(note):
    client = setup()
    client.respond("POST", "/channels/c1/canvas/ops", None)
    count = iter(range(1, 99))
    client.respond("POST", "/channels/c1/canvas/objects", lambda: {"id": f"o{next(count)}", "seq": 5})
    process(client, *(message(f"!board add {note}", f"m{i}") for i in range(20)), message("!board", "list"))
    return max(len(s["content"]) for s in client.sent)


def test_control_plain_notes_fit():
    assert longest("ab" * 120) <= SERVER_LIMIT


def test_notes_full_of_names_fit():
    found = longest("@a" * 120)
    assert found <= SERVER_LIMIT, found


if __name__ == "__main__":
    run_module_tests(globals())
