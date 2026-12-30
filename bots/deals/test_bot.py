#!/usr/bin/env python3
"""Commands and both loops against FakeAsyncClient and a scripted transport; run directly: python3 test_bot.py."""

import asyncio
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bot as deals  # noqa: E402
import datetime  # noqa: E402
import httpx  # noqa: E402
import db  # noqa: E402
import fixtures  # noqa: E402
from slimbots.authors import AuthorFilter  # noqa: E402
from slimbots.bot import UNEXPECTED_ERROR_REPLY  # noqa: E402
from slimbots.http import ApiError  # noqa: E402
from slimbots.permissions import Permissions  # noqa: E402
from slimbots.space import Space  # noqa: E402
from slimbots.testing import FakeAsyncClient, feed_frame  # noqa: E402

PEOPLE = {
    "u-admin": {"id": "u-admin", "username": "admin", "display_name": "Admin", "is_bot": False, "is_webhook": False},
    "u-ann": {"id": "u-ann", "username": "ann", "display_name": "Ann", "is_bot": False, "is_webhook": False},
    "u-bob": {"id": "u-bob", "username": "bob", "display_name": "Bob", "is_bot": False, "is_webhook": False},
}
STEAM = "platform=steam"
SEARCH = "storesearch"

def price_body(app_id, name="Portal 2", cents=999, currency="USD", discount=0):
    data = {"type": "game", "name": name, "steam_appid": app_id, "is_free": False, "price_overview": {"currency": currency, "initial": cents, "final": cents, "discount_percent": discount}}
    return json.dumps({str(app_id): {"success": True, "data": data}}).encode()

class Rig:
    """A fresh store, a recording client and a transport that answers from `self.web` by URL substring."""

    def __init__(self):
        self.client = FakeAsyncClient(me_id="bot-1")
        self.client.respond("GET", "/channels", [{"id": "c1", "name": "deals", "kind": "text", "category_id": None, "created_at": 0}])
        self.client.respond("GET", "/categories", [])
        deals.bot.channels = None
        deals.bot.client = self.client
        deals.bot.space = Space(self.client)
        deals.bot.authors = AuthorFilter(self.client, space=deals.bot.space)
        deals.CHOOSER._picks.clear()
        deals.last_refusal.clear()
        deals.bot.store = None
        deals.bot.data_path = os.path.join(tempfile.mkdtemp(), "deals.db")
        asyncio.run(deals.bot.space.refresh_members())
        asyncio.run(deals.bot.open_store(migrate=db.init_db))
        deals.STEAM_DELAY = 0
        self.web = {STEAM: (200, fixtures.raw("gamerpower_steam"))}
        self.calls = []
        deals.transport = httpx.MockTransport(self.transport)

    def transport(self, request):
        url = str(request.url)
        self.calls.append(url)
        for key, answer in self.web.items():
            if key in url:
                if isinstance(answer, Exception):
                    raise answer
                return httpx.Response(answer[0], content=answer[1])
        return httpx.Response(404)

    def price(self, app_id, **kwargs):
        self.web[f"appids={app_id}&"] = (200, price_body(app_id, **kwargs))

    def say(self, text, user="u-admin", permissions=Permissions.MANAGE_SERVER, channel="c1", keep_cooldowns=False):
        for command in () if keep_cooldowns else deals.bot.commands.values():
            for each in [command, *getattr(command, "unique_subcommands", lambda: [])()]:
                if each.cooldown is not None:
                    each.cooldown._last.clear()
        self.client.respond("GET", f"/users/{user}", PEOPLE[user])
        deals.bot.space.members.pop(user, None)
        member = deals.bot.space._make_member({**PEOPLE[user], "role_ids": []})
        member._base_permissions = permissions
        deals.bot.space.members[user] = member
        asyncio.run(deals.bot.process_message({"id": "m1", "channel_id": channel, "author_id": user, "content": text, "seq": 1}))

    def search(self, term, fixture):
        self.web[f"term={term}&"] = (200, fixtures.raw(fixture))

    def press(self, custom_id, user="u-ann"):
        message = next(m for m in reversed(self.client.sent) if m.get("components"))
        self.client.respond("PATCH", f"/channels/c1/messages/{message['id']}", {})
        frame = {"type": "interaction.created", "interaction_id": f"i-{custom_id}", "channel_id": "c1", "message_id": message["id"], "custom_id": custom_id, "user_id": user, "user_display_name": user, "created_at": 1}

        async def flow():
            await deals.bot._handle_frame(frame)
            while pending := [t for t in deals.bot._background_tasks if "pick-" not in t.get_name()]:
                await asyncio.gather(*pending)

        asyncio.run(flow())

    def buttons(self):
        message = next(m for m in reversed(self.client.sent) if m.get("components"))
        return [b["label"] for row in message["components"] for b in row["buttons"]]

    def sql(self, fn, *args):
        return asyncio.run(deals.bot.store.run(fn, *args))

    def freebies(self):
        return asyncio.run(deals.check_freebies())

    def watches(self):
        return asyncio.run(deals.check_watches())

    def setup(self):
        self.say("!deals setup")

    def titles(self):
        return [m["embeds"][0]["title"] for m in self.client.sent if m.get("embeds")]

    def pings(self):
        return [m["content"] for m in self.client.sent if not m.get("embeds") and "target" in m["content"]]

    def last_private(self):
        return self.client.ephemerals[-1]["content"]

    def last_reply(self):
        return self.client.sent[-1]["content"]

