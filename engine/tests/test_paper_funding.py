"""Paper funding (Phase 4 contract §8.11, D-107): Binance applied at the funding time with the
size AT that time; Hyperliquid and Lighter estimated for display only, never credited."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from paper_fakes import (
    BINANCE_SOL,
    LIGHTER_SOL,
    T0,
    MarketSpec,
    PaperHarness,
    ms,
    ticker_event,
)

from app.domain.enums import Side, TimeInForce, VenueId
from app.paper.config import PaperConfig
from app.paper.funding import (
    FundingSeen,
    funding_amount,
    funding_applied,
    funding_note,
    size_at,
)
from app.paper.store import MemoryPaperStore

D = Decimal


def test_funding_amount_rounds_toward_the_bigger_loss() -> None:
    assert funding_amount(D("1"), D("100"), D("0.0001")) == D("-0.01")  # a long pays
    assert funding_amount(D("-2"), D("100"), D("0.0001")) == D("0.02")  # a short receives
    # -0.333 × 3.3333 × 0.0001 = 0.000111... -> floor at 1E-12
    assert funding_amount(D("-0.333"), D("3.3333"), D("0.0001")) == D("0.000110998890")
    assert funding_amount(D("1"), D("3.3333"), D("0.00001")) == D("-0.000033333000")


def test_size_at_the_funding_time() -> None:
    t = datetime(2026, 10, 11, 13, 0, tzinfo=UTC)
    fills = [
        (Side.BUY, D("1"), t - timedelta(seconds=10)),  # before T: counted in the size at T
        (Side.BUY, D("2"), t + timedelta(seconds=1)),  # after T: taken back out
        (Side.SELL, D("0.5"), t + timedelta(seconds=2)),
    ]
    assert size_at(D("2.5"), fills, t) == D("1")


def test_funding_seen_must_be_within_120_s_before_the_funding_time() -> None:
    t = datetime(2026, 10, 11, 13, 0, tzinfo=UTC)
    fresh = FundingSeen(t, D("0.0001"), D("100"), t - timedelta(seconds=120))
    stale = FundingSeen(t, D("0.0001"), D("100"), t - timedelta(seconds=121))
    assert fresh.fresh_for() and not stale.fresh_for()


def test_which_venues_credit_funding() -> None:
    assert funding_applied(VenueId.BINANCE) is True
    assert funding_applied(VenueId.HYPERLIQUID) is False
    assert funding_applied(VenueId.LIGHTER) is False
    assert funding_note(VenueId.BINANCE) is None
    assert funding_note(VenueId.LIGHTER) == (
        "Lighter funding is not simulated in paper: its unit is not confirmed yet (DECISIONS "
        "D-059). The estimate shown uses the displayed rate and is not in your balance."
    )


# --------------------------------------------------------------------------- end to end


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


async def _long_one(h: PaperHarness, price: str) -> None:
    """Open a 1-lot long with an IOC against the book."""
    await h.place(side=Side.BUY, price=price, size="1", tif=TimeInForce.IOC)


async def test_binance_funding_is_applied_with_the_size_at_the_funding_time(harness: Any) -> None:
    h = await harness(BINANCE_SOL)
    funding_time = T0 + timedelta(seconds=60)
    await h.feed(h.book(bids=[("100.00", "50")], asks=[("100.01", "50")]))
    await _long_one(h, "100.01")
    before = {b.asset: b.total for b in await h.adapter().get_balances()}
    # The rate is seen every 10 s up to the funding time.
    for second in range(10, 60, 10):
        await h.feed(
            ticker_event(
                BINANCE_SOL,
                T0 + timedelta(seconds=second),
                mark="100",
                rate="0.0001",
                next_funding_time=funding_time,
            )
        )
    # One more lot just AFTER the funding time: it must not pay this funding.
    await h.feed(h.book(bids=[("100.00", "50")], asks=[("100.01", "50")], at=funding_time + ms(10)))
    await _long_one(h, "100.01")
    await h.advance(10)
    after = {b.asset: b.total for b in await h.adapter().get_balances()}
    taker_fee = D("100.01") * D("0.0005")  # the second lot's taker fee
    assert after["USDT"] - before["USDT"] == D("-0.01") - taker_fee  # 1 lot × 100 × 0.0001
    view = h.broker.account_view(VenueId.BINANCE, "main")
    position = view.positions[0]
    assert (position.funding_pnl, position.funding_estimate_usd) == (D("-0.01"), D("0"))
    assert position.funding_simulated is True and position.funding_note is None
    records = list(h.store.funding.values())  # type: ignore[attr-defined]
    assert [(r.position_size, r.payment, r.applied) for r in records] == [
        (D("1"), D("-0.01"), True)
    ]
    await h.advance(30)
    assert len(h.store.funding) == 1  # type: ignore[attr-defined]  # exactly once


async def test_lighter_funding_is_only_estimated(harness: Any) -> None:
    h = await harness(LIGHTER_SOL)
    funding_time = T0 + timedelta(seconds=30)
    await h.feed(h.book(bids=[("100.000", "50")], asks=[("100.010", "50")]))
    await _long_one(h, "100.010")
    before = {b.asset: b.total for b in await h.adapter().get_balances()}
    await h.feed(
        ticker_event(
            LIGHTER_SOL,
            T0 + timedelta(seconds=25),
            mark="100",
            rate="0.0002",
            next_funding_time=funding_time,
        )
    )
    await h.advance(15)
    after = {b.asset: b.total for b in await h.adapter().get_balances()}
    assert after == before  # never credited
    view = h.broker.account_view(VenueId.LIGHTER, "main")
    position = view.positions[0]
    assert position.funding_estimate_usd == D("-0.02")
    assert position.funding_pnl == D("0")
    assert position.funding_simulated is False
    assert position.funding_note is not None and "D-059" in position.funding_note
    assert (
        view.equity_note is not None
        and "Equity excludes estimated funding (-$0.02, unverified)." in view.equity_note
    )
    assert [r.applied for r in h.store.funding.values()] == [False]  # type: ignore[attr-defined]


async def test_a_stale_rate_is_skipped(harness: Any, caplog: pytest.LogCaptureFixture) -> None:
    h = await harness(BINANCE_SOL)
    funding_time = T0 + timedelta(seconds=300)
    await h.feed(h.book(bids=[("100.00", "50")], asks=[("100.01", "50")]))
    await _long_one(h, "100.01")
    await h.feed(
        ticker_event(
            BINANCE_SOL,
            T0 + timedelta(seconds=10),
            mark="100",
            rate="0.0001",
            next_funding_time=funding_time,
        )
    )
    await h.advance(5)  # the funding job reads it once (285 s before the funding time)...
    h.market._tickers.clear()  # type: ignore[attr-defined]  # ...then the ticker goes quiet
    with caplog.at_level("WARNING"):
        await h.advance(310)
    assert h.store.funding == {}  # type: ignore[attr-defined]
    assert any("no fresh rate" in record.getMessage() for record in caplog.records)


# --------------------------------------------------------------------------- halts and restarts


async def _rates_until(h: PaperHarness, funding_time: datetime, last_second: int) -> None:
    """Binance: the rate 0.0001 at mark 100 for ``funding_time``, seen every 5 s from 5 s."""
    for second in range(5, last_second + 1, 5):
        await h.feed(
            ticker_event(
                BINANCE_SOL,
                T0 + timedelta(seconds=second),
                mark="100",
                rate="0.0001",
                next_funding_time=funding_time,
            )
        )


async def test_a_funding_time_that_passes_during_a_halt_is_still_charged(harness: Any) -> None:
    store = MemoryPaperStore()
    h = await harness(BINANCE_SOL, store=store, config=PaperConfig(reload_after_halt_s=5.0))
    funding_time = T0 + timedelta(seconds=60)
    await h.feed(h.book(bids=[("100.00", "50")], asks=[("100.01", "50")]))
    await _long_one(h, "100.01")
    await _rates_until(h, funding_time, 55)
    await h.scheduler.run_until(T0 + timedelta(seconds=57))
    store.fail_next_commits(1)
    await h.place(side=Side.BUY, price="99.00", size="1")  # its commit fails: halted at 57 s
    assert VenueId.BINANCE in h.broker.halted()
    await h.advance(10)  # the reload (about 62 s), then the funding job
    assert h.broker.halted() == {}
    records = list(store.funding.values())
    assert [(r.funding_time, r.position_size, r.payment, r.applied) for r in records] == [
        (funding_time, D("1"), D("-0.01"), True)
    ]
    view = h.broker.account_view(VenueId.BINANCE, "main")
    assert view.positions[0].funding_pnl == D("-0.01")


async def test_a_funding_time_missed_while_the_engine_was_stopped_is_alerted(
    harness: Any,
) -> None:
    store = MemoryPaperStore()
    h = await harness(BINANCE_SOL, store=store)
    await h.feed(h.book(bids=[("100.00", "50")], asks=[("100.01", "50")]))
    await _long_one(h, "100.01")
    await h.close()  # stopped; the 13:00 funding passes while it is down
    missed = T0 + timedelta(hours=1)
    again = await harness(BINANCE_SOL, store=store, start=T0 + timedelta(hours=2))
    before = {b.asset: b.total for b in await again.adapter().get_balances()}
    await again.feed(
        ticker_event(
            BINANCE_SOL,
            again.now + ms(10),
            mark="100",
            rate="0.0001",
            next_funding_time=missed + timedelta(hours=8),
            interval_hours=8,
        )
    )
    await again.advance(6)
    alerts = [a for a in again.alerts.alerts if a[0] == "paper_funding_missed"]
    assert [(kind, severity) for kind, severity, _title, _detail in alerts] == [
        ("paper_funding_missed", "warning")
    ]
    assert alerts[0][3] == (
        "Paper Binance SOL-PERP: the funding at 2026-10-11 13:00 UTC was not charged to the "
        "paper balance (position 1 then): the paper venue was stopped or halted at that time. "
        "Live, this position would have paid or received it."
    )
    assert store.funding == {}  # nothing is invented: the alert says what is missing
    after = {b.asset: b.total for b in await again.adapter().get_balances()}
    assert after == before
    await again.advance(30)
    assert [a[0] for a in again.alerts.alerts].count("paper_funding_missed") == 1  # once


async def test_a_recorded_funding_time_is_not_reported_missed_after_a_restart(
    harness: Any,
) -> None:
    store = MemoryPaperStore()
    h = await harness(BINANCE_SOL, store=store)
    funding_time = T0 + timedelta(seconds=60)
    await h.feed(h.book(bids=[("100.00", "50")], asks=[("100.01", "50")]))
    await _long_one(h, "100.01")
    await _rates_until(h, funding_time, 55)
    await h.advance(15)
    assert len(store.funding) == 1  # recorded while running
    await h.close()
    # Back three hours later (more than the old 2 h reload window), still inside the interval.
    again = await harness(BINANCE_SOL, store=store, start=funding_time + timedelta(hours=3))
    await again.feed(
        ticker_event(
            BINANCE_SOL,
            again.now + ms(10),
            mark="100",
            rate="0.0001",
            next_funding_time=funding_time + timedelta(hours=8),
            interval_hours=8,
        )
    )
    await again.advance(6)
    assert "paper_funding_missed" not in again.alerts.kinds()


async def test_a_position_opened_after_the_last_funding_time_is_not_reported(
    harness: Any,
) -> None:
    store = MemoryPaperStore()
    h = await harness(BINANCE_SOL, store=store)
    await h.feed(h.book(bids=[("100.00", "50")], asks=[("100.01", "50")]))
    await _long_one(h, "100.01")
    await h.feed(
        ticker_event(
            BINANCE_SOL,
            h.now + ms(10),
            mark="100",
            rate="0.0001",
            next_funding_time=T0 + timedelta(hours=8),
            interval_hours=8,  # the previous funding time, T0, came before the position
        )
    )
    await h.advance(6)
    assert "paper_funding_missed" not in h.alerts.kinds()


# --------------------------------------------------------------------------- review, round 2
# A position opened between two funding jobs, just before a funding time, on a market the job
# had not read yet (Phase 4 review, round 2).

FUNDING_AT_63 = T0 + timedelta(seconds=63)  # between the job's runs at 60 s and 65 s


async def _rate_for_63_then_a_long_at_61(h: PaperHarness) -> None:
    """The rate for the 63 s funding time in the ticker every 10 s, then the market's first
    position: a long of 1 at about 61 s, 2 s before that funding time."""
    for second in range(10, 61, 10):
        await h.feed(
            ticker_event(
                BINANCE_SOL,
                T0 + timedelta(seconds=second),
                mark="100",
                rate="0.0001",
                next_funding_time=FUNDING_AT_63,
                interval_hours=8,
            )
        )
    at = T0 + timedelta(seconds=61)
    await h.feed(h.book(bids=[("100.00", "50")], asks=[("100.01", "50")], at=at))
    await _long_one(h, "100.01")
    assert h.now < FUNDING_AT_63
    await h.advance(4)  # past the funding time; the venue's ticker still shows it
    await h.feed(
        ticker_event(
            BINANCE_SOL,
            T0 + timedelta(seconds=75),
            mark="100",
            rate="0.0001",
            next_funding_time=FUNDING_AT_63 + timedelta(hours=8),
            interval_hours=8,
        )
    )
    await h.advance(30)


async def test_a_long_opened_just_before_a_funding_time_on_a_followed_market_pays_it(
    harness: Any,
) -> None:
    h = await harness(BINANCE_SOL)  # the market is held, as a running grid holds it
    await _rate_for_63_then_a_long_at_61(h)
    records = list(h.store.funding.values())  # type: ignore[attr-defined]
    assert [(r.funding_time, r.position_size, r.payment, r.applied) for r in records] == [
        (FUNDING_AT_63, D("1"), D("-0.01"), True)
    ]
    view = h.broker.account_view(VenueId.BINANCE, "main")
    assert view.positions[0].funding_pnl == D("-0.01")
    assert "paper_funding_missed" not in h.alerts.kinds()


async def test_a_funding_time_that_passed_before_its_rate_was_read_is_alerted(
    harness: Any,
) -> None:
    h = await harness(BINANCE_SOL, hold=False)  # nothing followed the market before the order
    await _rate_for_63_then_a_long_at_61(h)
    alerts = [a for a in h.alerts.alerts if a[0] == "paper_funding_missed"]
    assert [(kind, severity, detail) for kind, severity, _title, detail in alerts] == [
        (
            "paper_funding_missed",
            "warning",
            "Paper Binance SOL-PERP: the funding at 2026-10-11 12:01 UTC was not charged to the "
            "paper balance (position 1 then): no funding rate for this market was read before "
            "that time. Live, this position would have paid or received it.",
        )
    ]  # once, though the ticker showed that funding time for 10 s
    assert h.store.funding == {}  # type: ignore[attr-defined]  # nothing is invented
    view = h.broker.account_view(VenueId.BINANCE, "main")
    assert view.positions[0].funding_pnl == D("0")


async def test_a_restart_just_after_a_funding_time_reports_it_missed(harness: Any) -> None:
    store = MemoryPaperStore()
    h = await harness(BINANCE_SOL, store=store)
    await h.feed(h.book(bids=[("100.00", "50")], asks=[("100.01", "50")]))
    await _long_one(h, "100.01")
    await h.close()  # stopped across the 13:00 funding time
    missed = T0 + timedelta(hours=1)
    again = await harness(BINANCE_SOL, store=store, start=missed + timedelta(seconds=2))
    # Back 2 s after it: the venue's ticker still shows that funding time for a moment.
    for offset_s, funding_time in ((0, missed), (8, missed + timedelta(hours=8))):
        await again.feed(
            ticker_event(
                BINANCE_SOL,
                again.now + timedelta(seconds=offset_s) + ms(10),
                mark="100",
                rate="0.0001",
                next_funding_time=funding_time,
                interval_hours=8,
            )
        )
        await again.advance(6)
    await again.advance(30)
    alerts = [a for a in again.alerts.alerts if a[0] == "paper_funding_missed"]
    assert len(alerts) == 1
    assert "the funding at 2026-10-11 13:00 UTC was not charged" in alerts[0][3]
    assert store.funding == {}
