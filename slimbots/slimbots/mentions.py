"""Keeps a bot's own message from mentioning anybody it did not ask to; `server_reading` says what the server would read.
A bot names what it means to mention, spelled as written: `mentions=[member.mention(), "@[Core Team]"]`; see docs/framework.md."""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Iterable

from .server_reading import mentions_read
from .text import clip

log = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 4000
_BIDI_OVERRIDES = "\u202d\u202e"
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_ROLE = re.compile(r"\[([^\]\n]*)\]")
_URL = re.compile(r"https?://\S+")
_URL_LOGIN = re.compile(r"https?://([A-Za-z0-9._~%!$&'()*+,;=:@-]*@)")


def as_stored(text: str) -> str:
    """`text` as the server stores it: it drops control characters and bidi overrides before it looks for mentions."""
    def rewrites(char: str) -> bool:
        return char in _BIDI_OVERRIDES or (char not in "\n\t" and unicodedata.category(char) == "Cc")

    if not any(map(rewrites, text)):
        return text
    return "".join(char for char in text.replace("\r\n", "\n").replace("\r", "\n") if not rewrites(char))


def _mention_at(text: str, at: int) -> str | None:
    """The mention the `@` at `at` opens, as `@name` or `@[Role]`, else None."""
    role = _ROLE.match(text, at + 1)
    if role:
        return f"@[{role[1].strip()}]" if role[1].strip() else None
    name = _NAME.match(text, at + 1)
    return "@" + name[0].rstrip(".-") if name else None


def written_mentions(text: str) -> list[str]:
    """Every mention written in `text`, for an operator's own template that is meant to reach whom it names."""
    found = (_mention_at(text, at) for at, char in enumerate(text) if char == "@")
    return [mention for mention in found if mention]


def _break_at(at: int, found: set[int], logins: list[tuple[int, int]], links: list[tuple[int, int]]) -> tuple[int, int, str]:
    """The edit that stops the `@` at `at` mentioning: a link loses its login part or gets `%40`, other text a backslash."""
    login = next((span for span in logins if span[0] <= at < span[1]), None)
    if login and login[1] - 1 in found:
        return (*login, "")
    return (at, at + 1, "%40" if any(low <= at < high for low, high in links) else "\\@")


def limit_mentions(text: str, allowed: Iterable[str] = ()) -> str:
    """`text` with every mention not in `allowed` turned into plain words, in all the server does not read as code.
    Applying it twice changes nothing."""
    text = as_stored(text)
    wanted = {mention.casefold() for mention in allowed}
    while "@" in text:
        found = {at for at, mention in mentions_read(text) if mention.casefold() not in wanted}
        if not found:
            break
        logins = [url.span(1) for url in _URL_LOGIN.finditer(text)]
        links = [url.span() for url in _URL.finditer(text)]
        for start, end, instead in sorted({_break_at(at, found, logins, links) for at in found}, reverse=True):
            text = text[:start] + instead + text[end:]
    return text


def cut_message(text: str) -> str:
    """`text` as long as the server takes it in one message; a cut is said in the log."""
    if len(text) > MAX_MESSAGE_CHARS:
        _note_cut(len(text))
    return clip(text, MAX_MESSAGE_CHARS)


def _note_cut(length: int) -> None:
    log.warning("a message of %d characters was cut to %d; slimbots.text.pages makes several of one", length, MAX_MESSAGE_CHARS)


def limit_message(text: str, allowed: Iterable[str] = ()) -> str:
    """`limit_mentions`, cut to what the server takes; escaping can make a text that fits too long as well."""
    allowed = tuple(allowed)
    kept = as_stored(text)
    limited = limit_mentions(kept, allowed)
    if len(limited) <= MAX_MESSAGE_CHARS:
        return limited
    _note_cut(len(limited))
    while len(limited) > MAX_MESSAGE_CHARS:
        kept = clip(kept, len(kept) - (len(limited) - MAX_MESSAGE_CHARS))
        limited = limit_mentions(kept, allowed)
    return limited
