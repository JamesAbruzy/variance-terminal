"""The paper venue end to end on virtual time (Phase 4 contract §8.3 to §8.13).

A paper broker on a replay market with a MemoryPaperStore: placements, latency, activation,
post-only crossings per venue, the queue, print fills, cancels with their delay, IOC walks,
reservations, caps, rate windows, the account stream and its buffering, halts and reloads.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from paper_fakes import (
    BINANCE_SOL,
    BINANCE_SOL_SPOT,
    HYPERLIQUID_BTC,
    LIGHTER_SOL,
    T0,
    MarketSpec,
    PaperHarness,
    allow,
    invalid_event,
    make_book,
    ms,
)

from app.core.config import LighterAccountTier
from app.domain.enums import Liquidity, OrderState, Side, TimeInForce, VenueId
from app.domain.models import Fill, Order, RateLimitBudget
from app.paper.broker import PaperResetRefused
from app.paper.config import PaperConfig
from app.paper.exchange import BookInput, BookInvalidInput, StepContext, TradeInput, step
from app.paper.state import NO_PRINTS
from app.paper.store import MemoryPaperStore
from app.venues.base import (
    CancelOutcomeUnknown,
    NotSupportedError,
    OrderNotOpen,
    OrderRejectedLocally,
    PaperPermit,
)
from app.venues.errors import UnknownSymbolError, VenueRateLimited, VenueUnavailable

LI = VenueId.LIGHTER


@pytest.fixture
async def harness() -> AsyncIterator[Any]:
    built: list[PaperHarness] = []

    async def _make(*specs: MarketSpec, **kwargs: Any) -> PaperHarness:
        h = await PaperHarness.create(*specs, **kwargs)
        built.append(h)
        return h

    yield _make
    for h in built:
        await h.close()


async def _resting_bid(h: PaperHarness, price: str = "99.990", size: str = "1.000") -> Order:
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    return await h.place(side=Side.BUY, price=price, size=size)


# =========================================================================== placement


async def test_a_post_only_bid_is_accepted_then_rests_after_the_latency(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    task = h.start_place(h.request(side=Side.BUY, price="99.990", size="1.000"))
    await h.settle()
    assert not task.done()
    accepted = h.orders()[-1]
    assert accepted.state == OrderState.PENDING
    assert accepted.venue_order_id == "paper-lighter-1"
    assert accepted.venue_client_id == accepted.client_id  # Lighter: str(n)
    await h.advance(0.049)
    assert not task.done()  # Lighter Standard maker: 50 ms base, no extra
    await h.advance(0.002)
    order = await task
    assert order.state == OrderState.RESTING
    assert [o.state for o in h.orders()] == [OrderState.PENDING, OrderState.RESTING]
    assert h.now == T0 + ms(51)
    open_orders = await h.adapter().get_open_orders()
    assert [o.client_id for o in open_orders] == [order.client_id]


async def test_hyperliquid_makers_wait_380_ms(harness: Any) -> None:
    h = await harness(HYPERLIQUID_BTC)
    await h.feed(h.book(bids=[("82000", "1")], asks=[("82010", "1")]))
    task = h.start_place(h.request(side=Side.BUY, price="81990", size="0.001"))
    await h.settle()
    await h.advance(0.379)
    assert not task.done()
    await h.advance(0.002)
    assert (await task).state == OrderState.RESTING
    assert h.orders()[-1].venue_client_id == "0x" + format(1, "032x")


async def test_no_live_book_rejects_a_post_only_order(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    order = await h.place(side=Side.BUY, price="99.990", size="1.000")
    assert order.state == OrderState.REJECTED
    assert order.reject_reason == (
        "No live order book for SOL-PERP: the paper venue cannot check that a post-only order "
        "would not cross."
    )


@pytest.mark.parametrize(
    ("spec", "state", "reason"),
    [
        (LIGHTER_SOL, OrderState.CANCELLED, "canceled-post-only"),
        (
            MarketSpec(VenueId.HYPERLIQUID, "SOL-PERP", tick="0.001"),
            OrderState.REJECTED,
            "Post only order would have immediately matched (best ask 100.010).",
        ),
        (
            MarketSpec(VenueId.BINANCE, "SOL-PERP", tick="0.001"),
            OrderState.REJECTED,
            "-5022: Post Only order would cross the book (best ask 100.010).",
        ),
    ],
)
async def test_a_crossing_post_only_order_ends_the_venues_way(
    harness: Any, spec: MarketSpec, state: OrderState, reason: str
) -> None:
    h = await harness(spec)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    order = await h.place(side=Side.BUY, price="100.010", size="1.000")
    assert (order.state, order.reject_reason) == (state, reason)


async def test_binance_can_expire_a_crossing_post_only_order(harness: Any) -> None:
    spec = MarketSpec(VenueId.BINANCE, "SOL-PERP", tick="0.001")
    h = await harness(spec)
    h.adapter().simulate_post_only_expired(1)  # type: ignore[attr-defined]
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    first = await h.place(side=Side.SELL, price="100.000", size="1.000")
    second = await h.place(side=Side.SELL, price="100.000", size="1.000")
    assert (first.state, first.reject_reason) == (OrderState.CANCELLED, "EXPIRED")
    assert second.reject_reason == "-5022: Post Only order would cross the book (best bid 100.000)."


async def test_a_taker_print_below_a_stale_book_makes_a_bid_cross(harness: Any) -> None:
    # The book's best ask is 100.010, but a taker BUY at 99.995 since that book proves an ask
    # existed there: a bid at 99.995 would cross.
    h = await harness(LIGHTER_SOL)
    await h.feed(h.book(bids=[("99.900", "5")], asks=[("100.010", "4")]))
    await h.feed(h.trade("p1", price="99.995", size="0.1", side=Side.BUY, at=h.now + ms(10)))
    order = await h.place(side=Side.BUY, price="99.995", size="1.000")
    assert order.state == OrderState.CANCELLED  # Lighter: canceled-post-only


async def test_the_open_order_caps(harness: Any) -> None:
    # Lighter Standard: 30 orders per market. Market data used nothing of the shared 60
    # requests a minute here, so the rate window is not what stops the 31st order.
    idle = RateLimitBudget(venue=LI, limit=30, remaining=30, window_seconds=60, updated_at=T0)
    h = await harness(LIGHTER_SOL, rest_budget=idle)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    tasks = [
        h.start_place(h.request(side=Side.BUY, price=f"{90 + i * 0.01:.3f}", size="0.020"))
        for i in range(30)
    ]
    await h.settle()
    over = await h.place(side=Side.BUY, price="80.000", size="0.020")
    assert over.reject_reason == (
        "Too many open orders on SOL-PERP: Lighter allows 30 per market for this account."
    )
    for task in tasks:
        await h.finish(task)


async def test_reduce_only_with_nothing_to_reduce_is_rejected(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    order = await h.place(side=Side.SELL, price="100.020", size="1.000", reduce_only=True)
    assert (order.state, order.reject_reason) == (
        OrderState.REJECTED,
        "Reduce-only order would not reduce the position.",
    )


async def test_the_balance_check_and_reservations(harness: Any) -> None:
    h = await harness(LIGHTER_SOL, config=PaperConfig(starting_balance=Decimal("150")))
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    first = await h.place(side=Side.BUY, price="99.000", size="1.000")
    assert first.state == OrderState.RESTING
    balances = {b.asset: b for b in await h.adapter().get_balances()}
    assert balances["USDC"].total == Decimal("150")
    assert balances["USDC"].available == Decimal("51.000")  # 99.000 reserved (1x margin)
    second = await h.place(side=Side.BUY, price="98.000", size="1.000")
    assert second.reject_reason == "Insufficient paper balance: needs 98 USDC, 51 available."


async def test_unknown_market_and_gate_refusals_send_nothing(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    adapter = h.adapter()
    with pytest.raises(OrderRejectedLocally, match="Unknown market ETH-PERP on lighter"):
        await adapter.place_order(
            h.request(side=Side.BUY, price="1", size="1", spec=MarketSpec(LI, "ETH-PERP"))
        )
    with pytest.raises(OrderRejectedLocally, match="not a multiple of the tick size"):
        await adapter.place_order(h.request(side=Side.BUY, price="99.9901", size="1"))
    refusing = h.broker.adapter(LI, "main", trading_permit=allow())
    assert refusing is adapter  # cached per (venue, account)
    assert h.orders() == []
    with pytest.raises(UnknownSymbolError):
        await adapter.get_market_meta("ETH-PERP")


async def test_only_a_paper_permit_is_accepted(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    worker = h.broker.worker(LI)
    cls = type(h.adapter())
    with pytest.raises(TypeError):
        cls(h.settings, "main", trading_permit=lambda: True, worker=worker, market=h.market)  # type: ignore[arg-type]
    refused = cls(
        h.settings,
        "main",
        trading_permit=PaperPermit(
            lambda: "Engine is DISARMED: orders are refused until you arm it."
        ),
        worker=worker,
        market=h.market,
    )
    with pytest.raises(OrderRejectedLocally, match="DISARMED"):
        await refused.place_order(h.request(side=Side.BUY, price="99.990", size="1"))


async def test_market_data_never_comes_from_a_paper_adapter(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    adapter = h.adapter()
    for call in (
        adapter.connect(),
        adapter.get_tickers(),
        adapter.get_funding("SOL-PERP"),
        adapter.unsubscribe("SOL-PERP", "book"),
    ):
        with pytest.raises(NotSupportedError, match="Lighter paper venue: market data comes"):
            await call
    assert [m.symbol for m in await adapter.get_markets()] == ["SOL-PERP"]
    assert adapter.to_venue_symbol("sol-perp") == "SOL-PERP"
    assert adapter.simulated is True and adapter.absent_grace_s == 30.0
    assert adapter.supports_amend is False


# =========================================================================== fills


async def test_a_print_through_the_price_fills_at_our_price_as_maker(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    order = await _resting_bid(h)
    t = h.now + ms(200)
    await h.feed(h.trade("t1", price="99.980", size="0.4", side=Side.SELL, at=t))
    fills = h.fills()
    assert len(fills) == 1
    fill = fills[0]
    assert (fill.price, fill.size, fill.liquidity, fill.fee) == (
        Decimal("99.990"),
        Decimal("0.400"),
        Liquidity.MAKER,
        Decimal("0E-12"),
    )
    assert fill.fill_id == "paperfill-lighter-1"
    assert fill.client_id == order.client_id
    # The fill goes out BEFORE the order update it causes.
    events = h.account_events().events
    assert isinstance(events[-2], Fill) and isinstance(events[-1], Order)
    assert events[-1].state == OrderState.PARTIALLY_FILLED
    positions = await h.adapter().get_positions()
    assert positions[0].size == Decimal("0.400")


async def test_a_print_at_our_price_first_eats_the_queue(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    await h.feed(h.book(bids=[("100.000", "5"), ("99.990", "2")], asks=[("100.010", "4")]))
    order = await h.place(side=Side.BUY, price="99.990", size="1.000")
    assert order.state == OrderState.RESTING
    t = h.now + ms(200)
    await h.feed(h.trade("t1", price="99.990", size="1.5", side=Side.SELL, at=t))
    assert h.fills() == []  # 2 ahead of us, only 1.5 traded
    await h.feed(h.trade("t2", price="99.990", size="1.0", side=Side.SELL, at=t + ms(10)))
    assert [f.size for f in h.fills()] == [Decimal("0.500")]  # 0.5 left ahead, 0.5 for us


async def test_a_print_already_in_the_book_never_counts_twice(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    await h.feed(h.book(bids=[("100.000", "5"), ("99.990", "2")], asks=[("100.010", "4")]))
    await h.place(side=Side.BUY, price="99.990", size="1.000")
    t = h.now + ms(200)
    # The book update (venue ts t) already shows the 2 at 99.990 traded away...
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")], at=t, ts=t))
    # ...then the trade itself arrives (venue ts t): already reflected, no fill.
    await h.feed(h.trade("t1", price="99.990", size="2", side=Side.SELL, at=t + ms(5), ts=t))
    assert h.fills() == []


async def test_prints_before_the_order_went_live_never_fill(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    await _resting_bid(h)
    live_at = h.now
    # Received after live, but the venue time is within the 100 ms margin: not eligible.
    await h.feed(
        h.trade(
            "t1", price="99.000", size="5", side=Side.SELL, at=live_at + ms(1), ts=live_at + ms(50)
        )
    )
    assert h.fills() == []
    await h.feed(
        h.trade(
            "t2",
            price="99.000",
            size="5",
            side=Side.SELL,
            at=live_at + ms(150),
            ts=live_at + ms(100),
        )
    )
    assert [f.size for f in h.fills()] == [Decimal("1.000")]


async def test_one_print_is_shared_across_orders(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    await h.place(side=Side.BUY, price="99.990", size="1.000")
    await h.place(side=Side.BUY, price="99.980", size="1.000")
    t = h.now + ms(200)
    await h.feed(h.trade("t1", price="99.970", size="1.5", side=Side.SELL, at=t))
    assert [(f.price, f.size) for f in h.fills()] == [
        (Decimal("99.990"), Decimal("1.000")),
        (Decimal("99.980"), Decimal("0.500")),
    ]


# =========================================================================== cancels


async def test_a_cancel_returns_on_the_ack_and_takes_effect_after_the_speed_bump(
    harness: Any,
) -> None:
    h = await harness(LIGHTER_SOL)  # Lighter Standard: cancel 50 + 300 ms
    order = await _resting_bid(h)
    adapter = h.adapter()
    sent = h.now
    task = asyncio.get_running_loop().create_task(
        adapter.cancel_order("SOL-PERP", client_id=order.client_id)
    )
    await h.finish(task)
    assert h.now - sent == ms(50)  # the acknowledgement after the one-way latency
    assert h.orders()[-1].state == OrderState.RESTING  # still fillable during the bump
    await h.feed(h.trade("t1", price="99.900", size="0.2", side=Side.SELL, at=sent + ms(200)))
    assert [f.size for f in h.fills()] == [Decimal("0.200")]
    await h.advance(0.2)
    final = h.orders()[-1]
    assert final.state == OrderState.CANCELLED and final.filled_size == Decimal("0.200")
    assert h.now >= sent + ms(350)
    with pytest.raises(OrderNotOpen):
        await adapter.cancel_order("SOL-PERP", client_id=order.client_id)


async def test_a_cancel_before_activation_cancels_without_activating(harness: Any) -> None:
    h = await harness(BINANCE_SOL)  # Binance: no extras, cancel effect at base (50 ms)
    await h.feed(h.book(bids=[("100.00", "5")], asks=[("100.01", "4")]))
    place = h.start_place(h.request(side=Side.BUY, price="99.99", size="1.00"))
    await h.settle()
    accepted = h.orders()[-1]
    cancel = asyncio.get_running_loop().create_task(
        h.adapter().cancel_order("SOL-PERP", venue_order_id=accepted.venue_order_id)
    )
    await h.settle()
    placed = await h.finish(place)
    await h.finish(cancel)
    # Activation (t+50) was scheduled before the cancel (t+50): it activates, then cancels.
    assert placed.state == OrderState.RESTING
    await h.advance(0.1)
    assert h.orders()[-1].state == OrderState.CANCELLED


async def test_cancel_all_counts_and_never_fails_on_nothing(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    adapter = h.adapter()
    task = asyncio.get_running_loop().create_task(adapter.cancel_all())
    assert await h.finish(task) == 0
    await _resting_bid(h)
    await h.place(side=Side.BUY, price="99.980", size="1.000")
    task = asyncio.get_running_loop().create_task(adapter.cancel_all("SOL-PERP"))
    assert await h.finish(task) == 2
    await h.advance(0.5)
    assert await adapter.get_open_orders() == []


async def test_simulated_unclear_answers(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    order = await _resting_bid(h)
    adapter = h.adapter()
    adapter.simulate_cancel_unknown(1)
    with pytest.raises(CancelOutcomeUnknown):
        await adapter.cancel_order("SOL-PERP", client_id=order.client_id)
    assert h.orders()[-1].state == OrderState.RESTING  # nothing was scheduled
    adapter.simulate_place_unknown(1)
    task = h.start_place(h.request(side=Side.BUY, price="99.980", size="1.000"))
    await h.settle()
    answered = await task  # at once, before the latency
    assert answered.state == OrderState.PENDING
    await h.advance(0.1)
    assert h.orders()[-1].state == OrderState.RESTING  # it still activated


# =========================================================================== taker walks


async def test_an_ioc_walks_the_book_and_cancels_the_rest(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    await h.feed(h.book(bids=[("100.000", "0.5"), ("99.990", "0.3")], asks=[("100.010", "4")]))
    # A long position to sell (reduce-only needs one): buy it with an IOC first.
    buy = await h.place(side=Side.BUY, price="100.020", size="1.000", tif=TimeInForce.IOC)
    assert (buy.state, buy.filled_size) == (OrderState.FILLED, Decimal("1.000"))
    assert h.fills()[-1].liquidity == Liquidity.TAKER
    sell = await h.place(
        side=Side.SELL, price="99.990", size="1.000", tif=TimeInForce.IOC, reduce_only=True
    )
    assert sell.state == OrderState.CANCELLED
    assert sell.filled_size == Decimal("0.800")  # 0.5 at 100.000 + 0.3 at 99.990
    assert [(f.price, f.size) for f in h.fills()[-2:]] == [
        (Decimal("100.000"), Decimal("0.500")),
        (Decimal("99.990"), Decimal("0.300")),
    ]


async def test_rate_windows_refuse_past_the_venue_limit(harness: Any) -> None:
    # Lighter Standard: 60 requests a minute, shared with market data (here 58 used).
    budget = RateLimitBudget(venue=LI, limit=60, remaining=2, window_seconds=60, updated_at=T0)
    h = await harness(LIGHTER_SOL, rest_budget=budget)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    adapter = h.adapter()
    await adapter.get_balances()
    await adapter.get_balances()
    with pytest.raises(VenueRateLimited):
        await adapter.get_balances()
    current = await adapter.get_rate_limit_budget()
    assert (current.limit, current.remaining) == (2, 0)


# =========================================================================== the stream


async def test_events_before_the_first_subscription_are_buffered(harness: Any) -> None:
    h = await harness(LIGHTER_SOL, subscribe=False)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    await h.place(side=Side.BUY, price="99.990", size="1.000")
    assert h.orders() == []
    events = await h.subscribe(LI)
    assert [o.state for o in events.orders()] == [OrderState.PENDING, OrderState.RESTING]


# =========================================================================== halts


async def test_a_store_failure_halts_and_a_reload_resumes(harness: Any) -> None:
    store = MemoryPaperStore()
    h = await harness(
        LIGHTER_SOL,
        store=store,
        config=PaperConfig(reload_after_halt_s=5.0, reload_retry_s=30.0),
    )
    order = await _resting_bid(h)
    reconnects: list[str] = []
    h.adapter().set_reconnect_listener(lambda: reconnects.append("again"))
    store.fail_next_commits(1)
    t = h.now + ms(200)
    await h.feed(h.trade("t1", price="99.000", size="0.4", side=Side.SELL, at=t))
    assert h.fills() == []  # nothing emitted for the failed step
    assert h.broker.halted() == {LI: "its store failed (StoreFailure)"}
    assert "paper_store_failed" in h.alerts.kinds()
    # While halted: places are refused definitely, cancels unclear, reads unavailable.
    refused = await h.place(side=Side.BUY, price="99.000", size="1.000")
    assert refused.state == OrderState.REJECTED
    assert (
        refused.reject_reason == "Paper venue Lighter is halted: its store failed (StoreFailure)."
    )
    with pytest.raises(CancelOutcomeUnknown):
        await h.adapter().cancel_order("SOL-PERP", client_id=order.client_id)
    with pytest.raises(VenueUnavailable):
        await h.adapter().get_open_orders()
    await h.feed(h.trade("t2", price="99.000", size="0.4", side=Side.SELL, at=h.now + ms(10)))
    assert h.fills() == []  # prints during a halt are lost
    await h.advance(5.1)
    assert h.broker.halted() == {}
    assert "paper_store_recovered" in h.alerts.kinds()
    assert reconnects == ["again"]  # the order manager reconciles
    open_orders = await h.adapter().get_open_orders()
    assert [o.client_id for o in open_orders] == [order.client_id]
    await h.feed(h.trade("t3", price="99.000", size="0.4", side=Side.SELL, at=h.now + ms(10)))
    assert [f.size for f in h.fills()] == [Decimal("0.400")]
    assert store.fill_rows  # committed before it was emitted


async def test_a_failed_reload_retries(harness: Any) -> None:
    store = MemoryPaperStore()
    h = await harness(
        LIGHTER_SOL, store=store, config=PaperConfig(reload_after_halt_s=5.0, reload_retry_s=30.0)
    )
    await _resting_bid(h)
    store.fail_next_commits(1)
    store.fail_next_loads(1)
    await h.feed(h.trade("t1", price="99.000", size="0.4", side=Side.SELL, at=h.now + ms(200)))
    await h.advance(5.1)
    assert LI in h.broker.halted()  # the first reload failed
    await h.advance(30.0)
    assert h.broker.halted() == {}


async def test_stop_fails_pending_calls(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    task = h.start_place(h.request(side=Side.BUY, price="99.990", size="1.000"))
    await h.settle()
    await h.broker.stop()
    with pytest.raises(VenueUnavailable):
        await task


async def test_spot_balances_move_on_fills(harness: Any) -> None:
    h = await harness(BINANCE_SOL_SPOT)
    await h.feed(h.book(bids=[("100.00", "5")], asks=[("100.01", "4")]))
    await h.place(side=Side.BUY, price="99.99", size="1.000")
    await h.feed(
        h.trade("t1", price="99.90", size="2", side=Side.SELL, at=h.now + timedelta(seconds=1))
    )
    balances = {b.asset: b for b in await h.adapter().get_balances()}
    # 99.99 paid plus the 0.1 % maker fee (0.09999), in USDT; 1 SOL received.
    assert balances["USDT"].total == Decimal("10000") - Decimal("99.990") - Decimal("0.09999")
    assert balances["SOL"].total == Decimal("1.000")


async def test_lighter_premium_takers_pay_the_premium_fee(harness: Any) -> None:
    h = await harness(LIGHTER_SOL, tier=LighterAccountTier.PREMIUM)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    await h.place(side=Side.BUY, price="100.010", size="1.000", tif=TimeInForce.IOC)
    assert h.fills()[0].fee == Decimal("0.0280028")  # 100.010 x 0.00028


# =========================================================================== more walks


async def test_a_hyperliquid_ioc_walks_the_first_snapshot_after_its_effective_time(
    harness: Any,
) -> None:
    h = await harness(HYPERLIQUID_BTC)
    await h.feed(h.book(bids=[("82000", "1")], asks=[("82010", "0.05"), ("82020", "1")]))
    task = h.start_place(h.request(side=Side.BUY, price="82020", size="0.1", tif=TimeInForce.IOC))
    await h.settle()
    await h.advance(0.3)  # effective at 50 + 150 ms: the snapshot from before is not used
    assert not task.done()
    assert h.fills() == []
    fresh = h.book(
        bids=[("82000", "1")],
        asks=[("82015", "0.04"), ("82020", "0.03")],
        at=T0 + timedelta(seconds=3),
    )
    await h.feed(fresh)
    order = await h.finish(task)
    assert [(f.price, f.size) for f in h.fills()] == [
        (Decimal("82015"), Decimal("0.04000")),
        (Decimal("82020"), Decimal("0.03000")),
    ]
    assert (order.state, order.filled_size) == (OrderState.CANCELLED, Decimal("0.07000"))


async def test_a_hyperliquid_ioc_without_a_fresh_snapshot_ends_unfilled(harness: Any) -> None:
    h = await harness(HYPERLIQUID_BTC)
    await h.feed(h.book(bids=[("82000", "1")], asks=[("82010", "1")]))
    task = h.start_place(h.request(side=Side.BUY, price="82020", size="0.1", tif=TimeInForce.IOC))
    await h.settle()
    order = await h.finish(task, wait_s=10.0)
    assert (order.state, order.filled_size, order.reject_reason) == (
        OrderState.CANCELLED,
        Decimal("0"),
        "no fresh book within 8 s",
    )
    assert h.now >= T0 + timedelta(milliseconds=8200)


async def test_repeated_exits_on_identical_snapshots_never_oversell_a_level(harness: Any) -> None:
    h = await harness(BINANCE_SOL)
    await h.feed(h.book(bids=[("99.00", "1")], asks=[("100.00", "50")]))
    await h.place(side=Side.BUY, price="100.00", size="6.00", tif=TimeInForce.IOC)
    thin = [("100.00", "1"), ("99.90", "2"), ("99.00", "10")]
    sold: dict[Decimal, Decimal] = {}
    for attempt in range(3):
        await h.feed(h.book(bids=thin, asks=[("101.00", "5")], at=h.now + timedelta(seconds=1)))
        before = len(h.fills())
        await h.place(
            side=Side.SELL, price="99.50", size="2.00", tif=TimeInForce.IOC, reduce_only=True
        )
        for fill in h.fills()[before:]:
            sold[fill.price] = sold.get(fill.price, Decimal(0)) + fill.size
        assert attempt < 3
    # The same snapshot came back each time, but what the first exits took stays taken.
    assert sold == {Decimal("100.00"): Decimal("1.00"), Decimal("99.90"): Decimal("2.00")}


async def test_a_gtc_order_takes_what_crosses_and_rests_the_rest(harness: Any) -> None:
    h = await harness(BINANCE_SOL)
    await h.feed(h.book(bids=[("99.90", "5")], asks=[("100.00", "0.40"), ("100.10", "5")]))
    order = await h.place(side=Side.BUY, price="100.00", size="1.00", tif=TimeInForce.GTC)
    assert (order.state, order.filled_size) == (OrderState.PARTIALLY_FILLED, Decimal("0.40"))
    assert h.fills()[0].liquidity == Liquidity.TAKER
    # The rest rests at 100.00 and fills on a later print through it, as maker.
    await h.feed(h.trade("t1", price="99.95", size="1", side=Side.SELL, at=h.now + ms(200)))
    assert h.fills()[-1].liquidity == Liquidity.MAKER
    assert h.orders()[-1].state == OrderState.FILLED


async def test_a_store_failure_in_a_burst_of_prints_keeps_everyone_in_agreement(
    harness: Any,
) -> None:
    store = MemoryPaperStore()
    h = await harness(LIGHTER_SOL, store=store, config=PaperConfig(reload_after_halt_s=5.0))
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    for price in ("99.990", "99.980", "99.970"):
        await h.place(side=Side.BUY, price=price, size="1.000")
    t = h.now + ms(200)
    prints = [
        h.trade(f"b{i}", price="99.900", size="0.3", side=Side.SELL, at=t + ms(i)) for i in range(6)
    ]
    await h.feed(*prints[:2])
    store.fail_next_commits(1)
    await h.feed(*prints[2:])  # the third print's commit fails: halted, the rest dropped
    emitted = sorted((f.fill_id, f.size) for f in h.fills())
    stored = sorted((f.fill_id, f.size) for f in store.fill_rows.values())
    assert emitted == stored  # the order manager saw exactly what the store holds
    assert len(emitted) == 2
    assert LI in h.broker.halted()
    await h.advance(5.1)
    assert h.broker.halted() == {}
    venue_view = {o.client_id: o.filled_size for o in await h.adapter().get_open_orders()}
    stored_orders = {o.client_id: o.filled_size for o in store.orders.values() if o.live}
    assert venue_view == stored_orders


async def test_an_input_queue_overflow_halts_and_the_reload_still_runs(harness: Any) -> None:
    h = await harness(LIGHTER_SOL, config=PaperConfig(queue_capacity=3, reload_after_halt_s=5.0))
    worker = h.broker.worker(LI)
    for i in range(6):  # posted faster than the worker runs: the 4th overflows
        event = h.trade(f"o{i}", price="99.000", size="1", side=Side.SELL)
        assert event.trade is not None
        worker.post(TradeInput(event.trade, h.now))
    assert h.broker.halted() == {LI: "input queue overflowed"}
    await h.settle()
    await h.advance(5.1)
    assert h.broker.halted() == {}


async def test_a_cancel_before_an_ioc_walks_ends_it_unfilled(harness: Any) -> None:
    h = await harness(HYPERLIQUID_BTC)
    await h.feed(h.book(bids=[("82000", "1")], asks=[("82010", "1")]))
    task = h.start_place(h.request(side=Side.BUY, price="82020", size="0.1", tif=TimeInForce.IOC))
    await h.settle()
    await h.advance(0.3)  # waiting for a snapshot newer than its effective time
    accepted = h.orders()[-1]
    cancel = asyncio.get_running_loop().create_task(
        h.adapter().cancel_order("BTC-PERP", venue_order_id=accepted.venue_order_id)
    )
    await h.finish(cancel)
    order = await h.finish(task)
    assert (order.state, order.filled_size) == (OrderState.CANCELLED, Decimal("0"))
    await h.feed(
        h.book(bids=[("82000", "1")], asks=[("82010", "1")], at=h.now + timedelta(seconds=1))
    )
    assert h.fills() == []


def test_paper_adapter_classes() -> None:
    from app.paper.adapter import (
        PaperBinanceAdapter,
        PaperHyperliquidAdapter,
        PaperLighterAdapter,
        paper_adapter_class,
    )

    assert paper_adapter_class(VenueId.HYPERLIQUID) is PaperHyperliquidAdapter
    assert paper_adapter_class(VenueId.LIGHTER) is PaperLighterAdapter
    assert paper_adapter_class(VenueId.BINANCE) is PaperBinanceAdapter
    with pytest.raises(ValueError):
        paper_adapter_class(VenueId.OKX)


# =========================================================================== review fixes
# Phase 4 review, round 1 (paper): market impact, halts and reloads, Lighter's per-key queue,
# paper reset, views.

IOC = TimeInForce.IOC


async def _long(h: PaperHarness, size: str) -> None:
    """Binance SOL-PERP: open a long of ``size`` with an IOC buy into deep asks at 100.01."""
    await h.feed(h.book(bids=[("99.00", "1")], asks=[("100.01", "100")], at=h.now + ms(10)))
    bought = await h.place(side=Side.BUY, price="100.01", size=size, tif=IOC)
    assert bought.filled_size == Decimal(size)


async def _exit(h: PaperHarness, size: str, limit: str = "99.50") -> Order:
    """A stop exit's attempt: a reduce-only IOC sell."""
    order: Order = await h.place(side=Side.SELL, price=limit, size=size, tif=IOC, reduce_only=True)
    return order


