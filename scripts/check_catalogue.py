#!/usr/bin/env python3
"""Checks bots/catalogue.json, the list the slim-m app reads to offer these bots; its fields are described in docs/shipping-a-bot.md."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bot_images import NO_IMAGE, image_bots  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
MAX_WORDS = 12
BOT_FIELDS = {"id", "name", "summary", "permissions", "settings", "next"}
SETTING_FIELDS = {"name", "label", "required", "secret", "example"}
# What any member may do in an open channel, so a README need not ask for it.
ORDINARY = {"VIEW_CHANNEL", "SEND_MESSAGES", "ATTACH_FILES", "ADD_REACTIONS"}

# A bot with an image that the app does not offer, because a form and a token are not enough to set it up.
LEFT_OUT = {
    "homelab": "shows one of several services, each with settings of its own",
    "minecraft": "reads the log file of a server on the same machine",
    "roles": "asks for role ids, which the app does not show",
    "uptime-relay": "listens for other programs, so it needs an open port",
}


def main() -> int:
    problems = check(ROOT)
    for problem in problems:
        print(problem)
    print(f"bots/catalogue.json: {'ok' if not problems else f'{len(problems)} problem(s)'}")
    return 1 if problems else 0


def check(root: Path) -> list[str]:
    try:
        catalogue = json.loads((root / "bots/catalogue.json").read_text(encoding="utf-8"))
    except json.JSONDecodeError as err:
        return [f"not JSON: {err}"]
    ids = [bot.get("id") for bot in catalogue["bots"]]
    problems = check_version(catalogue.get("version"), root) + check_who_is_listed(ids, root)
    permissions = known_permissions(root)
    for bot in catalogue["bots"]:
        if bot.get("id") in image_bots(root):
            problems += [f"{bot['id']}: {p}" for p in check_bot(bot, permissions, readme(bot["id"], root))]
    return problems


def check_version(version: object, root: Path) -> list[str]:
    pyproject = (root / "slimbots/pyproject.toml").read_text(encoding="utf-8")
    library = re.search(r'^version = "(\d+\.\d+)', pyproject, re.MULTILINE)
    if library and version == library[1]:
        return []
    return [f"version is {version!r}, but the images of this library are tagged {library[1] if library else '?'}"]


def check_who_is_listed(ids: list, root: Path) -> list[str]:
    problems = [f"{bot}: listed twice" for bot in sorted({i for i in ids if ids.count(i) > 1})]
    if ids != sorted(ids):
        problems.append("the bots are not in alphabetical order")
    with_image = image_bots(root)
    problems += [f"{bot}: {NO_IMAGE.get(bot, 'no such bot')}, so there is no image to offer" for bot in ids if bot not in with_image]
    problems += [f"{bot}: listed here and in LEFT_OUT" for bot in ids if bot in LEFT_OUT]
    problems += [f"{bot}: add it to bots/catalogue.json, or to LEFT_OUT with the reason" for bot in with_image if bot not in ids and bot not in LEFT_OUT]
    return problems


def check_bot(bot: dict, permissions: set[str], text: str) -> list[str]:
    if bot.keys() != BOT_FIELDS:
        return [f"has the fields {sorted(bot)}, not {sorted(BOT_FIELDS)}"]
    problems = [p for field in ("name", "summary", "next") for p in check_line(field, bot[field])]
    for permission in bot["permissions"]:
        if permission not in permissions:
            problems.append(f"{permission} is not a permission in slimbots/permissions.py")
        elif permission not in ORDINARY and not names_permission(text, permission):
            problems.append(f"its README does not say that it needs {permission}")
    for setting in bot["settings"]:
        problems += check_setting(setting, text)
    return problems


def check_setting(setting: dict, text: str) -> list[str]:
    name = setting.get("name", "?")
    if setting.keys() - {"kind"} != SETTING_FIELDS:
        return [f"{name} has the fields {sorted(setting)}, not {sorted(SETTING_FIELDS)} and at most kind"]
    problems = check_line(f"label of {name}", setting["label"])
    if not re.search(rf"\b{re.escape(name)}\b", text):
        problems.append(f"its README does not name the setting {name}")
    if not (isinstance(setting["required"], bool) and isinstance(setting["secret"], bool) and isinstance(setting["example"], str)):
        problems.append(f"{name}: required and secret are true or false, example is text")
    if setting["secret"] and setting["example"]:
        problems.append(f"{name} is secret, so it has no example")
    if setting.get("kind", "channel") != "channel":
        problems.append(f"{name}: the only kind is channel, a setting that holds a channel id")
    return problems


def check_line(what: str, text: object) -> list[str]:
    if not isinstance(text, str) or not text.strip() or not text.isprintable():
        return [f"{what} is not one line of text"]
    return [f"{what} has more than {MAX_WORDS} words"] if len(text.split()) > MAX_WORDS else []


def names_permission(text: str, permission: str) -> bool:
    """A README writes it as in the code (MANAGE_ROLES) or as the app shows it (Manage Roles)."""
    return permission in text or permission.replace("_", " ").lower() in text.lower()


def known_permissions(root: Path) -> set[str]:
    source = (root / "slimbots/slimbots/permissions.py").read_text(encoding="utf-8")
    return set(re.findall(r"^    ([A-Z_]+) = 1 << \d+", source, re.MULTILINE))


def readme(bot: str, root: Path) -> str:
    return (root / "bots" / bot / "README.md").read_text(encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
