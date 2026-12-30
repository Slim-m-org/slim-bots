"""A first start in a large Space: one request says where every channel is now, and nothing old is answered."""

import logging

import pytest

from slimbots import ApiError, Bot, catchup, cursor
from slimbots.position import Position
from slimbots.testing import FakeAsyncClient, wire_bot


class Server(FakeAsyncClient):
    """Answers `/sync` as crates/slimm-server/src/http/sync.rs does; `old` is a server without `latest_seq`."""

    def __init__(self, newest, *, hidden=(), old=False):
        super().__init__(me_id="bot-1")
        self.newest, self.hidden, self.old = newest, set(hidden), old

    async def call(self, method, path, body=None, **kw):
        if (method, path) == ("POST", "/sync"):
            self.calls.append((method, path, body, None))
            if any(scope["channel_id"] == "typo" for scope in body["scopes"]):
                raise ApiError(400, {"error": "invalid uuid"})
            return {"scopes": [self.scope(s) for s in body["scopes"] if s["channel_id"] in self.newest and s["channel_id"] not in self.hidden]}
        if method == "GET" and path.endswith("/messages?limit=1"):
            self.calls.append((method, path, body, None))
            channel_id = path.split("/")[2]
            if channel_id in self.hidden or channel_id not in self.newest:
                raise ApiError(403, {"error": "forbidden"})
            seq = self.newest[channel_id]
            return [{"seq": seq}] if seq else []
        return await super().call(method, path, body, **kw)

    def scope(self, asked):
        newest = self.newest[asked["channel_id"]]
        answer = {"channel_id": asked["channel_id"], "messages": [], "has_more": False, "reset": asked["after_seq"] > newest}
        return answer if self.old else {**answer, "latest_seq": newest}

    def asked(self, method):
        return [path for verb, path, _, _ in self.calls if verb == method and ("sync" in path or "messages" in path)]


@pytest.fixture
def start(tmp_path):
    async def run(server, channels=None):
        import sqlite3

        bot = Bot(channels=channels)
        wire_bot(bot, server, me_id="bot-1")
        server.respond("GET", "/channels", [{"id": c, "name": c, "kind": "text"} for c in server.newest])
        await bot.space.refresh_channels()
        conn = sqlite3.connect(str(tmp_path / "cursor.db"), isolation_level=None)
        cursor.init_table(conn)
        bot._position = Position(conn)
        await bot._catch_up()
        return bot

    return run


async def test_two_hundred_new_channels_cost_two_requests_not_two_hundred(start):
    server = Server({f"c{n}": n for n in range(200)})
    bot = await start(server)
    assert server.asked("GET") == [] and len(server.asked("POST")) == 2
    assert bot._position.get("c7") == 7 and bot._position.get("c0") == 0


async def test_a_server_without_the_answer_is_asked_channel_by_channel(start):
    server = Server({"c1": 5, "c2": 0}, old=True)
    bot = await start(server)
    assert len(server.asked("GET")) == 2
    assert bot._position.get("c1") == 5 and bot._position.get("c2") == 0


async def test_a_configured_channel_the_bot_cannot_view_is_named_once_and_left_out(start, caplog):
    server = Server({"c1": 5, "secret": 9}, hidden=["secret"])
    bot = await start(server, channels={"c1", "secret"})
    await bot._catch_up()
    lines = [r for r in caplog.records if "skipping channel secret" in r.getMessage()]
    assert len(lines) == 1 and lines[0].levelno == logging.WARNING and lines[0].exc_info is None
    assert bot._position.get("secret") is None and bot._position.get("c1") == 5


async def test_a_mistyped_channel_id_does_not_take_the_others_with_it(start, caplog):
    server = Server({"c1": 5})
    bot = await start(server, channels={"c1", "typo"})
    assert bot._position.get("c1") == 5 and "skipping channel typo" in caplog.text


async def test_a_channel_too_far_behind_needs_no_second_request(start, tmp_path):
    server = Server({"c1": 5000})
    bot = await start(server)

    def far_behind(asked):
        return {"channel_id": "c1", "messages": [], "has_more": True, "reset": True, "latest_seq": 7000}

    server.scope = far_behind
    await bot._catch_up()
    assert bot._position.get("c1") == 7000 and server.asked("GET") == []


async def test_an_outage_is_not_read_as_an_old_server():
    client = FakeAsyncClient()
    client.respond("POST", "/sync", ApiError(503, {"error": "down"}))
    with pytest.raises(ApiError):
        await catchup.newest_seqs(client, ["c1"])
