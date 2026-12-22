"""RestClient: weight taken first, User-Agent, Decimal parsing, the error mapping, no retries."""

from __future__ import annotations

from decimal import Decimal

import httpx2
import pytest
from market_fakes import mock_http

from app.domain.enums import VenueId
from app.venues.common.budget import WeightBudget
from app.venues.common.rest import RestClient, retry_after_seconds
from app.venues.common.transport import USER_AGENT, Transport
from app.venues.errors import VenueDataError, VenueRateLimited, VenueUnavailable


def _client(routes: dict, venue: VenueId = VenueId.BINANCE, limit: int = 1200):  # type: ignore[type-arg]
    transport = mock_http(routes)
    client = RestClient(
        venue_id=venue,
        base_url="https://fapi.venue.test/",
        budget=WeightBudget(limit, venue=venue),
        transport=Transport(http=transport),
    )
    return client, transport


async def test_get_parses_decimals_and_takes_the_weight_first() -> None:
    client, transport = _client(
        {
            "GET /fapi/v1/depth": (
                200,
                '{"bids": [["109.65", 12.40]]}',
                {"X-MBX-USED-WEIGHT-1M": "21"},
            )
        }
    )
    body, headers = await client.get("/fapi/v1/depth", params={"symbol": "SOLUSDT"}, weight=20)
    assert body["bids"][0][1] == Decimal("12.40")
    assert str(body["bids"][0][1]) == "12.40"
    assert headers["x-mbx-used-weight-1m"] == "21"
    assert client.budget.remaining() == 1180
    request = transport.requests[0]
    assert request.url.params["symbol"] == "SOLUSDT"
    assert request.headers["user-agent"] == USER_AGENT
    await client.aclose()


async def test_post_sends_json() -> None:
    seen: list[bytes] = []

    def info(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.content)
        return httpx2.Response(200, text='{"universe": []}')

    client, _ = _client({"POST /info": info}, venue=VenueId.HYPERLIQUID)
    body, _headers = await client.post("/info", json_body={"type": "meta"}, weight=20)
    assert body == {"universe": []}
    assert b'"type"' in seen[0]
    await client.aclose()


@pytest.mark.parametrize(
    ("venue", "status", "headers", "retry_after"),
    [
        (VenueId.BINANCE, 429, {"Retry-After": "7"}, 7.0),
        (VenueId.HYPERLIQUID, 429, {}, 60.0),
        (VenueId.BINANCE, 418, {"Retry-After": "120"}, 120.0),  # Binance IP ban
        (VenueId.LIGHTER, 405, {}, 60.0),  # Lighter's rate limit answer
        (VenueId.BINANCE, 429, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, 60.0),
    ],
)
async def test_rate_limit_statuses(
    venue: VenueId, status: int, headers: dict[str, str], retry_after: float
) -> None:
    client, _ = _client({"/x": (status, "slow down", headers)}, venue=venue)
    with pytest.raises(VenueRateLimited) as exc:
        await client.get("/x", weight=1)
    assert exc.value.retry_after_s == retry_after
    assert exc.value.venue == venue


@pytest.mark.parametrize(
    ("venue", "status", "reason"),
    [
        (VenueId.BINANCE, 451, "blocked in this region (HTTP 451)"),
        (VenueId.BINANCE, 500, "HTTP 500"),
        (VenueId.BINANCE, 503, "HTTP 503"),
        (VenueId.BINANCE, 400, "HTTP 400"),
        (VenueId.BINANCE, 404, "HTTP 404"),
        (VenueId.HYPERLIQUID, 418, "HTTP 418"),  # only Binance's 418 is a rate limit
        (VenueId.BINANCE, 405, "HTTP 405"),  # only Lighter's 405 is a rate limit
        (VenueId.BINANCE, 302, "HTTP 302"),  # redirects are not followed
    ],
)
async def test_other_statuses_are_unavailable(venue: VenueId, status: int, reason: str) -> None:
    client, _ = _client({"/x": (status, "<html>" + "x" * 5000 + "</html>")}, venue=venue)
    with pytest.raises(VenueUnavailable) as exc:
        await client.get("/x", weight=1)
    assert exc.value.reason == reason
    assert exc.value.http_status == status
    assert "<html>" not in str(exc.value)  # bodies are never quoted


async def test_transport_errors_are_unavailable() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused", request=request)

    def slow(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("timed out", request=request)

    client, _ = _client({"/refuse": refuse, "/slow": slow})
    with pytest.raises(VenueUnavailable, match="failed \\(ConnectError\\)"):
        await client.get("/refuse", params={"secret": "never-logged"}, weight=1)
    with pytest.raises(VenueUnavailable, match="timed out") as exc:
        await client.get("/slow", params={"q": "1"}, weight=1)
    assert "q=1" not in str(exc.value)  # no query strings in error messages


async def test_a_body_that_is_not_json_is_a_data_error() -> None:
    client, _ = _client({"/x": "<html>maintenance</html>"})
    with pytest.raises(VenueDataError):
        await client.get("/x", weight=1)


async def test_no_retries_and_failed_requests_still_cost_weight() -> None:
    client, transport = _client({"/x": (500, "oops")}, limit=10)
    with pytest.raises(VenueUnavailable):
        await client.get("/x", weight=3)
    assert len(transport.requests) == 1  # tried exactly once
    assert client.budget.remaining() == 7


async def test_an_empty_budget_refuses_before_sending() -> None:
    client, transport = _client({"/x": "{}"}, limit=5)
    await client.get("/x", weight=5)
    with pytest.raises(VenueRateLimited):
        await client.get("/x", weight=1)
    assert len(transport.requests) == 1


async def test_the_client_reopens_after_aclose() -> None:
    client, transport = _client({"/x": "{}"})
    await client.get("/x", weight=1)
    await client.aclose()
    await client.aclose()  # idempotent
    await client.get("/x", weight=1)
    assert len(transport.requests) == 2
    await client.aclose()


def test_retry_after_seconds() -> None:
    assert retry_after_seconds(httpx2.Headers({"Retry-After": "12"})) == 12.0
    assert retry_after_seconds(httpx2.Headers({})) == 60.0
    assert retry_after_seconds(httpx2.Headers({"Retry-After": "-1"})) == 60.0
    assert retry_after_seconds(httpx2.Headers({"Retry-After": "nan"})) == 60.0
    assert retry_after_seconds(httpx2.Headers({}), default=120.0) == 120.0
