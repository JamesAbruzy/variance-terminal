"""Venue registry, the stub adapters (venues whose adapter does not exist yet) and the
base-class order gate. The factory that picks real adapters or stubs: test_venues_factory.py."""

from __future__ import annotations

import asyncio
import inspect
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from helpers import START_TIME, VENUE_ORDER
from pydantic import ValidationError

from app.core.config import Settings
from app.domain.enums import MarketType, OrderState, OrderType, Side, Timeframe, VenueId
from app.domain.models import MarketMeta, Order, OrderRequest
from app.domain.order_state import can_transition
from app.venues.base import (
    GATED_METHODS,
    MAIN_ACCOUNT,
    MSG_PAPER_PERMIT_ON_REAL_ADAPTER,
    MSG_PERMIT_UNCLEAR,
    MSG_TRADING_NOT_ENABLED,
    AmendOutcomeUnknown,
    CancelOutcomeUnknown,
    NotSupportedError,
    OrderNotOpen,
    OrderRejectedLocally,
    PaperPermit,
    TradingPermit,
    VenueAdapter,
    main_account_adapters,
)
from app.venues.errors import UnknownSymbolError
from app.venues.registry import VENUES, get_venue, keys_configured
from app.venues.stubs import STUB_CLASSES, TRADING_METHODS, StubAdapter


async def _noop_handler(_message: Any) -> None:
    return None


ORDER = OrderRequest(
    client_id="1",
    venue=VenueId.LIGHTER,
    account="main",
    symbol="SOL-PERP",
    side=Side.BUY,
    price=Decimal("110.30"),
    size=Decimal("0.100"),
    post_only=True,
)

# Lighter SOL-PERP: tick 0.01, lot 0.001, minimum 0.01 SOL and $10.
META = MarketMeta(
    venue=VenueId.LIGHTER,
    symbol="SOL-PERP",
    market_type=MarketType.PERP,
    base="SOL",
    quote="USDC",
    tick_size=Decimal("0.01"),
    lot_size=Decimal("0.001"),
    min_size=Decimal("0.01"),
    min_notional=Decimal("10"),
    maker_fee=Decimal("0"),
    taker_fee=Decimal("0.0002"),
)

# ORDER after the venue accepted it and 0.040 filled.
LIVE_ORDER = Order(
    client_id="1",
    venue=VenueId.LIGHTER,
    account="main",
    symbol="SOL-PERP",
    side=Side.BUY,
    order_type=OrderType.LIMIT,
    time_in_force=ORDER.time_in_force,
    price=Decimal("110.30"),
    size=Decimal("0.100"),
    filled_size=Decimal("0.040"),
    state=OrderState.PARTIALLY_FILLED,
    post_only=True,
    reduce_only=False,
    venue_order_id="777",
    created_at=START_TIME,
    updated_at=START_TIME,
)

# Arguments for every abstract method. The test below checks this covers all of them.
CALLS: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = {
    "connect": ((), {}),
    "subscribe_book": (("SOL-PERP", 50, _noop_handler), {}),
    "subscribe_trades": (("SOL-PERP", _noop_handler), {}),
    "subscribe_candles": (("SOL-PERP", Timeframe.M15, _noop_handler), {}),
    "unsubscribe": (("SOL-PERP", "book"), {}),
    "get_candles": (("SOL-PERP", Timeframe.H1), {"limit": 10}),
    "get_funding": (("SOL-PERP",), {}),
    "get_tickers": ((), {}),
    "_submit_order": ((ORDER, META), {}),
    "cancel_order": (("SOL-PERP",), {"client_id": "1"}),
    "cancel_all": ((), {}),
    "_submit_amend": ((LIVE_ORDER,), {"price": Decimal("110.20"), "size": None, "meta": META}),
    "get_balances": ((), {}),
    "get_positions": ((), {}),
    "get_open_orders": ((), {}),
    "get_fills": ((), {}),
    "get_order": (("SOL-PERP",), {"client_id": "1"}),
    "subscribe_account": ((_noop_handler, _noop_handler), {}),
    "unsubscribe_account": ((), {}),
    "get_markets": ((), {}),
    "get_market_meta": (("SOL-PERP",), {}),
    "get_rate_limit_budget": ((), {}),
    "to_venue_symbol": (("SOL-PERP",), {}),
    "from_venue_symbol": (("SOL", MarketType.PERP), {}),
}


def settings() -> Settings:
    return Settings(_env_file=None)


def stubs() -> dict[VenueId, StubAdapter]:
    """One stub per venue, for its main account (the network is blocked by conftest)."""
    return {venue: STUB_CLASSES[venue](settings()) for venue in VenueId}