def test_setup_needs_manage_server_and_sets_the_channel():
    rig = Rig()
    rig.say("!deals setup", permissions=0)
    assert "Manage Server" in rig.last_private() and rig.sql(db.get_config, "channel_id") is None
    rig.setup()
    assert rig.sql(db.get_config, "channel_id") == "c1" and "this channel" in rig.last_reply()

def test_nothing_is_fetched_or_posted_before_setup():
    rig = Rig()
    assert rig.freebies() == (0, "") and rig.calls == [] and rig.client.sent == []

def test_live_free_steam_games_post_once_with_embed_link_and_end_date():
    rig = Rig()
    rig.setup()
    posted, error = rig.freebies()
    assert posted == 1 and error == ""
    assert rig.titles() == ["Dwarven Realms (Steam) Key Giveaway"]
    sent = next(m for m in rig.client.sent if m.get("embeds"))
    assert "Free to keep on Steam" in sent["embeds"][0]["description"] and "no end date given" in sent["embeds"][0]["description"]
    assert rig.freebies()[0] == 0, "already posted"
    assert not any("epic" in u or "gog" in u for u in rig.calls) and len(rig.calls) == 2

def test_a_restart_does_not_repost():
    rig = Rig()
    rig.setup()
    rig.freebies()
    path = deals.bot.data_path
    deals.bot.store = None
    deals.bot.data_path = path
    asyncio.run(deals.bot.open_store(migrate=db.init_db))
    before = len(rig.client.sent)
    assert rig.freebies()[0] == 0 and len(rig.client.sent) == before

def test_a_refused_post_is_not_marked_seen_and_retries():
    rig = Rig()
    rig.setup()
    rig.client.respond("POST", "/channels/c1/messages", ApiError(403, {"error": "forbidden"}))
    assert rig.freebies()[0] == 0, "refused, so not marked seen"
    rig.client._responses.pop(("POST", "/channels/c1/messages"))
    assert rig.freebies()[0] == 1 and rig.titles()[-1] == "Dwarven Realms (Steam) Key Giveaway"


def test_a_failing_source_is_reported():
    rig = Rig()
    rig.setup()
    rig.web[STEAM] = (500, b"")
    assert rig.freebies() == (0, "http 500")


def test_the_sources_command_is_gone_and_epic_gog_are_not_offered():
    rig = Rig()
    rig.setup()
    rig.say("!deals sources epic,gog")
    reply = rig.last_reply().lower()
    assert "deals setup" in reply and "epic" not in reply and "gog" not in reply and "sources" not in reply
    assert asyncio.run(deals.bot.store.run(db.get_config, "sources")) is None

def test_an_at_sign_in_a_title_cannot_ping_anyone():
    rig = Rig()
    rig.setup()
    steam = fixtures.load("gamerpower_steam")
    steam[0]["title"] = "Hi @everyone game"
    rig.web[STEAM] = (200, json.dumps(steam).encode())
    rig.freebies()
    assert all("@" not in t for t in rig.titles())

