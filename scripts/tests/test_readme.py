"""The root README names every bot, so a new one can be found."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_the_table_has_a_line_for_every_folder_under_bots():
    listed = re.findall(r"^\| \[`bots/([\w-]+)`\]\(bots/\1/\) \| \S", (ROOT / "README.md").read_text(), re.MULTILINE)
    folders = [p.name for p in (ROOT / "bots").iterdir() if p.is_dir() and any(p.glob("*.py"))]
    assert sorted(listed) == sorted(folders)