def _sold(h: PaperHarness, since: int) -> dict[Decimal, Decimal]:
    sold: dict[Decimal, Decimal] = {}
    for fill in h.fills()[since:]:
        if fill.side == Side.SELL:
            sold[fill.price] = sold.get(fill.price, Decimal(0)) + fill.size
    return sold


def _live(h: PaperHarness, venue: VenueId, client_id: str) -> Any:
    """The paper venue's own record of a live order (no rate-counted read)."""
    orders = h.broker.worker(venue).state.accounts["main"].orders.values()
    return next(o for o in orders if o.client_id == client_id)


async def test_a_level_that_grows_gives_only_its_new_size(harness: Any) -> None:
    h = await harness(BINANCE_SOL)
    await _long(h, "10.00")
    start = len(h.fills())
    await h.feed(h.book(bids=[("100.00", "5")], asks=[("100.01", "50")], at=h.now + ms(100)))
    await _exit(h, "5.00")
    await h.feed(h.book(bids=[("100.00", "6")], asks=[("100.01", "50")], at=h.now + ms(100)))
    await _exit(h, "5.00")
    # The level never held more than 6: the second exit gets the 1 that is new, not 2.
    assert _sold(h, start) == {Decimal("100.00"): Decimal("6.00")}


async def test_a_flickering_level_gives_back_only_what_it_grew(harness: Any) -> None:
    h = await harness(BINANCE_SOL)
    await _long(h, "10.00")
    start = len(h.fills())
    await h.feed(h.book(bids=[("100.00", "5")], asks=[("100.01", "50")], at=h.now + ms(100)))
    await _exit(h, "5.00")
    assert _sold(h, start) == {Decimal("100.00"): Decimal("5.00")}
    for size in ("3", "5", "3", "5", "3", "5"):  # a market maker re-quoting part of the level
        await h.feed(h.book(bids=[("100.00", size)], asks=[("100.01", "50")], at=h.now + ms(150)))
    second = len(h.fills())
    await _exit(h, "5.00")
    assert _sold(h, second) == {Decimal("100.00"): Decimal("2.00")}


