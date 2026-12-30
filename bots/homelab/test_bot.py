#!/usr/bin/env python3
"""Tiles, polling and the command against FakeAsyncClient and scripted readers; run directly: python3 test_bot.py."""

import asyncio
import json
import os
import sys
import tempfile
from unittest import mock

import httpx

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bot as homelab  # noqa: E402
import sources  # noqa: E402
from slimbots import Canvas, urlpolicy  # noqa: E402
from slimbots.http import ApiError  # noqa: E402
from slimbots.permissions import Permissions  # noqa: E402
from slimbots.testing import FakeAsyncClient, feed_frame, human, run_module_tests, wire_bot  # noqa: E402

ADMIN = human("u-admin", "admin", "Admin")
PROXMOX_URL = "https://pve.lan:8006"
DEFAULT_CONFIG = {
    "PROXMOX_URL": PROXMOX_URL, "PROXMOX_TOKEN": "root@pam!bot=SECRET", "DOCKER_SOCKET": "", "JELLYFIN_URL": "", "JELLYFIN_KEY": "",
}
RESOURCES = [
    {"type": "node", "node": "pve", "status": "online", "cpu": 0.12, "mem": 4, "maxmem": 10},
    {"type": "qemu", "name": "nas", "vmid": 100, "status": "running"},
    {"type": "qemu", "name": "win", "vmid": 101, "status": "stopped"},
    {"type": "lxc", "name": "dns", "vmid": 102, "status": "running"},
]


class CanvasClient(FakeAsyncClient):
    """Adds the canvas routes: a placement echoes its id, an edit answers `affected` like the server does."""

    def __init__(self):
        super().__init__(me_id="bot-1")
        self.placed, self.ops, self.gone = [], [], set()

    async def call(self, method, path, body=None, **kw):
        if path.endswith("/canvas/objects") and method == "POST":
            self.placed.append(body)
            return {**body, "seq": len(self.placed)}
        if path.endswith("/canvas/ops"):
            self.ops.append(body)
            return {"affected": 0 if body.get("object_id") in self.gone else 1}
        return await super().call(method, path, body, **kw)


class Rig:
    def __init__(self, **config):
        for name, value in {**DEFAULT_CONFIG, **config}.items():
            setattr(homelab, name, value)
        self.client = CanvasClient()
        self.client.respond("GET", "/channels", [{"id": "c1", "name": "voice", "kind": "voice", "category_id": None, "created_at": 0}])
        self.client.respond("GET", "/categories", [])
        self.client.respond("GET", "/users/u-admin", {**ADMIN, "role_ids": []})
        self.web = {"cluster/resources": (200, json.dumps({"data": RESOURCES}).encode())}
        self.urls, self.headers = [], []
        homelab.bot.channels = None
        wire_bot(homelab.bot, self.client, db_name="homelab.db")
        asyncio.run(homelab.bot.space.refresh_channels())
        asyncio.run(homelab.bot.open_store(migrate=homelab.init_db))
        homelab.get_url = self.get
        homelab.canvas, homelab.problem = Canvas(self.client, "c1"), None
        homelab.status.clear()

    def get(self, url, headers, cafile=None):
        self.urls.append(url)
        self.headers.append(headers)
        for key, answer in self.web.items():
            if key in url:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return 404, b""

    def tick(self):
        asyncio.run(homelab.refresh())

    def say(self, text, permissions=Permissions.MANAGE_SERVER, channel_id="c1"):
        member = homelab.bot.space._make_member({**ADMIN, "role_ids": []})
        member._base_permissions = permissions
        homelab.bot.space.members["u-admin"] = member
        message = {"id": f"m{len(self.client.calls)}", "channel_id": channel_id, "author_id": "u-admin", "content": text, "seq": 1}
        asyncio.run(homelab.bot.process_message(message))
        return self.client.ephemerals[-1]["content"] if self.client.ephemerals else ""


def test_first_poll_places_one_note_with_the_node_and_guest_counts():
    rig = Rig()
    rig.tick()
    text = rig.client.placed[0]["props"]["text"]
    assert rig.client.placed[0]["kind"] == "note"
    assert "pve  cpu 12%  ram 40%" in text and "guests: 2 up, 1 down" in text and "down: win" in text
    assert rig.headers[0]["authorization"] == "PVEAPIToken=root@pam!bot=SECRET"


