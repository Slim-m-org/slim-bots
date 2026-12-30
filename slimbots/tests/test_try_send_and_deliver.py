"""`try_send` for a post that may go missing, `deliver` for one that must not: which refusal means what."""

import logging

import pytest

from slimbots import ApiError
from slimbots.testing import FakeAsyncClient

ROUTE = "/channels/c1/messages"


def refused(status, body=None):
    client = FakeAsyncClient()
    client.respond("POST", ROUTE, ApiError(status, {"error": "no"} if body is None else body))
    return client


async def test_a_sent_message_is_true_and_takes_what_send_takes():
    client = FakeAsyncClient()
    assert await client.try_send("c1", "hello", reply_to_id="m1", mentions=["@kim"]) is True
    assert client.sent[-1]["reply_to_id"] == "m1"


@pytest.mark.parametrize("status", [403, 404])
async def test_a_channel_that_refuses_is_false_with_one_line(caplog, status):
    caplog.set_level(logging.INFO)
    assert await refused(status).try_send("c1", "hello") is False
    (line,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "c1" in line.getMessage() and str(status) in line.getMessage() and "hello" not in line.getMessage()


@pytest.mark.parametrize("err", [ApiError(400, {"error": "too long"}), ApiError(500, {"error": "down"}), ApiError(None, "gone"),
                                 ApiError(404, "404 page not found"), ApiError(401, {"error": "invalid credentials"})], ids=str)
async def test_any_other_fault_is_raised(err):
    client = FakeAsyncClient()
    client.respond("POST", ROUTE, err)
    with pytest.raises(ApiError) as caught:
        await client.try_send("c1", "hello")
    assert caught.value is err


@pytest.mark.parametrize("status, body, done", [
    (403, None, False), (404, None, False), (404, "404 page not found", False), (429, None, False), (502, "", False), (None, "gone", False),
    (400, None, True), (413, None, True), (413, "too large", True), (409, None, True),
])
async def test_deliver_waits_for_the_channel_and_skips_a_text_that_can_never_be_posted(status, body, done):
    assert await refused(status, body).deliver("c1", "hello", message_id="m9") is done


async def test_a_refused_delivery_says_whether_it_comes_back(caplog):
    await refused(403).deliver("c1", "hello", message_id="m9")
    await refused(400).deliver("c1", "hello", message_id="m9")
    later, never = [r.getMessage() for r in caplog.records if "m9" in r.getMessage()]
    assert "trying later" in later and "skipped" in never and "c1" in later


async def test_a_revoked_token_is_never_swallowed():
    for call in (refused(401).try_send("c1", "x"), refused(401).deliver("c1", "x", message_id="m9")):
        with pytest.raises(ApiError):
            await call
