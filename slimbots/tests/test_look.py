import asyncio
import hashlib
import logging
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from slimbots import Bot, PictureError
from slimbots import cursor, look
from slimbots.http import ApiError, AsyncClient
from slimbots.testing import FakeAsyncClient

PNG = b"\x89PNG\r\n\x1a\nfirst"
GIF = b"GIF89asecond"


def _bot(tmp_path, *, me_id="bot-1"):
    bot = Bot()
    bot.client = FakeAsyncClient(me_id=me_id)
    bot.me_id = me_id
    bot._cursor_conn = sqlite3.connect(tmp_path / "state.db", isolation_level=None)
    cursor.init_table(bot._cursor_conn)
    for method in ("POST", "DELETE"):
        for kind in ("avatar", "banner"):
            bot.client.respond(method, f"/me/{kind}", None)
    return bot


def _writes(bot):
    return [(method, path) for method, path, _, _ in bot.client.calls if path.startswith("/me/")]


async def test_the_same_picture_is_not_uploaded_again_after_a_restart(tmp_path):
    picture = tmp_path / "logo.png"
    picture.write_bytes(PNG)
    first = _bot(tmp_path)
    assert await first.set_avatar(picture) is True

    restarted = _bot(tmp_path)
    assert await restarted.set_avatar(str(picture)) is False
    assert await restarted.set_avatar(PNG) is False
    assert _writes(restarted) == []

    picture.write_bytes(PNG + b"changed")
    assert await restarted.set_avatar(picture) is True
    assert _writes(restarted) == [("POST", "/me/avatar")]


async def test_avatar_and_banner_and_accounts_are_remembered_apart(tmp_path):
    bot = _bot(tmp_path)
    assert await bot.set_avatar(PNG) is True
    assert await bot.set_banner(PNG) is True
    assert await _bot(tmp_path, me_id="bot-2").set_avatar(PNG) is True


async def test_clearing_lets_the_same_file_go_up_again(tmp_path):
    bot = _bot(tmp_path)
    await bot.set_banner(GIF)
    await bot.clear_banner()
    assert await bot.set_banner(GIF) is True
    await bot.set_avatar(PNG)
    await bot.clear_avatar()
    assert _writes(bot) == [
        ("POST", "/me/banner"), ("DELETE", "/me/banner"), ("POST", "/me/banner"),
        ("POST", "/me/avatar"), ("DELETE", "/me/avatar"),
    ]


async def test_a_refused_upload_is_not_remembered(tmp_path):
    bot = _bot(tmp_path)

    def refuse():
        raise ApiError(403, {"error": "forbidden"})

    bot.client.respond("POST", "/me/avatar", refuse)
    with pytest.raises(ApiError):
        await bot.set_avatar(PNG)
    bot.client.respond("POST", "/me/avatar", None)
    assert await bot.set_avatar(PNG) is True


@pytest.mark.parametrize(
    ("data", "why"),
    [(b"%PDF-1.7", "not a PNG, JPEG, GIF or WebP"), (b"", "not a PNG"), (PNG + bytes(2 * 1024 * 1024), "2 MiB")],
)
async def test_a_wrong_or_huge_picture_is_refused_before_any_request(tmp_path, data, why):
    bot = _bot(tmp_path)
    with pytest.raises(PictureError, match=why):
        await bot.set_avatar(data)
    assert _writes(bot) == []


async def test_a_missing_file_names_itself(tmp_path):
    with pytest.raises(PictureError, match="nowhere.png"):
        await _bot(tmp_path).set_banner(tmp_path / "nowhere.png")


@pytest.mark.parametrize(
    ("status", "body", "why"),
    [(400, {"error": "avatar must be a still image"}, "still image"), (413, "", "too large")],
)
async def test_the_servers_refusal_says_why(status, body, why):
    client = AsyncClient("https://fake.invalid", "slimbot_fake", "test/1.0")
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, request.content))
        return httpx.Response(status, json=body) if body else httpx.Response(status)

    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://fake.invalid")
    with pytest.raises(PictureError, match=why):
        await client.set_avatar(GIF)
    assert seen == [("POST", "/me/avatar", GIF)]


async def test_the_configured_files_are_uploaded_and_a_bad_one_only_warns(tmp_path, monkeypatch, caplog):
    picture = tmp_path / "logo.png"
    picture.write_bytes(PNG)
    monkeypatch.setenv("SLIMM_BOT_AVATAR", str(picture))
    monkeypatch.setenv("SLIMM_BOT_BANNER", str(tmp_path / "nowhere.gif"))
    bot = _bot(tmp_path)
    with caplog.at_level(logging.WARNING):
        await look.apply_configured(bot)
    assert _writes(bot) == [("POST", "/me/avatar")]
    assert "SLIMM_BOT_BANNER" in caplog.text
    stored = bot._cursor_conn.execute("SELECT value FROM slimbots_pictures").fetchall()
    assert stored == [(hashlib.sha256(PNG).hexdigest(),)]


async def test_nothing_is_uploaded_without_the_settings(tmp_path, monkeypatch):
    monkeypatch.delenv("SLIMM_BOT_AVATAR", raising=False)
    monkeypatch.delenv("SLIMM_BOT_BANNER", raising=False)
    bot = _bot(tmp_path)
    await look.apply_configured(bot)
    assert bot.client.calls == []


def _ready_bot(tmp_path, monkeypatch, upload):
    picture = tmp_path / "logo.png"
    picture.write_bytes(PNG)
    monkeypatch.setenv("SLIMM_BOT_AVATAR", str(picture))
    monkeypatch.delenv("SLIMM_BOT_BANNER", raising=False)
    bot = _bot(tmp_path)

    async def nothing_to_replay():
        return None

    bot.client.set_avatar = upload
    bot._catch_up = nothing_to_replay
    return bot


