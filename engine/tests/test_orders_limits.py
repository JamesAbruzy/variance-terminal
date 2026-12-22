"""Rate specifications, venue order caps and reconciliation intervals (Part 5 §5.8, D-119),
plus the order context (§5.7, D-104)."""

from __future__ import annotations

import asyncio
import contextvars
from datetime import UTC, datetime, timedelta

import pytest

from app.core.config import LighterAccountTier, Settings
from app.core.scheduler import VirtualScheduler
from app.domain.enums import VenueId
from app.orders.context import CURRENT_ORDER_CONTEXT, OrderContext, order_context
from app.orders.limits import (
    MIN_RECONCILE_INTERVAL_S,
    RateLimitSpec,
    min_reconcile_interval_s,
    rate_limit_spec,
    venue_order_caps,
)
from app.orders.types import OrderOwner, OrderPurpose, Priority, RequestKind

STANDARD = LighterAccountTier.STANDARD
PREMIUM = LighterAccountTier.PREMIUM


def _windows(spec: RateLimitSpec) -> dict[str, tuple[float, int, int, bool]]:
    return {
        w.name: (w.window_s, w.engine_limit, w.venue_limit, w.shared_with_market_data)
        for w in spec.windows
    }


def _costs(spec: RateLimitSpec) -> dict[str, dict[str, int]]:
    return {
        kind.value: {
            w.name: spec.cost(kind, w.name) for w in spec.windows if spec.cost(kind, w.name)
        }
        for kind in RequestKind
    }


def test_lighter_standard_spec() -> None:
    spec = rate_limit_spec(VenueId.LIGHTER, STANDARD)
    assert _windows(spec) == {
        "requests": (60.0, 30, 60, True),
        "single_cancels": (60.0, 40, 40, False),
    }
    costs = _costs(spec)
    for kind in RequestKind:
        assert costs[kind.value]["requests"] == 1  # every kind counts against the 60 a minute
    assert costs["cancel"] == {"requests": 1, "single_cancels": 1}


def test_lighter_premium_spec() -> None:
    spec = rate_limit_spec(VenueId.LIGHTER, PREMIUM)
    assert _windows(spec) == {
        "send_tx": (60.0, 2000, 4000, False),
        "single_cancels": (60.0, 40, 40, False),
        "rest_weight": (60.0, 12000, 24000, True),
    }
    assert _costs(spec) == {
        "place": {"send_tx": 1},
        "cancel": {"single_cancels": 1},
        "cancel_all": {"send_tx": 1},
        "read_open_orders": {"rest_weight": 100},
        "read_positions": {"rest_weight": 300},
        "read_balances": {"rest_weight": 300},
        "read_fills": {"rest_weight": 200},
        "lookup": {"rest_weight": 100},
    }


def test_hyperliquid_spec() -> None:
    spec = rate_limit_spec(VenueId.HYPERLIQUID, None)
    assert _windows(spec) == {"ip_weight": (60.0, 600, 1200, True)}
    assert {k: v["ip_weight"] for k, v in _costs(spec).items()} == {
        "place": 1,
        "cancel": 1,
        "cancel_all": 21,
        "read_open_orders": 20,
        "read_positions": 2,
        "read_balances": 2,
        "read_fills": 20,
        "lookup": 2,
    }
    # The tier only matters on Lighter.
    assert rate_limit_spec(VenueId.HYPERLIQUID, PREMIUM) == spec


def test_binance_spec() -> None:
    spec = rate_limit_spec(VenueId.BINANCE, None)
    assert _windows(spec) == {
        "orders_10s": (10.0, 50, 100, False),
        "orders_1m": (60.0, 600, 1200, False),
        "ip_weight": (60.0, 1200, 2400, True),
    }
    assert _costs(spec) == {
        "place": {"orders_10s": 1, "orders_1m": 1},
        "cancel": {"ip_weight": 1},
        "cancel_all": {"ip_weight": 41},
        "read_open_orders": {"ip_weight": 40},
        "read_positions": {"ip_weight": 5},
        "read_balances": {"ip_weight": 5},
        "read_fills": {"ip_weight": 5},
        "lookup": {"ip_weight": 1},
    }


@pytest.mark.parametrize("venue", [VenueId.OKX, VenueId.BYBIT, VenueId.RISEX, VenueId.VARIATIONAL])
def test_other_venues_have_no_spec(venue: VenueId) -> None:
    with pytest.raises(ValueError):
        rate_limit_spec(venue, None)


