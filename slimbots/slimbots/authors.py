"""Resolving whether a message's author is automated; see docs/framework.md."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from .lifecycle import log_failure

if TYPE_CHECKING:
    from .http import AsyncClient
    from .space import Space

log = logging.getLogger(__name__)


class AuthorFilter:
    """Caches each author id's automated-or-not verdict for the process lifetime."""

    def __init__(self, client: AsyncClient, *, space: Space | None = None) -> None:
        self._client = client
        self._space = space
        self._automated: dict[str, bool] = {}

    async def is_automated(self, user_id: str) -> bool:
        if user_id in self._automated:
            return self._automated[user_id]
        cached = self._space.members.get(user_id) if self._space is not None else None
        if cached is not None:
            self._automated[user_id] = cached.is_bot or cached.is_webhook
            return self._automated[user_id]
        try:
            profile = await self._client.get_user(user_id)
        except Exception as err:
            # A failed lookup reads as human: wrongly skipping a bot beats wrongly ignoring a person.
            log_failure(log, err, "could not look up who wrote a message")
            return False
        automated = bool(profile.get("is_bot")) or bool(profile.get("is_webhook"))
        self._automated[user_id] = automated
        return automated
