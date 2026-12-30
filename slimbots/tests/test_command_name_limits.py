"""The server lists 50 names per bot; a name past that is said in the log instead of failing quietly."""

from slimbots import Bot
from slimbots.registration import registration_body


def test_names_past_the_fiftieth_are_named_in_the_log(caplog):
    bot = Bot(prefix="!", help_command=False)

    async def handler(ctx):
        pass

    for n in range(51):
        bot.command(name=f"c{n}", aliases=(f"a{n}",) if n > 49 else ())(handler)
    assert len(registration_body("!", bot.unique_commands())["commands"]) == 50
    assert [r.getMessage() for r in caplog.records] == [
        "the server lists 50 command names per bot; these are not registered and cannot get a private answer: c50, a50",
    ]