def test_deals_now_checks_everything_and_reports_a_failing_source():
    rig = Rig()
    rig.say("!deals now")
    assert "setup" in rig.last_reply()
    rig.setup()
    rig.web[STEAM] = (500, b"")
    rig.price(620)
    rig.say("!pricewatch 620 5", user="u-ann", permissions=0)
    rig.say("!deals now")
    assert "posted 0 new" in rig.last_private() and "Steam giveaways failed: http 500" in rig.last_private()
    rig.say("!deals now", permissions=0)
    assert "Manage Server" in rig.last_private()
    rig.say("!deals now", keep_cooldowns=True)
    rig.say("!deals now", keep_cooldowns=True)
    assert "slow down" in rig.client.ephemerals[-1]["content"]


def test_a_refused_deals_now_leaves_the_cooldown_for_a_moderator():
    rig = Rig()
    rig.setup()
    rig.say("!deals now", permissions=0)
    assert "Manage Server" in rig.last_private()
    rig.say("!deals now", keep_cooldowns=True)
    assert "slow down" not in rig.last_private() and "posted" in rig.last_private()


def due_after(seconds, key, interval):
    real = deals.time.time
    deals.time.time = lambda: real() + seconds
    try:
        return asyncio.run(deals.due(key, interval))
    finally:
        deals.time.time = real


def test_a_failed_freebies_fetch_is_retried_in_minutes_not_hours():
    rig = Rig()
    rig.setup()
    rig.web[STEAM] = (500, b"")
    assert rig.freebies() == (0, "http 500")
    key, interval = "last_freebies_at", deals.FREEBIES_INTERVAL
    assert not due_after(deals.RETRY_SECONDS - 60, key, interval)
    assert due_after(deals.RETRY_SECONDS + 60, key, interval)


def test_a_good_freebies_fetch_waits_the_whole_interval():
    rig = Rig()
    rig.setup()
    assert rig.freebies()[1] == ""
    assert not due_after(deals.RETRY_SECONDS + 60, "last_freebies_at", deals.FREEBIES_INTERVAL)
    assert due_after(deals.FREEBIES_INTERVAL + 60, "last_freebies_at", deals.FREEBIES_INTERVAL)


def test_a_watch_check_where_every_quote_failed_is_retried_in_minutes():
    rig = Rig()
    rig.setup()
    rig.price(620, cents=999)
    rig.say("!pricewatch 620 5", user="u-ann", permissions=0)
    rig.web["appids=620&"] = (503, b"")
    assert rig.watches() == 1
    key, interval = "last_watches_at", deals.WATCH_INTERVAL
    assert not due_after(deals.RETRY_SECONDS - 60, key, interval)
    assert due_after(deals.RETRY_SECONDS + 60, key, interval)
    rig.price(620, cents=999)
    rig.watches()
    assert not due_after(deals.RETRY_SECONDS + 60, key, interval), "one good quote is a finished check"


def test_deals_now_says_when_a_post_is_refused():
    rig = Rig()
    rig.setup()
    rig.client.respond("POST", "/channels/c1/messages", ApiError(403, {"error": "missing SEND_MESSAGES"}))
    rig.say("!deals now")
    assert "posted 0 new" in rig.last_private() and "was refused (missing SEND_MESSAGES)" in rig.last_private()


def test_deals_now_replies_when_the_check_itself_blows_up():
    rig = Rig()
    rig.setup()
    original = deals.check_freebies

    async def boom():
        raise KeyError("secret-detail")

    deals.check_freebies = boom
    try:
        rig.say("!deals now")
    finally:
        deals.check_freebies = original
    assert "the check failed" in rig.last_private() and "secret-detail" not in rig.last_private()
    async def down():
        raise ApiError(500, {"error": "down"})

    deals.check_freebies = down
    try:
        rig.say("!deals now")
    finally:
        deals.check_freebies = original
    assert "the check failed (http 500)" in rig.last_private()


def test_watch_add_by_link_and_by_id_then_list_and_remove_are_private_and_per_user():
    rig = Rig()
    rig.price(620)
    rig.say("!pricewatch https://store.steampowered.com/app/620/Portal_2/ $4.99", user="u-ann", permissions=0)
    assert "watching **Portal 2** (app 620) as `1`" in rig.last_private() and "9.99 USD" in rig.last_private()
    assert rig.client.sent == [], "replies stay private"
    rig.say("!pricewatch 620 3", user="u-ann", permissions=0)
    assert "updated the watch" in rig.last_private() and len(rig.sql(db.list_watches)) == 1
    rig.say("!pricewatch list", user="u-ann", permissions=0)
    assert "Portal 2" in rig.last_private() and "target 3.00 USD" in rig.last_private()
    rig.say("!pricewatch list", user="u-bob", permissions=0)
    assert "no watches yet" in rig.last_private()
    rig.say("!pricewatch remove 1", user="u-bob", permissions=0)
    assert "no watch `1`" in rig.last_private() and len(rig.sql(db.list_watches)) == 1
    rig.say("!pricewatch remove 1", user="u-ann", permissions=0)
    assert rig.sql(db.list_watches) == []