async def test_an_unchanging_book_is_never_resold_however_long_the_exit_runs(
    harness: Any,
) -> None:
    h = await harness(BINANCE_SOL)
    await _long(h, "10.00")
    start = len(h.fills())
    for _ in range(15):  # 15 s of identical snapshots, an exit IOC every second
        thin = h.book(
            bids=[("100.00", "2"), ("99.95", "1")],
            asks=[("100.05", "1")],
            at=h.now + timedelta(seconds=1),
        )
        await h.feed(thin)
        await _exit(h, "10.00", limit="99.70")
    assert _sold(h, start) == {
        Decimal("100.00"): Decimal("2.00"),
        Decimal("99.95"): Decimal("1.00"),
    }
    positions = await h.adapter().get_positions()
    assert positions[0].size == Decimal("7.00")


async def test_an_ioc_never_sells_into_levels_another_seller_swept(harness: Any) -> None:
    h = await harness(BINANCE_SOL)
    await _long(h, "10.00")
    start = len(h.fills())
    levels = [("100.00", "5"), ("99.99", "5"), ("99.98", "5"), ("99.97", "5")]
    await h.feed(h.book(bids=levels, asks=[("100.01", "50")], at=h.now + ms(100)))
    task = h.start_place(
        h.request(side=Side.SELL, price="99.90", size="10.00", tif=IOC, reduce_only=True)
    )
    await h.settle()
    sent = h.now
    # 20 ms later, before the next book, another seller sweeps the two best levels.
    await h.feed(
        h.trade("s1", price="100.00", size="5", side=Side.SELL, at=sent + ms(20)),
        h.trade("s2", price="99.99", size="5", side=Side.SELL, at=sent + ms(20)),
    )
    order = await h.finish(task)
    assert [(f.price, f.size) for f in h.fills()[start:]] == [
        (Decimal("99.98"), Decimal("5.00")),
        (Decimal("99.97"), Decimal("5.00")),
    ]
    assert order.avg_fill_price == Decimal("99.975")


