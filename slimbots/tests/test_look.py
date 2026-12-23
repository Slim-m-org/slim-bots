import hashlib
import logging
import sqlite3

import httpx
import pytest

from slimbots import Bot, PictureError
from slimbots import cursor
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
        await bot._apply_configured_look()
    assert _writes(bot) == [("POST", "/me/avatar")]
    assert "SLIMM_BOT_BANNER" in caplog.text
    stored = bot._cursor_conn.execute("SELECT value FROM slimbots_pictures").fetchall()
    assert stored == [(hashlib.sha256(PNG).hexdigest(),)]


async def test_nothing_is_uploaded_without_the_settings(tmp_path, monkeypatch):
    monkeypatch.delenv("SLIMM_BOT_AVATAR", raising=False)
    monkeypatch.delenv("SLIMM_BOT_BANNER", raising=False)
    bot = _bot(tmp_path)
    await bot._apply_configured_look()
    assert bot.client.calls == []
