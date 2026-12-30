#!/usr/bin/env python3
"""Commands, the op budget and undo against FakeAsyncClient and scripted sources; run directly: python3 test_bot.py."""

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bot as draw  # noqa: E402
import sources  # noqa: E402
from slimbots.models import Channel  # noqa: E402
from slimbots.http import ApiError  # noqa: E402
from slimbots.permissions import Permissions  # noqa: E402
from slimbots.testing import FakeAsyncClient, feed_frame, human, run_module_tests, wire_bot  # noqa: E402

ANN = human("u-ann", "ann", "Ann")
BOB = human("u-bob", "bob", "Bob")
real_reference_image = sources.reference_image
real_find_pictures = sources.find_pictures
CANDIDATE = {"url": "https://t/1.jpg", "title": "A cat", "creator": "Sam", "license": "CC BY 2.0", "landing": "https://page/1"}


def disc():
    return [[0 if (x - 24) ** 2 + (y - 24) ** 2 <= 196 else 255 for x in range(48)] for y in range(48)]


class CanvasClient(FakeAsyncClient):
    def __init__(self):
        super().__init__(me_id="bot-1")
        self.placed, self.ops, self.rate_limit_next = [], [], 0
        self.existing, self.viewport_error = [], None
        self.batches, self.batch_error = [], ApiError(404, {"error": "not found"})

    async def call(self, method, path, body=None, **kw):
        if path.endswith("/canvas/objects/batch") and method == "POST":
            self.batches.append(body)
            if self.batch_error:
                raise self.batch_error
            if self.rate_limit_next:
                self.rate_limit_next -= 1
                raise ApiError(429, {"error": "rate limited"})
            self.placed.extend(body["objects"])
            return {"objects": body["objects"]}
        if path.endswith("/canvas/objects") and method == "POST":
            if self.rate_limit_next:
                self.rate_limit_next -= 1
                raise ApiError(429, {"error": "rate limited"})
            self.placed.append(body)
            return {**body, "seq": len(self.placed)}
        if path.endswith("/canvas/objects") and method == "GET":
            if self.viewport_error:
                raise self.viewport_error
            return {"objects": self.existing, "has_more": False, "latest_seq": 1}
        if path.endswith("/canvas/ops"):
            self.ops.append(body)
            return {"affected": len(body.get("object_ids", []))}
        return await super().call(method, path, body, **kw)


class Rig:
    def __init__(self, grid=None, results=None):
        draw.PACE_SECONDS, draw.COOLDOWN_SECONDS, draw.AI_COOLDOWN, draw.MAX_STROKES, draw.RATE_BACKOFF = 0, 0, 0, 150, 0
        draw.last_draw.clear()
        self.client = CanvasClient()
        self.client.respond("GET", "/users/u-ann", {**ANN, "role_ids": []})
        self.client.respond("GET", "/users/u-bob", {**BOB, "role_ids": []})
        wire_bot(draw.bot, self.client, db_name="draw.db")
        asyncio.run(draw.bot.open_store(migrate=draw.store_db.init_db))
        draw.planner, draw.busy = None, set()
        draw.batch_state["available"] = None
        draw.bot.me_id = "bot-1"
        self.client.respond("GET", "/members/bot-1/permissions", {"permissions": Permissions.VIEW_CHANNEL | Permissions.USE_CANVAS})
        self.client.respond("GET", "/channels/c-voice/permissions", {"permissions": Permissions.VIEW_CHANNEL | Permissions.USE_CANVAS})
        for user in (ANN, BOB):
            self.grant_in_call(user, Permissions.VIEW_CHANNEL | Permissions.USE_CANVAS | Permissions.MANAGE_CANVAS)
        draw.bot.space.channels = {"c-voice": Channel({"id": "c-voice", "name": "lounge", "kind": "voice"})}
        self.in_call(ANN)
        self.in_call(BOB)
        self.searches, self.grid = [], grid if grid is not None else disc()

        def find(get, subject, google=None, report=None, serpapi=None, on_call=None):
            self.searches.append(subject)
            return iter([CANDIDATE] if results is None else results)

        sources.find_pictures = find
        sources.fetch_picture = lambda get, url: b"bytes"
        sources.decode_gray = lambda data, size: (self.grid, len(self.grid[0]), len(self.grid))

        async def no_gateway(frame):
            return None

        draw.bot.send_frame = no_gateway

    def grant_in_call(self, user, bits, channel="c-voice"):
        body = {"user_id": user["id"], "permissions": bits, "channel_id": channel}
        self.client.respond("GET", f"/members/{user['id']}/permissions?channel_id={channel}", body)

    def in_call(self, user, channel="c-voice"):
        draw.bot.voice._note_joined(channel, user["id"])

    def say(self, text, user=ANN, permissions=0, channel="c1"):
        member = draw.bot.space._make_member({**user, "role_ids": []})
        member._base_permissions = permissions
        draw.bot.space.members[user["id"]] = member
        asyncio.run(draw.bot.process_message({"id": "m1", "channel_id": channel, "author_id": user["id"], "content": text, "seq": 1}))
        return self.client.ephemerals[-1]["content"] if self.client.ephemerals else ""