def test_an_unchanged_poll_writes_nothing_and_a_change_edits_in_place():
    rig = Rig()
    rig.tick()
    rig.tick()
    assert len(rig.client.placed) == 1 and not rig.client.ops
    RESOURCES_DOWN = [dict(r) for r in RESOURCES]
    RESOURCES_DOWN[2]["status"] = "running"
    rig.web["cluster/resources"] = (200, json.dumps({"data": RESOURCES_DOWN}).encode())
    rig.tick()
    assert len(rig.client.placed) == 1
    assert rig.client.ops[0]["kind"] == "edit" and "guests: 3 up, 0 down" in rig.client.ops[0]["props"]["text"]
    assert rig.client.ops[0]["object_id"] == rig.client.placed[0]["id"]


def test_an_unreachable_source_shows_unreachable_and_recovers():
    rig = Rig()
    rig.web["cluster/resources"] = sources.SourceError("could not connect (TimeoutError)")
    rig.tick()
    assert "unreachable" in rig.client.placed[0]["props"]["text"]
    assert "unreachable" in rig.say("!homelab")
    rig.web["cluster/resources"] = (200, json.dumps({"data": RESOURCES}).encode())
    rig.tick()
    assert "guests:" in rig.client.ops[0]["props"]["text"]


def test_a_tile_someone_removed_is_placed_again():
    rig = Rig()
    rig.tick()
    rig.client.gone.add(rig.client.placed[0]["id"])
    rig.web["cluster/resources"] = (200, json.dumps({"data": RESOURCES[:2]}).encode())
    rig.tick()
    assert len(rig.client.placed) == 2


def test_a_removed_event_forgets_the_tile():
    rig = Rig()
    rig.tick()
    asyncio.run(homelab.on_canvas_objects_removed({"object_ids": [rig.client.placed[0]["id"]]}))
    rig.tick()
    assert len(rig.client.placed) == 2 and not rig.client.ops


def test_clearing_another_canvas_keeps_the_tiles():
    rig = Rig()
    rig.tick()
    asyncio.run(homelab.on_canvas_cleared({"channel_id": "other"}))
    rig.tick()
    assert len(rig.client.placed) == 1 and not rig.client.ops
    asyncio.run(homelab.on_canvas_cleared({"channel_id": "c1"}))
    rig.tick()
    assert len(rig.client.placed) == 2


def test_containers_and_jellyfin_tiles_sit_side_by_side():
    sock_body = json.dumps([
        {"Names": ["/web"], "State": "running", "Status": "Up 2 hours (unhealthy)"},
        {"Names": ["/db"], "State": "running", "Status": "Up 2 hours"},
        {"Names": ["/old"], "State": "exited", "Status": "Exited"},
    ]).encode()
    rig = Rig(DOCKER_SOCKET="/run/docker.sock", JELLYFIN_URL="http://jf", JELLYFIN_KEY="k")
    homelab.get_docker = lambda path, *a: (200, sock_body)
    rig.web["Sessions"] = (200, json.dumps([{"UserName": "ann", "NowPlayingItem": {"Name": "Alien"}, "PlayState": {"IsPaused": True}}, {"UserName": "x"}]).encode())
    rig.tick()
    texts = [p["props"]["text"] for p in rig.client.placed]
    assert "1 healthy, 1 unhealthy, 1 stopped" in texts[1] and "unhealthy: web" in texts[1] and "stopped: old" in texts[1]
    assert "ann: Alien (paused)" in texts[2] and "1 playing" in texts[2]
    xs = [p["x"] for p in rig.client.placed]
    assert xs[1] - xs[0] == homelab.TILE_W + homelab.GAP and xs[2] - xs[1] == homelab.TILE_W + homelab.GAP


def test_no_source_set_up_says_what_to_set_and_draws_nothing():
    rig = Rig(PROXMOX_URL="", PROXMOX_TOKEN="")
    rig.tick()
    assert not rig.client.placed
    assert "HOMELAB_PROXMOX_URL" in rig.say("!homelab")


def test_a_refused_canvas_write_is_reported_not_raised():
    rig = Rig()
    orig = rig.client.call

    async def refuse(method, path, body=None, **kw):
        if path.endswith("/canvas/objects"):
            raise ApiError(403, {"error": "forbidden"})
        return await orig(method, path, body, **kw)

    rig.client.call = refuse
    rig.tick()
    assert "canvas refused" in rig.say("!homelab")


