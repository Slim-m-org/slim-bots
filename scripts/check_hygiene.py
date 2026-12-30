#!/usr/bin/env python3
"""Repo rules CI enforces on contributed text: no em dash, no emoji, no invisible characters, plain comments one line, no print in a bot."""

from __future__ import annotations

import ast
import importlib.util
import io
import re
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXCLUDE_DIRS = {".git", "__pycache__", "node_modules", "smoke-transcripts", "LICENSES"}
TEXT_SUFFIXES = {".py", ".md", ".txt", ".json", ".yml", ".yaml", ".toml"}
EM_DASH = chr(0x2014)
GLYPH_RANGES = ((0x2190, 0x21FF), (0x2300, 0x23FF), (0x25A0, 0x27BF), (0x2B00, 0x2BFF), (0xFE0F, 0xFE0F), (0x1F000, 0x1FAFF))
LOCKFILE = re.compile(r".*\.lock\.txt")
ALLOWED_CONTROLS = {"\t", "\n"}


def _load_hidden_chars():
    """Loads slimbots/hidden_chars.py by path so the gate needs neither slimbots installed nor its runtime deps."""
    spec = importlib.util.spec_from_file_location("_hidden_chars", ROOT / "slimbots" / "slimbots" / "hidden_chars.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


is_hidden_char = _load_hidden_chars().is_hidden_char


def tracked_text_files(root: Path = ROOT) -> list[Path]:
    found = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if not path.is_file() or any(part in EXCLUDE_DIRS or part.endswith(".egg-info") for part in rel.parts):
            continue
        if path.suffix in TEXT_SUFFIXES and not LOCKFILE.fullmatch(path.name):
            found.append(path)
    return found


def character_problems(path: Path, text: str) -> list[str]:
    problems = []
    for number, line in enumerate(text.split("\n"), 1):
        if EM_DASH in line:
            problems.append(f"{path}:{number}: em dash, use a plain hyphen")
        if any(lo <= ord(ch) <= hi for ch in line for lo, hi in GLYPH_RANGES):
            problems.append(f"{path}:{number}: emoji or decorative glyph")
    return problems + hidden_char_problems(path, text)


def hidden_char_problems(path: Path, text: str) -> list[str]:
    """Walks the raw text, since splitlines() would treat U+2028 and U+2029 as line breaks and hide them."""
    problems = []
    number = 1
    for ch in text:
        if ch == "\n":
            number += 1
        elif ch not in ALLOWED_CONTROLS and is_hidden_char(ch):
            problems.append(f"{path}:{number}: invisible character U+{ord(ch):04X}, write it as a \\u escape")
    return problems


def comment_run_problems(path: Path, text: str) -> list[str]:
    """Flags two or more consecutive own-line `#` comments; shebangs, pragmas and trailing comments do not count."""
    lines = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            own_line = tok.type == tokenize.COMMENT and not tok.line[: tok.start[1]].strip()
            if own_line and not tok.start[0] == 1 and not re.match(r"#\s*(noqa|type:|pyright:|pragma)", tok.string):
                lines.append(tok.start[0])
    except (tokenize.TokenError, IndentationError):
        return []
    return [f"{path}:{b}: plain comment runs past one line" for a, b in zip(lines, lines[1:]) if b == a + 1]


def print_problems(path: Path, text: str) -> list[str]:
    """Flags `print(...)` in a bot: `bot.log` adds the time and the level and leaves keys out. `bots/ping` runs without the library."""
    if path.parts[0] != "bots" or path.parts[1] == "ping" or path.name.startswith("test_"):
        return []
    calls = [node for node in ast.walk(ast.parse(text)) if isinstance(node, ast.Call)]
    printed = [call.lineno for call in calls if isinstance(call.func, ast.Name) and call.func.id == "print"]
    return [f"{path}:{number}: print in a bot, use bot.log" for number in sorted(printed)]


def check(root: Path = ROOT) -> list[str]:
    problems = []
    for path in tracked_text_files(root):
        text = path.read_text(encoding="utf-8")
        problems += character_problems(path.relative_to(root), text)
        if path.suffix == ".py":
            problems += comment_run_problems(path.relative_to(root), text)
            problems += print_problems(path.relative_to(root), text)
    return problems


def main() -> int:
    problems = check()
    for p in problems:
        print(f"FAIL: {p}")
    print("hygiene: ok" if not problems else f"hygiene: {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
