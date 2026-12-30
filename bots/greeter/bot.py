#!/usr/bin/env python3
"""bot-greeter: posts a configurable welcome message when someone joins; see README.md."""

import sqlite3

from slimbots import Bot, KeyValueTable, Permissions
from slimbots.mentions import written_mentions


SETTINGS = KeyValueTable("settings")


def init_db(conn: sqlite3.Connection) -> None:
    SETTINGS.create(conn)
    conn.commit()


bot = Bot(prefix="!", default_data_path="greeter.db", store_migrate=init_db)

GREETER_MESSAGE = bot.setting("GREETER_MESSAGE", "Welcome, {member}! Make yourself at home.")
GREETER_CHANNEL = bot.setting("GREETER_CHANNEL", "")

CHANNEL_KEY = "welcome_channel"


def welcome_text(member):
    """`{member}` in `GREETER_MESSAGE` becomes an @mention; a message with any other `{...}` or a stray brace is sent as typed."""
    try:
        return GREETER_MESSAGE.format(member=member.mention())
    except (KeyError, IndexError, ValueError, AttributeError):
        return GREETER_MESSAGE.replace("{member}", member.mention())


def welcome_mentions(member):
    """The newcomer, and whoever the operator's own message names."""
    return [member.mention(), *written_mentions(GREETER_MESSAGE)]


def _read_setting(conn, key):
    return SETTINGS.get(conn, key)


def _write_setting(conn, key, value):
    SETTINGS.set(conn, key, value)
    conn.commit()


async def welcome_channel():
    """SLIMM_CHANNELS pins it outright; otherwise an admin's `!welcome here`, else `GREETER_CHANNEL`; None until one is set."""
    if bot.channel:
        return bot.channel
    store = await bot.open_store()
    stored = await store.run(_read_setting, CHANNEL_KEY)
    if stored and (bot.space.get_channel(stored) or not GREETER_CHANNEL):
        return stored
    if GREETER_CHANNEL:
        return await bot.space.find_channel_by_path(GREETER_CHANNEL)
    return None


@bot.event
async def on_member_join(member):
    channel_id = await welcome_channel()
    if channel_id is None:
        bot.log.warning("nobody was welcomed, there is no channel for it (GREETER_CHANNEL=%r); run %swelcome here or set GREETER_CHANNEL", GREETER_CHANNEL, bot.prefix)
        return
    await bot.client.try_send(channel_id, welcome_text(member), mentions=welcome_mentions(member))


async def invoker_can_view(ctx, channel):
    if channel.restricted is False or channel.id == ctx.channel_id:
        return True
    return await ctx.author_can(Permissions.VIEW_CHANNEL, channel.id)


async def welcome_where_text(ctx, channel):
    if channel is None:
        return f"no welcome channel set - run `{bot.prefix}welcome here`."
    if not await invoker_can_view(ctx, channel):
        return "welcomes go to a channel you cannot see."
    return f"welcomes go to #{channel.name}."


@bot.command(name="welcome", help="where welcomes go; `here` moves them to this channel", usage="[here]")
async def welcome(ctx, arg: str = ""):
    if arg.lower() != "here":
        channel_id = await welcome_channel()
        channel = bot.space.get_channel(channel_id) if channel_id else None
        await ctx.reply(await welcome_where_text(ctx, channel))
        return
    if not ctx.author.has_permission(Permissions.MANAGE_SERVER):
        await ctx.reply_ephemeral("only someone with Manage Server can move the welcome channel.", public_fallback=True)
        return
    if bot.channel:
        await ctx.reply("this bot's SLIMM_CHANNELS pins the welcome channel; change it there instead.")
        return
    store = await bot.open_store()
    await store.run(_write_setting, CHANNEL_KEY, ctx.channel_id)
    await ctx.reply("new members will be welcomed here.")


if __name__ == "__main__":
    bot.run_cli()