def test_redraw_removes_the_tiles_and_needs_manage_server():
    rig = Rig()
    rig.tick()
    assert "Manage Server" in rig.say("!homelab redraw", permissions=0)
    rig.say("!homelab redraw")
    assert rig.client.ops[0]["kind"] == "remove" and rig.client.ops[0]["object_ids"] == [rig.client.placed[0]["id"]]
    assert len(rig.client.placed) == 2


def test_the_token_never_reaches_a_reply():
    rig = Rig()
    rig.tick()
    assert "SECRET" not in rig.say("!homelab")


def scripted_transport(handler):
    seen = []
    sources.TRANSPORT = httpx.MockTransport(lambda request: seen.append(request) or handler(request))
    return seen


def fetched(url, headers=None):
    try:
        return sources.http_get(url, headers or {})
    except sources.SourceError as err:
        return str(err)
    finally:
        sources.TRANSPORT = None


def test_a_fetch_sends_the_token_and_the_bots_user_agent():
    seen = scripted_transport(lambda request: httpx.Response(200, content=b"{}"))
    assert fetched("https://pve.lan:8006/api2/json/x", {"authorization": "PVEAPIToken=t"}) == (200, b"{}")
    assert seen[0].headers["authorization"] == "PVEAPIToken=t" and seen[0].headers["user-agent"] == sources.USER_AGENT


def test_the_proxmox_ca_file_is_the_trust_the_fetch_uses():
    import certifi

    scripted_transport(lambda request: httpx.Response(200, content=b"{}"))
    try:
        assert sources.http_get("https://pve.lan:8006/x", {}, cafile=certifi.where()) == (200, b"{}")
    finally:
        sources.TRANSPORT = None


def test_a_redirect_to_another_host_is_refused_and_the_token_is_never_replayed():
    seen = scripted_transport(lambda request: httpx.Response(302, headers={"location": "https://elsewhere.example/steal"}))
    answer = fetched("https://pve.lan:8006/api2/json/x", {"authorization": "PVEAPIToken=SECRET"})
    assert answer == "homelab redirected to another host" and [r.url.host for r in seen] == ["pve.lan"]


def test_a_redirect_that_stays_on_the_host_is_followed():
    scripted_transport(lambda request: httpx.Response(302, headers={"location": "/final"}) if request.url.path == "/start" else httpx.Response(200, content=b"ok"))
    assert fetched("https://jf.lan/start") == (200, b"ok")


def test_an_oversized_answer_and_a_dead_host_are_sentences_that_name_no_url():
    scripted_transport(lambda request: httpx.Response(200, content=b"x" * (sources.MAX_BODY + 1)))
    assert fetched("https://pve.lan:8006/x") == "the answer is larger than 4 MB"

    def refuse(request):
        raise httpx.ConnectError("refused")

    scripted_transport(refuse)
    assert fetched("https://pve.lan:8006/x?token=SECRET") == "homelab could not be reached (ConnectError)"


DNS = {"pve.lan": ["192.168.1.10"], "jellyfin": ["172.18.0.5"], "pve.example.com": ["1.1.1.1"]}


def test_the_docker_reader_can_go_through_a_filtering_proxy_over_http():
    seen = scripted_transport(lambda request: httpx.Response(200, content=b"[]"))
    try:
        assert sources.docker_get("http://homelab-docker-proxy:2375/") == (200, b"[]")
    finally:
        sources.TRANSPORT = None
    assert [(r.method, r.url.host, r.url.port, r.url.path, r.url.query) for r in seen] == [
        ("GET", "homelab-docker-proxy", 2375, "/containers/json", b"all=1"),
    ]


def test_a_docker_setting_that_is_neither_a_socket_path_nor_an_http_url_stops_the_bot():
    Rig(DOCKER_SOCKET="tcp://homelab-docker-proxy:2375")
    homelab.ALLOW_HTTP = False
    assert "HOMELAB_DOCKER_SOCKET" in homelab.check_config()
    for good in ("/var/run/docker.sock", "run/docker.sock", "http://homelab-docker-proxy:2375", "https://docker.lan:2376"):
        Rig(DOCKER_SOCKET=good)
        assert homelab.check_config() is None, good