def test_registry_order_and_fields() -> None:
    assert [spec.id.value for spec in VENUES] == VENUE_ORDER
    lighter = get_venue(VenueId.LIGHTER)
    assert lighter.name == "Lighter"
    assert lighter.docs_path == "docs/venues/lighter.md"
    assert lighter.keys_required is True
    variational = get_venue(VenueId.VARIATIONAL)
    assert variational.keys_required is False
    assert variational.key_env_vars == ()


def test_every_key_env_var_is_a_secret_setting() -> None:
    fields = Settings.model_fields
    for spec in VENUES:
        for env_name in spec.key_env_vars:
            assert env_name.lower() in fields, env_name


def test_keys_configured_needs_every_variable() -> None:
    lighter = get_venue(VenueId.LIGHTER)
    assert keys_configured(lighter, settings()) is False
    partial = Settings(_env_file=None, lighter_account_index="1", lighter_api_key_index="2")
    assert keys_configured(lighter, partial) is False
    blank = Settings(
        _env_file=None,
        lighter_account_index="1",
        lighter_api_key_index="2",
        lighter_api_private_key="   ",
    )
    assert keys_configured(lighter, blank) is False
    full = Settings(
        _env_file=None,
        lighter_account_index="1",
        lighter_api_key_index="2",
        lighter_api_private_key="k",
    )
    assert keys_configured(lighter, full) is True


def test_variational_never_has_keys_configured() -> None:
    everything = Settings(
        _env_file=None, **{name.lower(): "x" for spec in VENUES for name in spec.key_env_vars}
    )
    assert keys_configured(get_venue(VenueId.VARIATIONAL), everything) is False
    for spec in VENUES:
        if spec.keys_required:
            assert keys_configured(spec, everything) is True


def test_one_stub_class_per_venue_in_registry_order() -> None:
    assert list(STUB_CLASSES) == [VenueId(venue) for venue in VENUE_ORDER]
    for venue_id, adapter in stubs().items():
        assert isinstance(adapter, StubAdapter)
        assert isinstance(adapter, VenueAdapter)
        assert adapter.venue_id == venue_id
        assert adapter.account == MAIN_ACCOUNT


def test_stubs_accept_and_ignore_a_transport() -> None:
    from app.venues.common.transport import Transport

    transport = Transport()
    adapter = STUB_CLASSES[VenueId.OKX](settings(), transport=transport)
    assert adapter.transport is transport
    assert adapter.health().connected is False


def test_account_is_fixed_per_instance() -> None:
    # No select_account(): switching accounts on a shared adapter would let two concurrent
    # grids send orders to each other's sub-account (DECISIONS D-025).
    assert "select_account" not in VenueAdapter.__abstractmethods__
    assert not hasattr(VenueAdapter, "select_account")
    adapter = STUB_CLASSES[VenueId.HYPERLIQUID](settings(), "grid1")
    assert adapter.account == "grid1"
    with pytest.raises(AttributeError):
        adapter.account = "grid2"  # type: ignore[misc]
    assert STUB_CLASSES[VenueId.OKX](settings()).account == "main"  # the default
    with pytest.raises(ValueError):
        STUB_CLASSES[VenueId.OKX](settings(), "")


@pytest.mark.parametrize("account", [" ", "\n", "main ", "Main", "MAIN", "-x", "a" * 33, None])
def test_bad_account_labels_are_refused(account: Any) -> None:
    # The same rule as the models' account field: an adapter for "main " would never match
    # its own orders and fills, which say "main".
    with pytest.raises(ValueError, match="not a valid label"):
        STUB_CLASSES[VenueId.OKX](settings(), account)


@pytest.mark.parametrize("account", ["main", "grid-sol", "grid1", "a"])
def test_good_account_labels_are_kept(account: str) -> None:
    assert STUB_CLASSES[VenueId.OKX](settings(), account).account == account


def test_main_account_adapters_is_one_per_venue() -> None:
    adapters: dict[Any, VenueAdapter] = {
        (venue, MAIN_ACCOUNT): adapter for venue, adapter in stubs().items()
    }
    extra = STUB_CLASSES[VenueId.LIGHTER](settings(), "grid1")
    adapters[(VenueId.LIGHTER, "grid1")] = extra
    venue_level = main_account_adapters(adapters)
    assert [adapter.venue_id.value for adapter in venue_level] == VENUE_ORDER
    assert extra not in venue_level


def test_calls_cover_every_abstract_method() -> None:
    assert set(CALLS) == set(VenueAdapter.__abstractmethods__)
    # The gated public methods are concrete: adapters implement _submit_* instead.
    assert not set(GATED_METHODS) & VenueAdapter.__abstractmethods__


