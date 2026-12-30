"""One look at the settings before the bot starts: every wrong or missing one is named, in one message."""

import logging

import pytest

from slimbots import Bot
from slimbots.lifecycle import Periodic, run_periodic


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    for name in ("SLIMM_URL", "SLIMM_BOT_TOKEN", "SLIMM_CHANNELS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(logging.getLogger(), "handlers", [logging.NullHandler()])
    return monkeypatch


def refusal(bot, **kwargs):
    with pytest.raises(SystemExit) as caught:
        bot.run_cli(**kwargs)
    return caught.value.code


def test_everything_wrong_is_named_at_once(settings):
    settings.setenv("SLIMM_URL", "http://slim.example")
    settings.setenv("POLL_SECONDS", "ten")
    settings.setenv("DIGEST_HOUR", "25")
    settings.setenv("ANNOUNCE", "maybe")
    settings.setenv("ROUTES", "films")
    bot = Bot(require_channels=True)
    assert bot.setting("POLL_SECONDS", 60, type=int) == 60
    assert bot.setting("DIGEST_HOUR", 9, type=int, minimum=0, maximum=23) == 9
    assert bot.setting("ANNOUNCE", True, type=bool) is True
    bot.setting("ROUTES", {}, type=dict)
    bot.setting("STEAM_KEY", required=True)
    assert refusal(bot, check=[lambda: "MEDIA_DIR is not a folder", lambda: None]).split("\n") == [
        "this bot cannot start until these are put right:",
        "- SLIMM_URL: refusing to send a bot token over http scheme to slim.example; use https",
        "- SLIMM_BOT_TOKEN is not set",
        "- SLIMM_CHANNELS is not set",
        "- POLL_SECONDS must be a whole number",
        "- DIGEST_HOUR must be 0 to 23",
        "- ANNOUNCE must be 1 or 0",
        "- ROUTES (bad entry 'films')",
        "- STEAM_KEY is not set",
        "- MEDIA_DIR is not a folder",
    ]


def test_a_check_may_load_the_settings_itself(settings):
    def load():
        settings.setenv("SLIMM_URL", "https://slim.example")
        settings.setenv("SLIMM_BOT_TOKEN", "slimbot_fake")
        settings.setenv("SLIMM_CHANNELS", "c1")

    bot = Bot(one_channel=True)
    settings.setattr(bot, "run", lambda: 0)
    assert refusal(bot, check=load) == 0 and bot.channel == "c1"


def test_a_check_reads_the_channels_the_bot_is_held_to(settings):
    settings.setenv("SLIMM_CHANNELS", "c1,c2")
    bot = Bot()
    assert "it names 2" in refusal(bot, check=lambda: f"it names {len(bot.channels or ())}")


def test_one_thing_wrong_is_one_sentence(settings):
    settings.setenv("SLIMM_URL", "https://slim.example")
    assert refusal(Bot()) == "SLIMM_BOT_TOKEN is not set"


def test_a_limit_with_one_end_and_a_value_inside_it(settings):
    bot = Bot()
    settings.setenv("POLL_SECONDS", "0")
    assert bot.setting("POLL_SECONDS", 60, type=int, minimum=5) == 60
    settings.setenv("COUNT", "99.5")
    assert bot.setting("COUNT", 1.0, type=float, maximum=50) == 1.0
    settings.setenv("OTHER", "nan")
    assert bot.setting("OTHER", 1.0, type=float) == 1.0
    assert bot._setting_errors == ["POLL_SECONDS must be at least 5", "COUNT must be at most 50", "OTHER must be a number"]
    settings.setenv("POLL_SECONDS", "5")
    assert bot.setting("POLL_SECONDS", 60, type=int, minimum=5) == 5


def test_two_channels_where_one_belongs_stop_the_bot(settings):
    settings.setenv("SLIMM_URL", "https://slim.example")
    settings.setenv("SLIMM_BOT_TOKEN", "slimbot_fake")
    settings.setenv("SLIMM_CHANNELS", "c1,c2")
    assert refusal(Bot(one_channel=True)) == "SLIMM_CHANNELS must be one channel, and it names 2"
    settings.setenv("SLIMM_CHANNELS", "")
    assert refusal(Bot(one_channel=True)) == "SLIMM_CHANNELS is not set"
    settings.setenv("SLIMM_CHANNELS", "c1")
    bot = Bot(one_channel=True)
    settings.setattr(bot, "run", lambda: 0)
    assert refusal(bot) == 0 and bot.channel == "c1"


async def test_an_interval_of_nothing_does_not_spin():
    from slimbots import lifecycle

    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 3:
            raise KeyboardInterrupt

    async def work():
        return None

    real = lifecycle.asyncio.sleep
    lifecycle.asyncio.sleep = sleep
    try:
        with pytest.raises(KeyboardInterrupt):
            await run_periodic("poll", Periodic(work, 0))
    finally:
        lifecycle.asyncio.sleep = real
    assert waits == [1.0, 1.0, 1.0]


def test_a_misspelled_event_is_named_with_the_right_one(caplog):
    bot = Bot()

    @bot.event
    async def on_mesage(message):
        pass

    @bot.event
    async def on_voice_join(event):
        pass

    @bot.event(name="something")
    async def other():
        pass

    bot._warn_of_unknown_events()
    assert [r.getMessage() for r in caplog.records] == [
        "nothing ever calls `on_mesage`; did you mean `on_message`?",
        "nothing ever calls `something`; docs/framework.md lists the events",
    ]


def test_every_event_the_library_calls_is_known():
    import pathlib
    import re

    import slimbots
    from slimbots.bot import KNOWN_EVENTS

    source = "\n".join(path.read_text() for path in pathlib.Path(slimbots.__file__).parent.glob("*.py"))
    called = set(re.findall(r'_(?:dispatch_event|spawn_event|spawn_typed|start_handler)\(\s*"(on_\w+)"', source))
    assert called and called <= KNOWN_EVENTS
