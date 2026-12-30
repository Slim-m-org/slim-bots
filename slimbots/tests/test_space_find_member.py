"""`Space.find_member`: cache first, then one fetch, and None instead of an exception when the user is gone."""

import pytest

from slimbots.http import ApiError
from slimbots.space import Space
from slimbots.testing import FakeAsyncClient

USER = {"id": "u1", "username": "nick", "display_name": "Nick", "is_bot": False, "is_webhook": False, "role_ids": []}


async def test_a_cached_member_is_returned_without_a_request():
    client = FakeAsyncClient()
    space = Space(client)
    client.respond("GET", "/users/u1", USER)
    cached = await space.fetch_member("u1")
    client.calls.clear()
    assert await space.find_member("u1") is cached
    assert client.calls == []


async def test_an_uncached_member_is_fetched_and_cached():
    client = FakeAsyncClient()
    space = Space(client)
    client.respond("GET", "/users/u1", USER)
    member = await space.find_member("u1")
    assert member is not None and member.username == "nick"
    assert space.members["u1"] is member


async def test_a_missing_user_reads_as_none():
    client = FakeAsyncClient()
    space = Space(client)
    client.respond("GET", "/users/gone", ApiError(404, {"error": "not found"}))
    assert await space.find_member("gone") is None


async def test_a_typed_dot_segment_asks_for_that_user_and_never_for_another_route():
    client = FakeAsyncClient()
    space = Space(client)
    client.respond("GET", "/users/..%2Fme", ApiError(404, {"error": "not found"}))
    assert await space.find_member("../me") is None
    assert client.calls == [("GET", "/users/..%2Fme", None, None)] and "../me" not in space.members


@pytest.mark.parametrize("failure", [
    ApiError(503, {"error": "unavailable"}), ApiError(None, "connection refused"), ApiError(401, {"error": "unauthorized"}),
    ApiError(403, {"error": "forbidden"}),
], ids=["server-error", "network", "revoked-token", "forbidden"])
async def test_a_failed_lookup_is_raised_not_read_as_no_such_user(failure):
    client = FakeAsyncClient()
    space = Space(client)
    client.respond("GET", "/users/u1", failure)
    with pytest.raises(ApiError) as raised:
        await space.find_member("u1")
    assert raised.value is failure
    assert "u1" not in space.members
