"""Discord webhooks (Phase 4 contract §10.11, D-122): the URL rules, the mask, and the client
(a mock transport: no network)."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest

from app.alerts.discord import (
    DISCORD_URL_PATTERN,
    DiscordClient,
    mask_webhook,
    validate_discord_url,
)

GOOD = (
    "https://discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWxYz_-0123456789k9Zq"
)


@pytest.mark.parametrize(
    "url",
    [
        GOOD,
        "https://discordapp.com/api/webhooks/12345/abcdefghijklmnopqrst",
        "https://ptb.discord.com/api/webhooks/12345/abcdefghijklmnopqrst",
        "https://canary.discord.com/api/webhooks/12345/abcdefghijklmnopqrst",
    ],
)
def test_valid_webhooks(url: str) -> None:
    assert validate_discord_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://discord.com/api/webhooks/12345/abcdefghijklmnopqrst",  # not https
        "https://discord.com.evil.example/api/webhooks/12345/abcdefghijklmnopqrst",
        "https://evil.example/api/webhooks/12345/abcdefghijklmnopqrst",
        "https://discord.com/api/webhooks/1234/abcdefghijklmnopqrst",  # id too short
        "https://discord.com/api/webhooks/12345/short",  # token too short
        "https://discord.com/api/webhooks/12345/abcdefghijklmnopqrst?wait=true",
        "https://discord.com/api/webhooks/12345/abcdefghijklmnopqrst/slack",
        " https://discord.com/api/webhooks/12345/abcdefghijklmnopqrst",
        "https://discord.com/api/webhooks/12345/abcdefghijklmnopqrst\n",
        "https://user@discord.com/api/webhooks/12345/abcdefghijklmnopqrst",
    ],
)
def test_invalid_webhooks(url: str) -> None:
    assert not validate_discord_url(url)


def test_the_pattern_is_the_contracts() -> None:
    assert DISCORD_URL_PATTERN.startswith("^https://(discord\\.com|discordapp\\.com|")


def test_the_mask_shows_only_the_last_4_characters() -> None:
    assert mask_webhook(GOOD) == "…k9Zq"
    assert "123456789012345678" not in mask_webhook(GOOD)
    assert mask_webhook("abc") == "…"


def transport(handler: Any) -> httpx2.MockTransport:
    return httpx2.MockTransport(handler)


async def test_a_post_sends_the_message_without_mentions() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(204)

    client = DiscordClient(transport(handler))
    try:
        result = await client.post(GOOD, "x" * 2500)
    finally:
        await client.aclose()
    assert result.ok and result.status == 204
    assert result.message == "Test message sent."
    body = json.loads(seen[0].content)
    assert body["username"] == "Terminal"
    assert body["allowed_mentions"] == {"parse": []}
    assert len(body["content"]) == 2000
    assert body["content"].endswith("…")
    assert str(seen[0].url) == GOOD


@pytest.mark.parametrize(
    ("status", "message", "gone"),
    [
        (404, "Discord answered 404: the webhook was deleted.", True),
        (401, "Discord answered 401: the webhook's token is not valid.", True),
        (403, "Discord answered 403: the webhook's token is not valid.", True),
        (500, "Discord answered 500.", False),
    ],
)
async def test_refusals(status: int, message: str, gone: bool) -> None:
    client = DiscordClient(transport(lambda request: httpx2.Response(status)))
    try:
        result = await client.post(GOOD, "hello")
    finally:
        await client.aclose()
    assert (result.ok, result.message, result.gone) == (False, message, gone)
    assert result.retryable == (status >= 500)
    assert GOOD not in result.message


async def test_a_429_carries_retry_after() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(429, json={"retry_after": 1.5, "global": False})

    client = DiscordClient(transport(handler))
    try:
        result = await client.post(GOOD, "hello")
    finally:
        await client.aclose()
    assert result.status == 429
    assert result.retry_after_s == 1.5


async def test_a_timeout_or_a_dropped_connection_never_echoes_the_url() -> None:
    def timeout(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout(f"timed out talking to {request.url}", request=request)

    def refused(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(f"cannot connect to {request.url}", request=request)

    for handler, expected in (
        (timeout, "Discord did not answer within 5 s."),
        (refused, "Could not reach Discord (ConnectError)."),
    ):
        client = DiscordClient(transport(handler))
        try:
            result = await client.post(GOOD, "hello")
        finally:
            await client.aclose()
        assert result.message == expected
        assert result.status is None and result.retryable
        assert "webhooks" not in result.message


async def test_an_invalid_url_is_never_posted() -> None:
    calls: list[Any] = []
    client = DiscordClient(transport(lambda r: calls.append(r) or httpx2.Response(204)))
    try:
        result = await client.post(
            "https://evil.example/api/webhooks/12345/abcdefghijklmnopqrst", "x"
        )
    finally:
        await client.aclose()
    assert not result.ok and calls == []


async def test_redirects_are_not_followed() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(301, headers={"Location": "https://evil.example/"})

    client = DiscordClient(transport(handler))
    try:
        result = await client.post(GOOD, "x")
    finally:
        await client.aclose()
    assert (result.ok, result.status) == (False, 301)
