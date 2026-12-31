#!/usr/bin/env python3
"""`!request link` over Jellyfin Quick Connect, with Jellyfin faked at the transport; run directly: python3 test_quick_connect.py."""

import asyncio
import json
import logging

import httpx
from slimbots import ApiError, Permissions
from slimbots.testing import run_module_tests
from test_bot import core, harness, may, seerr, seerr_api

import quick_connect
import seerr_cog
from arrkit.testkit import Patched

SECRET, TOKEN = "s3cretvalue", "t0kenvalue"
JELLYFIN_ID = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"


class Jellyfin:
    def __init__(self, *, approved=True, down=False, off=False, on_connect=None):
        self.approved, self.down, self.off = approved, down, off
        self.on_connect = on_connect
        self.seen = []

    def __call__(self, asked):
        path = asked.url.path
        self.seen.append((asked.method, path, asked.headers["authorization"]))
        if self.down:
            raise httpx.ConnectError("down")
        if path == "/QuickConnect/Initiate":
            return httpx.Response(401) if self.off else httpx.Response(200, json={"Code": "123456", "Secret": SECRET})
        if path == "/QuickConnect/Connect":
            assert asked.url.params["secret"] == SECRET
            if self.on_connect:
                self.on_connect()
            return httpx.Response(200, json={"Authenticated": self.approved})
        if path == "/Users/AuthenticateWithQuickConnect":
            assert json.loads(asked.content) == {"Secret": SECRET}
            dashed = f"{JELLYFIN_ID[:8]}-{JELLYFIN_ID[8:12]}-{JELLYFIN_ID[12:16]}-{JELLYFIN_ID[16:20]}-{JELLYFIN_ID[20:]}"
            return httpx.Response(200, json={"AccessToken": TOKEN, "User": {"Id": dashed.upper()}})
        assert path == "/Sessions/Logout"
        return httpx.Response(204)


def link(jellyfin, *, author="u1", setup=None, say="!request link", permissions=32, users=()):
    client = harness.setup()
    client.respond("POST", "/dms/u1", {"channel_id": "dm-u1"})
    client.respond("GET", "/members/u1/permissions?channel_id=c1", {"user_id": "u1", "permissions": 0, "channel_id": "c1"})
    if setup:
        setup(client)
    api = seerr_api()
    api.users = [*users, {"id": 7, "displayName": "Amy J", "jellyfinUserId": JELLYFIN_ID, "permissions": permissions}]
    api.routes["/user"] = lambda params: {"results": api.users[params["skip"]:params["skip"] + params["take"]]}
    seerr_cog.GUARD.cooldown._last.clear()

    async def run():
        await seerr.bot.process_message(harness.message(say, author=author))
        await harness.settle()

    changes = [("URL", "http://127.0.0.1:8096"), ("TRANSPORT", httpx.MockTransport(jellyfin)), ("POLL_SECONDS", 0.01), ("WAIT_SECONDS", 0.05)]
    saved = {name: getattr(quick_connect, name) for name, _ in changes}
    try:
        for name, value in changes:
            setattr(quick_connect, name, value)
        with Patched(core, "api", api):
            asyncio.run(run())
    finally:
        for name, value in saved.items():
            setattr(quick_connect, name, value)
    return client


def said(client, channel):
    return [m["content"] for m in client.sent if m["channel_id"] == channel]


def linked(member="u1"):
    return asyncio.run(seerr.bot.store.run(core.get_link, member))


def test_a_member_links_themselves_and_the_session_is_closed():
    jellyfin = Jellyfin()
    client = link(jellyfin)
    assert linked() == (7, "Amy J")
    assert "123456" in said(client, "dm-u1")[0] and 'Linked to the Seerr user "Amy J"' in said(client, "dm-u1")[1]
    assert "123456" not in " ".join(said(client, "c1"))
    method, path, header = jellyfin.seen[-1]
    assert (method, path) == ("POST", "/Sessions/Logout") and f'Token="{TOKEN}"' in header
    assert all(word in jellyfin.seen[0][2] for word in ("Client=", "Device=", "DeviceId=", "Version="))