def test_draw_places_stroke_objects_inside_its_slot_and_credits_the_source():
    rig = Rig()
    rig.say("!draw cat")
    assert rig.client.placed and len(rig.client.placed) <= draw.MAX_STROKES
    assert all(p["kind"] == "stroke" for p in rig.client.placed)
    left, top = draw.corner(0)
    for p in rig.client.placed:
        assert left <= p["x"] and p["x"] + p["w"] <= left + draw.SIZE + 1 and top <= p["y"] and p["y"] + p["h"] <= top + draw.SIZE + 1
        assert len(json.dumps(p["props"])) < 4096 and len(p["props"]["points"]) % 2 == 0
    reply = rig.client.sent[-1]["content"]
    assert "A cat" in reply and "Sam" in reply and "CC BY 2.0" in reply and "https://page/1" in reply


def test_the_drawing_is_recognisably_the_picture_not_a_scribble():
    rig = Rig()
    rig.say("!draw cat")
    xs = [p["x"] for p in rig.client.placed] + [p["x"] + p["w"] for p in rig.client.placed]
    left, _ = draw.corner(0)
    scale = draw.SIZE / 48
    assert abs(min(xs) - left - 8.5 * scale) < 2 * scale and abs(max(xs) - left - 39.5 * scale) < 2 * scale


def test_a_busy_picture_stays_inside_the_op_budget():
    state, rows = 7, []
    for _ in range(96):
        row = []
        for _ in range(96):
            state = (state * 1103515245 + 12345) % 2**31
            row.append(state % 256)
        rows.append(row)
    rig = Rig(grid=rows)
    draw.MAX_STROKES = 40
    rig.say("!draw static")
    assert 0 < len(rig.client.placed) <= 40


def test_undo_removes_the_whole_drawing_in_batches_and_only_your_own():
    rig = Rig()
    rig.say("!draw cat")
    placed = [p["id"] for p in rig.client.placed]
    assert "no drawing to undo" in rig.say("!draw undo", user=BOB)
    assert "removed your drawing" in rig.say("!draw undo")
    removed = [i for op in rig.client.ops for i in op["object_ids"]]
    assert removed == placed and all(len(op["object_ids"]) <= 64 for op in rig.client.ops)
    assert "no drawing to undo" in rig.say("!draw undo")


def test_clear_needs_manage_canvas_and_removes_every_drawing():
    rig = Rig()
    rig.say("!draw cat")
    rig.say("!draw dog", user=BOB)
    rig.grant_in_call(ANN, Permissions.VIEW_CHANNEL | Permissions.USE_CANVAS)
    assert "Manage Canvas" in rig.say("!draw clear")
    rig.grant_in_call(ANN, Permissions.VIEW_CHANNEL | Permissions.MANAGE_CANVAS)
    assert "removed 2 drawings" in rig.say("!draw clear")
    assert len([i for op in rig.client.ops for i in op["object_ids"]]) == len(rig.client.placed)