def test_watch_add_refuses_bad_input_unavailable_free_and_outages():
    rig = Rig()
    rig.say("!pricewatch")
    assert "try `!pricewatch" in rig.last_private()
    rig.say("!pricewatch portal 5")
    assert "could not search Steam (http 404)" in rig.last_private()
    rig.say("!pricewatch 620 cheap")
    assert "target price" in rig.last_private()
    rig.web["appids=1&"] = (200, fixtures.raw("appdetails_unavailable"))
    rig.say("!pricewatch 1 5")
    assert "region locked or removed" in rig.last_private()
    rig.web["appids=730&"] = (200, fixtures.raw("appdetails_free_to_play"))
    rig.say("!pricewatch 730 5")
    assert "free to play" in rig.last_private()
    rig.web["appids=620&"] = (429, b"")
    rig.say("!pricewatch 620 5")
    assert "could not reach Steam (http 429)" in rig.last_private()
    assert rig.sql(db.list_watches) == []

def test_the_watch_limit_is_per_user():
    rig = Rig()
    for app_id in range(1, deals.MAX_WATCHES_PER_USER + 1):
        rig.price(app_id)
        rig.say(f"!pricewatch {app_id} 5", user="u-ann", permissions=0)
    rig.price(99)
    rig.say("!pricewatch 99 5", user="u-ann", permissions=0)
    assert "at most" in rig.last_private()
    rig.say("!pricewatch 99 5", user="u-bob", permissions=0)
    assert "watching" in rig.last_private()

def test_a_drop_to_target_mentions_the_watcher_in_the_channel_once():
    rig = Rig()
    rig.setup()
    rig.price(620, cents=999)
    rig.say("!pricewatch 620 5", user="u-ann", permissions=0)
    rig.watches()
    assert rig.pings() == [], "above target"
    rig.price(620, cents=499, discount=50)
    rig.watches()
    assert len(rig.pings()) == 1
    ping = rig.pings()[0]
    assert ping.startswith("@ann ") and "4.99 USD (50% off)" in ping and "store.steampowered.com/app/620/" in ping
    assert rig.client.sent[-1]["channel_id"] == "c1"
    rig.watches()
    assert len(rig.pings()) == 1, "same price, no repeat"

def test_a_further_drop_pings_again_and_so_does_a_drop_after_a_rise():
    rig = Rig()
    rig.setup()
    rig.price(620, cents=999)
    rig.say("!pricewatch 620 5", user="u-ann", permissions=0)
    for cents, expected in ((499, 1), (399, 2), (450, 2), (999, 2), (450, 3)):
        rig.price(620, cents=cents)
        rig.watches()
        assert len(rig.pings()) == expected, (cents, expected)

def test_a_refused_ping_is_retried_at_the_next_check():
    rig = Rig()
    rig.setup()
    rig.price(620, cents=999)
    rig.say("!pricewatch 620 5", user="u-ann", permissions=0)
    rig.price(620, cents=400)
    rig.client.respond("POST", "/channels/c1/messages", ApiError(403, {"error": "forbidden"}))
    rig.watches()
    assert rig.sql(db.list_watches)[0]["notified_price_cents"] is None
    rig.client._responses.pop(("POST", "/channels/c1/messages"))
    rig.watches()
    assert len(rig.pings()) == 2, "the fake records the refused attempt too"
    assert rig.sql(db.list_watches)[0]["notified_price_cents"] == 400

def test_one_lookup_serves_every_watcher_of_a_game():
    rig = Rig()
    rig.setup()
    rig.price(620, cents=999)
    for user in ("u-ann", "u-bob"):
        rig.say("!pricewatch 620 5", user=user, permissions=0)
    rig.price(620, cents=400)
    rig.calls.clear()
    assert rig.watches() == 2 and len(rig.calls) == 1
    assert [p.split()[0] for p in rig.pings()] == ["@ann", "@bob"]

