"""HyperliquidAdapter's REST side against recorded responses (no network, D-066).

``POST /info`` is answered by a fake that dispatches on the request's ``type`` and serves the
files in tests/fixtures/hyperliquid. The clocks are fixed, so budgets, the funding cache and the
candle ``closed`` flags are deterministic.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from market_fakes import FakeWsConnector, fixture_text, mock_http

from app.core.config import Settings
from app.domain.enums import AdapterStatus, MarketType, Side, Timeframe, VenueId
from app.domain.models import OrderRequest
from app.venues.base import MAIN_ACCOUNT, MSG_TRADING_NOT_ENABLED, OrderRejectedLocally
from app.venues.common.jsonparse import ms_to_dt
from app.venues.common.transport import Transport
from app.venues.errors import UnknownSymbolError, VenueRateLimited, VenueUnavailable
from app.venues.factory import build_adapters
from app.venues.hyperliquid import HyperliquidAdapter
from app.venues.hyperliquid.constants import MARKET_DATA_WEIGHT_PER_MIN

HL = VenueId.HYPERLIQUID
NOW = datetime(2026, 10, 10, 14, 10, 15, 953000, tzinfo=UTC)  # when the fixtures were recorded
MINUTE_MS = 60_000


def to_ms(when: datetime) -> int:
    return (when - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(milliseconds=1)


class Mono:
    """A monotonic clock that moves only when the test says so."""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t


class FakeInfo:
    """``POST /info`` answered from the fixtures; ``answers[type]`` may be replaced, and
    ``candles`` holds the candleSnapshot answers in order (default: the recorded file)."""

    def __init__(self) -> None:
        self.answers: dict[str, Any] = {
            "metaAndAssetCtxs": fixture_text("hyperliquid", "metaAndAssetCtxs.json"),
            "spotMetaAndAssetCtxs": fixture_text("hyperliquid", "spotMetaAndAssetCtxs.json"),
        }
        self.candles: list[Any] = []
        self.bodies: list[dict[str, Any]] = []
        self.http = mock_http({"POST /info": self._answer})

    def _answer(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        kind = body["type"]
        if kind == "candleSnapshot":
            answer = (
                self.candles.pop(0)
                if self.candles
                else fixture_text("hyperliquid", "candleSnapshot_BTC_1m.json")
            )
        else:
            answer = self.answers[kind]
        if isinstance(answer, tuple):
            status, text, headers = answer
            return httpx2.Response(status, text=text, headers=headers)
        return httpx2.Response(200, text=answer)

    def count(self, kind: str) -> int:
        return sum(1 for body in self.bodies if body["type"] == kind)


def make_adapter(venue: FakeInfo, mono: Mono | None = None) -> HyperliquidAdapter:
    transport = Transport(
        http=venue.http, ws_connect=FakeWsConnector(), clock=lambda: NOW, monotonic=mono or Mono()
    )
    return HyperliquidAdapter(Settings(_env_file=None), transport=transport)


async def loaded(venue: FakeInfo, mono: Mono | None = None) -> HyperliquidAdapter:
    adapter = make_adapter(venue, mono)
    await adapter.get_markets()
    return adapter


# --------------------------------------------------------------------------- class & factory


def test_the_factory_builds_the_read_only_adapter_without_io() -> None:
    adapter = build_adapters(Settings(_env_file=None))[(HL, MAIN_ACCOUNT)]
    assert type(adapter) is HyperliquidAdapter
    assert adapter.status == AdapterStatus.READ_ONLY
    assert adapter.ticker_poll_interval_s == 15.0
    assert adapter.control_messages_per_min == 1000  # half of 2000 a minute per IP
    assert adapter.health().connected is False and adapter.link_health() == []


async def test_trading_is_refused_without_any_request() -> None:
    venue = FakeInfo()
    adapter = make_adapter(venue)
    order = OrderRequest(
        client_id="1",
        venue=HL,
        account="main",
        symbol="SOL-PERP",
        side=Side.BUY,
        price=Decimal("100"),
        size=Decimal("1"),
    )
    with pytest.raises(OrderRejectedLocally) as refused:
        await adapter.place_order(order)
    assert refused.value.errors == [MSG_TRADING_NOT_ENABLED]
    with pytest.raises(NotImplementedError, match="read-only market data adapter"):
        await adapter.cancel_order("SOL-PERP", client_id="1")
    with pytest.raises(NotImplementedError, match="trading arrives in Phase 5"):
        await adapter.get_balances()
    assert venue.bodies == []  # nothing reached the venue


# --------------------------------------------------------------------------- markets & budget


async def test_get_markets_builds_the_symbol_map_and_spends_40_weight() -> None:
    venue = FakeInfo()
    adapter = make_adapter(venue)
    metas = await adapter.get_markets()
    assert len(metas) == 491  # 178 perps + 313 USDC spot pairs
    assert [m.market_type for m in metas[:178]] == [MarketType.PERP] * 178
    assert venue.count("metaAndAssetCtxs") == venue.count("spotMetaAndAssetCtxs") == 1
    assert {"dex"} & set(venue.bodies[0]) == set()  # first perp dex only: no HIP-3
    assert adapter.to_venue_symbol("KPEPE-PERP") == "kPEPE"
    assert adapter.to_venue_symbol("hype/usdc") == "@107"
    assert adapter.from_venue_symbol("@107", MarketType.SPOT) == "HYPE/USDC"
    assert adapter.from_venue_symbol("SOL", MarketType.PERP) == "SOL-PERP"
    meta = await adapter.get_market_meta("BTC-PERP")
    assert (meta.tick_size, meta.lot_size, meta.max_leverage) == (
        Decimal("0.1"),
        Decimal("0.00001"),
        Decimal(40),
    )
    for unknown in ("PRL-PERP", "SOL-USDC-PERP", "BTC/USDC"):
        with pytest.raises(UnknownSymbolError):
            await adapter.get_market_meta(unknown)
    budget = await adapter.get_rate_limit_budget()
    assert (budget.venue, budget.limit, budget.window_seconds) == (HL, 600, 60)
    assert budget.remaining == MARKET_DATA_WEIGHT_PER_MIN - 40  # two requests of weight 20


async def test_market_data_never_spends_more_than_600_weight_a_minute() -> None:
    venue = FakeInfo()
    adapter = make_adapter(venue)  # the monotonic clock never moves: one long minute
    for _ in range(15):
        await adapter.get_markets()  # 15 x 2 x 20 = 600
    assert (await adapter.get_rate_limit_budget()).remaining == 0
    sent = len(venue.bodies)
    with pytest.raises(VenueRateLimited):
        await adapter.get_markets()
    assert len(venue.bodies) == sent  # refused before anything was sent


async def test_venue_http_errors_are_mapped() -> None:
    venue = FakeInfo()
    venue.answers["metaAndAssetCtxs"] = (429, "slow down", {"Retry-After": "7"})
    with pytest.raises(VenueRateLimited) as limited:
        await make_adapter(venue).get_markets()
    assert limited.value.retry_after_s == 7
    venue.answers["metaAndAssetCtxs"] = (500, "<html>oops</html>", {})
    with pytest.raises(VenueUnavailable, match="HTTP 500"):
        await make_adapter(venue).get_markets()


# --------------------------------------------------------------------------- tickers & funding


async def test_get_tickers_returns_every_listed_market() -> None:
    venue = FakeInfo()
    adapter = await loaded(venue)
    tickers = await adapter.get_tickers()
    assert len(tickers) == 491 and adapter.stats.parse_errors == 0
    rows = {t.symbol: t for t in tickers}
    sol = rows["SOL-PERP"]
    assert sol.funding is not None and sol.funding.rate == Decimal("0.0000125")
    assert sol.ts == NOW and sol.funding.next_funding_time == datetime(2026, 10, 10, 15, tzinfo=UTC)
    assert rows["HYPE/USDC"].funding is None


async def test_get_funding_reuses_a_context_under_30_seconds_old() -> None:
    venue, mono = FakeInfo(), Mono()
    adapter = await loaded(venue, mono)  # get_markets keeps the perp contexts
    funding = await adapter.get_funding("SOL-PERP")
    assert (funding.rate, funding.interval_hours, funding.unit_confirmed) == (
        Decimal("0.0000125"),
        1,
        False,
    )
    assert venue.count("metaAndAssetCtxs") == 1
    mono.t += 29.9
    await adapter.get_funding("BTC-PERP")
    assert venue.count("metaAndAssetCtxs") == 1
    mono.t += 0.1  # 30 s old: fetched again
    btc = await adapter.get_funding("BTC-PERP")
    assert venue.count("metaAndAssetCtxs") == 2 and btc.rate < 0


async def test_get_funding_refuses_spot_and_unknown_markets() -> None:
    adapter = await loaded(FakeInfo())
    with pytest.raises(ValueError, match=r"^HYPE/USDC is a spot market: only perps have funding$"):
        await adapter.get_funding("HYPE/USDC")
    with pytest.raises(UnknownSymbolError, match="Unknown market PRL-PERP on hyperliquid"):
        await adapter.get_funding("PRL-PERP")


# --------------------------------------------------------------------------- candles


def recorded_bars() -> list[dict[str, Any]]:
    return json.loads(fixture_text("hyperliquid", "candleSnapshot_BTC_1m.json"))


async def test_candles_closed_flags_follow_the_venue_clock() -> None:
    venue = FakeInfo()
    adapter = await loaded(venue)
    # The venue clock at the recording time (as a book or trade timestamp would set it).
    adapter._venue_clock.observe(NOW)
    candles = await adapter.get_candles("BTC-PERP", Timeframe.M1, limit=100)
    assert len(candles) == 100
    opens = [c.open_time for c in candles]
    assert opens == sorted(set(opens))  # ascending, unique, newest last
    assert opens[-1] == ms_to_dt(recorded_bars()[-1]["t"])  # 14:10, still forming
    assert [c.closed for c in candles] == [True] * 99 + [False]
    assert candles[0].close == Decimal(recorded_bars()[1]["c"])  # the oldest of the last 100
    request = venue.bodies[-1]["req"]
    end_ms = to_ms(NOW) + MINUTE_MS  # no end: up to now + one bar, so the forming bar is in
    assert request == {
        "coin": "BTC",
        "interval": "1m",
        "startTime": end_ms - 101 * MINUTE_MS,
        "endTime": end_ms,
    }


async def test_a_bar_is_closed_exactly_when_its_period_has_passed() -> None:
    adapter = await loaded(FakeInfo())
    adapter._venue_clock.observe(datetime(2026, 10, 10, 14, 11, tzinfo=UTC))  # the boundary
    candles = await adapter.get_candles("BTC-PERP", Timeframe.M1, limit=5)
    assert all(c.closed for c in candles)  # open 14:10 + 60 s <= 14:11:00.000


async def test_without_a_venue_clock_only_the_newest_bar_is_open() -> None:
    venue = FakeInfo()
    adapter = await loaded(venue)
    end = datetime(2026, 10, 10, 14, 0, tzinfo=UTC)
    candles = await adapter.get_candles("BTC-PERP", Timeframe.M1, end=end, limit=20)
    assert len(candles) == 20 and all(c.open_time < end for c in candles)
    assert candles[-1].open_time == datetime(2026, 10, 10, 13, 59, tzinfo=UTC)
    assert [c.closed for c in candles] == [True] * 19 + [False]  # D-062 fallback
    assert venue.bodies[-1]["req"]["endTime"] == to_ms(end) - 1  # endTime is inclusive


async def test_candle_volumes_are_rounded_to_the_markets_lot() -> None:
    # HYPE/USDC (@107) weekly bars carry float noise such as "9180293.4299999997" (recorded
    # 2026-10-10); its lot is 0.01, so every volume is a whole number of lots.
    venue = FakeInfo()
    venue.candles = [fixture_text("hyperliquid", "candleSnapshot_HYPE_USDC_1w.json")]
    adapter = await loaded(venue)
    candles = await adapter.get_candles("HYPE/USDC", Timeframe.W1, limit=20)
    raw = {bar["t"]: bar["v"] for bar in json.loads(venue_text("candleSnapshot_HYPE_USDC_1w.json"))}
    assert len(candles) == len(raw) == 13
    by_open = {to_ms(c.open_time): c for c in candles}
    assert raw[1787788800000] == "9180293.4299999997"
    assert str(by_open[1787788800000].volume) == "9180293.43"
    assert all(c.volume == c.volume.quantize(Decimal("0.01")) for c in candles)
    assert by_open[1784160000000].volume == Decimal("6408680.04")  # no noise: unchanged
    assert venue.bodies[-1]["req"]["coin"] == "@107"


def venue_text(name: str) -> str:
    return fixture_text("hyperliquid", name)


@pytest.mark.parametrize("limit", [0, 1001, True, 2.0])
async def test_candle_limit_must_be_1_to_1000(limit: Any) -> None:
    venue = FakeInfo()
    adapter = await loaded(venue)
    with pytest.raises(ValueError, match="1 to 1000"):
        await adapter.get_candles("BTC-PERP", Timeframe.M1, limit=limit)
    assert venue.count("candleSnapshot") == 0


async def test_unknown_market_candles() -> None:
    adapter = await loaded(FakeInfo())
    with pytest.raises(UnknownSymbolError):
        await adapter.get_candles("PRL-PERP", Timeframe.M1)


def bars(first_open_ms: int, count: int) -> str:
    rows = [
        {
            "t": first_open_ms + i * MINUTE_MS,
            "T": first_open_ms + (i + 1) * MINUTE_MS - 1,
            "s": "BTC",
            "i": "1m",
            "o": "100",
            "c": "100",
            "h": "100",
            "l": "100",
            "v": "1",
            "n": 1,
        }
        for i in range(count)
    ]
    return json.dumps(rows, separators=(",", ":"))


async def test_a_capped_page_is_followed_by_the_next_page() -> None:
    venue = FakeInfo()
    adapter = await loaded(venue)
    end_ms = to_ms(NOW) + MINUTE_MS
    first = (end_ms - 601 * MINUTE_MS) // MINUTE_MS * MINUTE_MS  # the bar holding startTime
    venue.candles = [bars(first, 500), bars(first + 500 * MINUTE_MS, 102)]  # 500 = docs cap
    budget_before = (await adapter.get_rate_limit_budget()).remaining
    candles = await adapter.get_candles("BTC-PERP", Timeframe.M1, limit=600)
    requests = [b["req"] for b in venue.bodies if b["type"] == "candleSnapshot"]
    assert [r["startTime"] for r in requests] == [end_ms - 601 * MINUTE_MS, first + 500 * MINUTE_MS]
    assert len(candles) == 600
    assert to_ms(candles[-1].open_time) == first + 601 * MINUTE_MS  # the forming bar
    # Weight: 20 + 1 per 60 expected candles: (20 + 602 // 60) + (20 + 103 // 60).
    assert budget_before - (await adapter.get_rate_limit_budget()).remaining == 30 + 21


async def test_a_candle_that_does_not_parse_is_skipped_and_counted() -> None:
    venue = FakeInfo()
    adapter = await loaded(venue)
    rows = recorded_bars()[-5:]
    rows[1] = {**rows[1], "h": "1"}  # high below low
    rows[2] = {**rows[2], "t": "soon"}
    venue.candles = [json.dumps(rows)]
    candles = await adapter.get_candles("BTC-PERP", Timeframe.M1, limit=5)
    assert len(candles) == 3
    assert adapter.stats.parse_errors == 2
    assert adapter.stats.last_error is not None and "candles" in adapter.stats.last_error


@pytest.mark.parametrize("answer", ['{"error":"oops"}', "null", "<html>not json</html>"])
async def test_an_unusable_candle_response_is_venue_unavailable(answer: str) -> None:
    venue = FakeInfo()
    adapter = await loaded(venue)
    venue.candles = [answer]
    with pytest.raises(VenueUnavailable, match="unexpected candleSnapshot response"):
        await adapter.get_candles("BTC-PERP", Timeframe.M1, limit=5)


async def test_close_is_idempotent_and_rest_works_again_after_it() -> None:
    venue = FakeInfo()
    adapter = await loaded(venue)
    await adapter.close()
    await adapter.close()
    assert len(await adapter.get_markets()) == 491  # the HTTP client re-opens on next use


async def test_market_data_bases_keep_only_those_markets() -> None:
    venue = FakeInfo()
    adapter = make_adapter(venue)
    adapter._settings = Settings(_env_file=None, market_data_bases="BTC")
    metas = await adapter.get_markets()
    assert {m.symbol for m in metas} == {"BTC-PERP"}  # Hyperliquid's spot BTC is UBTC
    tickers = await adapter.get_tickers()
    assert {t.symbol for t in tickers} == {"BTC-PERP"}
    with pytest.raises(UnknownSymbolError):
        await adapter.get_market_meta("ETH-PERP")