async def test_a_book_invalidated_during_a_halt_does_not_come_back(harness: Any) -> None:
    store = MemoryPaperStore()
    h = await harness(LIGHTER_SOL, store=store, config=PaperConfig(reload_after_halt_s=5.0))
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    store.fail_next_commits(1)
    await h.place(side=Side.BUY, price="99.000", size="1.000")  # its commit fails: halted
    assert LI in h.broker.halted()
    await h.feed(invalid_event(LIGHTER_SOL, h.now + ms(10), "venue disconnected"))
    assert h.broker.worker(LI).state.markets["SOL-PERP"].book is None  # cleared while halted
    await h.advance(5.1)
    assert h.broker.halted() == {}
    ioc = await h.place(side=Side.SELL, price="99.000", size="1.000", tif=IOC)
    assert (ioc.state, ioc.filled_size, ioc.reject_reason) == (
        OrderState.CANCELLED,
        Decimal("0"),
        "no live order book",
    )
    bid = await h.place(side=Side.BUY, price="99.990", size="1.000")
    assert bid.state == OrderState.REJECTED
    assert bid.reject_reason is not None and bid.reject_reason.startswith("No live order book")
    assert h.fills() == []


async def test_an_invalid_book_queued_before_a_halt_still_clears_the_book(harness: Any) -> None:
    store = MemoryPaperStore()
    h = await harness(LIGHTER_SOL, store=store, config=PaperConfig(reload_after_halt_s=5.0))
    await _resting_bid(h)  # 99.990
    worker = h.broker.worker(LI)
    fill = h.trade("t1", price="99.900", size="1", side=Side.SELL, at=h.now + ms(200))
    assert fill.trade is not None
    store.fail_next_commits(1)
    # Both queued before the worker runs: the fill's commit fails (halted), and the invalid
    # book is only reached after the halt. It must still clear the book.
    worker.post(TradeInput(fill.trade, fill.t))
    worker.post(BookInvalidInput("SOL-PERP", "venue disconnected"))
    await h.settle()
    assert LI in h.broker.halted()
    assert worker.state.markets["SOL-PERP"].book is None
    assert worker.dropped_while_halted == 1