def test_a_removed_app_is_noticed_after_three_missed_days_once():
    rig = Rig()
    rig.setup()
    rig.price(620, cents=999)
    rig.say("!pricewatch 620 5", user="u-ann", permissions=0)
    rig.web["appids=620&"] = (200, b'{"620": {"success": false}}')
    for _ in range(5):
        rig.watches()
    notices = [m["content"] for m in rig.client.sent if "not been available" in m["content"]]
    assert len(notices) == 1 and notices[0].startswith("@ann ") and "pricewatch remove 1" in notices[0]
    assert len(rig.sql(db.list_watches)) == 1, "the watch is kept"
    rig.price(620, cents=400)
    rig.watches()
    assert len(rig.pings()) == 1 and rig.sql(db.list_watches)[0]["misses"] == 0

def test_a_removed_member_loses_their_watches():
    rig = Rig()
    rig.setup()
    rig.price(620, cents=999)
    rig.say("!pricewatch 620 5", user="u-ann", permissions=0)
    rig.say("!pricewatch 620 5", user="u-bob", permissions=0)
    asyncio.run(feed_frame(deals.bot, {"type": "member.removed", "user_id": "u-ann"}))
    assert [w["user_id"] for w in rig.sql(db.list_watches)] == ["u-bob"]

def test_a_deleted_account_found_at_check_time_loses_its_watches_unpinged():
    rig = Rig()
    rig.setup()
    rig.price(620, cents=999)
    rig.say("!pricewatch 620 5", user="u-ann", permissions=0)
    deals.bot.space.members.pop("u-ann", None)
    rig.client.respond("GET", "/users/u-ann", ApiError(404, {"error": "not found"}))
    rig.price(620, cents=400)
    assert rig.watches() == 0
    assert rig.pings() == [] and rig.sql(db.list_watches) == []

def test_a_price_in_another_currency_than_the_watch_is_skipped_not_compared():
    rig = Rig()
    rig.setup()
    rig.price(620, cents=999)
    rig.say("!pricewatch 620 5", user="u-ann", permissions=0)
    rig.price(620, cents=300, currency="EUR")
    rig.watches()
    assert rig.pings() == []

def test_a_steam_outage_leaves_watches_untouched():
    rig = Rig()
    rig.setup()
    rig.price(620, cents=999)
    rig.say("!pricewatch 620 5", user="u-ann", permissions=0)
    rig.web["appids=620&"] = (503, b"")
    rig.watches()
    watch = rig.sql(db.list_watches)[0]
    assert watch["misses"] == 0 and watch["last_price_cents"] == 999

def test_the_loops_run_when_due_and_not_again_before_their_interval():
    rig = Rig()
    rig.setup()
    assert asyncio.run(deals.due("last_freebies_at", deals.FREEBIES_INTERVAL))
    rig.freebies()
    assert not asyncio.run(deals.due("last_freebies_at", deals.FREEBIES_INTERVAL))
    assert asyncio.run(deals.due("last_watches_at", deals.WATCH_INTERVAL))
    assert deals.FREEBIES_INTERVAL == 10800 and deals.WATCH_INTERVAL == 86400

def test_a_game_name_with_one_strong_hit_is_watched_and_echoed():
    rig = Rig()
    rig.price(620)
    rig.search("Portal%202", "storesearch_portal_2")
    rig.say("!pricewatch Portal 2 4.99", user="u-ann", permissions=0)
    assert "watching **Portal 2** (app 620)" in rig.last_private() and rig.client.sent == []
    assert rig.sql(db.list_watches)[0]["app_id"] == 620
    assert any("storesearch" in u and "term=Portal%202" in u and "cc=us" in u for u in rig.calls)


def test_a_name_and_price_split_on_any_whitespace():
    rig = Rig()
    rig.price(620)
    rig.search("Portal%202", "storesearch_portal_2")
    rig.say("!pricewatch Portal 2\n4.99", user="u-ann", permissions=0)
    assert "watching **Portal 2** (app 620)" in rig.last_private()
    assert rig.sql(db.list_watches)[0]["target_price_cents"] == 499


def test_a_name_that_matches_nothing_asks_for_the_app_id():
    rig = Rig()
    rig.search("zzzqqqxx", "storesearch_none")
    rig.say("!pricewatch zzzqqqxx 5", user="u-ann", permissions=0)
    assert 'no game matching "zzzqqqxx"' in rig.last_private() and "app id" in rig.last_private()
    assert rig.sql(db.list_watches) == []


