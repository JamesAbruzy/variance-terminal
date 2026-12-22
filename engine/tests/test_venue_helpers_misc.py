"""Venue errors, the read-only trading mixin, ThrottledLog and the Transport defaults."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.core.config import Settings
from app.domain.enums import AdapterStatus, Side, VenueId
from app.domain.models import OrderRequest, RateLimitBudget
from app.venues.base import MSG_TRADING_NOT_ENABLED, OrderRejectedLocally, VenueAdapter
from app.venues.common.link import CLOSE_TIMEOUT_S
from app.venues.common.logthrottle import ThrottledLog
from app.venues.common.readonly import ReadOnlyTradingMixin, read_only_error
from app.venues.common.transport import SOCKET_CLOSE_TIMEOUT_S, USER_AGENT, Transport, WsClosed
from app.venues.errors import (
    BookOutOfSync,
    UnknownSymbolError,
    VenueDataError,
    VenueError,
    VenueRateLimited,
    VenueUnavailable,
    short_text,
)

ORDER_REQUEST = OrderRequest(
    client_id="1",
    venue=VenueId.HYPERLIQUID,
    account="main",
    symbol="SOL-PERP",
    side=Side.BUY,
    price=Decimal("100"),
    size=Decimal("1"),
)


def test_error_classes_and_messages() -> None:
    down = VenueUnavailable(
        "blocked in this region (HTTP 451)", venue=VenueId.BINANCE, http_status=451
    )
    assert str(down) == down.reason == "blocked in this region (HTTP 451)"
    assert (down.venue, down.http_status) == (VenueId.BINANCE, 451)
    assert isinstance(down, VenueError)
    limited = VenueRateLimited(12.5, venue=VenueId.LIGHTER)
    assert limited.retry_after_s == 12.5
    assert VenueRateLimited(-3).retry_after_s == 0
    bad = VenueDataError("not a number", field="px")
    assert isinstance(bad, ValueError) and isinstance(bad, VenueError)
    assert (str(bad), bad.field, bad.venue) == ("px: not a number", "px", None)
    unknown = UnknownSymbolError(VenueId.LIGHTER, "PRL-PERP")
    assert str(unknown) == "Unknown market PRL-PERP on lighter."
    assert isinstance(unknown, ValueError)
    out = BookOutOfSync("SOL-PERP", "gap", venue=VenueId.LIGHTER)
    assert (out.symbol, str(out)) == ("SOL-PERP", "SOL-PERP book out of sync: gap")


def test_error_text_is_short() -> None:
    assert len(short_text("x" * 5000)) == 200
    assert short_text("a\n  b\tc") == "a b c"
    assert len(str(VenueUnavailable("y" * 5000))) <= 400


# --------------------------------------------------------------------------- read-only mixin


class ReadOnlyProbe(ReadOnlyTradingMixin, VenueAdapter):
    """A minimal read-only adapter: the market data methods are not needed here."""

    venue_id = VenueId.HYPERLIQUID
    status = AdapterStatus.READ_ONLY

    async def connect(self) -> None: ...
    async def subscribe_book(self, symbol, depth, on_book) -> None: ...  # type: ignore[no-untyped-def]
    async def subscribe_trades(self, symbol, on_trade) -> None: ...  # type: ignore[no-untyped-def]
    async def subscribe_candles(self, symbol, timeframe, on_candle) -> None: ...  # type: ignore[no-untyped-def]
    async def unsubscribe(self, symbol, channel, *, timeframe=None) -> None: ...  # type: ignore[no-untyped-def]
    async def get_candles(self, symbol, timeframe, *, start=None, end=None, limit=500):  # type: ignore[no-untyped-def]
        return []

    async def get_funding(self, symbol):  # type: ignore[no-untyped-def]
        raise NotImplementedError

    async def get_tickers(self):  # type: ignore[no-untyped-def]
        return []

    async def get_markets(self):  # type: ignore[no-untyped-def]
        return []

    async def get_market_meta(self, symbol):  # type: ignore[no-untyped-def]
        raise AssertionError("the gate must refuse before reading metadata")

    async def get_rate_limit_budget(self) -> RateLimitBudget:
        return RateLimitBudget(
            venue=self.venue_id,
            limit=1,
            remaining=1,
            window_seconds=60,
            updated_at=datetime.now(UTC),
        )

    def to_venue_symbol(self, symbol: str) -> str:
        return symbol

    def from_venue_symbol(self, venue_symbol, market_type):  # type: ignore[no-untyped-def]
        return venue_symbol


def test_the_mixin_completes_an_adapter_and_never_supplies_the_gate() -> None:
    assert not ReadOnlyProbe.__abstractmethods__
    assert "place_order" not in vars(ReadOnlyTradingMixin)
    assert "amend_order" not in vars(ReadOnlyTradingMixin)
    assert ReadOnlyProbe.place_order is VenueAdapter.place_order


async def test_place_order_is_refused_before_anything_else() -> None:
    adapter = ReadOnlyProbe(Settings(_env_file=None))
    with pytest.raises(OrderRejectedLocally) as exc:
        await adapter.place_order(ORDER_REQUEST)
    assert exc.value.errors == [MSG_TRADING_NOT_ENABLED]


@pytest.mark.parametrize(
    ("call", "method"),
    [
        (lambda a: a.cancel_order("SOL-PERP", client_id="1"), "cancel_order"),
        (lambda a: a.cancel_all(), "cancel_all"),
        (lambda a: a.get_balances(), "get_balances"),
        (lambda a: a.get_positions(), "get_positions"),
        (lambda a: a.get_open_orders(), "get_open_orders"),
        (lambda a: a.get_fills(), "get_fills"),
        (lambda a: a.get_order("SOL-PERP", client_id="1"), "get_order"),
        (lambda a: a.subscribe_account(None, None), "subscribe_account"),
        (lambda a: a.unsubscribe_account(), "unsubscribe_account"),
        (lambda a: a._submit_order(None, None), "place_order"),
        (lambda a: a._submit_amend(None, price=None, size=None, meta=None), "amend_order"),
    ],
)
async def test_every_trading_method_is_read_only(call, method: str) -> None:  # type: ignore[no-untyped-def]
    adapter = ReadOnlyProbe(Settings(_env_file=None))
    with pytest.raises(NotImplementedError) as exc:
        await call(adapter)
    assert str(exc.value) == (
        f"Hyperliquid: {method} is not implemented yet (read-only market data adapter; "
        "trading arrives in Phase 5)."
    )


def test_read_only_error_names_the_trading_phase() -> None:
    assert "trading arrives in Phase 6" in str(read_only_error(VenueId.BINANCE, "cancel_all"))
    assert "no public trading API" in str(read_only_error(VenueId.VARIATIONAL, "cancel_all"))


# --------------------------------------------------------------------------- ThrottledLog


def test_throttled_log(caplog: pytest.LogCaptureFixture) -> None:
    now = [0.0]
    log = ThrottledLog(logging.getLogger("throttle-test"), 60.0, monotonic=lambda: now[0])
    with caplog.at_level(logging.WARNING):
        assert log.warning("k", "bad row %s", "x") is True
        assert log.warning("k", "bad row %s", "y") is False
        assert log.warning("k", "bad row %s", "z") is False
        assert log.warning("other", "different key") is True
        now[0] = 61.0
        assert log.warning("k", "bad row %s", "w") is True
    lines = [r.getMessage() for r in caplog.records]
    assert lines == ["bad row x", "different key", "bad row w (2 similar suppressed)"]
    assert log.suppressed == {}


# --------------------------------------------------------------------------- Transport


def test_transport_defaults_are_the_real_thing() -> None:
    transport = Transport()
    assert transport.http is None
    assert transport.ws_connect is None
    assert callable(transport.connector())  # websockets_connector(), built without I/O
    assert transport.clock().tzinfo is not None
    assert USER_AGENT.startswith("terminal-engine/")
    closed = WsClosed(1001, "going away")
    assert (closed.code, closed.reason) == (1001, "going away")


def test_socket_close_fits_inside_the_adapter_close_budget() -> None:
    # D-068: Binance never answers a close frame, so every Binance socket close lasts the
    # library's full close timeout. The library gives up first, our outer guard after it, and
    # a link's stop() (guard + 0.5 s) must still fit the 2 s an adapter's close() may take.
    adapter_close_budget_s = 2.0
    assert SOCKET_CLOSE_TIMEOUT_S < CLOSE_TIMEOUT_S
    assert adapter_close_budget_s >= CLOSE_TIMEOUT_S + 0.5
