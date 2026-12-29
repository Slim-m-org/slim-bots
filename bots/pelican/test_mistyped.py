#!/usr/bin/env python3
"""A command sent without its server name costs no wait; run directly: python3 test_mistyped.py."""

from slimbots.testing import run_module_tests
from test_bot import last, process, setup


def test_control_a_command_that_ran_starts_the_wait():
    client = setup()
    process(client, "u-plain", "!server valheim")
    process(client, "u-plain", "!server valheim")
    assert len(client.sent) == 1 and "try again" in client.ephemerals[-1]["content"]


def test_a_command_without_a_name_does_not_start_the_wait():
    client = setup()
    process(client, "u-plain", "!server")
    assert "missing a value" in client.ephemerals[-1]["content"]
    process(client, "u-plain", "!server valheim")
    assert client.sent and "valheim" in last(client).lower(), client.ephemerals[-1]["content"]


if __name__ == "__main__":
    run_module_tests(globals())