async def test_an_ioc_in_flight_across_a_halt_walks_the_book_after_it(harness: Any) -> None:
    store = MemoryPaperStore()
    h = await harness(LIGHTER_SOL, store=store, config=PaperConfig(reload_after_halt_s=5.0))
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    ioc = h.start_place(h.request(side=Side.SELL, price="99.000", size="1.000", tif=IOC))
    await h.settle()  # accepted; Lighter Standard walks it 350 ms later
    store.fail_next_commits(1)
    await h.place(side=Side.BUY, price="98.000", size="1.000")  # this commit fails: halted
    assert LI in h.broker.halted()
    assert (await ioc).state == OrderState.PENDING  # its outcome is not final: unknown
    # While halted the market moves; the paper venue drops the book, the hub keeps it.
    await h.feed(h.book(bids=[("99.500", "2")], asks=[("99.510", "4")], at=h.now + ms(500)))
    await h.advance(5.1)
    assert h.broker.halted() == {}
    assert [(f.price, f.size) for f in h.fills()] == [(Decimal("99.500"), Decimal("1.000"))]


class _CommitLandsThenRaises(MemoryPaperStore):
    """A store whose next commit is stored, then raises (an ambiguous COMMIT on Postgres)."""

    def __init__(self) -> None:
        super().__init__()
        self.lose_next_answers = 0

    async def commit(self, changes: Any) -> None:
        await super().commit(changes)
        if self.lose_next_answers > 0:
            self.lose_next_answers -= 1
            raise ConnectionResetError("the answer to the commit was lost")


async def test_a_place_whose_commit_may_have_landed_is_answered_unknown(harness: Any) -> None:
    store = _CommitLandsThenRaises()
    h = await harness(LIGHTER_SOL, store=store, config=PaperConfig(reload_after_halt_s=5.0))
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    store.lose_next_answers = 1
    answer = await h.place(side=Side.BUY, price="99.990", size="1.000")
    assert answer.state == OrderState.PENDING  # unknown: never a definite "rejected"
    assert answer.venue_order_id is None and answer.reject_reason is None
    assert LI in h.broker.halted()
    await h.advance(5.1)  # the reload finds the order the commit did store: it rests
    open_orders = await h.adapter().get_open_orders()
    assert [(o.client_id, o.state) for o in open_orders] == [(answer.client_id, OrderState.RESTING)]
    # A place the step REFUSED stays a definite rejection, whatever its commit did.
    store.fail_next_commits(1)
    refused = await h.place(side=Side.SELL, price="100.020", size="1.000", reduce_only=True)
    assert refused.state == OrderState.REJECTED


