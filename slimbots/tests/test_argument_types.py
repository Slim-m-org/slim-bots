"""The ways a handler can ask for its arguments; every one is written as somebody coming from discord.py would."""

import enum
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, List, Literal, Optional, Union

import pytest

from slimbots import Bot, Channel, Duration, Member, Permissions, Role
from slimbots.testing import FakeAsyncClient, feed_frame, human, wire_bot


class Colour(enum.Enum):
    RED = "#f00"
    BLUE = "#00f"


def even(word):
    if int(word) % 2:
        raise ValueError("odd")
    return int(word)


@pytest.fixture
async def bot():
    bot, client = Bot(prefix="!"), FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/members", [human("u1"), human("kim")])
    client.respond("GET", "/channels", [{"id": "c1", "name": "general", "kind": "text"}, {"id": "c2", "name": "staff", "kind": "text"}])
    client.respond("GET", "/roles", [{"id": "r1", "name": "Core Team", "permissions": 0}])
    client.respond("GET", "/members/u1/permissions?channel_id=c1", {"permissions": int(Permissions.VIEW_CHANNEL), "channel_id": "c1"})
    client.respond("GET", "/members/u1/permissions?channel_id=c2", {"permissions": 0, "channel_id": "c2"})
    wire_bot(bot, client, me_id="bot-1")
    await bot.space.refresh_roles()
    await bot.space.refresh_channels()
    await bot.space.refresh_members()
    return bot


async def ask(bot, handler, typed):
    """What `handler` was given for `!try <typed>`, or the sentence the member read instead."""
    got = []

    async def recording(*args, **kwargs):
        got.append((args[1:], kwargs))

    bot.command(name="try")(handler)
    bot.get_command("try").func = recording
    await feed_frame(bot, {"type": "message.created", "channel_id": "c1", "message": {
        "id": "m1", "seq": 1, "channel_id": "c1", "author_id": "u1", "content": f"!try {typed}",
    }})
    return got[0] if got else bot.client.ephemerals[-1]["content"]


async def test_an_optional_member_is_a_member_and_none_without_a_word(bot):
    async def new(ctx, who: Member | None = None): ...

    args, _ = await ask(bot, new, "@kim")
    assert isinstance(args[0], Member) and args[0].id == "kim"


async def test_an_optional_without_a_default_may_be_left_out(bot):
    async def old(ctx, n: Optional[int]): ...

    assert await ask(bot, old, "") == ((None,), {})


async def test_an_optional_number_is_a_number(bot):
    async def handler(ctx, n: Union[int, None] = 3): ...

    assert await ask(bot, handler, "5") == ((5,), {})


async def test_an_optional_text_at_the_end_takes_the_rest_of_the_line(bot):
    async def handler(ctx, n: int, reason: str | None = None): ...

    assert await ask(bot, handler, "5 because of  this") == ((5, "because of  this"), {})


async def test_a_reason_after_a_star_is_passed_by_name(bot):
    async def handler(ctx, who: Member, *, reason: str = "none given"): ...

    args, named = await ask(bot, handler, "@kim too loud")
    assert args[0].id == "kim" and named == {"reason": "too loud"}


async def test_a_reason_after_a_star_keeps_its_default(bot):
    async def handler(ctx, n: int, *, reason: str = "none given"): ...

    assert await ask(bot, handler, "5") == ((5,), {"reason": "none given"})


async def test_star_names_are_separate_words(bot):
    async def handler(ctx, first: int, *names: str): ...

    assert await ask(bot, handler, "1 ann bob") == ((1, "ann", "bob"), {})
    assert bot.get_command("try").usage == "<first> [names...]"


async def test_star_members_are_members(bot):
    async def handler(ctx, *who: Member): ...

    args, _ = await ask(bot, handler, "@kim @u1")
    assert [m.id for m in args] == ["kim", "u1"]


@pytest.mark.parametrize("typed, value", [("yes", True), ("No", False), ("off", False), ("1", True), ("maybe", "`flag` must be yes or no, got `maybe`")])
async def test_yes_and_no(bot, typed, value):
    async def handler(ctx, flag: bool): ...

    said = await ask(bot, handler, typed)
    assert said == (((value,), {}) if isinstance(value, bool) else value)


