"""The icon.png beside a bot's program: uploaded to a bare account, never over somebody else's choice."""

import logging
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from slimbots import Bot, cursor, look
from slimbots.http import ApiError
from slimbots.testing import FakeAsyncClient

PNG = b"\x89PNG\r\n\x1a\nicon"
NEWER = b"\x89PNG\r\n\x1a\nnewer icon"
OWN = b"GIF89athe admin's"


class Server:
    """The one account's picture, as GET /me and POST /me/avatar tell it."""

    def __init__(self):
        self.picture = None
        self.stamp = None
        self.uploads = []
        self.clock = 1000

    def set(self, data):
        self.clock += 1
        self.picture, self.stamp = data, self.clock

    def remove(self):
        self.picture = self.stamp = None


class Client(FakeAsyncClient):
    def __init__(self, server, me_id):
        super().__init__(me_id=me_id)
        self.server = server
        self.respond("GET", "/me", lambda: {"id": me_id, "avatar_updated_at": server.stamp})

    async def set_avatar(self, picture):
        self.server.uploads.append(picture)
        self.server.set(picture)
        return {"avatar_updated_at": self.server.stamp}


@pytest.fixture
def program(tmp_path, monkeypatch):
    monkeypatch.delenv("SLIMM_BOT_AVATAR", raising=False)
    monkeypatch.delenv("SLIMM_BOT_BANNER", raising=False)
    monkeypatch.delenv("SLIMM_CONNECTOR", raising=False)
    (tmp_path / "bot.py").write_text("")
    (tmp_path / "icon.png").write_bytes(PNG)
    monkeypatch.setattr(sys.modules["__main__"], "__file__", str(tmp_path / "bot.py"), raising=False)
    return tmp_path


def _start(tmp_path, server, *, me_id="bot-1"):
    """A bot as a fresh process has it: nothing in memory, the same state file."""
    bot = Bot()
    bot.client = Client(server, me_id)
    bot.me_id = me_id
    bot._cursor_conn = sqlite3.connect(tmp_path / "state.db", isolation_level=None)
    cursor.init_table(bot._cursor_conn)
    return bot


async def _run(tmp_path, server, **kwargs):
    await look.apply_configured(_start(tmp_path, server, **kwargs))


async def test_a_bare_account_gets_the_icon_once(program):
    server = Server()
    await _run(program, server)
    restarted = _start(program, server)
    await look.apply_configured(restarted)
    assert server.uploads == [PNG]
    assert restarted.client.calls == []


async def test_a_picture_set_by_somebody_else_is_kept_and_not_replaced_once_removed(program):
    server = Server()
    server.set(OWN)
    await _run(program, server)
    server.remove()
    await _run(program, server)
    assert server.uploads == []


async def test_a_removed_picture_is_not_brought_back(program):
    server = Server()
    await _run(program, server)
    server.remove()
    await _run(program, server)
    (program / "icon.png").write_bytes(NEWER)
    await _run(program, server)
    assert server.uploads == [PNG]
    assert server.picture is None


async def test_a_changed_icon_replaces_only_the_bots_own_upload(program):
    server = Server()
    await _run(program, server)
    (program / "icon.png").write_bytes(NEWER)
    await _run(program, server)
    await _run(program, server)
    assert server.uploads == [PNG, NEWER]


async def test_a_changed_icon_leaves_a_picture_set_over_the_bots(program):
    server = Server()
    await _run(program, server)
    server.set(OWN)
    (program / "icon.png").write_bytes(NEWER)
    await _run(program, server)
    assert server.uploads == [PNG]
    assert server.picture == OWN


@pytest.mark.parametrize("act", ["set", "clear"])
async def test_the_bots_own_code_setting_or_clearing_wins(program, act):
    server = Server()
    await _run(program, server)
    bot = _start(program, server)
    if act == "set":
        await bot.set_avatar(OWN)
    else:
        bot.client.respond("DELETE", "/me/avatar", None)
        await bot.clear_avatar()
        server.remove()
    (program / "icon.png").write_bytes(NEWER)
    await _run(program, server)
    assert NEWER not in server.uploads


async def test_an_account_the_bot_uploaded_to_before_this_rule_is_left_alone(program):
    server = Server()
    bot = _start(program, server)
    await bot.set_avatar(OWN)
    server.remove()
    await _run(program, server)
    assert server.uploads == [OWN]


