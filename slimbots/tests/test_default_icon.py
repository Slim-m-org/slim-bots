"""The icon.png beside a bot's program: uploaded to a bare account, never over somebody else's choice."""

import asyncio
import logging
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from slimbots import Bot, cursor, default_icon, look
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
    """Answers the routes themselves, so the library's own request path runs."""

    def __init__(self, server, me_id):
        super().__init__(me_id=me_id)
        self.server = server
        self.respond("GET", "/me", lambda: {"id": me_id, "avatar_updated_at": server.stamp})

    async def call(self, method, path, body=None, **kwargs):
        if (method, path) == ("POST", "/me/avatar") and (method, path) not in self._responses:
            self.server.uploads.append(kwargs["raw_body"])
            self.server.set(kwargs["raw_body"])
            return {"avatar_updated_at": self.server.stamp}
        return await super().call(method, path, body, **kwargs)


@pytest.fixture
def program(tmp_path, monkeypatch):
    monkeypatch.delenv("SLIMM_BOT_AVATAR", raising=False)
    monkeypatch.delenv("SLIMM_BOT_BANNER", raising=False)
    monkeypatch.delenv("SLIMM_CONNECTOR", raising=False)
    monkeypatch.setattr(default_icon, "RETRY_SECONDS", 0)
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


async def _apply(bot):
    """Both startup uploads, as a ready bot runs them."""
    await look.apply_configured(bot)
    bot._ready_dispatched.set()
    await default_icon.apply_icon(bot)


async def _run(tmp_path, server, **kwargs):
    await _apply(_start(tmp_path, server, **kwargs))


async def test_a_bare_account_gets_the_icon_once(program):
    server = Server()
    await _run(program, server)
    restarted = _start(program, server)
    await _apply(restarted)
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
    await _apply(bot)
    assert server.uploads == []


def _refusing(bot, status, *, stored=None, times=99):
    """POST /me/avatar fails `times` times; `stored` runs first, as a server that acted and then lost the answer."""
    tries = []

    def answer():
        tries.append(status)
        if stored is not None:
            stored()
        if len(tries) >= times:
            del bot.client._responses[("POST", "/me/avatar")]
        raise ApiError(status, "")

    bot.client.respond("POST", "/me/avatar", answer)
    return tries


async def test_a_refusal_is_said_once_per_icon_and_tried_again_each_start(program, caplog):
    server = Server()
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            bot = _start(program, server)
            tries = _refusing(bot, 404)
            await _apply(bot)
            assert tries == [404]
    assert [record.getMessage().count("icon.png") for record in caplog.records] == [1]
    caplog.clear()
    (program / "icon.png").write_bytes(NEWER)
    bot = _start(program, server)
    _refusing(bot, 404)
    with caplog.at_level(logging.WARNING):
        await _apply(bot)
    assert len(caplog.records) == 1
    await _run(program, server)
    assert server.uploads == [NEWER]


@pytest.mark.parametrize("status", [503, 429, None])
async def test_a_passing_failure_is_tried_again_at_most_three_times(program, status):
    server = Server()
    bot = _start(program, server)
    tries = _refusing(bot, status, times=2)
    await _apply(bot)
    assert (len(tries), server.uploads) == (2, [PNG])

    other = Server()
    stuck = _start(program, other, me_id="bot-2")
    tries = _refusing(stuck, status)
    await _apply(stuck)
    assert len(tries) == 3


async def test_a_retry_reads_the_picture_again_and_keeps_one_set_meanwhile(program):
    server = Server()
    bot = _start(program, server)
    tries = _refusing(bot, 503, stored=lambda: server.set(OWN))
    await _apply(bot)
    assert (len(tries), server.picture) == (1, OWN)


async def test_a_retry_of_a_replacement_never_brings_back_a_removed_picture(program):
    server = Server()
    await _run(program, server)
    (program / "icon.png").write_bytes(NEWER)
    bot = _start(program, server)
    tries = _refusing(bot, 502, stored=server.remove)
    await _apply(bot)
    assert (len(tries), server.picture) == (1, None)


async def test_the_retries_are_the_librarys_own(program):
    server = Server()
    bot = _start(program, server)
    seen = []
    real = bot.client.call

    async def spy(method, path, body=None, **kwargs):
        if method == "POST":
            seen.append(kwargs.get("retries"))
        return await real(method, path, body, **kwargs)

    bot.client.call = spy
    await _apply(bot)
    assert seen == [0]