async def test_lighter_runs_a_place_after_an_earlier_cancel_on_the_same_key(
    harness: Any,
) -> None:
    h = await harness(LIGHTER_SOL)  # Standard: a cancel takes effect 50 + 300 ms after sending
    old = await _resting_bid(h)  # 99.990
    t0 = h.now
    cancel = asyncio.get_running_loop().create_task(
        h.adapter().cancel_order("SOL-PERP", client_id=old.client_id)
    )
    await h.settle()
    place = h.start_place(h.request(side=Side.BUY, price="99.980", size="1.000", client_id="901"))
    await h.settle()
    await h.advance(0.06)
    # Its own 50 ms are over, but it queues behind the cancel sent before it on the same key.
    assert _live(h, LI, old.client_id or "").state == OrderState.RESTING
    assert _live(h, LI, "901").state == OrderState.PENDING
    # A print through both prices at +200 ms: live, only the old bid can be filled by it.
    await h.feed(h.trade("t1", price="99.970", size="0.5", side=Side.SELL, at=t0 + ms(200)))
    placed = await h.finish(place)
    await h.finish(cancel)
    assert placed.state == OrderState.RESTING
    assert [(f.client_id, f.price, f.size) for f in h.fills()] == [
        (old.client_id, Decimal("99.990"), Decimal("0.500"))
    ]
    assert _live(h, LI, "901").live_at == t0 + ms(350)  # after the cancel took effect
    final = {o.client_id: (o.state, o.filled_size) for o in h.orders()}
    assert final[old.client_id] == (OrderState.CANCELLED, Decimal("0.500"))


async def test_lighter_runs_a_place_after_an_earlier_ioc_on_the_same_key(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    t0 = h.now
    ioc = h.start_place(h.request(side=Side.BUY, price="100.010", size="1.000", tif=IOC))
    await h.settle()
    bid = h.start_place(h.request(side=Side.BUY, price="99.980", size="1.000", client_id="902"))
    await h.settle()
    await h.advance(0.2)
    assert not bid.done()  # behind the IOC, which takes effect at +350 ms
    placed = await h.finish(bid)
    assert placed.state == OrderState.RESTING
    assert (await h.finish(ioc)).state == OrderState.FILLED
    assert _live(h, LI, "902").live_at == t0 + ms(350)


async def test_binance_has_no_per_key_queue(harness: Any) -> None:
    h = await harness(BINANCE_SOL)
    await h.feed(h.book(bids=[("100.00", "5")], asks=[("100.01", "4")]))
    t0 = h.now
    ioc = h.start_place(h.request(side=Side.BUY, price="100.01", size="1.00", tif=IOC))
    bid = h.start_place(h.request(side=Side.BUY, price="99.98", size="1.00", client_id="902"))
    await h.finish(ioc)
    assert (await h.finish(bid)).state == OrderState.RESTING
    assert _live(h, VenueId.BINANCE, "902").live_at == t0 + ms(50)


async def test_after_a_restart_lighter_still_queues_behind_a_stored_cancel(
    harness: Any,
) -> None:
    store = MemoryPaperStore()
    h = await harness(LIGHTER_SOL, store=store)
    old = await _resting_bid(h)
    sent = h.now
    cancel = asyncio.get_running_loop().create_task(
        h.adapter().cancel_order("SOL-PERP", client_id=old.client_id)
    )
    await h.finish(cancel)  # acknowledged; it takes effect at sent + 350 ms
    await h.close()
    again = await harness(LIGHTER_SOL, store=store, start=h.now)
    await again.feed(again.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    placed = await again.place(side=Side.BUY, price="99.980", size="1.000", client_id="903")
    assert placed.state == OrderState.RESTING
    assert _live(again, LI, "903").live_at == sent + ms(350)


async def test_a_reset_with_a_halted_venue_resets_no_venue(harness: Any) -> None:
    store = MemoryPaperStore()
    h = await harness(
        LIGHTER_SOL, BINANCE_SOL, store=store, config=PaperConfig(reload_after_halt_s=60.0)
    )
    await h.feed(h.book(bids=[("100.000", "5")], asks=[("100.010", "4")]))
    await h.place(side=Side.BUY, price="100.010", size="1.000", tif=IOC)  # a Lighter position
    await h.feed(h.book(bids=[("100.00", "5")], asks=[("100.01", "4")], spec=BINANCE_SOL))
    store.fail_next_commits(1)
    halting = h.start_place(h.request(side=Side.BUY, price="99.00", size="1.00", spec=BINANCE_SOL))
    await h.finish(halting)
    assert VenueId.BINANCE in h.broker.halted()
    with pytest.raises(PaperResetRefused) as refused:
        await h.broker.reset()  # every venue: Lighter comes first, Binance is halted
    assert refused.value.reasons == (
        "Paper venue Binance is halted: its store failed (StoreFailure).",
    )
    view = h.broker.account_view(LI, "main")
    assert view.reset_at is None
    assert [(p.symbol, p.size) for p in view.positions] == [("SOL-PERP", Decimal("1.000"))]


async def test_a_spot_account_shows_its_unrealised_loss(harness: Any) -> None:
    h = await harness(BINANCE_SOL_SPOT)
    await h.feed(h.book(bids=[("100.00", "5")], asks=[("100.01", "4")]))
    await h.place(side=Side.BUY, price="99.99", size="1.000")
    await h.feed(
        h.trade("t1", price="99.90", size="2", side=Side.SELL, at=h.now + timedelta(seconds=1))
    )
    await h.feed(h.book(bids=[("97.90", "5")], asks=[("97.95", "4")], at=h.now + ms(100)))
    view = h.broker.account_view(VenueId.BINANCE, "main")
    [position] = view.positions
    assert position.unrealised_pnl == Decimal("-2.065")  # 1 x (mid 97.925 - entry 99.99)
    assert view.unrealised_pnl_usd == Decimal("-2.065")
    # Equity values the SOL at the mark already: it is not counted a second time.
    balances = {b.asset: b.total for b in view.balances}
    assert view.equity_usd == balances["USDT"] + balances["USDC"] + Decimal("97.925")


async def test_a_latency_below_the_default_is_warned_at_start(
    harness: Any, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING", logger="app.paper.broker"):
        await harness(LIGHTER_SOL, config=PaperConfig(latency_ms=0))
    warned = [r.getMessage() for r in caplog.records if "PAPER_LATENCY_MS" in r.getMessage()]
    assert warned == [
        "PAPER_LATENCY_MS is 0 ms, below its 50 ms default: paper cancels and maker activations "
        "will look faster than live (set it to at least half the venue ping measured from the "
        "VPS)."
    ]
    caplog.clear()
    with caplog.at_level("WARNING", logger="app.paper.broker"):
        await harness(LIGHTER_SOL)
    assert not [r for r in caplog.records if "PAPER_LATENCY_MS" in r.getMessage()]


# =========================================================================== review fixes
# Phase 4 review, round 2 (paper): Hyperliquid walks use the prints since the previous book,
# the print extremes survive a long burst, a released market keeps no book, Binance spot
# crossings answer -2010.

HL = VenueId.HYPERLIQUID
BN = VenueId.BINANCE
HL_SOL = MarketSpec(HL, "SOL-PERP", tick="0.01", lot="0.01", min_size="0.01")
SWEPT_BIDS = [("100.00", "1"), ("99.00", "1"), ("90.00", "10")]
DEEP_ASKS = [("100.10", "50")]


async def _hl_long(h: PaperHarness) -> None:
    """Hyperliquid SOL-PERP: open a long of 1 (an IOC buy walks the next snapshot)."""
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS))
    task = h.start_place(h.request(side=Side.BUY, price="100.10", size="1.00", tif=IOC))
    await h.settle()
    await h.advance(0.5)
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS))
    assert (await h.finish(task)).filled_size == Decimal("1.00")


async def _sweep(h: PaperHarness, side: Side, prices: tuple[str, ...]) -> None:
    """Taker prints of 1 at each price, 1 ms apart from now (another taker sweeping)."""
    start = h.now
    for i, price in enumerate(prices):
        await h.feed(h.trade(f"sw{i}", price=price, size="1", side=side, at=start + ms(10 + i)))


def _hl_exit(h: PaperHarness, limit: str = "80.00") -> asyncio.Task[Order]:
    """A stop exit on Hyperliquid: a reduce-only IOC sell of the whole long."""
    return h.start_place(
        h.request(side=Side.SELL, price=limit, size="1.00", tif=IOC, reduce_only=True)
    )