# The stubs name the public method in their messages, not the private _submit_* one.
PUBLIC_NAME = {"_submit_order": "place_order", "_submit_amend": "amend_order"}


def _call(adapter: VenueAdapter, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    result = getattr(adapter, name)(*args, **kwargs)
    if inspect.isawaitable(result):
        asyncio.run(result)  # type: ignore[arg-type]


@pytest.mark.parametrize("venue_id", list(VenueId))
def test_every_abstract_method_raises_not_implemented(venue_id: VenueId, no_network: None) -> None:
    adapter = STUB_CLASSES[venue_id](settings())
    spec = get_venue(venue_id)
    for name, (args, kwargs) in CALLS.items():
        label = PUBLIC_NAME.get(name, name)
        with pytest.raises(NotImplementedError) as exc:
            _call(adapter, name, args, kwargs)
        message = str(exc.value)
        if not spec.has_trading_api and label in TRADING_METHODS:
            # Never coming, so "not supported" rather than "not implemented yet".
            assert isinstance(exc.value, NotSupportedError)
            assert message == (
                f"{spec.name}: {label} is not supported "
                f"(no public trading API, see {spec.docs_path})."
            )
            continue
        assert not isinstance(exc.value, NotSupportedError)
        assert message.startswith(f"{spec.name}: {label} is not implemented yet")
        assert f"market data arrives in Phase {spec.market_data_phase}" in message
        if spec.has_trading_api:
            assert f"trading in Phase {spec.trading_phase}" in message
        else:
            assert "no public trading API" in message
            assert "None" not in message


def test_only_variational_has_no_trading_api() -> None:
    # docs/venues/variational.md: no public trading API; revisit when one is published.
    without = [spec.id for spec in VENUES if not spec.has_trading_api]
    assert without == [VenueId.VARIATIONAL]
    assert get_venue(VenueId.VARIATIONAL).trading_phase is None
    for adapter in stubs().values():
        assert adapter.has_trading_api is get_venue(adapter.venue_id).has_trading_api


def test_trading_methods_are_real_method_names() -> None:
    assert set(GATED_METHODS) <= TRADING_METHODS
    for name in TRADING_METHODS:
        assert callable(getattr(VenueAdapter, name)), name


@pytest.mark.parametrize("venue_id", list(VenueId))
def test_public_place_and_amend_on_stubs_send_nothing(venue_id: VenueId, no_network: None) -> None:
    adapter = STUB_CLASSES[venue_id](settings())
    spec = get_venue(venue_id)
    order = ORDER.model_copy() if venue_id == VenueId.LIGHTER else ORDER.evolve(venue=venue_id)
    if spec.has_trading_api:
        # No arm switch before Phase 4, so no stub has a trading permit: refused
        # before the metadata is even read (a stub's get_market_meta would raise
        # NotImplementedError instead).
        with pytest.raises(OrderRejectedLocally) as refused:
            asyncio.run(adapter.place_order(order))
        assert refused.value.errors == [MSG_TRADING_NOT_ENABLED]
    else:
        with pytest.raises(NotSupportedError, match="place_order is not supported"):
            asyncio.run(adapter.place_order(order))
    live = LIVE_ORDER.evolve(venue=venue_id)
    with pytest.raises(NotSupportedError) as amend_exc:
        asyncio.run(adapter.amend_order(live, price=Decimal("110.20")))
    if spec.has_trading_api:
        assert "supports_amend is False" in str(amend_exc.value)
    else:
        assert "no public trading API" in str(amend_exc.value)


def test_error_types() -> None:
    # Code that catches "not available" catches both; the kill switch can tell them apart.
    assert issubclass(NotSupportedError, NotImplementedError)
    # A local refusal is a ValueError: nothing was sent.
    refused = OrderRejectedLocally(["a", "b"])
    assert isinstance(refused, ValueError)
    assert refused.errors == ["a", "b"]
    assert str(refused) == "a; b"


# --------------------------------------------------------------------------- the order gate
# Spec safety rule 8 must not depend on each adapter remembering to call validate_order: the
# base place_order / amend_order run the account check and the gate before _submit_*.


def _allow() -> bool:
    """A trading permit that always allows (the engine's checks ARMED and the mode)."""
    return True


class GateProbe(StubAdapter):
    """A Lighter adapter with metadata that records what would have been sent.

    Built with an always-allow trading permit unless told otherwise, so the order-gate tests
    reach validate_order; the permit tests pass their own (or ``use_default_permit=True`` for
    the engine's default: no permit at all).
    """

    venue_id = VenueId.LIGHTER
    supports_amend = True

    def __init__(
        self,
        settings: Settings,
        account: str = MAIN_ACCOUNT,
        *,
        trading_permit: TradingPermit = _allow,
        use_default_permit: bool = False,
    ) -> None:
        super().__init__(
            settings, account, trading_permit=None if use_default_permit else trading_permit
        )
        self.meta_requests: list[str] = []
        self.submitted: list[OrderRequest] = []
        self.amended: list[tuple[Order, Decimal | None, Decimal | None]] = []

    async def get_market_meta(self, symbol: str) -> MarketMeta:
        self.meta_requests.append(symbol)
        return META

    async def _submit_order(self, request: OrderRequest, meta: MarketMeta) -> Order:
        self.submitted.append(request)
        return LIVE_ORDER.evolve(filled_size=Decimal("0"), state=OrderState.PENDING)

    async def _submit_amend(
        self, order: Order, *, price: Decimal | None, size: Decimal | None, meta: MarketMeta
    ) -> Order:
        self.amended.append((order, price, size))
        return order


def _probe(account: str = MAIN_ACCOUNT) -> GateProbe:
    return GateProbe(settings(), account)


async def test_a_valid_order_reaches_submit() -> None:
    probe = _probe()
    result = await probe.place_order(ORDER)
    assert probe.submitted == [ORDER]
    assert probe.meta_requests == ["SOL-PERP"]
    assert result.state == OrderState.PENDING


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"price": Decimal("110.305")}, "not a multiple of the tick size 0.01"),
        ({"size": Decimal("0.0015")}, "not a multiple of the lot size 0.001"),
        ({"price": Decimal("50.00")}, "below the minimum notional 10"),
        ({"symbol": "BTC-PERP"}, "market metadata is for SOL-PERP"),
    ],
)
async def test_an_invalid_order_never_reaches_submit(changes: dict[str, Any], message: str) -> None:
    probe = _probe()
    with pytest.raises(OrderRejectedLocally) as exc:
        await probe.place_order(ORDER.evolve(**changes))
    assert any(message in error for error in exc.value.errors)
    assert probe.submitted == []


