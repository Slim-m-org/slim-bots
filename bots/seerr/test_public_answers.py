#!/usr/bin/env python3
"""What a member typed comes back in a public answer without waking anybody; run directly: python3 test_public_answers.py."""

import asyncio

from slimbots.testing import human, mentions_in, run_module_tests
from test_bot import core, harness, process, message, seerr, seerr_api, setup

import seerr_cog
from arrkit.testkit import Patched

NAMED = "@everyone @sam @[Core Team]"


def answers(text, api, *, author="u1"):
    client = setup()
    asyncio.run(seerr.bot.store.run(core.set_link, "u1", 5, "amy"))
    with Patched(core, "api", api):
        process(message(text, author=author))
    return [m["content"] for m in client.sent]


def approver_answers(text, api):
    client = harness.setup(
        members=[human("u1", "nick", "Nick", role_ids=["r-admin"]), human("u2", "amy", "Amy", role_ids=[])],
        roles=[{"id": "r-admin", "name": "admin", "permissions": 1, "is_everyone": False}],
    )
    seerr_cog.GUARD.cooldown._last.clear()
    with Patched(core, "api", api):
        process(message(text))
    return [m["content"] for m in client.sent]


def test_control_the_buttons_for_a_search_wake_nobody():
    api = seerr_api()
    api.search_results = [{"id": 1, "mediaType": "movie", "title": "Dune"}]
    (said,) = answers(f"!request {NAMED}", api)
    assert "match(es) for" in said and mentions_in(said) == set(), said


def test_a_search_that_finds_nothing_wakes_nobody():
    (said,) = answers(f"!request {NAMED}", seerr_api())
    assert "nothing found" in said and mentions_in(said) == set(), said


def test_a_search_for_what_is_there_already_wakes_nobody():
    api = seerr_api()
    api.search_results = [{"id": 1, "mediaType": "movie", "title": "Dune", "mediaInfo": {"status": 5}}]
    (said,) = answers(f"!request {NAMED}", api)
    assert "already requested" in said and mentions_in(said) == set(), said


def test_an_unknown_seerr_name_wakes_nobody():
    (said,) = approver_answers(f"!request link @amy {NAMED}", seerr_api())
    assert "no seerr user" in said and mentions_in(said) == set(), said


def test_a_seerr_users_own_display_name_wakes_nobody():
    api = seerr_api()
    api.users = [{"id": 9, "displayName": "@everyone", "username": "mallory"}]
    (said,) = approver_answers("!request link @amy mallory", api)
    assert "linked" in said and mentions_in(said) == {"amy"}, said


def test_a_new_requests_post_wakes_nobody():
    client = setup()
    post = {"kind": "requested", "title": "Dune", "media_type": "movie", "by": "@everyone"}
    asyncio.run(seerr.bot.client.send("c1", core.render_text(post)))
    (said,) = [m["content"] for m in client.sent]
    assert "Dune" in said and mentions_in(said) == set(), said


if __name__ == "__main__":
    run_module_tests(globals())
