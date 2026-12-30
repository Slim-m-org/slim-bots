"""Private answers to a typed command, so `!pause` and friends leave nothing for the room to scroll past (backlog 163)."""

from __future__ import annotations

from slimbots import ApiError

NOT_PRIVATE = "i could not answer you privately - type that again."


async def tell(ctx, content="", *, embed=None):
    """Answers only the invoker; the channel hears no more than that it did not work, such as past the server's 15 minutes."""
    await ctx.reply_ephemeral(content, embed=embed, public_fallback=NOT_PRIVATE)


async def tidy(ctx):
    """Deletes the invoker's command once it worked; a bot without MANAGE_MESSAGES there just leaves it."""
    message_id = ctx.message.get("id")
    if message_id is None:
        return
    try:
        await ctx.bot.client.delete_message(ctx.channel_id, message_id)
    except ApiError:
        pass
