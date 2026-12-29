"""Every bot posts through the library, which mentions nobody unless the bot names them; a new bot is held to both."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import check_bot_pr as c  # noqa: E402

BOTS = ROOT / "bots"
FIRST_SAFE_RELEASE = (0, 30, 0)
# bots/ping has no library on purpose, and posts one fixed reply.
RAW_POSTERS = {"ping/bot.py"}


def sources():
    return sorted(p for p in BOTS.glob("*/*.py") if not p.name.startswith(("test_", "fake")))


def writes_a_message(call: ast.Call) -> bool:
    """A REST call by hand that posts or edits a message's text."""
    words = [n.value for arg in call.args for n in ast.walk(arg) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    return bool({"POST", "PATCH"} & set(words)) and any(re.search(r"/messages(/?$)", word) for word in words)


def test_no_bot_writes_a_message_past_the_library():
    found = {
        str(path.relative_to(BOTS)) for path in sources()
        for node in ast.walk(ast.parse(path.read_text())) if isinstance(node, ast.Call) and writes_a_message(node)
    }
    assert found == RAW_POSTERS


def test_the_one_bot_without_the_library_posts_only_a_fixed_word():
    text = (BOTS / "ping" / "bot.py").read_text()
    reply = re.search(r'^REPLY = "([^"]*)"$', text, re.MULTILINE)
    assert reply and "@" not in reply[1]
    assert re.findall(r"(?<!def )\bsend\(frame\[[^\]]*\], (\w+)\)", text) == ["REPLY"]


def test_every_bot_on_the_library_asks_for_a_release_that_limits_mentions():
    old = []
    for path in sorted(BOTS.glob("*/requirements.txt")):
        floor = c.pinned_floor(path.read_text())
        if floor is not None and floor < FIRST_SAFE_RELEASE:
            old.append(path.parent.name)
    assert not old, f"pin slim-m>={c.dotted(FIRST_SAFE_RELEASE)} in: {', '.join(old)}"
