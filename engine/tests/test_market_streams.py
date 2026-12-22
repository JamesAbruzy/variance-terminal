"""The per-connection Outbox: replies first, newest state wins, trades accumulate, closed
candles are never replaced (D-065, Phase 2 contract §11.4)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.api.schemas import (
    CandleOut,
    MarketTicker,
    TradeOut,
    WsBook,
    WsCandle,
    WsError,
    WsPong,
    WsSubscribed,
    WsTickers,
    WsTrades,
)
from app.domain.enums import MarketType, Side, Timeframe, VenueId
from app.engine.market_data.streams import Outbox, StreamKey

T0 = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)
BOOK = StreamKey("book", VenueId.BINANCE, "SOL-PERP")
BOOK2 = StreamKey("book", VenueId.LIGHTER, "SOL-PERP")
TRADES = StreamKey("trades", VenueId.BINANCE, "SOL-PERP")
CANDLES = StreamKey("candles", VenueId.BINANCE, "SOL-PERP", Timeframe.M1)


def _book(seq: int) -> WsBook:
    return WsBook(
        venue=VenueId.BINANCE,
        symbol="SOL-PERP",
        seq=seq,
        ts=T0,
        received_at=T0,
        bids=[(Decimal("1"), Decimal("1"))],
        asks=[],
    )


def _trades(ids: range, snapshot: bool = False) -> WsTrades:
    return WsTrades(
        venue=VenueId.BINANCE,
        symbol="SOL-PERP",
        snapshot=snapshot,
        trades=[
            TradeOut(trade_id=str(i), price=Decimal("1"), size=Decimal("1"), side=Side.BUY, ts=T0)
            for i in ids
        ],
    )


def _candle(minute: int, closed: bool, close: str = "1") -> WsCandle:
    price = Decimal(close)
    return WsCandle(
        venue=VenueId.BINANCE,
        symbol="SOL-PERP",
        timeframe=Timeframe.M1,
        candle=CandleOut(
            open_time=T0 + timedelta(minutes=minute),
            open=price,
            high=price,
            low=price,
            close=price,
            volume=Decimal("0"),
            closed=closed,
        ),
    )


def _row(symbol: str, mark: str) -> MarketTicker:
    return MarketTicker(
        venue=VenueId.BINANCE,
        symbol=symbol,
        market_type=MarketType.PERP,
        bid=None,
        ask=None,
        mid=None,
        spread_bps=None,
        last=None,
        mark=Decimal(mark),
        volume_24h_quote=None,
        funding=None,
        price_source=None,
        ts=None,
        updated_at=T0,
    )


def test_control_messages_go_first() -> None:
    outbox = Outbox()
    outbox.push(BOOK, _book(1))
    outbox.push_control(
        WsSubscribed(
            id="s1", channel="book", venue=VenueId.BINANCE, symbol="SOL-PERP", timeframe=None
        )
    )
    out = outbox.drain()
    assert [type(m).__name__ for m in out] == ["WsSubscribed", "WsBook"]


def test_a_newer_book_replaces_the_queued_one() -> None:
    outbox = Outbox()
    outbox.push(BOOK, _book(1))
    outbox.push(BOOK2, _book(2))
    outbox.push(BOOK, _book(3))
    out = outbox.drain()
    assert [m.seq for m in out] == [2, 3]  # type: ignore[attr-defined]
    assert len(outbox) == 0


def test_trades_accumulate_and_split_into_messages_of_100() -> None:
    outbox = Outbox()
    outbox.push(TRADES, _trades(range(0, 80)))
    outbox.push(TRADES, _trades(range(80, 150)))
    out = outbox.drain()
    assert [len(m.trades) for m in out] == [100, 50]  # type: ignore[attr-defined]
    assert [m.snapshot for m in out] == [False, False]  # type: ignore[attr-defined]
    ids = [t.trade_id for m in out for t in m.trades]  # type: ignore[attr-defined]
    assert ids == [str(i) for i in range(150)]  # oldest first, nothing lost


def test_trades_beyond_500_drop_the_oldest() -> None:
    outbox = Outbox()
    for start in range(0, 600, 100):
        outbox.push(TRADES, _trades(range(start, start + 100)))
    out = outbox.drain()
    ids = [t.trade_id for m in out for t in m.trades]  # type: ignore[attr-defined]
    assert len(ids) == 500
    assert ids[0] == "100" and ids[-1] == "599"
    assert outbox.dropped_trades == 100


def test_a_snapshot_replaces_queued_trades_and_keeps_its_flag_on_the_first_chunk() -> None:
    outbox = Outbox()
    outbox.push(TRADES, _trades(range(0, 10)))
    outbox.push(TRADES, _trades(range(100, 250), snapshot=True))
    outbox.push(TRADES, _trades(range(250, 260)))
    out = outbox.drain()
    assert [m.snapshot for m in out] == [True, False]  # type: ignore[attr-defined]
    ids = [t.trade_id for m in out for t in m.trades]  # type: ignore[attr-defined]
    assert ids == [str(i) for i in range(100, 260)]


def test_closed_candles_are_never_replaced() -> None:
    outbox = Outbox()
    outbox.push(CANDLES, _candle(0, False, "1"))
    outbox.push(CANDLES, _candle(0, False, "2"))  # replaces the forming bar
    outbox.push(CANDLES, _candle(0, True, "3"))  # the final bar: supersedes the forming one
    outbox.push(CANDLES, _candle(1, False, "4"))
    outbox.push(CANDLES, _candle(1, False, "5"))
    outbox.push(CANDLES, _candle(1, True, "6"))
    outbox.push(CANDLES, _candle(2, False, "7"))
    out = outbox.drain()
    closes = [(m.candle.open_time.minute, str(m.candle.close), m.candle.closed) for m in out]  # type: ignore[attr-defined]
    assert closes == [(0, "3", True), (1, "6", True), (2, "7", False)]


def test_tickers_merge_by_market() -> None:
    outbox = Outbox()
    outbox.push(
        StreamKey("ticker", VenueId.BINANCE, "SOL-PERP"),
        WsTickers(tickers=[_row("SOL-PERP", "1"), _row("BTC-PERP", "2")]),
    )
    outbox.push(
        StreamKey("ticker", VenueId.BINANCE, "SOL-PERP"), WsTickers(tickers=[_row("SOL-PERP", "3")])
    )
    out = outbox.drain()
    assert len(out) == 1
    rows = out[0].tickers  # type: ignore[attr-defined]
    assert [(r.symbol, str(r.mark)) for r in rows] == [("BTC-PERP", "2"), ("SOL-PERP", "3")]


def test_errors_are_queued_as_they_are() -> None:
    outbox = Outbox()
    outbox.push(BOOK, WsError(code="unknown_market", message="x", id="s1"))
    outbox.push(BOOK, WsError(code="unknown_market", message="y", id="s1"))
    assert [m.message for m in outbox.drain()] == ["x", "y"]  # type: ignore[attr-defined]


def test_control_lane_is_bounded() -> None:
    outbox = Outbox(max_control=3)
    for i in range(5):
        outbox.push_control(WsPong(id=str(i), server_time=T0))
    assert [m.id for m in outbox.drain()] == ["2", "3", "4"]  # type: ignore[attr-defined]
    assert outbox.dropped_control == 2


async def test_get_waits_for_the_next_message() -> None:
    outbox = Outbox()
    waiter = asyncio.create_task(outbox.get())
    await asyncio.sleep(0.01)
    assert not waiter.done()
    outbox.push(BOOK, _book(9))
    message = await asyncio.wait_for(waiter, 1.0)
    assert message.seq == 9  # type: ignore[attr-defined]
    assert outbox.get_nowait() is None
