"""The list the app reads: every bot is in it or left out for a reason, and nothing in it promises what the bot does not do."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import check_catalogue  # noqa: E402

CATALOGUE = json.loads((ROOT / "bots" / "catalogue.json").read_text())
BOTS = {bot["id"]: bot for bot in CATALOGUE["bots"]}
README = "Settings: `GREETER_MESSAGE`. It needs `MANAGE_ROLES`."


@pytest.fixture
def repo(tmp_path):
    """A repo with one bot whose catalogue passes, and a way to change that catalogue."""
    write(tmp_path / "slimbots/pyproject.toml", 'version = "0.32.1"\n')
    write(tmp_path / "slimbots/slimbots/permissions.py", (ROOT / "slimbots/slimbots/permissions.py").read_text())
    write(tmp_path / "bots/greeter/bot.py", "")
    write(tmp_path / "bots/greeter/README.md", README)
    write(tmp_path / "bots/catalogue.json", json.dumps({"version": "0.32", "bots": [a_bot()]}))
    return tmp_path


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def a_bot(**changed):
    setting = {"name": "GREETER_MESSAGE", "label": "Text", "required": True, "secret": False, "example": "Welcome!"}
    bot = {
        "id": "greeter", "name": "Greeter", "summary": "Welcomes new members.", "permissions": ["SEND_MESSAGES"],
        "settings": [setting], "next": "Type !welcome here.",
    }
    return bot | changed


def a_setting(**changed):
    return a_bot(settings=[a_bot()["settings"][0] | changed])


def problems_of(repo, *bots, version="0.32"):
    write(repo / "bots/catalogue.json", json.dumps({"version": version, "bots": list(bots)}))
    return "\n".join(check_catalogue.check(repo))


def test_the_catalogue_of_this_repo_passes():
    assert check_catalogue.check(ROOT) == []


def test_a_right_catalogue_passes(repo):
    assert problems_of(repo, a_bot()) == ""


@pytest.mark.parametrize(
    ("bot", "problem"),
    [
        (a_bot(permissions=["MANAGE_SERVER"]), "README does not say that it needs MANAGE_SERVER"),
        (a_bot(permissions=["MANAGE_EVERYTHING"]), "not a permission"),
        (a_bot(summary="word " * 13), "more than 12 words"),
        (a_bot(next=""), "next is not one line"),
        (a_bot(extra="field"), "has the fields"),
        (a_setting(name="GREETER_TYPO"), "does not name the setting GREETER_TYPO"),
        (a_setting(secret=True), "secret, so it has no example"),
        (a_setting(required="yes"), "true or false"),
        (a_setting(kind="role"), "the only kind is channel"),
        (a_bot(id="gretter"), "gretter: no such bot"),
    ],
)
def test_a_wrong_entry_is_named(repo, bot, problem):
    assert problem in problems_of(repo, bot)


def test_the_version_is_the_tag_of_the_images(repo):
    assert "tagged 0.32" in problems_of(repo, a_bot(), version="0.31")


def test_a_bot_is_listed_once_and_none_is_forgotten(repo):
    assert "listed twice" in problems_of(repo, a_bot(), a_bot())
    assert "greeter: add it to bots/catalogue.json" in problems_of(repo)


def test_no_reason_outlives_its_bot():
    assert set(check_catalogue.LEFT_OUT) <= set(check_catalogue.image_bots(ROOT))


@pytest.mark.parametrize("bot", sorted(BOTS))
def test_with_the_required_settings_filled_in_only_the_token_is_missing(bot, tmp_path):
    """The app asks for these and nothing else, so a bot that stopped for another one could not be set up there."""
    given = {setting["name"]: a_value(setting) for setting in BOTS[bot]["settings"] if setting["required"]}
    env = given | {
        "PATH": os.environ["PATH"], "PYTHONPATH": str(ROOT / "slimbots"), "PYTHONDONTWRITEBYTECODE": "1",
        "SLIMM_URL": "https://your.space", "SLIMM_DB_PATH": str(tmp_path / "bot.db"),
    }
    run = subprocess.run([sys.executable, "bot.py"], cwd=ROOT / "bots" / bot, env=env, capture_output=True, text=True, timeout=60, check=False)
    said = run.stdout + run.stderr
    assert re.findall(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b", said) == ["SLIMM_BOT_TOKEN"], said


def a_value(setting):
    return "0198a4c8-0000-7000-8000-000000000001" if setting.get("kind") == "channel" else setting["example"] or "a-key"