def test_an_ambiguous_name_offers_a_pick_list_and_only_the_invoker_may_choose():
    rig = Rig()
    rig.price(400, name="Portal", cents=999)
    rig.search("portal%20tower", "storesearch_portal")
    rig.say("!pricewatch portal tower 5", user="u-ann", permissions=0)
    assert rig.buttons()[:3] == ["Portal 2 (620)", "Portal (400)", "Portal Knights (374040)"] and len(rig.buttons()) == 6, "five candidates and Cancel"
    assert rig.sql(db.list_watches) == []
    rig.press("dealspick:sel:1", user="u-bob")
    assert rig.sql(db.list_watches) == [], "someone else pressed"
    rig.press("dealspick:sel:1", user="u-ann")
    watches = rig.sql(db.list_watches)
    assert [(w["app_id"], w["user_id"], w["target_price_cents"]) for w in watches] == [(400, "u-ann", 500)]
    assert any("watching **Portal** (app 400)" in str(call[2]) for call in rig.client.calls if call[0] == "PATCH")
    assert rig.client.component_edits[-1]["components"] == [], "the buttons are gone once a pick is made"


def test_a_steam_search_outage_says_so_and_adds_nothing():
    rig = Rig()
    rig.web["storesearch"] = (503, b"")
    rig.say("!pricewatch portal 5", user="u-ann", permissions=0)
    assert "could not search Steam (http 503)" in rig.last_private() and "app id" in rig.last_private()
    assert rig.sql(db.list_watches) == []


def test_a_link_or_id_never_touches_the_search():
    rig = Rig()
    rig.price(620)
    rig.say("!pricewatch https://store.steampowered.com/app/620/Portal_2/ 5", user="u-ann", permissions=0)
    rig.say("!pricewatch 620 5", user="u-ann", permissions=0)
    assert not any("storesearch" in u for u in rig.calls)


def test_an_unexpected_error_in_a_deals_command_gets_a_generic_private_reply():
    rig = Rig()

    def boom(*args):
        raise KeyError("db secret")

    original = db.count_watches
    db.count_watches = boom
    try:
        rig.say("!pricewatch 620 5", user="u-ann", permissions=0)
    finally:
        db.count_watches = original
    assert rig.last_private() == UNEXPECTED_ERROR_REPLY and "secret" not in rig.last_private()


def test_the_help_and_usage_strings_name_pricewatch_not_watch():
    rig = Rig()
    rig.say("!pricewatch")
    assert "!pricewatch <game name" in rig.last_private() and "!watch" not in rig.last_private()
    rig.say("!pricewatch list", user="u-bob", permissions=0)
    assert "!pricewatch <game name" in rig.last_private() and "!watch" not in rig.last_private()
    rig.say("!deals")
    assert "!pricewatch" in rig.last_reply() and "!watch" not in rig.last_reply()


def at(hour, day=1):
    return datetime.datetime(2026, 10, day, hour, 5, tzinfo=datetime.timezone.utc)


def digest_rig():
    rig = Rig()
    rig.web["featuredcategories"] = (200, fixtures.raw("featuredcategories_specials"))
    rig.setup()
    return rig


def digests(rig):
    return [m for m in rig.client.sent if m.get("embeds") and "deals for" in (m["embeds"][0].get("title") or "")]


def test_the_digest_is_off_until_an_admin_turns_it_on_and_only_an_admin_can():
    rig = digest_rig()
    assert not asyncio.run(deals.digest_due(at(20)))
    rig.say("!deals digest on", user="u-ann", permissions=0)
    assert "Manage Server" in rig.last_private() and not asyncio.run(deals.digest_due(at(20)))
    rig.say("!deals digest on")
    assert "is on" in rig.last_private() and asyncio.run(deals.digest_due(at(20)))
    rig.say("!deals digest off")
    assert "is off" in rig.last_private() and not asyncio.run(deals.digest_due(at(20)))


def test_the_digest_waits_for_its_hour_and_posts_once_a_day():
    rig = digest_rig()
    rig.say("!deals digest on")
    rig.say("!deals digest 9")
    assert "09:00 UTC" in rig.last_private()
    assert not asyncio.run(deals.digest_due(at(8)))
    assert asyncio.run(deals.digest_due(at(9)))
    posted, error = asyncio.run(deals.check_digest(at(9)))
    assert posted == 6 and error == "" and len(digests(rig)) == 1
    assert not asyncio.run(deals.digest_due(at(23)))
    assert asyncio.run(deals.digest_due(at(9, day=2)))