async def test_on_ready_fires_while_the_upload_still_hangs_and_only_one_upload_starts(tmp_path, monkeypatch):
    attempts, release, started = [], asyncio.Event(), asyncio.Event()

    async def hanging(data):
        attempts.append(data)
        started.set()
        await release.wait()

    bot = _ready_bot(tmp_path, monkeypatch, hanging)
    ready = []

    @bot.event
    async def on_ready():
        ready.append(True)

    await asyncio.wait_for(bot._catch_up_then_ready(lambda: None), 5)
    await asyncio.wait_for(started.wait(), 5)
    uploading = list(bot._background_tasks)
    assert ready == [True] and [task.done() for task in uploading] == [False]

    (tmp_path / "logo.png").write_bytes(GIF)
    await asyncio.wait_for(bot._catch_up_then_ready(lambda: None), 5)
    release.set()
    await asyncio.wait_for(asyncio.gather(*bot._background_tasks), 5)
    assert ready == [True, True]
    assert attempts == [PNG]


async def test_an_upload_with_no_answer_is_given_up_with_a_reason(tmp_path, monkeypatch, caplog):
    async def stuck(data):
        await asyncio.sleep(3600)

    monkeypatch.setattr(look, "UPLOAD_SECONDS", 0.05)
    bot = _ready_bot(tmp_path, monkeypatch, stuck)
    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(look.apply_configured(bot), 5)
    assert "SLIMM_BOT_AVATAR: no answer within 0.05 seconds" in caplog.text


async def test_two_uploads_at_once_store_the_one_the_server_got_last(tmp_path):
    bot = _bot(tmp_path)
    sent, held = [], asyncio.Event()

    async def upload(data):
        if data == PNG:
            await held.wait()
        sent.append(data)

    bot.client.set_avatar = upload
    first = asyncio.create_task(bot.set_avatar(PNG))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(bot.set_avatar(GIF))
    await asyncio.sleep(0.05)
    held.set()
    await asyncio.wait_for(asyncio.gather(first, second), 5)

    assert sent == [PNG, GIF]
    assert await bot.set_avatar(GIF) is False


async def test_a_hanging_avatar_upload_does_not_hold_back_the_banner(tmp_path):
    bot = _bot(tmp_path)
    release = asyncio.Event()

    async def hanging(data):
        await release.wait()

    bot.client.set_avatar = hanging
    avatar = asyncio.create_task(bot.set_avatar(PNG))
    await asyncio.sleep(0.05)
    try:
        assert await asyncio.wait_for(bot.set_banner(PNG), 5) is True
    finally:
        release.set()
        await asyncio.wait_for(avatar, 5)


async def test_state_that_cannot_be_written_still_sends_a_picture_once_per_process(tmp_path, caplog):
    bot = _bot(tmp_path)
    bot._cursor_conn.close()
    with caplog.at_level(logging.WARNING):
        assert await bot.set_avatar(PNG) is True
        assert await bot.set_avatar(PNG) is False
    assert _writes(bot) == [("POST", "/me/avatar")]
    assert "the next start will" in caplog.text


async def test_a_refused_file_is_not_sent_twice_by_one_process_and_is_tried_again_by_the_next(tmp_path):
    def refuse():
        raise ApiError(413, "")

    first = _bot(tmp_path)
    first.client.respond("POST", "/me/avatar", refuse)
    for _ in range(2):
        with pytest.raises(PictureError, match="too large"):
            await first.set_avatar(GIF)
    assert _writes(first) == [("POST", "/me/avatar")]

    restarted = _bot(tmp_path)
    assert await restarted.set_avatar(GIF) is True


async def test_a_locked_state_file_never_stalls_the_loop(tmp_path, monkeypatch):
    monkeypatch.setattr(look, "STATE_SECONDS", 0.3)
    bot = _bot(tmp_path)
    holder = sqlite3.connect(tmp_path / "state.db", isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    ticks = []

    async def beat():
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.01)

    beating = asyncio.create_task(beat())
    try:
        assert await bot.set_banner(PNG) is True
    finally:
        beating.cancel()
        holder.close()
    assert max(later - earlier for earlier, later in zip(ticks, ticks[1:])) < 0.2
    assert len(ticks) > 10


async def test_a_picture_that_never_finishes_reading_does_not_hold_up_shutdown(tmp_path):
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    script = (
        "import asyncio, sys\n"
        "from slimbots import look\n"
        "async def main():\n"
        "    try:\n"
        "        await asyncio.wait_for(look.read_picture(sys.argv[1]), 0.1)\n"
        "    except asyncio.TimeoutError:\n"
        "        print('gave up')\n"
        "asyncio.run(main())\n"
    )
    done = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-c", script, str(pipe)], capture_output=True, text=True, timeout=30,
        env={**os.environ, "PYTHONPATH": str(Path(look.__file__).parents[1])},
    )
    assert done.stdout.strip() == "gave up", done.stderr


async def test_an_entry_from_under_the_server_address_is_carried_over(tmp_path):
    bot = _bot(tmp_path)
    old = look.KeyValueTable("slimbots_pictures")
    old.create(bot._cursor_conn)
    old.set(bot._cursor_conn, f"{bot.client.base}|bot-1|avatar", hashlib.sha256(PNG).hexdigest())
    assert await bot.set_avatar(PNG) is False
    assert _writes(bot) == []

    moved = _bot(tmp_path)
    moved.client.base = "https://elsewhere.invalid"
    assert await moved.set_avatar(PNG) is False
