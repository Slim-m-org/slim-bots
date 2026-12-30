"""One line when the connection goes, one when it is back, and one in between only when it takes long; see docs/framework.md."""

from __future__ import annotations

import logging
from typing import Callable

from websockets.exceptions import ConnectionClosed

from .lifecycle import OUTSIDE_FAILURES
from .logs import CHANGE

# How long an outage has lasted when it is mentioned again: 5 minutes, 1 hour, 6 hours.
REMIND_SECONDS = (300.0, 3600.0, 21600.0)
SERVICE_RESTART = 1012


def lasted(seconds: float) -> str:
    """`3 s`, `5 min 3 s` or `2 h 7 min`."""
    minutes, rest = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min {rest} s" if minutes else f"{rest} s"


def server_restarted(err: BaseException) -> bool:
    """Whether the server closed the socket because it is restarting, which it does to every bot at once."""
    return isinstance(err, ConnectionClosed) and err.rcvd is not None and err.rcvd.code == SERVICE_RESTART


class Outage:
    """Tells the story of one bot's connection to `server` in as few lines as it can."""

    def __init__(self, log: logging.Logger, server: str, clock: Callable[[], float]) -> None:
        self._log = log
        self._server = server
        self._clock = clock
        self._since: float | None = None
        self._tries = 0
        self._reminded = 0
        self._was_connected = False

    def failed(self, err: BaseException) -> None:
        """One attempt or connection ended in `err`; a bug keeps its traceback, every time."""
        self._tries += 1
        now = self._clock()
        started = self._since is None
        if self._since is None:
            self._since = now
        if not isinstance(err, OUTSIDE_FAILURES):
            self._log.error("the connection to %s broke on a bug in the bot, trying again", self._server, exc_info=err)
            return
        text = f"{type(err).__name__}: {err}"
        if started:
            what = "lost the connection to" if self._was_connected else "cannot reach"
            self._log.warning("%s %s, trying again until it works: %s", what, self._server, text, extra=CHANGE)
            return
        away = now - self._since
        if self._reminded < len(REMIND_SECONDS) and away >= REMIND_SECONDS[self._reminded]:
            self._reminded += 1
            self._log.warning("still no connection to %s after %s and %d tries: %s", self._server, lasted(away), self._tries, text, extra=CHANGE)

    def over(self, introduction: str) -> None:
        """The bot is connected; the first time says `introduction`, later ones how long it was away."""
        if not self._was_connected:
            self._log.info("connected to %s as %s", self._server, introduction)
        elif self._since is not None:
            self._log.info("connected to %s again after %s", self._server, lasted(self._clock() - self._since), extra=CHANGE)
        self._since = None
        self._tries = self._reminded = 0
        self._was_connected = True
