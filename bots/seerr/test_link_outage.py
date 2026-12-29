#!/usr/bin/env python3
"""`!request link` tells a seerr that did not answer apart from a name it does not know; run directly: python3 test_link_outage.py."""

from slimbots.testing import run_module_tests
from test_bot import seerr_api
from test_public_answers import approver_answers


def test_control_a_name_seerr_does_not_know_is_said_to_be_unknown():
    assert approver_answers("!request link @amy bob", seerr_api()) == ['there is no seerr user called "bob".']


def test_a_seerr_that_is_down_is_not_said_to_lack_the_name():
    api = seerr_api()
    api.fail_with = OSError("down")
    said = approver_answers("!request link @amy bob", api)
    assert said == ["seerr is unavailable right now (it did not answer)."], said


if __name__ == "__main__":
    run_module_tests(globals())
