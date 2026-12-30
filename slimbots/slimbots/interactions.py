"""A member pressing one of this bot's buttons, or using a menu entry or call control (decisions 0039 and 0045)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from . import components
from .context import permissions_of
from .http import ApiError, is_token_revoked
from .lifecycle import guard_dispatch, log_failure, refusal_words
from .permissions import Permissions
from .ui import UiRoutes

if TYPE_CHECKING:
    from .bot import Bot
    from .embeds import Embed

log = logging.getLogger(__name__)

UNEXPECTED_PRESS_REPLY = "something went wrong with that; try again in a moment."

ButtonHandler = Callable[["Interaction"], Awaitable[Any]]


class Interaction:
    """One press or use. Answer within 15 minutes with `reply_ephemeral`, `edit_components` or `ack`."""

    def __init__(self, frame: dict[str, Any], bot: Bot) -> None:
        self.id = frame["interaction_id"]
        self.channel_id = frame["channel_id"]
        self.kind = frame.get("kind", "button")
        # A call control is used on a call, which has no message.
        self.message_id = frame.get("message_id")
        self.custom_id = frame["custom_id"]
        # The pick on a call control registered with options; None from a server too old to send it.
        self.option_id = frame.get("option_id")
        self.user_id = frame["user_id"]
        self.user_display_name = frame.get("user_display_name")
        self.created_at = frame.get("created_at")
        self.bot = bot
        self.answered = False

    async def reply_ephemeral(
        self, content: str = "", *, embed: Embed | None = None, attachment_ids: list[str] | None = None,
    ) -> Any:
        """Answers only the member who pressed; the server allows three of these per press."""
        assert self.bot.client is not None
        result = await self.bot.client.send_ephemeral_to_press(
            self.channel_id, self.id, content,
            attachment_ids=attachment_ids, embeds=[embed.to_wire()] if embed else None,
        )
        self.answered = True
        return result

    async def edit_components(self, layout: components.Rows) -> Any:
        """Replaces the buttons on the pressed message (`[]` clears them) and answers this press."""
        assert self.bot.client is not None
        if self.message_id is None:
            raise ValueError("a call control names no message, so it has no buttons to replace")
        result = await self.bot.client.edit_components(
            self.channel_id, self.message_id, layout, interaction_id=self.id,
        )
        self.answered = True
        return result

    async def author_can(self, permission: int, channel_id: str | None = None) -> bool:
        """Whether the member who pressed holds `permission` in this channel or `channel_id`; False when it cannot be checked."""
        return Permissions.contains(await permissions_of(self.bot, self.user_id, channel_id or self.channel_id), permission)

    async def ack(self) -> None:
        """Says the press was seen and needs no visible answer."""
        assert self.bot.client is not None
        await self.bot.client.ack_interaction(self.channel_id, self.id)
        self.answered = True


async def _settle(interaction: Interaction, failure: Exception | None) -> None:
    """Acks a press its handler left unanswered; after a failure the member reads why, as after a failing command."""
    if failure is None:
        if not interaction.answered:
            await guard_dispatch(interaction.ack)
        return
    try:
        await interaction.reply_ephemeral(refusal_words(failure) or UNEXPECTED_PRESS_REPLY)
    except ApiError as err:
        if is_token_revoked(err):
            raise
        log_failure(log, err, "could not tell the member why `%s` failed", interaction.custom_id)


class ButtonRoutes:
    """`@bot.button("hit")` for one custom_id, `@bot.button(prefix="vote:")` for a family of them."""

    def __init__(self) -> None:
        self._routes: list[tuple[str | None, str | None, ButtonHandler]] = []

    def add(self, custom_id: str | None, prefix: str | None, func: ButtonHandler) -> None:
        if (custom_id is None) == (prefix is None):
            raise ValueError("button() takes a custom_id or a prefix, not both and not neither")
        self._routes.append((custom_id, prefix, func))

    def matching(self, custom_id: str) -> list[ButtonHandler]:
        return [
            f for exact, prefix, f in self._routes
            if exact == custom_id or (prefix is not None and custom_id.startswith(prefix))
        ]


async def dispatch_press(bot: Bot, routes: ButtonRoutes, frame: dict[str, Any]) -> None:
    """Runs `on_interaction` listeners and the matching handlers, then acks a press that no handler answered."""
    interaction = Interaction(frame, bot)
    await bot._dispatch_event("on_interaction", interaction)
    handlers = routes.matching(interaction.custom_id)
    failure: Exception | None = None

    async def report(err: Exception) -> None:
        nonlocal failure
        failure = err
        log_failure(log, err, "unhandled error in button `%s`", interaction.custom_id)

    for handler in handlers:
        await guard_dispatch(handler, interaction, on_error=report)
    if handlers:
        await _settle(interaction, failure)


async def dispatch_ui(bot: Bot, routes: UiRoutes, frame: dict[str, Any]) -> None:
    """Runs `on_interaction` listeners and the entry's handler, then acks a use that nothing answered."""
    interaction = Interaction(frame, bot)
    await bot._dispatch_event("on_interaction", interaction)
    handler = routes.handler(interaction.kind, interaction.custom_id)
    if handler is None:
        return
    failure: Exception | None = None

    async def report(err: Exception) -> None:
        nonlocal failure
        failure = err
        log_failure(log, err, "unhandled error in %s `%s`", interaction.kind, interaction.custom_id)

    await guard_dispatch(handler, interaction, on_error=report)
    await _settle(interaction, failure)