@pytest.mark.parametrize("typed, value", [("red", Colour.RED), ("BLUE", Colour.BLUE), ("green", "`colour` must be one of: RED, BLUE")])
async def test_an_enum_is_picked_by_name(bot, typed, value):
    async def handler(ctx, colour: Colour): ...

    said = await ask(bot, handler, typed)
    assert said == (((value,), {}) if isinstance(value, Colour) else value)
    assert bot.get_command("try").options == [{"name": "colour", "required": True, "choices": ["RED", "BLUE"]}]


@pytest.mark.parametrize("typed, value", [("2", ((2,), {})), ("5", "`size` must be one of: 1, 2")])
async def test_a_literal_is_one_of_its_values(bot, typed, value):
    async def handler(ctx, size: Literal[1, 2]): ...

    assert await ask(bot, handler, typed) == value


@pytest.mark.parametrize("typed", ["#general", "GENERAL", "c1"])
async def test_a_channel_by_name_or_id(bot, typed):
    async def handler(ctx, where: Channel): ...

    args, _ = await ask(bot, handler, typed)
    assert args[0].id == "c1"


@pytest.mark.parametrize("typed", ["#staff", "#nowhere"])
async def test_a_channel_the_member_cannot_see_reads_like_one_that_does_not_exist(bot, typed):
    async def handler(ctx, where: Channel): ...

    assert await ask(bot, handler, typed) == f"no channel called `{typed}` here"


@pytest.mark.parametrize("typed", ["@[Core Team] hello there", "r1 hello there"])
async def test_a_role_with_a_space_in_its_name_is_one_word(bot, typed):
    async def handler(ctx, role: Role, text: str): ...

    args, _ = await ask(bot, handler, typed)
    assert args[0].id == "r1" and args[1] == "hello there"


async def test_a_role_the_bot_may_not_read_is_said_so(bot):
    async def handler(ctx, role: Role): ...

    bot.space.roles_readable = False
    bot.permissions_readable = False
    assert await ask(bot, handler, "Core") == "I can't look up roles: my account needs the Manage roles permission"


@pytest.mark.parametrize("kind, typed, value", [
    (Decimal, "1.50", Decimal("1.50")), (even, "4", 4), (Decimal, "ten", "`x` cannot be `ten`"), (even, "3", "`x` cannot be `3`"),
])
async def test_any_type_or_function_that_takes_a_word(bot, kind, typed, value):
    async def handler(ctx, x: kind): ...

    said = await ask(bot, handler, typed)
    assert said == (value if isinstance(value, str) else ((value,), {}))


async def test_a_week_is_a_duration(bot):
    async def handler(ctx, wait: Duration): ...

    assert await ask(bot, handler, "1w2d") == ((9 * 86400,), {})


async def test_a_plain_or_any_argument_is_the_word(bot):
    async def handler(ctx, first, second: Any): ...

    assert await ask(bot, handler, "one two") == (("one", "two"), {})


@pytest.mark.parametrize("kind", [list, List[str], list[int], dict, int | str, Union[int, Member], date, timedelta])
def test_a_type_no_word_can_become_is_refused_when_the_command_is_declared(kind):
    async def handler(ctx, x: kind): ...

    with pytest.raises(TypeError, match="`x` has the type"):
        Bot().command(name="try")(handler)


async def test_help_of_a_subcommand_shows_the_subcommand(bot):
    @bot.group()
    async def remind(ctx): ...

    @remind.command(name="in", help="Remind me after a while")
    async def remind_in(ctx, wait: Duration, *, text: str): ...

    await feed_frame(bot, {"type": "message.created", "channel_id": "c1", "message": {
        "id": "m1", "seq": 1, "channel_id": "c1", "author_id": "u1", "content": "!help remind in",
    }})
    assert bot.client.ephemerals[-1]["content"] == "`!remind in <wait> <text...>`\nRemind me after a while"
