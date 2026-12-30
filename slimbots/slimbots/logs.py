"""What `run_cli` prints: one line per event with time, level and bot, repeats counted, secrets blanked; see docs/framework.md."""

from __future__ import annotations

import logging
import os
import re
import sys
import sysconfig
import time
from pathlib import Path
from typing import Any, Mapping

LINE = "%(asctime)s %(levelname)-8s %(bot)s  %(message)s%(repeats)s"
TIME = "%Y-%m-%d %H:%M:%S%z"
LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}

# Seconds without the same line after which its count starts again, and how many different lines are remembered.
QUIET_SECONDS = 24 * 3600.0
# The same for a line that tells of a change, passed as `extra=CHANGE`: hold it back only while it comes by the second.
CHANGE = {"quiet_seconds": 60.0}
MAX_KINDS = 500

SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|_KEY$|_KEY_|WEBHOOK", re.IGNORECASE)
SECRET_SHAPE = re.compile(r"(?i)(bearer\s+|slimbot_|[?&](?:api_?key|key|(?:access_)?token|sig|secret|password)=)[^\s&'\"]+")
PASSWORD_IN_URL = re.compile(r"(://[^/\s:@]*:)[^/\s@]+@")
MIN_SECRET_CHARS = 8
# Secrets that came another way than the environment, such as from the host of a connector.
_other_secrets: set[str] = set()
HIDDEN = "[hidden]"

# Folders many images keep their program in, which say nothing about which bot it is.
NAMELESS_FOLDERS = frozenset({"", "app", "src", "bot"})
STANDARD_LIBRARY = sysconfig.get_paths()["stdlib"]


class OwnLines(logging.Filter):
    """The library's and the program's own lines from `level` up, anything else installed from warning up.
    httpx names every address it calls at info, keys included."""

    def __init__(self, level: int) -> None:
        super().__init__()
        self.level = level

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING or record.name.split(".")[0] in ("slimbots", "bot"):
            return record.levelno >= self.level
        installed = "site-packages" in record.pathname or record.pathname.startswith(STANDARD_LIBRARY)
        return not installed and record.levelno >= self.level


def _printed_elsewhere(record: logging.LogRecord) -> bool:
    """Whether the program gave this record's logger, or one above it but the root, a handler that prints it already."""
    logger: logging.Logger | None = logging.getLogger(record.name)
    while logger is not None and logger.parent is not None:
        if any(record.levelno >= handler.level and not isinstance(handler, logging.NullHandler) for handler in logger.handlers):
            return True
        logger = logger.parent
    return False


class Repeats(logging.Filter):
    """Lets the 1st, 10th, 100th... of one identical line through with its count, and starts again after a quiet day."""

    def __init__(self) -> None:
        super().__init__()
        self._seen: dict[tuple[str, int, str, str], tuple[int, float, str]] = {}

    def filter(self, record: logging.LogRecord) -> bool:
        error = record.exc_info[1] if record.exc_info else None
        key = (record.name, record.levelno, record.getMessage(), _place(error) if error else "")
        count, last, since = self._seen.pop(key, (0, 0.0, ""))
        if not count or record.created - last > getattr(record, "quiet_seconds", QUIET_SECONDS):
            count, since = 0, time.strftime("%d %b %H:%M", time.localtime(record.created))
        count += 1
        self._seen[key] = (count, record.created, since)
        if len(self._seen) > MAX_KINDS:
            del self._seen[next(iter(self._seen))]
        record.repeats = f" ({count} times since {since})" if count > 1 else ""
        return str(count).strip("0") == "1"


def _place(err: BaseException) -> str:
    """The error's class and the line that raised it, so two bugs behind one message stay two kinds."""
    trace = err.__traceback__
    while trace is not None and trace.tb_next is not None:
        trace = trace.tb_next
    where = f"{trace.tb_frame.f_code.co_filename}:{trace.tb_lineno}" if trace is not None else ""
    return f"{type(err).__name__} {where}"


class LineFormatter(logging.Formatter):
    def __init__(self, bot: str) -> None:
        super().__init__(LINE, TIME)
        self.bot = bot

    def format(self, record: logging.LogRecord) -> str:
        record.bot = self.bot or "bot"
        record.repeats = getattr(record, "repeats", "")
        return blank_secrets(super().format(record))


def remember_secrets(settings: Mapping[str, Any]) -> None:
    """Has the secrets among `settings`, by their names, blanked as those in the environment are."""
    _other_secrets.update(_secrets_in(settings))


def _secrets_in(settings: Mapping[str, Any]) -> set[str]:
    return {
        value for name, value in settings.items()
        if isinstance(value, str) and len(value) >= MIN_SECRET_CHARS and SECRET_NAME.search(name)
    }


def blank_secrets(text: str) -> str:
    """`text` without the value of any setting whose name says it is a secret, nor anything shaped like a key."""
    for value in sorted(_secrets_in(os.environ) | _other_secrets, key=len, reverse=True):
        text = text.replace(value, HIDDEN)
    text = PASSWORD_IN_URL.sub(rf"\1{HIDDEN}@", text)
    return SECRET_SHAPE.sub(rf"\1{HIDDEN}", text)


def _program_folder() -> str:
    """The name of the folder the program is in, or "" when that folder names nothing."""
    folder = Path(sys.argv[0]).resolve().parent.name
    return "" if folder in NAMELESS_FOLDERS else folder


def setup_logging(bot: str | None = None) -> bool:
    """Sends every logger to stderr in one format, from `SLIMM_LOG_LEVEL` up.
    Does nothing, and returns False, when the root logger has a handler; one on another logger keeps its lines to itself."""
    root = logging.getLogger()
    if root.handlers:
        return False
    word = os.environ.get("SLIMM_LOG_LEVEL") or "info"
    level = LEVELS.get(word.strip().lower(), logging.INFO)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(LineFormatter(bot or _program_folder()))
    handler.addFilter(lambda record: not _printed_elsewhere(record))
    handler.addFilter(OwnLines(level))
    handler.addFilter(Repeats())
    root.addHandler(handler)
    root.setLevel(min(level, logging.WARNING))
    if word.strip().lower() not in LEVELS:
        logging.getLogger("slimbots").warning("SLIMM_LOG_LEVEL is %r, not one of %s; using info", word, ", ".join(LEVELS))
    return True


def name_nameless(username: str | None) -> None:
    """Puts the account's name in the lines of a program whose folder names nothing, such as an image's `/app`."""
    for handler in logging.getLogger().handlers:
        if isinstance(handler.formatter, LineFormatter) and not handler.formatter.bot:
            handler.formatter.bot = username or ""