async def test_a_state_file_that_cannot_be_written_uploads_nothing(program, caplog):
    server = Server()
    await _run(program, Server(), me_id="someone-else")
    bot = _start(program, server)
    (program / "state.db").chmod(0o400)
    with caplog.at_level(logging.WARNING):
        await _apply(bot)
    assert server.uploads == []
    assert "icon.png" in caplog.text


async def test_a_state_file_locked_after_the_upload_warns_once_and_truly(program, monkeypatch, caplog):
    monkeypatch.setattr(look, "STATE_SECONDS", 0.05)
    server = Server()
    bot = _start(program, server)
    holder = sqlite3.connect(program / "state.db", isolation_level=None)
    real = bot.client.call

    async def lock_after(method, path, body=None, **kwargs):
        reply = await real(method, path, body, **kwargs)
        if method == "POST":
            holder.execute("BEGIN EXCLUSIVE")
        return reply

    bot.client.call = lock_after
    with caplog.at_level(logging.WARNING):
        await _apply(bot)
    holder.close()
    assert len(caplog.records) == 1
    assert "could not set" not in caplog.text


async def test_an_upload_remembered_under_the_server_address_counts(program):
    server = Server()
    bot = _start(program, server)
    table = look.KeyValueTable("slimbots_pictures")
    table.create(bot._cursor_conn)
    table.set(bot._cursor_conn, f"{bot.client.base}|bot-1|avatar", "an earlier digest")
    await _apply(bot)
    assert server.uploads == []


async def test_an_upload_remembered_only_in_memory_counts(program):
    server = Server()
    bot = _start(program, server)
    bot._pictures["bot-1|avatar"] = "sent, never written down"
    await _apply(bot)
    assert server.uploads == []


async def test_an_upload_the_server_put_no_time_on_is_never_replaced(program):
    server = Server()
    bot = _start(program, server)
    bot.client.respond("POST", "/me/avatar", {})
    await _apply(bot)
    server.set(PNG)
    (program / "icon.png").write_bytes(NEWER)
    await _run(program, server)
    assert server.uploads == []


async def test_two_starts_at_once_upload_once(program):
    server = Server()
    bot = _start(program, server)
    bot._ready_dispatched.set()
    await asyncio.gather(default_icon.apply_icon(bot), default_icon.apply_icon(bot))
    assert server.uploads == [PNG]


def _ready(program, server, on_ready):
    bot = _start(program, server)

    async def nothing_to_replay():
        return None

    bot._catch_up = nothing_to_replay
    bot.event(on_ready)
    return bot


async def test_a_picture_on_ready_sets_itself_is_not_replaced_by_the_icon(program):
    server = Server()

    async def on_ready():
        await asyncio.sleep(0.05)
        server.set(OWN)

    bot = _ready(program, server, on_ready)
    await bot._catch_up_then_ready(lambda: None)
    await asyncio.wait_for(asyncio.gather(*bot._background_tasks), 5)
    assert (server.uploads, server.picture) == ([], OWN)


async def test_an_on_ready_that_never_returns_does_not_hold_the_icon_back(program, monkeypatch):
    monkeypatch.setattr(default_icon, "READY_SECONDS", 0.05)
    server = Server()

    async def on_ready():
        await asyncio.Event().wait()

    bot = _ready(program, server, on_ready)
    running = asyncio.create_task(bot._catch_up_then_ready(lambda: None))
    try:
        for _ in range(200):
            if server.uploads:
                break
            await asyncio.sleep(0.01)
        assert server.uploads == [PNG]
    finally:
        running.cancel()
        await asyncio.gather(running, *bot._background_tasks, return_exceptions=True)


async def test_state_that_cannot_be_read_uploads_nothing(program, caplog):
    server = Server()
    bot = _start(program, server)
    bot._cursor_conn.close()
    with caplog.at_level(logging.WARNING):
        await _apply(bot)
    assert server.uploads == []
    assert "icon.png" in caplog.text


@pytest.mark.parametrize("value", ["off", " OFF "])
async def test_off_switches_the_icon_off(program, monkeypatch, value):
    monkeypatch.setenv("SLIMM_BOT_AVATAR", value)
    server = Server()
    bot = _start(program, server)
    await _apply(bot)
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
    await _apply(bot)
    (program / "icon.png").unlink()
    bare = _start(program, server)
    await _apply(bare)
    assert bot.client.calls == [] and bare.client.calls == []


SHOW = "from slimbots import default_icon\nprint(default_icon.icon_beside_program())\n"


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
