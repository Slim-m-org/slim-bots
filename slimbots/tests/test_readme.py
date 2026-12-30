"""The code in README.md, which is also the PyPI page, runs as it stands and does what the text beside it says."""

import asyncio
import re
from pathlib import Path

import pytest

from slimbots.testing import FakeAsyncClient, handle_frame, human, wire_bot

README = Path(__file__).resolve().parents[1] / "README.md"
BLOCKS = re.findall(r"^```python\n(.*?)^```$", README.read_text(), re.MULTILINE | re.DOTALL)
EVERYTHING = 2**62 - 1


@pytest.fixture
def page(monkeypatch):
    """Every block run in order in one module, as somebody who follows the page from top to bottom has it."""
    monkeypatch.setenv("WEATHER_URL", "https://weather.example")
    monkeypatch.setenv("SLIMM_CHANNELS", "c1")
    names = {"__name__": "bot"}
    for block in BLOCKS:
        exec(compile(block, str(README), "exec"), names)
    return names


@pytest.fixture
def client(page):
    client = FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/members", [human("u-1", "sam", "Sam", role_ids=["r-1"]), human("u-2", "kim", "Kim", role_ids=[])])
    client.respond("GET", "/roles", [{"id": "r-1", "name": "Admin", "permissions": EVERYTHING}, {"id": "r-2", "name": "Host", "permissions": 0}])
    client.respond("PUT", "/members/u-2/roles/r-2", None)
    wire_bot(page["bot"], client, me_id="bot-1")

    async def fill():
        await page["bot"].space.refresh_roles()
        await page["bot"].space.refresh_members()

    asyncio.run(fill())
    return client


def said(page, client, text):
    message = {"id": "m1", "author_id": "u-1", "channel_id": "c1", "content": text, "seq": 1}
    handle_frame(page["bot"], {"type": "message.created", "channel_id": "c1", "message": message})
    return client.sent[-1].get("content")


def test_the_page_has_code_to_run():
    assert len(BLOCKS) >= 8


@pytest.mark.parametrize("typed, answer", [
    ("!ping", "pong"),
    ("!greet @kim", "hello, Kim!"),
    ("!greet @kim good morning", "good morning, Kim!"),
    ("!quiet @kim", "Kim: 600 seconds, no reason given"),
    ("!quiet @kim 1h far too loud", "Kim: 3600 seconds, far too loud"),
    ("!remind in 10m tea is ready", "in 600 seconds: tea is ready"),
    ("!remind", "try `!remind in <duration> <text>`"),
    ("!promote @kim Host", "Kim is Host now."),
    ("!rsvp chess tonight?", "chess tonight?"),
])
def test_each_command_on_the_page_answers(page, client, typed, answer):
    assert said(page, client, typed) == answer


def test_the_card_and_the_poll_are_sent(page, client):
    said(page, client, "!card")
    assert client.sent[-1]["embeds"][0]["fields"] == [{"name": "chips", "value": "120", "inline": False}]
    said(page, client, "!poll")
    assert client.sent[-1]["poll"]["options"] == ["chess", "go"]


def test_the_buttons_answer_whoever_presses(page, client):
    said(page, client, "!rsvp chess tonight?")
    assert [b["custom_id"] for b in client.sent[-1]["components"][0]["buttons"]] == ["rsvp:yes", "rsvp:no"]
    handle_frame(page["bot"], {
        "type": "interaction.created", "interaction_id": "i1", "channel_id": "c1", "message_id": "m9",
        "custom_id": "rsvp:yes", "user_id": "u-2", "user_display_name": "Kim", "created_at": 1,
    })
    assert "only you can see this" in client.ephemerals[-1]["content"]


def test_the_test_on_the_page_passes(page):
    page["test_ping_answers"]()


def test_the_settings_on_the_page_leave_nothing_to_complain_about(page):
    assert page["bot"]._setting_errors == []
    assert (page["WEATHER_URL"], page["WEATHER_POLL_SECONDS"]) == ("https://weather.example", 300)