def test_lighter_needs_a_tier() -> None:
    with pytest.raises(ValueError):
        rate_limit_spec(VenueId.LIGHTER, None)


def test_specs_are_read_only() -> None:
    spec = rate_limit_spec(VenueId.BINANCE, None)
    with pytest.raises(TypeError):
        spec.costs[RequestKind.PLACE] = {}  # type: ignore[index]
    with pytest.raises(TypeError):
        spec.costs[RequestKind.PLACE]["orders_10s"] = 9  # type: ignore[index]


def test_venue_order_caps() -> None:
    standard = Settings(_env_file=None)
    premium = Settings(_env_file=None, lighter_account_tier="premium")
    caps = venue_order_caps(standard, VenueId.LIGHTER)
    assert (caps.per_market, caps.per_account) == (30, 250)
    caps = venue_order_caps(premium, VenueId.LIGHTER)
    assert (caps.per_market, caps.per_account) == (1000, 1500)
    caps = venue_order_caps(standard, VenueId.HYPERLIQUID)
    assert (caps.per_market, caps.per_account) == (None, 1000)
    caps = venue_order_caps(standard, VenueId.BINANCE)
    assert (caps.per_market, caps.per_account) == (200, None)
    caps = venue_order_caps(standard, VenueId.OKX)
    assert (caps.per_market, caps.per_account) == (None, None)


def test_min_reconcile_interval() -> None:
    assert MIN_RECONCILE_INTERVAL_S[(VenueId.LIGHTER, STANDARD)] == 60.0
    assert min_reconcile_interval_s(VenueId.LIGHTER, STANDARD) == 60.0
    assert min_reconcile_interval_s(VenueId.LIGHTER, PREMIUM) == 0.0
    assert min_reconcile_interval_s(VenueId.HYPERLIQUID, STANDARD) == 0.0
    assert min_reconcile_interval_s(VenueId.BINANCE, None) == 0.0


def test_priorities_order_urgent_first() -> None:
    assert Priority.URGENT < Priority.EXIT < Priority.ENTRY


# --------------------------------------------------------------------------- the order context

OWNER = OrderOwner(grid_id=3, purpose=OrderPurpose.BID, ladder_epoch=0, rung_index=2)


def test_order_context_sets_and_resets() -> None:
    assert CURRENT_ORDER_CONTEXT.get() is None
    with order_context(OWNER, 7):
        assert CURRENT_ORDER_CONTEXT.get() == OrderContext(owner=OWNER, call_id=7)
        other = OrderOwner(
            grid_id=4, purpose=OrderPurpose.TAKE_PROFIT, ladder_epoch=1, rung_index=0
        )
        with order_context(other, 8):
            assert CURRENT_ORDER_CONTEXT.get() == OrderContext(owner=other, call_id=8)
        assert CURRENT_ORDER_CONTEXT.get() == OrderContext(owner=OWNER, call_id=7)
    assert CURRENT_ORDER_CONTEXT.get() is None


def test_order_context_resets_after_an_exception() -> None:
    with pytest.raises(RuntimeError), order_context(OWNER, 1):
        raise RuntimeError("boom")
    assert CURRENT_ORDER_CONTEXT.get() is None


async def test_a_task_created_inside_keeps_the_context_and_timers_do_not() -> None:
    seen: list[OrderContext | None] = []

    async def adapter_call() -> None:
        await asyncio.sleep(0)
        seen.append(CURRENT_ORDER_CONTEXT.get())

    scheduler = VirtualScheduler(datetime(2026, 10, 11, tzinfo=UTC))
    with order_context(OWNER, 5):
        task = asyncio.create_task(adapter_call())
        # A timer scheduled from inside the call must NOT carry it (D-104).
        scheduler.call_at(
            scheduler.now() + timedelta(seconds=1), lambda: seen.append(CURRENT_ORDER_CONTEXT.get())
        )
    assert CURRENT_ORDER_CONTEXT.get() is None
    await task
    await scheduler.advance(1)
    assert seen == [OrderContext(owner=OWNER, call_id=5), None]
    # A plain copy of the context made inside still holds it: the call id is what limits it.
    with order_context(OWNER, 6):
        copied = contextvars.copy_context()
    assert copied.run(CURRENT_ORDER_CONTEXT.get) == OrderContext(owner=OWNER, call_id=6)