def test_the_area_holds_six_drawings_and_undo_frees_a_slot():
    rig = Rig()
    for _ in range(draw.SLOTS):
        rig.say("!draw cat")
    rig.client.existing = list(rig.client.placed)
    rig.say("!draw cat")
    assert "holds 6 drawings" in rig.client.ephemerals[-1]["content"]
    rig.say("!draw undo")
    count = len(rig.client.placed)
    rig.say("!draw cat")
    assert len(rig.client.placed) > count


def test_a_rate_limited_placement_is_retried_not_dropped():
    rig = Rig()
    rig.client.rate_limit_next = 2
    rig.say("!draw cat")
    assert rig.client.placed and "strokes" in rig.client.sent[-1]["content"]


def test_nothing_found_and_a_flat_picture_each_get_a_sentence():
    assert "no picture matched" in Rig(results=[]).say("!draw zzzz")
    assert "could not turn" in Rig(grid=[[200] * 30 for _ in range(30)]).say("!draw blank")


def test_bad_input_and_the_per_member_cooldown():
    rig = Rig()
    assert "draw undo" in rig.say("!draw")
    assert "under 60 characters" in rig.say("!draw " + "x" * 80)
    draw.COOLDOWN_SECONDS = 60
    rig.say("!draw cat")
    assert "can draw again" in rig.say("!draw cat")
    assert not rig.searches[1:]


def test_pillow_missing_is_reported_once_not_tried_on_every_candidate():
    rig = Rig(results=[CANDIDATE, CANDIDATE, CANDIDATE])

    def no_pillow(data, size):
        raise sources.SourceError("Pillow is not installed on this bot, so it cannot read pictures")

    sources.decode_gray = no_pillow
    assert "Pillow is not installed" in rig.say("!draw cat")


def test_an_at_sign_in_the_query_cannot_ping():
    rig = Rig()
    rig.say("!draw @everyone")
    assert "@everyone" not in rig.client.sent[-1]["content"]


def test_a_board_cleared_in_the_app_takes_new_traced_drawings():
    rig = Rig()
    for _ in range(draw.SLOTS):
        rig.say("!draw trace cat")
    rig.client.existing = list(rig.client.placed)
    rig.say("!draw trace cat")
    assert "holds 6 drawings" in rig.client.ephemerals[-1]["content"]
    before = len(rig.client.placed)
    rig.client.existing = []
    rig.say("!draw trace cat")
    assert len(rig.client.placed) > before


def test_a_full_board_that_is_still_there_stays_full():
    rig = Rig()
    for _ in range(draw.SLOTS):
        rig.say("!draw trace cat")
    rig.client.existing = list(rig.client.placed)
    before = len(rig.client.placed)
    rig.say("!draw trace cat")
    assert len(rig.client.placed) == before and "holds 6 drawings" in rig.client.ephemerals[-1]["content"]


def test_an_attempt_that_drew_nothing_waits_only_a_little():
    rig = Rig(results=[])
    draw.COOLDOWN_SECONDS = 60
    assert "no picture matched" in rig.say("!draw zzzz")
    reply = rig.say("!draw zzzz")
    assert "again in" in reply and int(reply.split("again in ")[1].split("s")[0]) <= draw.RETRY_SECONDS + 1


def test_a_deleted_accounts_words_go_and_its_drawing_can_still_be_cleared():
    rig = Rig()
    rig.say("!draw cat")
    asyncio.run(feed_frame(draw.bot, {"type": "member.removed", "user_id": "u-ann", "deleted": True}))
    kept = draw.bot.store.connection.execute("SELECT user_id, query FROM drawings").fetchall()
    assert [tuple(row) for row in kept] == [("", "")]
    assert "removed 1 drawing" in rig.say("!draw clear", user=BOB, permissions=Permissions.MANAGE_CANVAS)


def test_a_404_that_is_not_the_servers_own_keeps_the_drawing_for_another_try():
    rig = Rig()
    rig.say("!draw cat")
    original = rig.client.call

    async def proxy(method, path, body=None, **kw):
        if path.endswith("/canvas/ops"):
            raise ApiError(404, {"error": "not found"})
        return await original(method, path, body, **kw)

    rig.client.call = proxy
    rig.say("!draw undo")
    assert draw.bot.store.connection.execute("SELECT live FROM drawings").fetchall()[0][0] == 1

if __name__ == "__main__":
    run_module_tests(globals())
