import json

import httpx
import pytest

from slimbots import BadArgument
from slimbots.arguments import _member
from slimbots.http import ApiError, AsyncClient
from slimbots.space import Space


async def test_raw_body_sends_bytes_as_is_not_json():
    seen = {}

    def handler(request):
        seen["content"] = request.content
        seen["json_header"] = request.headers.get("content-type")
        return httpx.Response(200, json={"id": "att-1"})

    client = AsyncClient("https://fake.invalid", "slimbot_fake", "test/1.0")
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://fake.invalid")

    result = await client.call("POST", "/attachments", raw_body=b"\x89PNGdata")
    assert seen["content"] == b"\x89PNGdata"
    assert result == {"id": "att-1"}


async def test_json_body_still_works_when_raw_body_is_not_given():
    seen = {}

    def handler(request):
        seen["content"] = request.content
        return httpx.Response(200, json={"ok": True})

    client = AsyncClient("https://fake.invalid", "slimbot_fake", "test/1.0")
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://fake.invalid")

    await client.call("POST", "/x", {"a": 1})
    assert seen["content"] == b'{"a":1}' or b"a" in seen["content"]


def _client(handler):
    client = AsyncClient("https://fake.invalid", "slimbot_fake", "test/1.0")
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://fake.invalid", headers={"authorization": "Bearer slimbot_fake"})
    return client


async def test_download_returns_the_raw_body_with_the_bots_auth():
    seen = {}

    def handler(request):
        seen["auth"], seen["url"] = request.headers.get("authorization"), str(request.url)
        return httpx.Response(200, content=b"\x89PNGbytes")

    assert await _client(handler).download("/attachments/abc") == b"\x89PNGbytes"
    assert seen == {"auth": "Bearer slimbot_fake", "url": "https://fake.invalid/attachments/abc"}


async def test_download_refuses_a_body_past_max_bytes_even_without_a_content_length():
    from slimbots.http import ApiError, ResponseTooLarge

    async def stream():
        yield b"a" * 60
        yield b"b" * 60

    def handler(request):
        return httpx.Response(200, content=stream())

    try:
        await _client(handler).download("/x", max_bytes=100)
    except ResponseTooLarge as err:
        assert isinstance(err, ApiError) and err.status is None and err.limit == 100
    else:
        raise AssertionError("expected ResponseTooLarge")


async def test_download_refuses_on_a_declared_length_before_reading():
    from slimbots.http import ResponseTooLarge

    def handler(request):
        return httpx.Response(200, content=b"x" * 50, headers={"content-length": "500"})

    try:
        await _client(handler).download("/x", max_bytes=100)
    except ResponseTooLarge:
        pass
    else:
        raise AssertionError("expected ResponseTooLarge")


async def test_download_turns_an_http_error_and_a_network_failure_into_api_errors():
    from slimbots.http import ApiError

    def missing(request):
        return httpx.Response(404, json={"error": "not found"})

    try:
        await _client(missing).download("/x")
    except ApiError as err:
        assert err.status == 404 and err.reason == "not found"

    def broken(request):
        raise httpx.ConnectError("down")

    try:
        await _client(broken).download("/x")
    except ApiError as err:
        assert err.status is None
    else:
        raise AssertionError("expected ApiError")


async def test_download_gives_up_after_the_timeout_with_an_api_error():
    import asyncio

    from slimbots import http
    from slimbots.http import ApiError

    async def slow():
        await asyncio.sleep(1)
        yield b"late"

    def handler(request):
        return httpx.Response(200, content=slow())

    original = http.DEFAULT_TIMEOUT
    http.DEFAULT_TIMEOUT = 0.05
    try:
        await _client(handler).download("/x")
    except ApiError as err:
        assert err.status is None and "timed out" in str(err)
    else:
        raise AssertionError("expected ApiError")
    finally:
        http.DEFAULT_TIMEOUT = original


async def test_text_a_member_typed_stays_one_path_segment():
    seen = []

    def handler(request):
        seen.append(request.url.raw_path)
        return httpx.Response(200, json={})

    client = _client(handler)
    for typed in ("../me", "a?b=1", "x/../../me", "a#b"):
        await client.get_user(typed)
    await client.member_permissions("../me")
    assert seen == [b"/users/..%2Fme", b"/users/a%3Fb%3D1", b"/users/x%2F..%2F..%2Fme", b"/users/a%23b", b"/members/..%2Fme/permissions"]


@pytest.mark.parametrize("typed", [".", ".."])
async def test_a_bare_dot_segment_is_refused_as_not_found_and_sends_nothing(typed):
    seen = []
    client = _client(lambda request: seen.append(request.url.raw_path) or httpx.Response(200, json={}))
    for call in (client.get_user, client.member_permissions, client.open_dm):
        with pytest.raises(ApiError) as raised:
            await call(typed)
        assert raised.value.status == 404
    assert seen == []


async def test_a_member_argument_that_is_only_dots_reads_as_no_such_member():
    seen = []
    client = _client(lambda request: seen.append(request.url.raw_path) or httpx.Response(200, json={}))
    ctx = type("Ctx", (), {"bot": type("B", (), {"space": Space(client)})()})()
    for typed in ("..", ".", "@.."):
        with pytest.raises(BadArgument, match="no member called"):
            await _member(ctx, typed, "who")
    assert seen == []


async def test_an_id_that_is_already_safe_is_sent_unchanged():
    seen = []
    client = _client(lambda request: seen.append(request.url.path) or httpx.Response(200, json={}))
    await client.get_user("0192b1c2-7d3e-7a10-8c55-3f2a9d4e6b70")
    assert seen == ["/users/0192b1c2-7d3e-7a10-8c55-3f2a9d4e6b70"]


def test_a_plaintext_base_that_is_not_loopback_is_refused_before_any_request():
    import pytest

    with pytest.raises(ValueError, match="refusing to send a bot token over http"):
        AsyncClient("http://10.0.0.5:8080", "slimbot_fake", "test/1.0")
    for allowed in ("https://my.space", "http://localhost:8080", "http://127.0.0.1:8080", "http://[::1]:8080"):
        AsyncClient(allowed, "slimbot_fake", "test/1.0")


async def test_send_marks_a_repost_of_a_member_and_leaves_the_field_out_otherwise():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "m1", "channel_id": "c1", "content": "x"})

    client = _client(handler)
    await client.send("c1", "quoted", repost_of_author_id="u9")
    await client.send("c1", "plain")
    assert bodies[0]["repost_of_author_id"] == "u9"
    assert "repost_of_author_id" not in bodies[1]
