"""Private answers to a typed command, so `!pause` and friends leave nothing for the room to scroll past (backlog 163)."""

from __future__ import annotations

from slimbots import ApiError
from slimbots.http import is_not_found


async def tell(ctx, content="", *, embed=None):
    """Answers only the invoker, falling back to a public reply past the server's 15-minute window so an error is not lost.
    A command the member deleted gets no answer at all: the channel is no place for a private one."""
    try:
        await ctx.reply_ephemeral(content, embed=embed, public_fallback=True)
    except ApiError as err:
        if not is_not_found(err):
            await ctx.reply(content, embed=embed)


async def tidy(ctx):
    """Deletes the invoker's command once it worked; a bot without MANAGE_MESSAGES there just leaves it."""
    message_id = ctx.message.get("id")
    if message_id is None:
        return
    try:
        await ctx.bot.client.delete_message(ctx.channel_id, message_id)
    except ApiError:
        pass
