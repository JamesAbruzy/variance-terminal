"""Binance's snapshot + diff procedure (``DepthSync``) against recorded streams.

The recorded diff streams start BEFORE their REST snapshot was taken and run on after it, so
they cross the snapshot's ``lastUpdateId`` exactly as in production. The ``synthetic/`` gap
files are the same streams with one event line removed: a real gap.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from market_fakes import fixture_text

from app.domain.enums import Side, VenueId
from app.venues.binance.book_sync import (
    FUTURES_RULES,
    SPOT_RULES,
    Action,
    ChainRules,
    DepthSync,
    Phase,
)
from app.venues.binance.parse import (
    DepthEvent,
    DepthSnapshot,
    parse_depth_event,
    parse_depth_snapshot,
)
from app.venues.common.jsonparse import loads
from app.venues.errors import BookOutOfSync

RECEIVED = datetime(2026, 10, 10, 14, 13, 20, tzinfo=UTC)
D = Decimal


def events(name: str, *, futures: bool) -> list[DepthEvent]:
    out = []
    for line in fixture_text("binance", name).splitlines():
        msg = loads(line)
        if "stream" in msg:
            out.append(parse_depth_event(msg["data"], RECEIVED, futures=futures))
    return out


def snapshot(product: str) -> DepthSnapshot:
    return parse_depth_snapshot(loads(fixture_text("binance", f"{product}_depth_SOLUSDC.json")))


def rules_for(product: str) -> ChainRules:
    return FUTURES_RULES if product == "futures" else SPOT_RULES


def run(product: str, stream: str | None = None) -> tuple[DepthSync, list[tuple[Action, int]]]:
    """Buffer every event, then apply the snapshot (the worst case: everything buffered)."""
    futures = product == "futures"
    sync = DepthSync(rules_for(product))
    outcomes = [
        sync.on_event(e)
        for e in events(stream or f"ws_{product}_depth_SOLUSDC.jsonl", futures=futures)
    ]
    assert outcomes[0].action == Action.FETCH_SNAPSHOT  # asked for once, at the first event
    assert {o.action for o in outcomes[1:]} == {Action.NONE}
    result = sync.on_snapshot(snapshot(product))
    return sync, [(result.action, result.event.final_id if result.event else 0)]


# The independent replay of the same recordings (plain dicts, Binance's rules) gives these.
EXPECTED = {
    "futures": {
        "last_u": 11782594460798,
        "bids": [("109.6900", "109.99"), ("109.6800", "437.54"), ("109.6700", "262.70")],
        "asks": [("109.7000", "160.75"), ("109.7100", "203.62"), ("109.7200", "205.71")],
        "sizes": (1004, 998),
    },
    "spot": {
        "last_u": 6916330000,
        "bids": [("109.74000000", "51.81600000"), ("109.73000000", "62.61900000")],
        "asks": [("109.75000000", "44.54000000"), ("109.76000000", "39.52700000")],
        "sizes": (1001, 999),
    },
}


@pytest.mark.parametrize("product", ["futures", "spot"])
def test_recorded_snapshot_plus_diffs_give_the_expected_book(product: str) -> None:
    sync, result = run(product)
    expected = EXPECTED[product]
    assert result == [(Action.PUBLISH, expected["last_u"])]
    assert sync.phase == Phase.LIVE
    top_bids = sync.book.top(Side.BUY, 3)
    top_asks = sync.book.top(Side.SELL, 3)
    for got, (price, size) in zip(top_bids, expected["bids"], strict=False):
        assert got == (D(price), D(size))
    for got, (price, size) in zip(top_asks, expected["asks"], strict=False):
        assert got == (D(price), D(size))
    assert (len(sync.book._bids), len(sync.book._asks)) == expected["sizes"]
    book = sync.book.build(
        venue=VenueId.BINANCE,
        symbol="SOL-USDC-PERP" if product == "futures" else "SOL/USDC",
        depth=50,
        ts=RECEIVED,
        received_at=RECEIVED,
        seq=expected["last_u"],
    )
    assert len(book.bids) == len(book.asks) == 50
    assert book.bids[0].price < book.asks[0].price


def test_futures_first_event_straddles_the_snapshot_and_older_ones_are_dropped() -> None:
    snap = snapshot("futures")
    evs = events("ws_futures_depth_SOLUSDC.jsonl", futures=True)
    straddling = [e for e in evs if e.first_id <= snap.last_update_id <= e.final_id]
    assert len(straddling) == 1 and straddling[0].final_id == snap.last_update_id  # u == L
    sync = DepthSync(FUTURES_RULES)
    sync.on_event(evs[0])
    sync.on_snapshot(snap)  # only the first event was buffered: it is older, so dropped
    assert sync.phase == Phase.AWAIT_FIRST
    index = evs.index(straddling[0])
    for event in evs[1:index]:
        assert sync.on_event(event).action == Action.NONE  # still older than the snapshot
    assert sync.on_event(evs[index]).action == Action.PUBLISH
    assert sync.on_event(evs[index + 1]).action == Action.PUBLISH  # pu chain holds


def test_spot_first_event_must_contain_last_update_id_plus_one() -> None:
    snap = snapshot("spot")
    evs = events("ws_spot_depth_SOLUSDC.jsonl", futures=False)
    sync = DepthSync(SPOT_RULES)
    sync.on_event(evs[0])
    assert sync.on_snapshot(snap).action == Action.NONE
    applied = [e for e in evs if sync.on_event(e).action == Action.PUBLISH]
    assert applied[0].first_id <= snap.last_update_id + 1 <= applied[0].final_id
    assert all(e.final_id > snap.last_update_id for e in applied)


@pytest.mark.parametrize("product", ["futures", "spot"])
def test_a_gap_in_the_recorded_stream_asks_for_a_resync(product: str) -> None:
    futures = product == "futures"
    evs = events(f"synthetic/ws_{product}_depth_gap.jsonl", futures=futures)
    sync = DepthSync(rules_for(product))
    sync.on_event(evs[0])
    sync.on_snapshot(snapshot(product))
    actions = [sync.on_event(e) for e in evs[1:]]
    resyncs = [o for o in actions if o.action == Action.RESYNC]
    assert len(resyncs) >= 1
    assert "gap in the diff stream" in resyncs[0].reason


def test_a_snapshot_older_than_the_stream_asks_for_a_resync() -> None:
    evs = events("ws_futures_depth_SOLUSDC.jsonl", futures=True)
    snap = snapshot("futures")
    late = [e for e in evs if e.first_id > snap.last_update_id]
    sync = DepthSync(FUTURES_RULES)
    sync.on_event(late[0])
    outcome = sync.on_snapshot(snap)
    assert outcome.action == Action.RESYNC and "older than the stream" in outcome.reason


def test_too_many_buffered_events_restart_the_sync() -> None:
    evs = events("ws_futures_depth_SOLUSDC.jsonl", futures=True)
    sync = DepthSync(FUTURES_RULES, max_buffer=3)
    assert [sync.on_event(e).action for e in evs[:3]] == [
        Action.FETCH_SNAPSHOT,
        Action.NONE,
        Action.NONE,
    ]
    assert sync.on_event(evs[3]).action == Action.RESYNC


def test_reset_pause_and_a_late_snapshot() -> None:
    evs = events("ws_futures_depth_SOLUSDC.jsonl", futures=True)
    sync = DepthSync(FUTURES_RULES)
    sync.on_event(evs[0])
    sync.pause()
    assert sync.on_event(evs[1]).action == Action.NONE  # paused: ignored
    assert sync.on_snapshot(snapshot("futures")).action == Action.NONE  # late: ignored
    assert len(sync.book) == 0
    sync.reset()
    assert sync.on_event(evs[1]).action == Action.FETCH_SNAPSHOT  # a fresh start


def test_a_crossed_snapshot_is_never_buildable() -> None:
    crossed = parse_depth_snapshot(
        loads(fixture_text("binance", "synthetic/futures_depth_crossed.json"))
    )
    evs = events("ws_futures_depth_SOLUSDC.jsonl", futures=True)
    sync = DepthSync(FUTURES_RULES)
    for event in evs:
        sync.on_event(event)
    assert sync.on_snapshot(crossed).action == Action.PUBLISH
    with pytest.raises(BookOutOfSync):  # the adapter resyncs instead of publishing
        sync.book.build(
            venue=VenueId.BINANCE,
            symbol="SOL-USDC-PERP",
            depth=50,
            ts=RECEIVED,
            received_at=RECEIVED,
            seq=1,
        )


def test_a_negative_size_in_an_event_asks_for_a_resync() -> None:
    evs = events("ws_futures_depth_SOLUSDC.jsonl", futures=True)
    sync, _ = run("futures")
    last = evs[-1]
    bad = DepthEvent(
        first_id=last.final_id + 1,
        final_id=last.final_id + 2,
        prev_final_id=last.final_id,
        event_time=RECEIVED,
        bids=((D("109.6900"), D("-1")),),
        asks=(),
        received_at=RECEIVED,
    )
    outcome = sync.on_event(bad)
    assert outcome.action == Action.RESYNC and "bad level" in outcome.reason