def test_neither_secret_nor_token_reaches_a_message_or_a_log_line():
    lines = []

    class Keep(logging.Handler):
        def emit(self, record):
            if record.name.split(".")[0] != "httpx":
                lines.append(record.getMessage())

    handler = Keep()
    logging.getLogger().addHandler(handler)
    try:
        everything = [link(Jellyfin()), link(Jellyfin(approved=False))]
    finally:
        logging.getLogger().removeHandler(handler)
    text = " ".join(lines + [m["content"] for client in everything for m in client.sent])
    assert SECRET not in text and TOKEN not in text


def test_a_code_nobody_enters_times_out():
    client = link(Jellyfin(approved=False))
    assert linked() is None and "not entered in time" in said(client, "dm-u1")[-1]
    assert quick_connect._waiting == {}


def test_an_account_somebody_else_holds_is_refused():
    def taken(_client):
        asyncio.run(seerr.bot.store.run(core.set_link, "u2", 7, "Amy J"))

    client = link(Jellyfin(), setup=taken)
    assert linked() is None and linked("u2") == (7, "Amy J")
    assert "already linked to someone else" in said(client, "dm-u1")[-1]


def test_a_seerr_account_that_manages_requests_needs_an_approver():
    for permissions in (2, 16, 32 | 16, None):
        client = link(Jellyfin(), permissions=permissions)
        assert linked() is None and "only an approver can link it" in said(client, "dm-u1")[-1]


def test_an_approver_links_their_own_managing_account():
    link(Jellyfin(), permissions=2, setup=lambda client: may(client, "u1", Permissions.MANAGE_SERVER))
    assert linked() == (7, "Amy J")


def test_a_wait_that_was_cancelled_links_nothing():
    client = link(Jellyfin(on_connect=lambda: quick_connect.cancel("u1")))
    assert linked() is None and len(said(client, "dm-u1")) == 1


def test_a_deleted_member_or_an_unlink_cancels_the_wait():
    harness.setup()
    quick_connect._waiting["u1"] = object()
    asyncio.run(seerr.on_member_deleted({"user_id": "u1"}))
    assert quick_connect._waiting == {}
    quick_connect._waiting["u1"] = object()
    harness.process(harness.message("!request unlink"))
    assert quick_connect._waiting == {}


def test_a_second_link_while_one_waits_gets_no_second_code():
    jellyfin, wait = Jellyfin(), object()
    client = link(jellyfin, setup=lambda _c: quick_connect._waiting.update(u1=wait))
    assert jellyfin.seen == [] and "already waiting" in said(client, "c1")[-1]
    assert quick_connect._waiting.pop("u1") is wait


def test_a_user_past_the_first_page_is_found():
    link(Jellyfin(), users=[{"id": 1000 + n, "permissions": 32} for n in range(250)])
    assert linked() == (7, "Amy J")


def test_an_unreachable_jellyfin_or_one_without_quick_connect_is_said():
    assert "unavailable" in said(link(Jellyfin(down=True)), "c1")[-1]
    assert "turned off" in said(link(Jellyfin(off=True)), "c1")[-1]
    assert quick_connect._waiting == {}


def test_a_member_who_cannot_be_messaged_gets_no_code():
    def blocked(client):
        client.respond("POST", "/dms/u1", ApiError(403, {"error": "forbidden"}))

    client = link(Jellyfin(), setup=blocked)
    assert "123456" not in " ".join(m["content"] for m in client.sent) and linked() is None
    assert "could not send you a private message" in said(client, "c1")[-1]


def test_unlink_alone_removes_your_own_link():
    client = link(Jellyfin(), say="!request unlink", setup=lambda _c: asyncio.run(seerr.bot.store.run(core.set_link, "u1", 7, "Amy J")))
    assert linked() is None and said(client, "c1") == ["unlinked your account."]


def test_an_unlinked_member_is_pointed_at_link():
    client = link(Jellyfin(), say="!request dune")
    assert "type `!request link`" in said(client, "c1")[-1]


if __name__ == "__main__":
    run_module_tests(globals())
