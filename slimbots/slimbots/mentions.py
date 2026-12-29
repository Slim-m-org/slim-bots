"""Keeps a bot's own message from mentioning anybody it did not ask to; reads text as slim-m's server does (mention_grammar.rs, code_fences.rs).
A bot names what it means to mention, spelled as written: `mentions=[member.mention(), "@[Core Team]"]`; see docs/framework.md."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator

_BIDI_OVERRIDES = "\u202d\u202e"
_FENCE_SPACE = r"[\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*"
_FENCE_OPEN = re.compile(rf"```[A-Za-z0-9_+#-]*{_FENCE_SPACE}")
_FENCE_CLOSE = re.compile(rf"```{_FENCE_SPACE}")
_CODE_SPAN = re.compile(r"`[^`]+`")
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_ROLE = re.compile(r"\[([^\]\n]*)\]")
_URL = re.compile(r"https?://\S+")


def as_stored(text: str) -> str:
    """`text` as the server stores it: it drops control characters and bidi overrides before it looks for mentions."""
    def rewrites(char: str) -> bool:
        return char in _BIDI_OVERRIDES or (char not in "\n\t" and unicodedata.category(char) == "Cc")

    if not any(map(rewrites, text)):
        return text
    return "".join(char for char in text.replace("\r\n", "\n").replace("\r", "\n") if not rewrites(char))


def _prose_spans(text: str) -> Iterator[tuple[int, int]]:
    """The stretches of `text` outside fenced blocks and inline code."""
    lines = text.split("\n")
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line) + 1)
    index = 0
    while index < len(lines):
        if _FENCE_OPEN.fullmatch(lines[index]):
            close = next((j for j in range(index + 1, len(lines)) if _FENCE_CLOSE.fullmatch(lines[j])), None)
            if close is not None:
                index = close + 1
                continue
        at = 0
        for span in _CODE_SPAN.finditer(lines[index]):
            yield starts[index] + at, starts[index] + span.start()
            at = span.end()
        yield starts[index] + at, starts[index] + len(lines[index])
        index += 1


def _escaped(text: str, at: int) -> bool:
    return (at - len(text[:at].rstrip("\\"))) % 2 == 1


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


def limit_mentions(text: str, allowed: Iterable[str] = ()) -> str:
    """`text` with every mention not in `allowed` turned into plain words; inside a link the `@` becomes `%40`.
    Code is left as it is, since nothing in it mentions; applying it twice changes nothing."""
    text = as_stored(text)
    if "@" not in text:
        return text
    wanted = {mention.casefold() for mention in allowed}
    links = [link.span() for link in _URL.finditer(text)]
    out: list[str] = []
    done = 0
    for start, end in _prose_spans(text):
        for at in (i for i in range(start, end) if text[i] == "@"):
            mention = None if _escaped(text, at) else _mention_at(text, at)
            if mention is None or mention.casefold() in wanted:
                continue
            in_link = any(low <= at < high for low, high in links)
            out += [text[done:at], "%40" if in_link else "\\@"]
            done = at + 1
    return "".join([*out, text[done:]])