@pytest.mark.parametrize("client_id", [None, "0", "abc", str(2**48)], ids=repr)
async def test_an_order_without_a_usable_client_id_never_reaches_submit(
    client_id: object,
) -> None:
    # model_construct skips the field check; the gate re-checks it (D-041), so an order that
    # could never be found again after an unknown outcome is not sent.
    probe = _probe()
    bad = OrderRequest.model_construct(**{**dict(ORDER), "client_id": client_id})
    with pytest.raises(OrderRejectedLocally, match="Client ID must be a whole number"):
        await probe.place_order(bad)
    assert probe.submitted == []


@pytest.mark.parametrize(
    "changes", [{"account": "grid1"}, {"venue": VenueId.BINANCE}], ids=["account", "venue"]
)
async def test_another_accounts_order_is_refused_before_anything_else(
    changes: dict[str, Any],
) -> None:
    probe = _probe()
    with pytest.raises(OrderRejectedLocally, match="but this adapter is lighter account 'main'"):
        await probe.place_order(ORDER.evolve(**changes))
    assert probe.submitted == []
    assert probe.meta_requests == []  # refused before even reading the metadata


async def test_a_valid_amend_reaches_submit() -> None:
    probe = _probe()
    await probe.amend_order(LIVE_ORDER, price=Decimal("110.20"))
    await probe.amend_order(LIVE_ORDER, size=Decimal("0.150"))
    assert probe.amended == [
        (LIVE_ORDER, Decimal("110.20"), None),
        (LIVE_ORDER, None, Decimal("0.150")),
    ]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"price": Decimal("110.305")}, "not a multiple of the tick size 0.01"),
        ({"price": Decimal("50.00")}, "below the minimum notional 10"),
        ({"size": Decimal("0.040")}, "must be greater than the 0.04 already filled"),
        ({}, "Nothing to amend"),
    ],
)
async def test_an_invalid_amend_never_reaches_submit(kwargs: dict[str, Any], message: str) -> None:
    probe = _probe()
    with pytest.raises(OrderRejectedLocally) as exc:
        await probe.amend_order(LIVE_ORDER, **kwargs)
    assert any(message in error for error in exc.value.errors)
    assert probe.amended == []


async def test_amending_another_accounts_order_is_refused() -> None:
    probe = _probe("grid1")
    with pytest.raises(OrderRejectedLocally, match="account 'grid1'"):
        await probe.amend_order(LIVE_ORDER, price=Decimal("110.20"))
    assert probe.amended == []
    assert probe.meta_requests == []


