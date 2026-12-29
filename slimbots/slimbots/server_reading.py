"""Which `@` slim-m's server reads as a mention: a port of code_fences.rs and mention_grammar.rs.
Two readings, the released server's (0.138.0) and the next one's; keep both until no old server is left."""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Iterator

_FENCE = "```"
_MESSAGE_LINK = "slimm://message?"
_SPACES = "\t\n\x0b\x0c\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_FENCE_OPEN = re.compile(rf"```[A-Za-z0-9_+#-]*[{_SPACES}]*")
_CODE_SPAN = re.compile(r"`[^`\n]+`")
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_LINK_ADDRESS = re.compile(rf"[^{_SPACES}]+")

Span = tuple[int, int]


def mentions_read(text: str) -> Iterator[tuple[int, str]]:
    """Each `(index of the @, "@name" or "@[Role]")` either server reads in `text`, which is text as stored."""
    blocks = _fenced_blocks(text)
    for filler, code_spans in ((" ", _released_code_spans), ("\n", _next_code_spans)):
        prose, at = _without(text, range(len(text)), blocks, filler)
        lines = prose.split("\n")
        spans, start = [], 0
        for line in lines:
            spans += [(start + low, start + high) for low, high in code_spans(line)]
            start += len(line) + 1
        prose, at = _without(prose, at, spans, " ")
        for where, mention in (*_usernames(prose), *_roles(prose)):
            yield at[where], mention


def _without(text: str, at, spans: list[Span], filler: str) -> tuple[str, list[int]]:
    """`text` with each span turned into `filler`, and where each remaining character came from."""
    out, origin, done = [], [], 0
    for start, end in spans:
        out += [text[done:start], filler]
        origin += [*at[done:start], -1]
        done = end
    return "".join([*out, text[done:]]), [*origin, *at[done:]]


def _escaped(text: str, at: int) -> bool:
    before = at
    while before and text[before - 1] == "\\":
        before -= 1
    return (at - before) % 2 == 1


def _usernames(prose: str) -> Iterator[tuple[int, str]]:
    done = 0
    for at, char in enumerate(prose):
        if char != "@" or at < done or _escaped(prose, at):
            continue
        name = _NAME.match(prose, at + 1)
        if name:
            kept = name[0].rstrip(".-")
            done = at + 1 + len(kept)
            yield at, "@" + kept


def _roles(prose: str) -> Iterator[tuple[int, str]]:
    done = 0
    while (at := prose.find("@[", done)) != -1:
        done = at + 2
        if _escaped(prose, at):
            continue
        end = re.compile(r"[\n\]]").search(prose, done)
        if end is None:
            return
        if end[0] == "]":
            name = prose[done : end.start()].strip()
            if name:
                yield at, f"@[{name}]"
        done = end.end() if end[0] == "]" else end.start()


def _released_code_spans(line: str) -> list[Span]:
    return [span.span() for span in re.finditer(r"`[^`]+`", line)]


def _next_code_spans(line: str) -> list[Span]:
    """A backtick inside a role mention or a message link belongs to that; an escaped one is text."""
    spans: list[Span] = []
    last_bracket = max(line.rfind("]"), 0)
    done = 0
    for found in re.finditer(r"[`@s]", line):
        at, mark = found.start(), found[0]
        if at < done:
            continue
        if mark == "s":
            done = at + _message_link_length(line, at)
        elif _escaped(line, at):
            continue
        elif mark == "@" and at < last_bracket:
            done = at + _role_length(line, at)
        elif mark == "`" and (code := _CODE_SPAN.match(line, at)):
            spans.append(code.span())
            done = code.end()
    return spans


def _role_length(line: str, at: int) -> int:
    end = line.find("]", at + 2) if line.startswith("@[", at) else -1
    if end == -1 or all(char.isspace() or char == "\ufeff" for char in line[at + 2 : end]):
        return 0
    return end + 1 - at


def _message_link_length(line: str, at: int) -> int:
    before = line[at - 1] if at else ""
    if (before.isascii() and before.isalnum()) or before == "_" or not line.startswith(_MESSAGE_LINK, at):
        return 0
    address = _LINK_ADDRESS.match(line, at + len(_MESSAGE_LINK))
    return address.end() - at if address else 0


def _closes_at(line: str) -> int | None:
    at = line.find(_FENCE)
    if at == -1:
        return None
    rest = line[at + 3 :]
    return at if not rest.strip(_SPACES) or _FENCE_OPEN.fullmatch(rest) else None


def _own_line_blocks(text: str) -> dict[int, int]:
    """Blocks whose two marks each begin a line: where each opens, to where it ends."""
    found: dict[int, int] = {}
    closer: tuple[int, int] | None = None
    end = len(text)
    for line in reversed(text.split("\n")):
        start = end - len(line)
        if closer and closer[1] == 0 and _FENCE_OPEN.fullmatch(line):
            found[start] = closer[0] + 3
        closes = _closes_at(line)
        if closes is not None:
            closer = (start, closes)
        end = max(start - 1, 0)
    return found


def _is_in_passing(text: str, at: int) -> bool:
    """Whether the mark at `at` stands between the words of a line and so may only be spoken of."""
    line = text[at:].split("\n", 1)[0]
    return at != 0 and text[at - 1] != "\n" and not _FENCE_OPEN.fullmatch(line)


def _inside_emphasis(text: str, words_from: int, at: int, end: int) -> bool:
    """Whether a block on one line stands in bold or struck words, which would come apart around it."""
    if "\n" in text[at:end]:
        return False
    start = text.rfind("\n", 0, at) + 1
    stop = text.find("\n", start)
    line = text[start : stop if stop != -1 else len(text)]
    for mark in (r"\*\*", "~~"):
        marks = [start + found.start() for found in re.finditer(mark, line)]
        opened = bisect_left(marks, at) - bisect_left(marks, min(words_from, at))
        if opened % 2 == 1 and bisect_left(marks, end) < len(marks):
            return True
    return False


def _inline_block_start(text: str, words_from: int, at: int, inside: str) -> int | None:
    """Where the block opened in passing at `at` begins, its quote mark included; None for an empty one."""
    if not inside.strip(_SPACES):
        return None
    line = text[words_from:at].rsplit("\n", 1)[-1]
    return at - len(line) if line.strip(" ") in (">", ">>>") else at


def _fenced_blocks(text: str) -> list[Span]:
    """Reads the marks from left to right; one that nothing closes is plain text."""
    spans: list[Span] = []
    if _FENCE not in text:
        return spans
    own_lines = _own_line_blocks(text)
    last_bars = text.rfind("||")
    at = words_from = counted = 0
    in_spoiler = False
    while (at := text.find("`", at)) != -1:
        if _escaped(text, at):
            at += 1
            continue
        if not text.startswith(_FENCE, at):
            code = _CODE_SPAN.match(text, at)
            at = code.end() if code else at + 1
            continue
        if at in own_lines:
            start, end = at, own_lines[at]
        else:
            close = text.find(_FENCE, at + 3)
            if close == -1:
                break
            if close in own_lines and _is_in_passing(text, at):
                at += 3
                continue
            end = close + 3
            in_spoiler ^= text[counted:at].count("||") % 2 == 1
            counted = end
            kept = (in_spoiler and last_bars >= end) or _inside_emphasis(text, words_from, at, end)
            found = None if kept else _inline_block_start(text, words_from, at, text[at + 3 : close])
            if found is None:
                at = end
                continue
            start = found
        spans.append((start, end))
        at = words_from = counted = end
        in_spoiler = False
    return spans