def test_a_plaintext_lan_url_stops_the_bot_unless_the_operator_allows_it():
    with mock.patch.object(urlpolicy, "resolve_addresses", lambda host: DNS[host]):
        Rig(PROXMOX_URL="http://pve.lan:8006")
        homelab.ALLOW_HTTP = False
        assert "refusing a plaintext HOMELAB_PROXMOX_URL" in homelab.check_config() and "HOMELAB_ALLOW_HTTP" in homelab.check_config()
        homelab.ALLOW_HTTP = True
        assert homelab.check_config() is None
        Rig(PROXMOX_URL="http://pve.example.com:8006")
        assert "covers only a host on your own network" in homelab.check_config()
        homelab.ALLOW_HTTP = False
        Rig(JELLYFIN_URL="http://10.0.0.100:8096", JELLYFIN_KEY="k")
        assert "HOMELAB_JELLYFIN_URL" in homelab.check_config()


def test_https_loopback_a_bare_docker_name_and_unset_sources_pass_the_url_check():
    with mock.patch.object(urlpolicy, "resolve_addresses", lambda host: DNS[host]):
        for urls in ({"PROXMOX_URL": "https://pve.lan:8006"}, {"PROXMOX_URL": "http://localhost:8006"}, {"JELLYFIN_URL": "http://jellyfin:8096", "JELLYFIN_KEY": "k"}, {"PROXMOX_URL": "", "PROXMOX_TOKEN": ""}):
            Rig(**urls)
            homelab.ALLOW_HTTP = False
            assert homelab.check_config() is None, urls


def test_a_url_that_carries_credentials_is_refused():
    Rig(PROXMOX_URL="https://root:hunter2@pve.lan:8006")
    homelab.ALLOW_HTTP = False
    problem = homelab.check_config()
    assert "must not embed credentials" in problem and "hunter2" not in problem


def resolve_with(channel):
    homelab.CANVAS_CHANNEL = "c1"
    rig = Rig()
    rig.client.respond("GET", "/channels", [{"id": "c1", "name": "design", "category_id": None, "created_at": 0, **channel}])
    asyncio.run(homelab.bot.space.refresh_channels())
    try:
        return homelab.resolve_channel()
    finally:
        homelab.CANVAS_CHANNEL = None


def refusal_for(channel):
    try:
        resolve_with(channel)
    except RuntimeError as err:
        return str(err)
    raise AssertionError(f"{channel} was accepted")


def test_a_canvas_channel_and_a_voice_channel_with_the_canvas_on_are_accepted():
    assert resolve_with({"kind": "canvas", "canvas_enabled": True, "voice_enabled": False}).id == "c1"
    assert resolve_with({"kind": "voice", "canvas_enabled": True, "voice_enabled": True}).id == "c1"


def test_a_voice_channel_from_an_older_server_is_accepted_as_before():
    assert resolve_with({"kind": "voice"}).id == "c1"


def test_a_voice_channel_with_the_canvas_off_is_refused_naming_the_setting():
    assert refusal_for({"kind": "voice", "canvas_enabled": False, "voice_enabled": True}) == "The canvas is off in design; turn it on in that channel's settings."


def test_a_thread_and_an_unknown_kind_are_refused():
    assert "voice channel" in refusal_for({"kind": "voice", "parent_message_id": "m1"})
    assert "voice channel" in refusal_for({"kind": "stage"})


def test_a_non_voice_channel_is_refused_at_connect():
    homelab.CANVAS_CHANNEL = "voice"
    rig = Rig()
    rig.client.respond("GET", "/channels", [{"id": "c1", "name": "voice", "kind": "text", "category_id": None, "created_at": 0}])
    asyncio.run(homelab.bot.space.refresh_channels())
    try:
        homelab.resolve_channel()
    except RuntimeError as err:
        assert "voice channel" in str(err)
    else:
        raise AssertionError("a text channel was accepted")
    homelab.CANVAS_CHANNEL = None


def test_status_names_a_public_canvas_channel_to_anyone():
    rig = Rig()
    homelab.bot.space.channels["c1"].restricted = False
    assert rig.say("!homelab", permissions=0, channel_id="c-text").startswith("drawing on #voice")