async def test_amend_without_support_is_refused() -> None:
    class NoAmend(GateProbe):
        supports_amend = False

    probe = NoAmend(settings())
    with pytest.raises(NotSupportedError, match="cancel and re-place"):
        await probe.amend_order(LIVE_ORDER, price=Decimal("110.20"))
    assert probe.amended == []


async def test_a_venue_without_trading_api_sends_nothing() -> None:
    class VariationalProbe(GateProbe):
        venue_id = VenueId.VARIATIONAL

    probe = VariationalProbe(settings())
    with pytest.raises(NotSupportedError, match="no public trading API"):
        await probe.place_order(ORDER.evolve(venue=VenueId.VARIATIONAL))
    with pytest.raises(NotSupportedError, match="no public trading API"):
        await probe.amend_order(LIVE_ORDER.evolve(venue=VenueId.VARIATIONAL), price=Decimal("1"))
    assert (probe.submitted, probe.amended, probe.meta_requests) == ([], [], [])


@pytest.mark.parametrize("method", GATED_METHODS)
def test_overriding_a_gated_method_is_refused(method: str) -> None:
    async def bypass(self: Any, *args: Any, **kwargs: Any) -> None:
        return None

    with pytest.raises(TypeError, match=f"must not override {method}"):
        type("Bypass", (GateProbe,), {method: bypass})


@pytest.mark.parametrize("method", GATED_METHODS)
def test_a_mixin_supplying_a_gated_method_is_refused(method: str) -> None:
    # The natural Phase 6 design: one ccxt helper class shared by Binance, OKX and Bybit,
    # listed before the adapter base. The subclass's own namespace has no place_order, but
    # the MRO would pick the helper's and skip the gate, so __init_subclass__ asks the MRO.
    async def bypass(self: Any, *args: Any, **kwargs: Any) -> str:
        return "SENT WITHOUT GATE"

    mixin = type("CcxtTrading", (), {method: bypass})  # a plain class, not a VenueAdapter
    with pytest.raises(TypeError, match=rf"must not override {method} \(from CcxtTrading\)"):
        type("SneakyLighter", (mixin, GateProbe), {})


def test_a_mixin_after_the_adapter_base_cannot_shadow_the_gate() -> None:
    # Listed AFTER the base, the helper's place_order is never the one used: allowed.
    async def bypass(self: Any, *args: Any, **kwargs: Any) -> str:
        return "SENT WITHOUT GATE"

    mixin = type("LateHelper", (), {"place_order": bypass})
    late = type("LateLighter", (GateProbe, mixin), {})
    assert late.place_order is VenueAdapter.place_order


# --------------------------------------------------------------------------- the trading permit
# Spec safety rules 1 and 4: an order leaves only when the engine says so (ARMED, and allowed
# in this TRADING_MODE). The adapter asks a permit given by the engine; without one (Phase 1)
# it refuses, before reading metadata and again right before sending.


async def test_without_a_permit_nothing_is_sent_or_even_looked_up() -> None:
    probe = GateProbe(settings(), use_default_permit=True)
    with pytest.raises(OrderRejectedLocally) as exc:
        await probe.place_order(ORDER)
    assert exc.value.errors == [MSG_TRADING_NOT_ENABLED]
    with pytest.raises(OrderRejectedLocally) as amend_exc:
        await probe.amend_order(LIVE_ORDER, price=Decimal("110.20"))
    assert amend_exc.value.errors == [MSG_TRADING_NOT_ENABLED]
    assert (probe.submitted, probe.amended, probe.meta_requests) == ([], [], [])


async def test_a_refusing_permit_gives_its_reason() -> None:
    probe = GateProbe(settings(), trading_permit=lambda: "Engine is DISARMED.")
    with pytest.raises(OrderRejectedLocally) as exc:
        await probe.place_order(ORDER)
    assert exc.value.errors == ["Engine is DISARMED."]
    assert (probe.submitted, probe.meta_requests) == ([], [])


@pytest.mark.parametrize("verdict", [None, False, 1, "", "   ", "True"], ids=repr)
async def test_an_unclear_permit_refuses(verdict: object) -> None:
    # Only exactly True allows. None is what a check that forgot to "return" gives; a
    # non-blank string is a refusal reason, so only blank ones are "unclear".
    probe = GateProbe(settings(), trading_permit=lambda: verdict)  # type: ignore[arg-type,return-value]
    with pytest.raises(OrderRejectedLocally) as exc:
        await probe.place_order(ORDER)
    expected = verdict if isinstance(verdict, str) and verdict.strip() else MSG_PERMIT_UNCLEAR
    assert exc.value.errors == [expected]
    assert probe.submitted == []


