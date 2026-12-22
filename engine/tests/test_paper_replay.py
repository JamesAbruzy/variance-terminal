"""The deterministic replay harness and the fixture tapes (Phase 4 contract §8.17, §13 item 3).

Every tape in tests/fixtures/replay/ loads, is listed in its README and stays under 300 KB.
Each synthetic tape pins one rule of the paper venue (§8.5 to §8.11) end to end: the tape is
played on virtual time against a paper broker, with orders placed between its events.
Replaying the same tape twice gives the same fills, ids and balances.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Any

import pytest
from paper_fakes import (
    FIXTURES_REPLAY,
    LIGHTER_SOL,
    T0,
    MarketSpec,
    PaperHarness,
    book_event,
    ms,
    synthetic_header,
    trade_event,
)

from app.core.scheduler import VirtualScheduler
from app.domain.enums import OrderState, Side, TimeInForce, VenueId
from app.domain.models import Order
from app.engine.market_data.errors import UnknownMarket, VenueNotAvailable
from app.paper.replay import (
    ReplayDriver,
    ReplayEvent,
    ReplayMarket,
    dump_event,
    dump_header,
    load_replay,
    merge_events,
    parse_replay,
)
from app.paper.store import MemoryPaperStore

D = Decimal
MAX_TAPE_BYTES = 300 * 1024
Action = tuple[datetime, Callable[[PaperHarness], Awaitable[Any]]]


def tape(name: str) -> tuple[Any, list[ReplayEvent]]:
    return load_replay(FIXTURES_REPLAY / name)


@pytest.fixture
async def harness() -> AsyncIterator[Any]:
    built: list[PaperHarness] = []

    async def _make(header: Any, **kwargs: Any) -> PaperHarness:
        h = await PaperHarness.create(MarketSpec.from_meta(header.meta), **kwargs)
        built.append(h)
        return h

    yield _make
    for h in built:
        await h.close()


def place(
    side: Side, price: str, size: str, tif: TimeInForce = TimeInForce.POST_ONLY, **kw: Any
) -> Callable[[PaperHarness], Awaitable[Any]]:
    async def action(h: PaperHarness) -> None:
        h.start_place(h.request(side=side, price=price, size=size, tif=tif, **kw))

    return action


# =========================================================================== the tapes


def test_every_fixture_tape_loads_is_small_and_listed() -> None:
    readme = (FIXTURES_REPLAY / "README.md").read_text(encoding="utf-8")
    tapes = sorted(FIXTURES_REPLAY.glob("*.jsonl"))
    assert len(tapes) >= 15
    for path in tapes:
        header, events = load_replay(path)
        assert path.stat().st_size <= MAX_TAPE_BYTES, path.name
        assert f"`{path.name}`" in readme, f"{path.name} is not in the README"
        assert events, path.name
        assert all(a.t <= b.t for a, b in pairwise(events))
        if path.name.startswith("recorded_"):
            assert header.source == "recorded"
            assert any(e.kind == "book" for e in events) and any(e.kind == "trade" for e in events)
        else:
            assert header.source == "synthetic"


def test_a_tape_round_trips_through_its_text() -> None:
    header, events = tape("synthetic_lighter_queue_at_price.jsonl")
    text = "\n".join([dump_header(header), *(dump_event(e) for e in events)])
    again_header, again = parse_replay(text)
    assert again_header == header
    assert again == events


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda lines: lines[1:], "line 1"),  # no header
        (lambda lines: [lines[0], lines[2], lines[1]], "t goes backwards"),
        (lambda lines: [*lines, lines[1].replace('"99.990"', "99.990")], "number string"),
        (lambda lines: [*lines, '{"t":"2026-10-11T12:00:09.000Z","kind":"nope"}'], "unknown event"),
    ],
)
def test_bad_tapes_are_refused(mutate: Callable[[list[str]], list[str]], message: str) -> None:
    text = (FIXTURES_REPLAY / "synthetic_lighter_book_before_trade.jsonl").read_text("utf-8")
    lines = [line for line in text.split("\n") if line]
    with pytest.raises(ValueError, match=message):
        parse_replay("\n".join(mutate(lines)))


def test_merge_events_keeps_one_timeline() -> None:
    first = tape("synthetic_lighter_queue_at_price.jsonl")
    second = tape("synthetic_hyperliquid_level_grows.jsonl")
    merged = merge_events([first, second])
    assert len(merged) == len(first[1]) + len(second[1])
    assert all(a.t <= b.t for a, b in pairwise(merged))


# =========================================================================== the market


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def on_book(self, book: Any) -> None:
        self.calls.append(("book", book.seq))

    def on_trade(self, trade: Any, received_at: datetime) -> None:
        self.calls.append(("trade", (trade.trade_id, received_at)))

    def on_book_invalid(self, venue: VenueId, symbol: str, reason: str) -> None:
        self.calls.append(("invalid", reason))


async def test_the_replay_market_is_a_market_view() -> None:
    header = synthetic_header(LIGHTER_SOL, "test")
    market = ReplayMarket([(header, [])])
    assert market.venues == [VenueId.LIGHTER]
    assert market.market_meta(VenueId.LIGHTER, "sol-perp") == header.meta
    assert [m.symbol for m in market.markets(VenueId.LIGHTER)] == ["SOL-PERP"]
    with pytest.raises(UnknownMarket):
        market.market_meta(VenueId.LIGHTER, "ETH-PERP")
    with pytest.raises(VenueNotAvailable):
        market.market_meta(VenueId.BINANCE, "SOL-PERP")
    assert market.book_depth_cap(VenueId.LIGHTER) == 50
    assert market.book_depth_cap(VenueId.HYPERLIQUID) == 20
    listener = Recorder()
    book = book_event(LIGHTER_SOL, T0, bids=[("100", "1")], asks=[("101", "1")], seq=7)
    await market.feed(book)
    handle = await market.add_market_listener(VenueId.LIGHTER, "SOL-PERP", listener)
    assert listener.calls == [("book", 7)]  # the current book at once, no past trades
    await market.feed(
        trade_event(LIGHTER_SOL, T0 + ms(5), "x", price="100", size="1", side=Side.SELL)
    )
    await market.feed(
        ReplayEvent(
            t=T0 + ms(6),
            kind="invalid",
            reason="book resync",
            venue=VenueId.LIGHTER,
            symbol="SOL-PERP",
        )
    )
    assert listener.calls[1:] == [("trade", ("x", T0 + ms(5))), ("invalid", "book resync")]
    assert market.live_book(VenueId.LIGHTER, "SOL-PERP") is None
    market.remove_market_listener(handle)
    await market.feed(book)
    assert len(listener.calls) == 3


async def test_the_driver_runs_timers_between_events() -> None:
    header, events = tape("synthetic_lighter_queue_at_price.jsonl")
    scheduler = VirtualScheduler(events[0].t)
    market = ReplayMarket([(header, events)])
    fired: list[datetime] = []
    scheduler.call_at(events[0].t + timedelta(seconds=2.5), lambda: fired.append(scheduler.now()))
    seen: list[str] = []

    async def on_event(event: ReplayEvent) -> None:
        seen.append(event.kind)

    driver = ReplayDriver(events, scheduler=scheduler, market=market)
    await driver.run(until=events[0].t + timedelta(seconds=3), on_event=on_event)
    assert fired == [events[0].t + timedelta(seconds=2.5)]
    assert seen == ["book", "trade", "trade"]
    assert driver.remaining == 2
    await driver.run()
    assert driver.remaining == 0


# =========================================================================== one rule per tape


async def _play(h: PaperHarness, events: list[ReplayEvent], actions: list[Action]) -> None:
    await h.play(events, actions)
    await h.advance(1)


async def test_tape_book_before_trade_gives_no_fill_for_the_reflected_print(harness: Any) -> None:
    header, events = tape("synthetic_lighter_book_before_trade.jsonl")
    h = await harness(header)
    await _play(h, events, [(T0 + ms(100), place(Side.BUY, "99.990", "1.000"))])
    assert [f.size for f in h.fills()] == [D("0.500")]  # only the print after the book
    assert h.orders()[-1].state == OrderState.PARTIALLY_FILLED


async def test_tape_hyperliquid_level_grows_assigns_the_fresh_queue(harness: Any) -> None:
    header, events = tape("synthetic_hyperliquid_level_grows.jsonl")
    h = await harness(header)
    await _play(h, events, [(T0 + timedelta(seconds=2.5), place(Side.BUY, "81990", "0.1"))])
    # Assigned 3 at the t=5 snapshot; 1 + 1.5 eaten; the 0.6 print fills 0.1 after the last 0.5.
    assert [f.size for f in h.fills()] == [D("0.10000")]


async def test_tape_identical_snapshots_never_oversell_a_level(harness: Any) -> None:
    header, events = tape("synthetic_binance_identical_snapshots.jsonl")
    h = await harness(header)
    actions: list[Action] = [
        (T0 + ms(10), place(Side.BUY, "100.00", "6.00", TimeInForce.IOC)),
        *(
            (
                T0 + timedelta(seconds=second, milliseconds=100),
                place(Side.SELL, "99.50", "2.00", TimeInForce.IOC, reduce_only=True),
            )
            for second in (1, 2, 3)
        ),
    ]
    await _play(h, events, actions)
    sold: dict[Decimal, Decimal] = {}
    for fill in h.fills():
        if fill.side == Side.SELL:
            sold[fill.price] = sold.get(fill.price, D(0)) + fill.size
    assert sold == {D("100.00"): D("1.00"), D("99.90"): D("2.00")}


async def test_tape_prints_replayed_after_a_restart_never_fill(harness: Any) -> None:
    header, events = tape("synthetic_lighter_replay_after_restart.jsonl")
    store = MemoryPaperStore()
    first = await harness(header, store=store)
    await _play(first, events, [(T0 + ms(100), place(Side.BUY, "99.990", "1.000"))])
    assert [f.size for f in first.fills()] == [D("0.400"), D("0.300")]
    await first.close()
    restart = T0 + timedelta(minutes=2)
    second = await harness(header, store=store, start=restart)
    replayed = [
        ReplayEvent(
            t=restart + ms(10 + i), kind="trade", trade=e.trade, venue=e.venue, symbol=e.symbol
        )
        for i, e in enumerate(events)
        if e.kind == "trade"
    ]
    fresh_book = book_event(LIGHTER_SOL, restart, bids=[("100.000", "5")], asks=[("100.010", "4")])
    await second.play([fresh_book, *replayed])
    assert second.fills() == []
    new = trade_event(
        LIGHTER_SOL, restart + ms(500), "r3", price="99.950", size="1", side=Side.SELL
    )
    await second.feed(new)
    assert [f.size for f in second.fills()] == [D("0.300")]


@pytest.mark.parametrize(
    ("name", "state", "reason"),
    [
        ("synthetic_lighter_post_only_cross.jsonl", OrderState.CANCELLED, "canceled-post-only"),
        (
            "synthetic_hyperliquid_post_only_cross.jsonl",
            OrderState.REJECTED,
            "Post only order would have immediately matched (best ask 100.005).",
        ),
        (
            "synthetic_binance_post_only_cross.jsonl",
            OrderState.REJECTED,
            "-5022: Post Only order would cross the book (best ask 100.005).",
        ),
    ],
)
async def test_tape_post_only_crossings_end_the_venues_way(
    harness: Any, name: str, state: OrderState, reason: str
) -> None:
    header, events = tape(name)
    h = await harness(header)
    await _play(h, events, [(T0 + ms(600), place(Side.BUY, "100.005", "1.000"))])
    final: Order = h.orders()[-1]
    assert (final.state, final.reject_reason) == (state, reason)


async def test_tape_queue_at_price_and_partial_fills(harness: Any) -> None:
    header, events = tape("synthetic_lighter_queue_at_price.jsonl")
    h = await harness(header)
    await _play(h, events, [(T0 + ms(100), place(Side.BUY, "99.990", "1.000"))])
    assert [f.size for f in h.fills()] == [D("0.500"), D("0.200"), D("0.300")]
    assert [o.state for o in h.orders()][-3:] == [
        OrderState.PARTIALLY_FILLED,
        OrderState.PARTIALLY_FILLED,
        OrderState.FILLED,
    ]


async def test_tape_binance_funding_counts_the_size_at_the_funding_time(harness: Any) -> None:
    header, events = tape("synthetic_binance_funding.jsonl")
    h = await harness(header)
    actions: list[Action] = [
        (T0 + timedelta(seconds=1), place(Side.BUY, "100.01", "1.00", TimeInForce.IOC)),
        (T0 + timedelta(seconds=60.02), place(Side.BUY, "100.01", "1.00", TimeInForce.IOC)),
    ]
    await _play(h, events, actions)
    records = list(h.store.funding.values())  # type: ignore[attr-defined]
    assert [(r.position_size, r.payment, r.applied) for r in records] == [
        (D("1.00"), D("-0.01"), True)
    ]


@pytest.mark.parametrize(
    ("name", "price", "size", "estimate"),
    [
        ("synthetic_lighter_funding_estimate.jsonl", "100.010", "1.000", "-0.00125"),
        ("synthetic_hyperliquid_funding_estimate.jsonl", "82010", "0.1", "-0.1025"),
    ],
)
async def test_tape_funding_is_only_estimated_on_unconfirmed_venues(
    harness: Any, name: str, price: str, size: str, estimate: str
) -> None:
    header, events = tape(name)
    h = await harness(header)
    actions: list[Action] = [
        (T0 + timedelta(seconds=1), place(Side.BUY, price, size, TimeInForce.IOC))
    ]
    await _play(h, events, actions)
    await h.advance(10)
    view = h.broker.account_view(header.venue, "main")
    assert view.funding_estimate_usd == D(estimate)
    assert view.funding_pnl_usd == D("0")
    assert [r.applied for r in h.store.funding.values()] == [False]  # type: ignore[attr-defined]


async def _down_up_run(harness: Any) -> PaperHarness:
    header, events = tape("synthetic_lighter_down_up.jsonl")
    h = await harness(header)
    ladder = [("99.800", "1"), ("99.500", "1"), ("99.000", "1")]
    actions: list[Action] = [
        (T0 + ms(100 + i), place(Side.BUY, price, size)) for i, (price, size) in enumerate(ladder)
    ]
    actions.append(
        (T0 + timedelta(seconds=400), place(Side.SELL, "100.200", "3.000", reduce_only=True))
    )
    await _play(h, events, actions)
    return h


async def test_tape_down_then_up_fills_the_ladder_and_the_exit(harness: Any) -> None:
    h = await _down_up_run(harness)
    buys = [f for f in h.fills() if f.side == Side.BUY]
    sells = [f for f in h.fills() if f.side == Side.SELL]
    assert sum(f.size for f in buys) == D("3.000")
    assert sum(f.size for f in sells) == D("3.000")
    view = h.broker.account_view(VenueId.LIGHTER, "main")
    # Bought 99.8 + 99.5 + 99.0, sold 3 at 100.2: realised 0.4 + 0.7 + 1.2 = 2.3 (no fees).
    # Each sale's piece is rounded toward the bigger loss at 1E-12 (D-135): never above 2.3,
    # and within the tie-out tolerance of it.
    assert D("2.3") - D("1E-9") < view.realised_pnl_usd <= D("2.3")
    assert view.positions[0].size == D("0")


async def test_the_same_tape_replayed_twice_gives_the_same_result(harness: Any) -> None:
    first = await _down_up_run(harness)
    second = await _down_up_run(harness)

    def summary(h: PaperHarness) -> list[tuple[Any, ...]]:
        return [
            (f.fill_id, f.venue_order_id, f.client_id, f.price, f.size, f.fee, f.ts)
            for f in h.fills()
        ]

    assert summary(first) == summary(second)
    assert [o.model_dump() for o in first.orders()] == [o.model_dump() for o in second.orders()]
    one = first.broker.account_view(VenueId.LIGHTER, "main")
    two = second.broker.account_view(VenueId.LIGHTER, "main")
    assert (one.balances, one.realised_pnl_usd) == (two.balances, two.realised_pnl_usd)
