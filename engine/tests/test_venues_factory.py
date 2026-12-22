"""The adapter factory, VenueAdapter health aggregation and the stream argument rule."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from helpers import VENUE_ORDER
from market_fakes import FakeMarketAdapter

from app.core.config import Settings
from app.domain.enums import AdapterStatus, Side, Timeframe, VenueId
from app.domain.models import OrderRequest
from app.venues.base import (
    MAIN_ACCOUNT,
    MSG_TRADING_NOT_ENABLED,
    AdapterStats,
    NotSupportedError,
    OrderRejectedLocally,
    PaperPermit,
    VenueAdapter,
    check_stream_args,
)
from app.venues.binance import BinanceAdapter
from app.venues.common.link import LinkHealth
from app.venues.common.transport import Transport
from app.venues.factory import ADAPTER_CLASSES, build_adapters
from app.venues.hyperliquid import HyperliquidAdapter
from app.venues.lighter import LighterAdapter
from app.venues.registry import get_venue
from app.venues.stubs import BybitStub, OkxStub, RisexStub, VariationalStub

T0 = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)


def settings() -> Settings:
    return Settings(_env_file=None)


def test_adapter_classes() -> None:
    assert dict(ADAPTER_CLASSES) == {
        VenueId.HYPERLIQUID: HyperliquidAdapter,
        VenueId.LIGHTER: LighterAdapter,
        VenueId.VARIATIONAL: VariationalStub,
        VenueId.RISEX: RisexStub,
        VenueId.BINANCE: BinanceAdapter,
        VenueId.OKX: OkxStub,
        VenueId.BYBIT: BybitStub,
    }
    with pytest.raises(TypeError):
        ADAPTER_CLASSES[VenueId.OKX] = OkxStub  # type: ignore[index]


def test_build_adapters_seven_in_registry_order_without_io() -> None:
    # conftest blocks DNS and connections: building must not need either.
    transport = Transport()
    adapters = build_adapters(settings(), transport=transport)
    assert list(adapters) == [(VenueId(venue), MAIN_ACCOUNT) for venue in VENUE_ORDER]
    for (venue, account), adapter in adapters.items():
        assert type(adapter) is ADAPTER_CLASSES[venue]
        assert adapter.venue_id == venue
        assert adapter.account == account == MAIN_ACCOUNT
        assert adapter._trading_permit is None  # real adapters get no permit until Phase 5
        assert adapter.transport is transport
        assert adapter.health().connected is False


ORDER = OrderRequest(
    client_id="1",
    venue=VenueId.HYPERLIQUID,
    account="main",
    symbol="SOL-PERP",
    side=Side.BUY,
    price=Decimal("100"),
    size=Decimal("1"),
)


@pytest.mark.parametrize("venue", list(VenueId))
async def test_every_built_adapter_refuses_orders_without_io(venue: VenueId) -> None:
    adapter = build_adapters(settings())[(venue, MAIN_ACCOUNT)]
    order = ORDER.evolve(venue=venue)
    if get_venue(venue).has_trading_api:
        with pytest.raises(OrderRejectedLocally) as exc:
            await adapter.place_order(order)
        assert exc.value.errors == [MSG_TRADING_NOT_ENABLED]
    else:
        with pytest.raises(NotSupportedError):
            await adapter.place_order(order)


@pytest.mark.parametrize("venue", list(VenueId))
def test_no_real_adapter_takes_a_paper_permit(venue: VenueId) -> None:
    # D-104: only app.paper adapters are simulated; every class the factory builds refuses a
    # paper permit at construction, and has no automatic "absent" grace (Phase 5 sets it).
    cls = ADAPTER_CLASSES[venue]
    assert cls.simulated is False
    assert cls.absent_grace_s is None
    with pytest.raises(TypeError, match="a paper permit can only be given to a paper adapter"):
        cls(settings(), MAIN_ACCOUNT, trading_permit=PaperPermit(lambda: True))


def test_a_read_only_adapter_can_be_built_by_a_factory() -> None:
    fake = FakeMarketAdapter.for_venue(VenueId.LIGHTER)(settings())
    assert fake.status == AdapterStatus.READ_ONLY
    assert fake.venue_id == VenueId.LIGHTER
    assert isinstance(fake, VenueAdapter)


# --------------------------------------------------------------------------- health


def _adapter() -> VenueAdapter:
    return FakeMarketAdapter.for_venue(VenueId.BINANCE)(settings())


def test_health_without_links_keeps_the_phase1_behaviour() -> None:
    adapter = _adapter()
    adapter.mark_heard(T0, 12.4)
    health = adapter.health()
    assert (health.connected, health.latency_ms, health.last_heard_at) == (False, 12, T0)
    assert adapter.link_health() == []


def test_health_aggregates_the_links() -> None:
    adapter = _adapter()
    public = LinkHealth("futures-public", connected=True, last_heard_at=T0, latency_ms=41)
    market = LinkHealth(
        "futures-market", connected=True, last_heard_at=T0 - timedelta(seconds=3), latency_ms=None
    )
    spot = LinkHealth(
        "spot", connected=True, last_heard_at=T0 + timedelta(seconds=1), latency_ms=97
    )
    for link in (public, market, spot):
        adapter.register_link(link)
    health = adapter.health()
    assert health.connected is True
    assert health.last_heard_at == T0 - timedelta(seconds=3)  # the OLDEST link
    assert health.latency_ms == 97  # the HIGHEST known latency
    spot.connected = False  # one dead socket must not hide behind two healthy ones
    assert adapter.health().connected is False
    market.last_heard_at = None
    assert adapter.health().last_heard_at is None  # a link never heard: no "last heard"
    assert [link.name for link in adapter.link_health()] == [
        "futures-public",
        "futures-market",
        "spot",
    ]


def test_link_health_returns_copies_and_reregistering_replaces() -> None:
    adapter = _adapter()
    link = LinkHealth("ws", connected=True)
    adapter.register_link(link)
    adapter.link_health()[0].connected = False
    assert adapter.health().connected is True  # a copy was changed, not the live record
    adapter.register_link(LinkHealth("ws", connected=False))
    assert len(adapter.link_health()) == 1
    assert adapter.health().connected is False


def test_no_latency_known() -> None:
    adapter = _adapter()
    adapter.register_link(LinkHealth("ws", connected=True, last_heard_at=T0))
    assert adapter.health().latency_ms is None


def test_stats_are_live_counters() -> None:
    adapter = _adapter()
    assert adapter.stats == AdapterStats()
    adapter.stats.parse_errors += 2
    adapter.stats.resyncs["SOL-PERP"] = 1
    assert adapter.stats.parse_errors == 2
    assert adapter.stats.resyncs == {"SOL-PERP": 1}


def test_ticker_poll_interval_default() -> None:
    assert VenueAdapter.ticker_poll_interval_s == 15.0


def test_book_freshness_override_only_for_hyperliquid() -> None:
    # D-067: None = the hub's 5 s default. Only Hyperliquid's slow 20-level feed overrides it.
    assert VenueAdapter.book_fresh_s is None
    assert HyperliquidAdapter.book_fresh_s == 12.0
    assert LighterAdapter.book_fresh_s is None
    assert BinanceAdapter.book_fresh_s is None


# --------------------------------------------------------------------------- stream arguments


def test_check_stream_args() -> None:
    check_stream_args("book", None)
    check_stream_args("trades", None)
    check_stream_args("candles", Timeframe.M1)
    with pytest.raises(ValueError, match="needs the timeframe"):
        check_stream_args("candles", None)
    with pytest.raises(ValueError, match="only allowed for candles"):
        check_stream_args("book", Timeframe.M1)
    with pytest.raises(ValueError, match="unknown channel"):
        check_stream_args("ticker", None)


async def test_the_fake_adapter_follows_the_unsubscribe_rule() -> None:
    adapter = _adapter()
    with pytest.raises(ValueError):
        await adapter.unsubscribe("SOL-PERP", "candles")
    with pytest.raises(ValueError):
        await adapter.unsubscribe("SOL-PERP", "book", timeframe=Timeframe.M1)