async def test_a_permit_that_raises_sends_nothing() -> None:
    def broken() -> bool:
        raise RuntimeError("engine state unavailable")

    probe = GateProbe(settings(), trading_permit=broken)
    with pytest.raises(RuntimeError):
        await probe.place_order(ORDER)
    assert (probe.submitted, probe.meta_requests) == ([], [])


def test_a_permit_must_be_callable() -> None:
    with pytest.raises(TypeError, match="trading_permit"):
        STUB_CLASSES[VenueId.LIGHTER](settings(), trading_permit=True)  # type: ignore[arg-type]


class DisarmedWhileLookingUp(GateProbe):
    """The kill switch is pressed while get_market_meta is waiting for the venue."""

    def __init__(self, settings: Settings) -> None:
        self.armed = True
        super().__init__(settings, trading_permit=self._permit)

    def _permit(self) -> bool | str:
        return True if self.armed else "Engine is DISARMED."

    async def get_market_meta(self, symbol: str) -> MarketMeta:
        meta = await super().get_market_meta(symbol)
        self.armed = False  # disarmed during the await
        return meta


async def test_disarming_during_the_metadata_lookup_stops_the_order() -> None:
    probe = DisarmedWhileLookingUp(settings())
    with pytest.raises(OrderRejectedLocally, match="DISARMED"):
        await probe.place_order(ORDER)
    assert probe.meta_requests == ["SOL-PERP"]  # the first check passed ...
    assert probe.submitted == []  # ... but the second, right before sending, did not
    probe.armed = True
    with pytest.raises(OrderRejectedLocally, match="DISARMED"):
        await probe.amend_order(LIVE_ORDER, price=Decimal("110.20"))
    assert probe.amended == []


async def test_cancels_are_not_gated_by_the_permit() -> None:
    # The kill switch must be able to cancel while disarmed: with no permit, cancel_order
    # and cancel_all still reach the adapter (here the stub's "not implemented yet").
    probe = GateProbe(settings(), use_default_permit=True)
    with pytest.raises(NotImplementedError, match="cancel_order is not implemented yet"):
        await probe.cancel_order("SOL-PERP", client_id="1")
    with pytest.raises(NotImplementedError, match="cancel_all is not implemented yet"):
        await probe.cancel_all()


# --------------------------------------------------------------------------- amend: unknown outcome


def test_an_amended_order_cannot_go_back_to_pending() -> None:
    # Why an unclear amend RAISES AmendOutcomeUnknown instead of returning state=pending:
    # the state machine has no way back to pending, and a partially filled order cannot be
    # pending at all (the model refuses it).
    assert not can_transition(OrderState.RESTING, OrderState.PENDING)
    assert not can_transition(OrderState.PARTIALLY_FILLED, OrderState.PENDING)
    assert LIVE_ORDER.state == OrderState.PARTIALLY_FILLED
    with pytest.raises(ValidationError, match="a pending order cannot have a filled_size"):
        LIVE_ORDER.evolve(state=OrderState.PENDING)


async def test_amend_outcome_unknown_reaches_the_caller_with_the_original_order() -> None:
    class TimesOut(GateProbe):
        async def _submit_amend(
            self, order: Order, *, price: Decimal | None, size: Decimal | None, meta: MarketMeta
        ) -> Order:
            raise AmendOutcomeUnknown(order, "timeout after 5 s")

    probe = TimesOut(settings())
    with pytest.raises(AmendOutcomeUnknown) as exc:
        await probe.amend_order(LIVE_ORDER, price=Decimal("110.20"))
    assert exc.value.order is LIVE_ORDER  # as it was BEFORE the amend, still partially filled
    assert str(exc.value) == (
        "The outcome of the amend of lighter SOL-PERP order 1 is unknown: timeout after 5 s"
    )
    # Not a local refusal: something may have reached the venue.
    assert not isinstance(exc.value, OrderRejectedLocally)
    no_detail = AmendOutcomeUnknown(LIVE_ORDER.evolve(client_id=None))
    assert str(no_detail) == "The outcome of the amend of lighter SOL-PERP order 777 is unknown"


@pytest.mark.parametrize("venue_id", list(VenueId))
def test_health_reports_disconnected_and_close_is_noop(venue_id: VenueId) -> None:
    adapter = STUB_CLASSES[venue_id](settings())
    health = adapter.health()
    assert health.id == venue_id
    assert health.connected is False
    assert health.latency_ms is None
    assert health.last_heard_at is None
    asyncio.run(adapter.close())  # must not raise


