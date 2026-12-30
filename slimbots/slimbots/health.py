"""A file a connected bot keeps touching, and `python -m slimbots.health` to ask about it; see docs/framework.md."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from pathlib import Path

TOUCH_SECONDS = 30.0
# Three missed touches: a bot that lost its server, or whose event loop hangs.
STALE_SECONDS = 3 * TOUCH_SECONDS

log = logging.getLogger(__name__)


def health_file() -> Path | None:
    """The path in `SLIMM_HEALTH_FILE`, or None when that is empty and there is no health file."""
    path = os.environ.get("SLIMM_HEALTH_FILE", "").strip()
    return Path(path) if path else None


async def keep_touching() -> None:
    """Touches the health file until cancelled; a file that cannot be written is logged once and tried again."""
    path = health_file()
    if path is None:
        return
    complained = False
    while True:
        try:
            await asyncio.to_thread(path.touch)
            complained = False
        except OSError as err:
            if not complained:
                log.warning("cannot touch the health file %s: %s", path, err)
            complained = True
        await asyncio.sleep(TOUCH_SECONDS)


def problem(now: float | None = None) -> str | None:
    """Why this bot does not count as healthy, or None; without a health file nothing is known, so nothing is wrong."""
    path = health_file()
    if path is None:
        return None
    try:
        age = (time.time() if now is None else now) - path.stat().st_mtime
    except OSError:
        return "the bot has not connected yet"
    return None if age <= STALE_SECONDS else f"the bot was last connected {round(age)} seconds ago"


def main() -> int:
    found = problem()
    print(found or ("healthy" if health_file() else "no health file is set (SLIMM_HEALTH_FILE)"))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