def test_status_does_not_name_a_restricted_canvas_channel_to_a_member_elsewhere():
    rig = Rig()
    homelab.bot.space.channels["c1"].restricted = True
    rig.client.respond("GET", "/members/u-admin/permissions", {"permissions": 0, "channel_id": "c1"})
    reply = rig.say("!homelab", permissions=Permissions.MANAGE_SERVER, channel_id="c-text")
    assert "#voice" not in reply
    assert reply.startswith("drawing on a channel you cannot see")


def test_status_names_a_restricted_canvas_channel_in_that_channel_or_to_a_member_who_can_view_it():
    rig = Rig()
    homelab.bot.space.channels["c1"].restricted = True
    assert rig.say("!homelab", permissions=0, channel_id="c1").startswith("drawing on #voice")
    rig.client.respond("GET", "/members/u-admin/permissions", {"permissions": Permissions.VIEW_CHANNEL, "channel_id": "c1"})
    assert rig.say("!homelab", permissions=0, channel_id="c-text").startswith("drawing on #voice")


def test_a_canvas_turned_off_is_said_and_drawing_resumes_when_it_is_back_on():
    homelab.CANVAS_CHANNEL = "c1"
    rig = Rig()
    channel = {"id": "c1", "name": "voice", "kind": "voice", "category_id": None, "created_at": 0, "voice_enabled": True}
    try:
        asyncio.run(feed_frame(homelab.bot, {"type": "channel.updated", "channel": {**channel, "canvas_enabled": False}}))
        rig.tick()
        assert not rig.client.placed and "The canvas is off in voice" in rig.say("!homelab")
        asyncio.run(feed_frame(homelab.bot, {"type": "channel.updated", "channel": {**channel, "canvas_enabled": True}}))
        rig.tick()
        assert len(rig.client.placed) == 1
    finally:
        homelab.CANVAS_CHANNEL = None


def test_a_redraw_during_a_poll_leaves_one_tile():
    rig = Rig()
    original = homelab.read_tile

    async def slow(name):
        await asyncio.sleep(0.05)
        return await original(name)

    async def both():
        await asyncio.gather(homelab.refresh(), homelab.refresh())

    homelab.read_tile = slow
    try:
        asyncio.run(both())
    finally:
        homelab.read_tile = original
    assert len(rig.client.placed) == 1


def test_a_404_that_is_not_the_servers_own_does_not_place_a_second_tile():
    rig = Rig()
    rig.tick()
    original = rig.client.call

    async def proxy(method, path, body=None, **kw):
        if path.endswith("/canvas/ops"):
            raise ApiError(404, "not found")
        return await original(method, path, body, **kw)

    rig.client.call = proxy
    rig.web["cluster/resources"] = (200, json.dumps({"data": RESOURCES[:2]}).encode())
    rig.tick()
    assert len(rig.client.placed) == 1


def test_a_canvas_channel_outside_slimm_channels_is_pointed_out():
    rig = Rig()
    homelab.bot.channels = {"c-text"}
    try:
        assert "SLIMM_CHANNELS does not name that channel" in rig.say("!homelab", channel_id="c-text")
    finally:
        homelab.bot.channels = None


def test_a_member_elsewhere_learns_nothing_of_a_hidden_channel_the_bot_cannot_draw_on():
    for setting, broken in (("c1", {"canvas_enabled": False}), ("voice", {"kind": "text"})):
        homelab.CANVAS_CHANNEL = setting
        rig = Rig()
        channel = {"id": "c1", "name": "voice", "kind": "voice", "category_id": None, "created_at": 0, "voice_enabled": True, "restricted": True, **broken}
        try:
            asyncio.run(feed_frame(homelab.bot, {"type": "channel.updated", "channel": channel}))
            rig.client.respond("GET", "/members/u-admin/permissions", {"permissions": 0, "channel_id": "c1"})
            reply = rig.say("!homelab", permissions=0, channel_id="c-text")
            assert "voice" not in reply and "a channel you cannot see" in reply, reply
            rig.client.respond("GET", "/members/u-admin/permissions", {"permissions": Permissions.VIEW_CHANNEL, "channel_id": "c1"})
            assert rig.say("!homelab", permissions=0, channel_id="c-text") == homelab.problem
        finally:
            homelab.CANVAS_CHANNEL = None


if __name__ == "__main__":
    run_module_tests(globals())