async def test_two_accounts_on_one_state_file_are_remembered_apart(program):
    first, second = Server(), Server()
    second.set(OWN)
    await _run(program, first)
    await _run(program, second, me_id="bot-2")
    await _run(program, first)
    assert (first.uploads, second.uploads) == ([PNG], [])


async def test_a_server_that_does_not_say_whether_there_is_a_picture_is_left_alone(program):
    server = Server()
    bot = _start(program, server)
    bot.client.respond("GET", "/me", {"id": "bot-1"})
    await look.apply_configured(bot)
    assert server.uploads == []


async def test_a_refused_upload_is_one_line_and_is_tried_again_next_start(program, caplog):
    server = Server()
    bot = _start(program, server)

    async def refuse(picture):
        raise ApiError(404, "")

    bot.client.set_avatar = refuse
    with caplog.at_level(logging.WARNING):
        await look.apply_configured(bot)
    assert [record.getMessage().count("icon.png") for record in caplog.records] == [1]
    await _run(program, server)
    assert server.uploads == [PNG]


async def test_state_that_cannot_be_read_uploads_nothing(program, caplog):
    server = Server()
    bot = _start(program, server)
    bot._cursor_conn.close()
    with caplog.at_level(logging.WARNING):
        await look.apply_configured(bot)
    assert server.uploads == []
    assert "icon.png" in caplog.text


@pytest.mark.parametrize("value", ["off", " OFF "])
async def test_off_switches_the_icon_off(program, monkeypatch, value):
    monkeypatch.setenv("SLIMM_BOT_AVATAR", value)
    server = Server()
    bot = _start(program, server)
    await look.apply_configured(bot)
    assert bot.client.calls == [] and server.uploads == []


async def test_an_empty_setting_is_the_same_as_none(program, monkeypatch):
    monkeypatch.setenv("SLIMM_BOT_AVATAR", "")
    server = Server()
    await _run(program, server)
    assert server.uploads == [PNG]


async def test_a_named_file_wins_over_the_icon(program, monkeypatch):
    (program / "named.png").write_bytes(NEWER)
    monkeypatch.setenv("SLIMM_BOT_AVATAR", str(program / "named.png"))
    server = Server()
    await _run(program, server)
    assert server.uploads == [NEWER]


async def test_no_icon_and_a_connector_do_nothing(program):
    server = Server()
    bot = _start(program, server)
    bot.connector = True
    bot._host_settings = {}
    await look.apply_configured(bot)
    (program / "icon.png").unlink()
    bare = _start(program, server)
    await look.apply_configured(bare)
    assert bot.client.calls == [] and bare.client.calls == []


SHOW = "from slimbots import look\nprint(look.icon_beside_program())\n"


def _find(cwd, *args, stdin=None):
    done = subprocess.run(
        [sys.executable, *args], cwd=cwd, input=stdin, capture_output=True, text=True, timeout=30,
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(Path(look.__file__).parents[1]), str(cwd)])},
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_the_icon_is_found_beside_the_program_however_it_was_started(tmp_path):
    home = tmp_path / "bots" / "x"
    home.mkdir(parents=True)
    (home / "bot.py").write_text(SHOW)
    (home / "__init__.py").write_text("")
    (home / "icon.png").write_bytes(PNG)
    (tmp_path / "link.py").symlink_to(home / "bot.py")
    icon = str((home / "icon.png").resolve())

    assert _find(tmp_path, "bots/x/bot.py") == icon
    assert _find(tmp_path, "-m", "bots.x.bot") == icon
    assert _find(tmp_path, "link.py") == icon
    assert _find(home, "-c", SHOW) == "None"
    assert _find(home, "-", stdin=SHOW) == "None"
    assert _find(home, "-i", stdin=SHOW) == "None"


def test_every_bot_ships_a_small_square_still_png():
    bots = Path(__file__).resolve().parents[2] / "bots"
    folders = [folder for folder in sorted(bots.iterdir()) if (folder / "bot.py").is_file()]
    assert folders
    seen = {}
    for folder in folders:
        data = (folder / "icon.png").read_bytes()
        assert data.startswith(b"\x89PNG\r\n\x1a\n") and b"acTL" not in data, folder.name
        assert (int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")) == (512, 512), folder.name
        assert len(data) < 40_000, folder.name
        assert data not in seen, f"{folder.name} has the picture of {seen.get(data)}"
        seen[data] = folder.name