def test_mark_heard_updates_health() -> None:
    adapter = STUB_CLASSES[VenueId.BINANCE](settings())
    at: datetime = START_TIME
    adapter.mark_heard(at, 37)
    health = adapter.health()
    assert health.last_heard_at == at
    assert health.latency_ms == 37


@pytest.mark.parametrize(
    ("latency", "stored"),
    [
        (-3, 0),  # clock skew: receive time minus venue time can be a little negative
        (-0.4, 0),
        (12.7, 13),  # (t1 - t0) * 1000 is a float
        (12.0, 12),
        (0, 0),
        (None, None),
        (float("nan"), None),
        (float("inf"), None),
        (True, None),  # a bool is not a latency
    ],
)
def test_mark_heard_normalises_latency(latency: Any, stored: int | None) -> None:
    adapter = STUB_CLASSES[VenueId.BINANCE](settings())
    adapter.mark_heard(START_TIME, latency)
    assert adapter.health().latency_ms == stored  # and health() still works


def test_mark_heard_refuses_a_naive_time_and_keeps_health_working() -> None:
    adapter = STUB_CLASSES[VenueId.LIGHTER](settings())
    adapter.mark_heard(START_TIME, 5)
    with pytest.raises(ValueError, match="timezone-aware"):
        adapter.mark_heard(START_TIME.replace(tzinfo=None), 9)
    health = adapter.health()  # unchanged, and still valid
    assert (health.last_heard_at, health.latency_ms) == (START_TIME, 5)


def test_mark_heard_converts_to_utc() -> None:
    adapter = STUB_CLASSES[VenueId.LIGHTER](settings())
    plus_two = START_TIME.astimezone(timezone(timedelta(hours=2)))
    adapter.mark_heard(plus_two, 1)
    last = adapter.health().last_heard_at
    assert last == START_TIME
    assert last is not None and last.utcoffset() == timedelta(0)


def test_stub_status_is_not_implemented() -> None:
    for adapter in stubs().values():
        assert adapter.status == "not_implemented"
        assert adapter.supports_amend is False


# ---------------------------------------------------------------- Phase 4: the paper permit
# D-104: a PaperPermit is only valid on a simulated (paper) adapter. The constructor refuses
# it on any other adapter, and the gate refuses it again, before get_market_meta, if it ever
# got there another way. Real adapters keep refusing every order (no permit until Phase 5).


def test_trading_not_enabled_message_names_phase_5() -> None:
    assert MSG_TRADING_NOT_ENABLED == (
        "Trading is not enabled for this adapter: it has no trading permit "
        "(real venue orders arrive in Phase 5; Phase 4 trades on paper only)."
    )
    assert MSG_PAPER_PERMIT_ON_REAL_ADAPTER == (
        "Refused: a paper permit was given to a real venue adapter."
    )


def test_a_paper_permit_wraps_a_callable() -> None:
    answers: list[str] = []

    def check() -> bool:
        answers.append("asked")
        return True

    permit = PaperPermit(check)
    assert permit.paper_only is True
    assert PaperPermit.paper_only is True
    assert permit() is True
    assert answers == ["asked"]
    assert PaperPermit(lambda: "Engine is DISARMED.")() == "Engine is DISARMED."
    with pytest.raises(TypeError):
        PaperPermit(True)  # type: ignore[arg-type]


def test_adapters_are_real_and_have_no_absent_grace_by_default() -> None:
    assert VenueAdapter.simulated is False
    assert VenueAdapter.absent_grace_s is None
    for cls in STUB_CLASSES.values():
        assert cls.simulated is False
        assert cls.absent_grace_s is None


def test_the_constructor_refuses_a_paper_permit_on_a_real_adapter() -> None:
    with pytest.raises(TypeError, match="a paper permit can only be given to a paper adapter"):
        GateProbe(settings(), trading_permit=PaperPermit(lambda: True))
    for cls in STUB_CLASSES.values():
        with pytest.raises(TypeError, match="paper adapter"):
            cls(settings(), trading_permit=PaperPermit(lambda: True))


class SimulatedProbe(GateProbe):
    """Stands in for an app.paper adapter: the class says simulated."""

    simulated = True


async def test_a_simulated_adapter_accepts_a_paper_permit() -> None:
    probe = SimulatedProbe(settings(), trading_permit=PaperPermit(lambda: True))
    await probe.place_order(ORDER)
    assert probe.submitted == [ORDER]
    refusing = SimulatedProbe(settings(), trading_permit=PaperPermit(lambda: "Engine is DISARMED."))
    with pytest.raises(OrderRejectedLocally) as exc:
        await refusing.place_order(ORDER)
    assert exc.value.errors == ["Engine is DISARMED."]