def _walked(h: PaperHarness, since: int) -> list[tuple[Decimal, Decimal]]:
    return [(f.price, f.size) for f in h.fills()[since:]]


async def test_a_hyperliquid_exit_after_a_sweep_sells_no_better_than_the_sweep(
    harness: Any,
) -> None:
    # Taker sells swept 100 and 99 and printed at 90 since the last snapshot. The stop exit's
    # IOC then waits for the next snapshot, which shows the bids back (the wick recovered):
    # live, the IOC executed in the wick. It must not sell at the recovered 100.
    h = await harness(HL_SOL)
    await _hl_long(h)
    start = len(h.fills())
    t = h.now + timedelta(seconds=1)
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS, at=t))
    await _sweep(h, Side.SELL, ("100.00", "99.00", "90.00"))
    task = _hl_exit(h)
    await h.settle()
    await h.advance(1.0)
    assert not task.done()  # it waits for a snapshot received after its effective time
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS, at=t + timedelta(seconds=3)))
    order = await h.finish(task)
    assert _walked(h, start) == [(Decimal("90.00"), Decimal("1.00"))]  # what Binance gives
    assert order.state == OrderState.FILLED


async def test_prints_received_while_a_hyperliquid_ioc_waits_still_adjust_it(
    harness: Any,
) -> None:
    h = await harness(HL_SOL)
    await _hl_long(h)
    start = len(h.fills())
    t = h.now + timedelta(seconds=1)
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS, at=t))
    task = _hl_exit(h)
    await h.settle()
    await h.advance(0.3)  # effective at +200 ms: waiting for the next snapshot
    assert not task.done()
    await _sweep(h, Side.SELL, ("100.00", "99.00", "90.00"))  # meanwhile
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS, at=t + timedelta(seconds=3)))
    await h.finish(task)
    assert _walked(h, start) == [(Decimal("90.00"), Decimal("1.00"))]


async def test_a_stop_exit_limited_above_the_sweep_sells_nothing(harness: Any) -> None:
    h = await harness(HL_SOL)
    await _hl_long(h)
    start = len(h.fills())
    t = h.now + timedelta(seconds=1)
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS, at=t))
    await _sweep(h, Side.SELL, ("100.00", "99.00", "90.00"))
    task = _hl_exit(h, limit="95.00")
    await h.settle()
    await h.advance(1.0)
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS, at=t + timedelta(seconds=3)))
    order = await h.finish(task)
    assert (order.state, order.filled_size) == (OrderState.CANCELLED, Decimal("0"))
    assert _walked(h, start) == []
    positions = await h.adapter().get_positions()
    assert positions[0].size == Decimal("1.00")  # still to sell


async def test_a_hyperliquid_buy_after_a_sweep_of_the_asks_pays_no_less_than_it(
    harness: Any,
) -> None:
    swept_asks = [("100.10", "1"), ("100.20", "1"), ("110.00", "10")]
    h = await harness(HL_SOL)
    t = h.now + timedelta(seconds=1)
    await h.feed(h.book(bids=[("100.00", "50")], asks=swept_asks, at=t))
    await _sweep(h, Side.BUY, ("100.10", "100.20", "110.00"))
    task = h.start_place(h.request(side=Side.BUY, price="120.00", size="1.00", tif=IOC))
    await h.settle()
    await h.advance(1.0)
    await h.feed(h.book(bids=[("100.00", "50")], asks=swept_asks, at=t + timedelta(seconds=3)))
    await h.finish(task)
    assert _walked(h, 0) == [(Decimal("110.00"), Decimal("1.00"))]


async def test_an_invalid_book_keeps_the_sweep_for_an_ioc_still_to_walk(harness: Any) -> None:
    # Accepted, then the sweep, then the venue drops before the IOC's effective time: the
    # IOC walks the first snapshot after the reconnect, still adjusted by that sweep.
    h = await harness(HL_SOL)
    await _hl_long(h)
    start = len(h.fills())
    t = h.now + timedelta(seconds=1)
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS, at=t))
    task = _hl_exit(h)
    await h.settle()
    await _sweep(h, Side.SELL, ("100.00", "99.00", "90.00"))
    await h.feed(invalid_event(HL_SOL, h.now + ms(20), "venue disconnected"))
    market = h.broker.worker(HL).state.markets["SOL-PERP"]
    assert market.book is None and market.prints != NO_PRINTS
    await h.advance(1.0)
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS, at=t + timedelta(seconds=3)))
    await h.finish(task)
    assert _walked(h, start) == [(Decimal("90.00"), Decimal("1.00"))]
    assert h.broker.worker(HL).state.markets["SOL-PERP"].prints == NO_PRINTS


async def test_an_invalid_book_drops_its_prints_when_no_ioc_is_to_walk(harness: Any) -> None:
    h = await harness(HL_SOL)
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS))
    await _sweep(h, Side.SELL, ("100.00",))
    assert h.broker.worker(HL).state.markets["SOL-PERP"].prints != NO_PRINTS
    await h.feed(invalid_event(HL_SOL, h.now + ms(20), "venue disconnected"))
    market = h.broker.worker(HL).state.markets["SOL-PERP"]
    assert (market.book, market.prints) == (None, NO_PRINTS)


async def test_the_lowest_print_of_a_long_burst_still_prices_the_exit(harness: Any) -> None:
    # Only the newest 2 prints are kept, and the low print comes first; the burst after it
    # must not lift the exit above where the market traded.
    h = await harness(HL_SOL, config=PaperConfig(prints_kept=2))
    await _hl_long(h)
    start = len(h.fills())
    t = h.now + timedelta(seconds=1)
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS, at=t))
    await h.feed(h.trade("low", price="90.00", size="1", side=Side.SELL, at=t + ms(10)))
    for i in range(5):
        burst = h.trade(f"b{i}", price="100.00", size="0.1", side=Side.SELL, at=t + ms(20 + i))
        await h.feed(burst)
    market = h.broker.worker(HL).state.markets["SOL-PERP"]
    assert [p.price for p in market.print_trades] == [Decimal("100.00"), Decimal("100.00")]
    task = _hl_exit(h)
    await h.settle()
    await h.advance(1.0)
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS, at=t + timedelta(seconds=3)))
    await h.finish(task)
    assert _walked(h, start) == [(Decimal("90.00"), Decimal("1.00"))]


async def test_a_taker_print_pushed_out_by_a_burst_still_makes_a_bid_cross(harness: Any) -> None:
    h = await harness(LIGHTER_SOL, config=PaperConfig(prints_kept=2))
    await h.feed(h.book(bids=[("99.900", "5")], asks=[("100.010", "4")]))
    await h.feed(h.trade("p1", price="99.995", size="0.1", side=Side.BUY, at=h.now + ms(10)))
    for i in range(3):
        later = h.trade(f"p{i + 2}", price="100.010", size="0.1", side=Side.BUY, at=h.now + ms(1))
        await h.feed(later)
    order = await h.place(side=Side.BUY, price="99.995", size="1.000")
    assert (order.state, order.reject_reason) == (OrderState.CANCELLED, "canceled-post-only")


async def test_a_snapshot_that_reaches_an_ioc_before_its_activation_keeps_the_sweep(
    harness: Any,
) -> None:
    # A real-time race: the next snapshot, received exactly at the IOC's effective time, is
    # queued before the activation timer. The IOC walks it then, with the prints since the
    # previous snapshot (walking it later, from the timer, would see none of them).
    h = await harness(HL_SOL)
    await _hl_long(h)
    t = h.now + timedelta(seconds=1)
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS, at=t))
    await _sweep(h, Side.SELL, ("100.00", "99.00", "90.00"))
    request = h.request(side=Side.SELL, price="80.00", size="1.00", tif=IOC, reduce_only=True)
    task = h.start_place(request)
    await h.settle()
    worker = h.broker.worker(HL)
    accepted = _live(h, HL, request.client_id)
    assert accepted.state == OrderState.PENDING and accepted.due_at is not None
    due = accepted.due_at
    book = make_book(HL_SOL, due, bids=SWEPT_BIDS, asks=DEEP_ASKS)
    result = step(worker.state, BookInput(book), worker.rules, StepContext(now=due))
    assert [(f.price, f.size) for f in result.changes.fills] == [
        (Decimal("90.00"), Decimal("1.00"))
    ]
    # (That pure step was not committed; the real IOC still ends on its own.)
    await h.finish(task, wait_s=10.0)


