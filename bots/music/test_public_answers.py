#!/usr/bin/env python3
"""A search, a link's name and a display name come back in public without waking anybody; run directly: python3 test_public_answers.py."""

import music_core
from slimbots.testing import mentions_in, run_module_tests
from test_bot import PUBLIC_URL, music, replies, scenario, setup

NAMED_URL = "https://93.184.216.34/%40everyone"
ROLE_URL = "https://93.184.216.34/%40%5BCore%20Team%5D"


def test_control_an_ordinary_link_wakes_nobody():
    client = setup()
    scenario(client, f"~play {PUBLIC_URL}")
    assert replies(client)[0] == "playing **stream.mp3** in #voice-room."


def test_a_search_that_finds_nothing_wakes_nobody():
    client = setup(jellyfin=True)
    original = music_core.search_tracks

    async def nothing(_query, limit=5):
        return []

    music_core.search_tracks = nothing
    try:
        scenario(client, "~play @everyone @sam @[Core Team]")
    finally:
        music_core.search_tracks = original
    said = replies(client)[-1]
    assert "nothing found" in said and mentions_in(said) == set(), said


def test_the_name_in_a_link_wakes_nobody_when_played_queued_listed_or_skipped():
    client = setup()
    scenario(client, f"~play {NAMED_URL}?long", f"~play {ROLE_URL}", "~queue", "~np", "~skip")
    said = replies(client)
    assert len(said) >= 5 and [s for s in said if mentions_in(s)] == [], said


def test_the_name_of_whoever_stopped_it_wakes_nobody():
    client = setup()
    member = music.bot.space.members["u1"]
    member.display_name = "@everyone"
    scenario(client, f"~play {PUBLIC_URL}?long", "~stop")
    said = replies(client)[-1]
    assert "music stopped" in said and mentions_in(said) == set(), said


if __name__ == "__main__":
    run_module_tests(globals())
