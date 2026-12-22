"""The test setup itself: unit tests cannot reach the network, live tests are opt-in (D-066)."""

from __future__ import annotations

import socket

import httpx2
import pytest

from app.core.config import Settings


def test_dns_and_connections_are_blocked() -> None:
    with pytest.raises(AssertionError, match="network access attempted"):
        socket.getaddrinfo("api.hyperliquid.xyz", 443)
    with pytest.raises(AssertionError, match="network access attempted"):
        socket.create_connection(("fapi.binance.com", 443))


async def test_a_real_http_client_cannot_get_out() -> None:
    async with httpx2.AsyncClient() as client:
        with pytest.raises((AssertionError, httpx2.HTTPError)):
            await client.get("https://api.hyperliquid.xyz/info")


def test_market_data_is_off_in_tests() -> None:
    assert Settings(_env_file=None).market_data_enabled is False


@pytest.mark.live
def test_live_tests_run_only_with_the_option(request: pytest.FixtureRequest) -> None:
    # Skipped in a normal run (and so by scripts/check.*); with --live it runs, with the
    # network open, and touches nothing.
    assert request.config.getoption("--live") is True
    assert socket.getaddrinfo.__name__ != "_blocked"