def test_the_digest_links_each_game_and_mentions_no_one():
    rig = digest_rig()
    asyncio.run(deals.check_digest(at(18)))
    embed = digests(rig)[0]["embeds"][0]
    assert embed["title"] == "Steam deals for 2026-10-01"
    assert "[Moon Sweepers](https://store.steampowered.com/app/" in embed["description"]
    assert "@" not in embed["description"]


def test_a_game_featured_this_week_is_not_repeated_but_returns_after_it():
    rig = digest_rig()
    asyncio.run(deals.check_digest(at(18)))
    posted, _ = asyncio.run(deals.check_digest(at(18, day=2)))
    assert posted == 0 and len(digests(rig)) == 1, "the same six games were posted twice in a week"
    posted, _ = asyncio.run(deals.check_digest(at(18, day=9)))
    assert posted == 6 and len(digests(rig)) == 2


def test_a_steam_failure_posts_nothing_and_tries_again_the_same_day():
    rig = digest_rig()
    rig.say("!deals digest on")
    rig.web["featuredcategories"] = (503, b"")
    assert asyncio.run(deals.check_digest(at(18))) == (0, "http 503")
    assert digests(rig) == [] and asyncio.run(deals.digest_due(at(19)))


def test_a_refused_digest_post_is_retried():
    rig = digest_rig()
    rig.say("!deals digest on")
    rig.client.respond("POST", "/channels/c1/messages", ApiError(403, {"error": "missing SEND_MESSAGES"}))
    assert asyncio.run(deals.check_digest(at(18)))[0] == 0
    assert asyncio.run(deals.digest_due(at(19)))


def test_a_bad_digest_setting_is_explained():
    rig = digest_rig()
    rig.say("!deals digest 30")
    assert "0 to 23" in rig.last_private() and rig.sql(db.get_config, "digest_hour") is None


def test_a_member_the_server_cannot_look_up_has_no_mention():
    rig = Rig()
    rig.client.respond("GET", "/users/u-zed", ApiError(503, "unavailable"))
    assert asyncio.run(deals.mention_for("u-zed")) is None


def test_one_odd_giveaway_entry_does_not_stop_the_others():
    rig = Rig()
    rig.setup()
    steam = fixtures.load("gamerpower_steam")
    odd = {key: value for key, value in steam[0].items() if key != "title"}
    rig.web[STEAM] = (200, json.dumps([odd, "nonsense", *steam]).encode())
    assert rig.freebies() == (1, "")


def test_a_ping_whose_answer_was_lost_is_sent_again_under_the_same_id():
    rig = Rig()
    rig.setup()
    rig.price(620, cents=999)
    rig.say("!pricewatch 620 5", user="u-ann", permissions=0)
    rig.price(620, cents=400)
    rig.client.respond("POST", "/channels/c1/messages", ApiError(None, "answer lost"))
    rig.watches()
    rig.client._responses.pop(("POST", "/channels/c1/messages"))
    rig.watches()
    first, second = [m["id"] for m in rig.client.sent if "target" in m.get("content", "")]
    assert first == second


def test_the_same_price_after_a_rise_is_a_new_ping():
    rig = Rig()
    rig.setup()
    rig.price(620, cents=999)
    rig.say("!pricewatch 620 5", user="u-ann", permissions=0)
    for cents in (400, 999, 400):
        rig.price(620, cents=cents)
        rig.watches()
    first, second = [m["id"] for m in rig.client.sent if "target" in m.get("content", "")]
    assert first != second


def test_each_check_runs_on_its_own_so_one_that_fails_leaves_the_others():
    assert {"deals-freebies", "deals-watches", "deals-digest"} <= set(deals.bot._periodic)


def test_a_deleted_deals_channel_is_forgotten():
    rig = Rig()
    rig.setup()
    asyncio.run(feed_frame(deals.bot, {"type": "channel.deleted", "channel_id": "other"}))
    assert rig.sql(db.get_config, "channel_id") == "c1"
    asyncio.run(feed_frame(deals.bot, {"type": "channel.deleted", "channel_id": "c1"}))
    assert rig.sql(db.get_config, "channel_id") is None


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"PASS: {test.__name__}")
    print(f"all {len(tests)} tests passed")