async def test_a_released_market_keeps_no_stale_book(harness: Any) -> None:
    h = await harness(BINANCE_SOL)  # held by "test", like a running grid
    await h.feed(h.book(bids=[("100.00", "50")], asks=[("100.01", "50")]))
    await h.place(side=Side.BUY, price="100.01", size="1.00", tif=IOC)
    h.broker.release_market(BN, "SOL-PERP", "test")
    await h.settle()
    assert h.market.listener_count(BN, "SOL-PERP") == 0
    assert h.broker.worker(BN).state.markets["SOL-PERP"].book is None
    # Unseen by the paper venue: the market falls to 80, then the venue disconnects.
    crash = h.book(bids=[("80.00", "50")], asks=[("80.01", "50")], at=h.now + timedelta(seconds=60))
    await h.feed(crash)
    await h.feed(invalid_event(BINANCE_SOL, h.now + timedelta(seconds=1), "venue disconnected"))
    assert h.market.live_book(BN, "SOL-PERP") is None
    start = len(h.fills())
    ioc = await h.place(side=Side.SELL, price="70.00", size="1.00", tif=IOC, reduce_only=True)
    assert (ioc.state, ioc.filled_size, ioc.reject_reason) == (
        OrderState.CANCELLED,
        Decimal("0"),
        "no live order book",
    )
    bid = await h.place(side=Side.BUY, price="79.00", size="1.00")
    assert (bid.state, bid.reject_reason) == (
        OrderState.REJECTED,
        "No live order book for SOL-PERP: the paper venue cannot check that a post-only order "
        "would not cross.",
    )
    assert h.fills()[start:] == []


async def test_a_released_market_trades_on_the_hubs_book_when_listened_to_again(
    harness: Any,
) -> None:
    h = await harness(BINANCE_SOL)
    await h.feed(h.book(bids=[("100.00", "50")], asks=[("100.01", "50")]))
    await h.place(side=Side.BUY, price="100.01", size="1.00", tif=IOC)
    h.broker.release_market(BN, "SOL-PERP", "test")
    await h.settle()
    crash = h.book(bids=[("80.00", "50")], asks=[("80.01", "50")], at=h.now + timedelta(seconds=60))
    await h.feed(crash)
    start = len(h.fills())
    # The order brings the listener back, and it delivers the hub's current book: 80, never 100.
    await h.place(side=Side.SELL, price="70.00", size="1.00", tif=IOC, reduce_only=True)
    assert _walked(h, start) == [(Decimal("80.00"), Decimal("1.00"))]


async def test_a_halt_reload_gives_a_released_market_no_book(harness: Any) -> None:
    # A halt reload takes each market's book from the hub. A market no listener feeds any more
    # must not get one: nothing would ever update or invalidate that copy again.
    store = MemoryPaperStore()
    config = PaperConfig(reload_after_halt_s=5.0)
    h = await harness(BINANCE_SOL, BINANCE_SOL_SPOT, store=store, config=config)
    for spec in (BINANCE_SOL, BINANCE_SOL_SPOT):
        await h.feed(h.book(bids=[("100.00", "50")], asks=[("100.01", "50")], spec=spec))
    await h.place(side=Side.BUY, price="100.01", size="1.00", tif=IOC)
    h.broker.release_market(BN, "SOL-PERP", "test")
    await h.settle()
    store.fail_next_commits(1)
    await h.place(side=Side.BUY, price="99.00", size="1.000", spec=BINANCE_SOL_SPOT)
    assert BN in h.broker.halted()
    await h.advance(6)  # the reload
    assert h.broker.halted() == {}
    markets = h.broker.worker(BN).state.markets
    assert markets["SOL-PERP"].book is None  # released: no listener keeps a book current
    assert markets["SOL/USDT"].book is not None  # still listened to: the hub's book
    # Unseen by the paper venue: the market falls to 80, then the venue disconnects.
    crash = h.book(bids=[("80.00", "50")], asks=[("80.01", "50")], at=h.now + timedelta(seconds=60))
    await h.feed(crash)
    await h.feed(invalid_event(BINANCE_SOL, h.now + timedelta(seconds=1), "venue disconnected"))
    start = len(h.fills())
    ioc = await h.place(side=Side.SELL, price="70.00", size="1.00", tif=IOC, reduce_only=True)
    assert (ioc.state, ioc.filled_size, ioc.reject_reason) == (
        OrderState.CANCELLED,
        Decimal("0"),
        "no live order book",
    )
    assert h.fills()[start:] == []


async def test_an_invalid_book_clears_prints_left_on_a_market_without_a_book(
    harness: Any,
) -> None:
    # A Hyperliquid IOC kept the sweep across a disconnect, then ended with no fresh book.
    # The market's next invalid book (here: its listener released) still drops those prints,
    # though the book is already gone: they must not price a later walk.
    h = await harness(HL_SOL, hold=False)
    await h.feed(h.book(bids=SWEPT_BIDS, asks=DEEP_ASKS))
    task = h.start_place(h.request(side=Side.BUY, price="100.10", size="1.00", tif=IOC))
    await h.settle()
    await _sweep(h, Side.SELL, ("100.00", "90.00"))
    await h.feed(invalid_event(HL_SOL, h.now + ms(20), "venue disconnected"))
    assert h.broker.worker(HL).state.markets["SOL-PERP"].prints != NO_PRINTS
    order = await h.finish(task, wait_s=10.0)
    assert (order.state, order.reject_reason) == (OrderState.CANCELLED, "no fresh book within 8 s")
    await h.settle()  # no order left: the listener goes, and an invalid book with it
    assert h.market.listener_count(HL, "SOL-PERP") == 0
    market = h.broker.worker(HL).state.markets["SOL-PERP"]
    assert (market.book, market.prints) == (None, NO_PRINTS)


async def test_a_listener_unwanted_by_the_time_it_registers_leaves_no_book(harness: Any) -> None:
    h = await harness(BINANCE_SOL, hold=False)
    await h.feed(h.book(bids=[("100.00", "50")], asks=[("100.01", "50")]))
    # A registration that finishes when no holder and no order wants the market any more:
    # it delivered the hub's book, which is dropped again with the listener.
    await h.broker._ensure_listener(BN, "SOL-PERP")
    await h.settle()
    assert h.market.listener_count(BN, "SOL-PERP") == 0
    assert h.broker.worker(BN).state.markets["SOL-PERP"].book is None


async def test_binance_spot_and_futures_end_a_crossing_post_only_their_own_way(
    harness: Any,
) -> None:
    h = await harness(BINANCE_SOL_SPOT, BINANCE_SOL)
    h.adapter(BN).simulate_post_only_expired(1)  # type: ignore[attr-defined]
    for spec in (BINANCE_SOL_SPOT, BINANCE_SOL):
        await h.feed(h.book(bids=[("100.00", "5")], asks=[("100.01", "4")], spec=spec))
    spot = await h.place(side=Side.BUY, price="100.01", size="1.000", spec=BINANCE_SOL_SPOT)
    assert (spot.state, spot.reject_reason) == (
        OrderState.REJECTED,
        "-2010: Order would immediately match and take. (best ask 100.01)",
    )
    # A spot crossing never expires, so the hook is still there for the futures crossing.
    perp = await h.place(side=Side.SELL, price="100.00", size="1.00", spec=BINANCE_SOL)
    assert (perp.state, perp.reject_reason) == (OrderState.CANCELLED, "EXPIRED")
    again = await h.place(side=Side.SELL, price="100.00", size="1.00", spec=BINANCE_SOL)
    assert again.reject_reason == "-5022: Post Only order would cross the book (best bid 100.00)."