async def test_an_instance_cannot_claim_to_be_simulated() -> None:
    # The check reads the CLASS attribute: setting it on an instance changes nothing.
    probe = GateProbe(settings())
    probe.simulated = True  # type: ignore[misc]
    asked: list[str] = []
    probe._trading_permit = PaperPermit(lambda: asked.append("x") or True)  # type: ignore[func-returns-value]
    with pytest.raises(OrderRejectedLocally) as exc:
        await probe.place_order(ORDER)
    assert exc.value.errors == [MSG_PAPER_PERMIT_ON_REAL_ADAPTER]
    assert asked == []


async def test_a_paper_permit_smuggled_onto_a_real_adapter_is_refused_before_anything() -> None:
    # Bypass the constructor check, as a wiring bug could; every place and amend must still be
    # refused, before the permit is even asked, before get_market_meta, and nothing is sent.
    probe = GateProbe(settings())
    asked: list[str] = []

    def permit_check() -> bool:
        asked.append("asked")
        return True

    probe._trading_permit = PaperPermit(permit_check)
    for _ in range(3):
        with pytest.raises(OrderRejectedLocally) as exc:
            await probe.place_order(ORDER)
        assert exc.value.errors == [MSG_PAPER_PERMIT_ON_REAL_ADAPTER]
        with pytest.raises(OrderRejectedLocally) as amend_exc:
            await probe.amend_order(LIVE_ORDER, price=Decimal("110.20"))
        assert amend_exc.value.errors == [MSG_PAPER_PERMIT_ON_REAL_ADAPTER]
    assert probe.meta_requests == []
    assert probe.submitted == []
    assert probe.amended == []
    assert asked == []


class UnknownMarketProbe(GateProbe):
    async def get_market_meta(self, symbol: str) -> MarketMeta:
        self.meta_requests.append(symbol)
        raise UnknownSymbolError(VenueId.LIGHTER, symbol)


async def test_an_unknown_market_is_a_local_refusal() -> None:
    # Nothing was sent, so the order manager may record a definite "rejected" (§5.2).
    probe = UnknownMarketProbe(settings())
    with pytest.raises(OrderRejectedLocally) as exc:
        await probe.place_order(ORDER)
    assert exc.value.errors == ["Unknown market SOL-PERP on lighter."]
    assert isinstance(exc.value.__cause__, UnknownSymbolError)
    with pytest.raises(OrderRejectedLocally) as amend_exc:
        await probe.amend_order(LIVE_ORDER, price=Decimal("110.20"))
    assert amend_exc.value.errors == ["Unknown market SOL-PERP on lighter."]
    assert probe.submitted == [] and probe.amended == []


def test_cancel_outcome_unknown_and_order_not_open_carry_the_order() -> None:
    unknown = CancelOutcomeUnknown(
        VenueId.LIGHTER, "SOL-PERP", client_id="17", detail="timeout after 5 s"
    )
    assert (unknown.venue, unknown.symbol, unknown.client_id, unknown.venue_order_id) == (
        VenueId.LIGHTER,
        "SOL-PERP",
        "17",
        None,
    )
    assert str(unknown) == (
        "The outcome of the cancel of lighter SOL-PERP order 17 is unknown: timeout after 5 s"
    )
    every = CancelOutcomeUnknown(VenueId.HYPERLIQUID, None)
    assert str(every) == "The outcome of the cancel of hyperliquid orders is unknown"
    not_open = OrderNotOpen(VenueId.BINANCE, "SOL-PERP", venue_order_id="abc")
    assert (not_open.venue, not_open.symbol, not_open.client_id, not_open.venue_order_id) == (
        VenueId.BINANCE,
        "SOL-PERP",
        None,
        "abc",
    )
    assert str(not_open) == "binance SOL-PERP order abc is not open"
    # Neither is a local refusal: the venue was asked.
    assert not isinstance(unknown, OrderRejectedLocally)
    assert not isinstance(not_open, OrderRejectedLocally)


def test_account_reconnected_calls_the_listener() -> None:
    probe = GateProbe(settings())
    probe.account_reconnected()  # no listener: nothing happens
    calls: list[str] = []
    probe.set_reconnect_listener(lambda: calls.append("reconnected"))
    probe.account_reconnected()
    probe.account_reconnected()
    assert calls == ["reconnected", "reconnected"]
    probe.set_reconnect_listener(None)
    probe.account_reconnected()
    assert calls == ["reconnected", "reconnected"]
