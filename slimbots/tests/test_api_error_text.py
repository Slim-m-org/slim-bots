"""An error's text is one line: the server's own sentence, or the name of what answered instead of it."""

import logging

import httpx
import pytest

from slimbots import ApiError
from slimbots.http import AsyncClient, is_not_found, route_of

CLOUDFLARE = "<!DOCTYPE html>\n<!--[if lt IE 7]> <html class=\"no-js ie6 oldie\" lang=\"en-US\"> <![endif]-->\nYour IP: 203.0.113.7"


def test_a_web_page_is_named_not_quoted():
    assert str(ApiError(521, CLOUDFLARE)) == "HTTP 521: a web page instead of an answer, so not from slim-m itself"
    assert "<" not in str(ApiError(404, "\n <html><body>nope</body></html>"))


def test_the_servers_own_sentence_and_the_missing_permission_are_kept():
    err = ApiError(403, {"error": "insufficient permissions", "missing": ["KICK_MEMBERS", "BAN_MEMBERS"]})
    assert str(err) == "HTTP 403: insufficient permissions (missing: KICK_MEMBERS, BAN_MEMBERS)"
    assert err.missing == ["KICK_MEMBERS", "BAN_MEMBERS"]
    assert ApiError(403, {"error": "forbidden", "missing": None}).missing == [] and ApiError(500, "x").missing == []


def test_any_other_answer_is_cut_to_one_short_line():
    text = str(ApiError(502, "bad\ngateway " + "x" * 1000))
    assert text.startswith("HTTP 502: bad gateway xxx") and "\n" not in text and len(text) < 250


async def failing(handler, monkeypatch):
    client = AsyncClient("https://slim.example", "slimbot_t", "ua")
    client._http = httpx.AsyncClient(base_url=client.base, transport=httpx.MockTransport(handler))

    async def no_wait(seconds):
        return None

    return client, no_wait


async def test_a_network_error_without_words_is_named_by_its_kind(monkeypatch):
    def timeout(request):
        raise httpx.ReadTimeout("")

    client, no_wait = await failing(timeout, monkeypatch)
    with pytest.raises(ApiError) as caught:
        await client.call("GET", "/me", sleep=no_wait)
    assert str(caught.value) == "network error: ReadTimeout"


async def test_a_call_that_finally_failed_leaves_one_info_line_without_typed_words(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    client, no_wait = await failing(lambda request: httpx.Response(500, json={"error": "down"}), monkeypatch)
    with pytest.raises(ApiError):
        await client.call("PUT", "/messages/0190-ab/reactions/hello%20there", sleep=no_wait)
    lines = [r.getMessage() for r in caplog.records if r.name == "slimbots.http"]
    assert lines == ["PUT /messages/*/reactions/* failed: HTTP 500: down"]


@pytest.mark.parametrize("path, route", [
    ("/me", "/me"),
    ("/users/nick", "/users/*"),
    ("/channels/019/messages/01a/components", "/channels/*/messages/*/components"),
    ("/channels/019/canvas/ops", "/channels/*/canvas/ops"),
    ("/attachments?filename=my%20secret.txt", "/attachments"),
    ("/bots/commands", "/bots/commands"),
])
def test_a_route_is_shown_without_ids_names_or_queries(path, route):
    assert route_of(path) == route


@pytest.mark.parametrize("body, said_so", [
    ({"error": "message not found"}, True), ("404 page not found", False), ("", False), (CLOUDFLARE, False),
], ids=["slim-m", "a-proxys-text", "no-words", "a-web-page"])
def test_only_the_servers_own_404_means_that_something_is_gone(body, said_so):
    assert is_not_found(ApiError(404, body)) is said_so
