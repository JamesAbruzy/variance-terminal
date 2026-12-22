"""Budgeted REST calls with one error mapping for every venue (Phase 2 contract §7.4).

Each request:
1. takes its ``weight`` from the ``WeightBudget`` first (even if it then fails: the venue
   counts failed requests too);
2. sends ``User-Agent: terminal-engine/<version>``;
3. parses the body with ``jsonparse.loads`` (numbers to Decimal, never float).

Failures become exactly one of:

    timeout, connection error, 5xx                -> VenueUnavailable
    429 (any venue), 418 (Binance), 405 (Lighter) -> VenueRateLimited (Retry-After, else 60 s)
    451                                           -> VenueUnavailable("blocked in this ...")
    any other non-2xx                            -> VenueUnavailable("HTTP <status>")
    a body that is not JSON                       -> VenueDataError

The client never retries by itself (the caller decides), and never logs a URL with its query
string above debug level.

    client = RestClient(venue_id=VenueId.BINANCE, base_url="https://fapi.binance.com",
                        budget=WeightBudget(1200, venue=VenueId.BINANCE), transport=transport)
    body, headers = await client.get("/fapi/v1/depth", params={"symbol": "SOLUSDT"}, weight=20)
    await client.aclose()      # in the adapter's close(); the client re-opens on next use
"""

from __future__ import annotations

import logging
import math
from typing import Any

import httpx2

from app.domain.enums import VenueId
from app.venues.common.budget import WeightBudget
from app.venues.common.jsonparse import loads
from app.venues.common.transport import USER_AGENT, Transport
from app.venues.errors import VenueRateLimited, VenueUnavailable

logger = logging.getLogger(__name__)

DEFAULT_RETRY_AFTER_S = 60.0
MSG_HTTP_451 = "blocked in this region (HTTP 451)"

# Statuses that mean "slow down" besides 429, per venue: Binance answers 418 when an IP is
# banned for ignoring 429s; Lighter answers 405 when its rate limit is hit.
_EXTRA_RATE_LIMIT_STATUS: dict[VenueId, int] = {VenueId.BINANCE: 418, VenueId.LIGHTER: 405}


def retry_after_seconds(headers: httpx2.Headers, default: float = DEFAULT_RETRY_AFTER_S) -> float:
    """The ``Retry-After`` header in seconds (a number), else ``default``."""
    raw = headers.get("retry-after")
    if raw is None:
        return default
    try:
        seconds = float(raw.strip())
    except ValueError:
        return default  # an HTTP date: rare from these venues; the default is safe
    return seconds if math.isfinite(seconds) and seconds >= 0 else default


class RestClient:
    def __init__(
        self,
        *,
        venue_id: VenueId,
        base_url: str,
        budget: WeightBudget,
        transport: Transport,
        timeout_s: float = 10.0,
    ) -> None:
        self.venue_id = VenueId(venue_id)
        self.base_url = base_url.rstrip("/")
        self.budget = budget
        self._transport = transport
        self._timeout_s = timeout_s
        self._client: httpx2.AsyncClient | None = None  # created on first use (no I/O in init)

    def _http(self) -> httpx2.AsyncClient:
        if self._client is None:
            self._client = httpx2.AsyncClient(
                base_url=self.base_url,
                transport=self._transport.http,  # None = the real network
                timeout=self._timeout_s,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                follow_redirects=False,
            )
        return self._client

    async def get(
        self, path: str, *, params: dict[str, Any] | None = None, weight: int
    ) -> tuple[Any, httpx2.Headers]:
        return await self._request("GET", path, params=params, json_body=None, weight=weight)

    async def post(self, path: str, *, json_body: Any, weight: int) -> tuple[Any, httpx2.Headers]:
        return await self._request("POST", path, params=None, json_body=json_body, weight=weight)

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None,
        json_body: Any,
        weight: int,
    ) -> tuple[Any, httpx2.Headers]:
        await self.budget.acquire(weight)  # VenueRateLimited if the budget is far from free
        logger.debug("%s %s %s", self.venue_id.value, method, path)  # path only, no query
        try:
            response = await self._http().request(method, path, params=params, json=json_body)
        except httpx2.TimeoutException:
            raise VenueUnavailable(f"{method} {path} timed out", venue=self.venue_id) from None
        except httpx2.HTTPError as exc:  # connection refused, DNS, TLS, protocol errors
            raise VenueUnavailable(
                f"{method} {path} failed ({type(exc).__name__})", venue=self.venue_id
            ) from None
        status = response.status_code
        if 200 <= status < 300:
            return loads(response.content, venue=self.venue_id), response.headers
        if status == 429 or status == _EXTRA_RATE_LIMIT_STATUS.get(self.venue_id):
            raise VenueRateLimited(
                retry_after_seconds(response.headers),
                venue=self.venue_id,
                message=f"{method} {path}: HTTP {status} (rate-limited)",
            )
        if status == 451:
            raise VenueUnavailable(MSG_HTTP_451, venue=self.venue_id, http_status=451)
        # 5xx and every other refusal: the body is not quoted (it may be a long HTML page).
        raise VenueUnavailable(f"HTTP {status}", venue=self.venue_id, http_status=status)
