"""Request, response and WebSocket message models (the JSON shapes in ARCHITECTURE.md §5-6,
and Part 3 §10-11 for market data).

The web app mirrors these in ``web/src/api/types.ts``; change both together.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from app.core.config import AppEnv
from app.domain.enums import (
    AdapterStatus,
    MarketType,
    Side,
    Timeframe,
    TradingMode,
    VenueId,
    VenueKind,
)
from app.domain.models import VenueHealth
from app.domain.symbols import normalize_symbol
from app.domain.types import DecimalStr, ExactDecimalStr, UtcDatetime
from app.grid.config import MAX_PRICE, MIN_PRICE, GridConfig
from app.grid.maths import BOOK_DEPTH_MAX, BookSnapshot, Issue, PreviewResult, TickerPrices
from app.grid.status import GridStatus


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- errors (docs only)


class ErrorDetail(ApiModel):
    code: str
    message: str
    retry_after: int | None = None
    fields: list[dict[str, object]] | None = None
    # grid_invalid (Phase 3): every issue of the engine's preview of the grid (§7.6).
    issues: list[Issue] | None = None
    # Phase 4: every reason behind a refusal (arming, switching a grid on, a paper reset).
    reasons: list[str] | None = None


# Phase 4 names shared by several shapes below (contract Part 5 §11).
ArmStateName = Literal["disarmed", "arming", "armed", "disarming"]
KillStateName = Literal["idle", "running", "done"]


class ErrorEnvelope(ApiModel):
    error: ErrorDetail


# --------------------------------------------------------------------------- HTTP


class HealthResponse(ApiModel):
    status: Literal["ok"]
    version: str


class LoginRequest(ApiModel):
    password: str = Field(min_length=1, max_length=1024)


class MeResponse(ApiModel):
    authenticated: Literal[True]
    session_expires_at: UtcDatetime  # absolute expiry (the idle timeout may end it sooner)
    idle_timeout_minutes: int


class EngineStatus(ApiModel):
    """The ``engine`` object of /api/system/status. Since Phase 4 the counters are real (the
    engine loop refreshes them every second, contract §10.13)."""

    armed: bool
    armed_since: UtcDatetime | None
    started_at: UtcDatetime
    auto_resume: bool
    grids_running: int
    grids_total: int
    open_orders: int
    parked_exits: int
    rate_budget_remaining: int | None
    last_loop_at: UtcDatetime | None
    last_venue_read_at: UtcDatetime | None
    # Phase 4: the arm switch's state (``armed`` is true exactly when this is "armed"), the
    # kill switch, and whether this engine holds the trading lease (D-134).
    arm_state: ArmStateName
    kill_state: KillStateName
    lease_held: bool
    # True while a lease this engine held is lost and being re-acquired (its kill switch still
    # reaches its orders); ``kill_allowed`` is false only for an engine that never held it.
    lease_lost: bool
    kill_allowed: bool


class SystemStatus(ApiModel):
    version: str
    app_env: AppEnv
    trading_mode: TradingMode
    engine: EngineStatus
    venues: list[VenueHealth]
    server_time: UtcDatetime


class MakerFeeByType(ApiModel):
    """The maker fee per market type (Phase 4, §10.14); null = not known (never zero)."""

    perp: DecimalStr | None
    spot: DecimalStr | None


class VenueInfo(ApiModel):
    id: VenueId
    name: str
    kind: VenueKind
    products: list[MarketType]
    adapter: AdapterStatus
    keys_required: bool
    keys_configured: bool  # a yes/no only: key values and variable names never leave the server
    docs: str
    market_data_phase: int
    trading_phase: int | None  # null: the venue has no public trading API (Variational)
    # The configured account tier (Lighter: LIGHTER_ACCOUNT_TIER, D-078); null elsewhere.
    account_tier: Literal["standard", "premium"] | None
    # Orders that may be open at once on one market for this account (Lighter: from the
    # tier); null where the cap is not known yet (it arrives with trading, Phases 5-6).
    max_open_orders_per_market: int | None
    # The maker fee this account pays, a fraction ("0.00004" = 0.4 bps; Lighter: from the
    # tier). Null where it is not known without API keys (D-060): never read it as zero. The
    # grid preview checks every take-profit against it. Phase 4: the perp value of
    # ``maker_fee_by_type`` (in PAPER mode the paper fee, contract §10.14).
    maker_fee: DecimalStr | None
    maker_fee_by_type: MakerFeeByType


# --------------------------------------------------------------------------- market data (Phase 2)
# The JSON shapes of the Phase 2 contract §10.2. Every money field is a DecimalStr (a
# plain-notation string on the wire) and every time a UtcDatetime ("...123Z"). The browser
# never does arithmetic on these values (D-063): the engine computes mid, spread and funding
# per hour, and the web app only formats the strings.

VenueMarketsStateName = Literal["disabled", "loading", "ready", "error"]


class VenueMarketsState(ApiModel):
    id: VenueId
    state: VenueMarketsStateName
    market_count: int
    markets_loaded_at: UtcDatetime | None
    error: str | None


class MarketListing(ApiModel):
    venue: VenueId
    symbol: str
    venue_symbol: str
    market_type: MarketType
    base: str
    quote: str  # spot: the quote asset; perp: the settle asset
    tick_size: DecimalStr
    lot_size: DecimalStr
    min_size: DecimalStr
    min_notional: DecimalStr
    max_leverage: DecimalStr | None
    maker_fee: DecimalStr | None  # None = not published by the venue (never zero, D-060)
    taker_fee: DecimalStr | None
    max_price_sig_figs: int | None
    # The cross-venue asset this market trades (app/domain/assets.py): the base, or an id of
    # its own for a known ticker clash ("PRL@binance").
    asset: str
    # Why ``asset`` is not the base (a known ticker clash), else null. Only the static clash
    # table applies here; the live 10 % price check is a watchlist feature.
    asset_note: str | None


class MarketsResponse(ApiModel):
    venues: list[VenueMarketsState]
    markets: list[MarketListing]


class WatchlistEntry(ApiModel):
    venue: VenueId
    symbol: str
    base: str
    quote: str
    market_type: Literal["perp"]
    # The cross-venue asset this market trades (app/domain/assets.py). Entries of one base are
    # the same coin only when their ``asset`` matches: "PRL@lighter" and "PRL@binance" are two
    # different coins that share the ticker PRL. Never compare prices across different ids.
    asset: str
    # Why ``asset`` is not simply the base (a known clash, or prices that disagree), else null.
    asset_note: str | None


class WatchlistResponse(ApiModel):
    bases: list[str]
    entries: list[WatchlistEntry]


class FundingOut(ApiModel):
    rate: DecimalStr  # a fraction per interval_hours (D-040)
    interval_hours: int
    rate_1h: DecimalStr  # rate / interval_hours, computed by the engine
    next_funding_time: UtcDatetime | None
    unit_confirmed: bool  # false = display-only, shown "unverified" (D-059)


class MarketTicker(ApiModel):
    venue: VenueId
    symbol: str
    market_type: MarketType
    bid: DecimalStr | None
    ask: DecimalStr | None
    mid: DecimalStr | None
    spread_bps: DecimalStr | None
    last: DecimalStr | None
    mark: DecimalStr | None
    volume_24h_quote: DecimalStr | None
    funding: FundingOut | None
    price_source: Literal["book", "ticker"] | None
    ts: UtcDatetime | None
    updated_at: UtcDatetime


class TickersResponse(ApiModel):
    tickers: list[MarketTicker]
    server_time: UtcDatetime


class CandleOut(ApiModel):
    open_time: UtcDatetime
    open: DecimalStr
    high: DecimalStr
    low: DecimalStr
    close: DecimalStr
    volume: DecimalStr
    closed: bool


class CandlesResponse(ApiModel):
    venue: VenueId
    symbol: str
    timeframe: Timeframe
    server_time: UtcDatetime
    candles: list[CandleOut]


class LinkStatus(ApiModel):
    name: str
    connected: bool
    last_heard_at: UtcDatetime | None
    latency_ms: int | None
    reconnects: int
    last_error: str | None


class BookStatus(ApiModel):
    symbol: str
    resyncs: int
    last_update_at: UtcDatetime | None


class SubscriptionCounts(ApiModel):
    book: int
    trades: int
    candles: int


class RestBudgetOut(ApiModel):
    limit: int
    remaining: int
    window_seconds: int
    # What limit and remaining count: plain requests (Lighter Standard) or request weight.
    unit: Literal["requests", "weight"]


class VenueMarketStatus(ApiModel):
    id: VenueId
    state: VenueMarketsStateName
    connected: bool
    links: list[LinkStatus]
    market_count: int
    markets_loaded_at: UtcDatetime | None
    tickers_updated_at: UtcDatetime | None
    subscriptions: SubscriptionCounts
    books: list[BookStatus]
    rest_budget: RestBudgetOut | None
    parse_errors: int
    last_error: str | None


class MarketStatusResponse(ApiModel):
    enabled: bool
    server_time: UtcDatetime
    venues: list[VenueMarketStatus]


# --------------------------------------------------------------------------- WebSocket


class WsHello(ApiModel):
    type: Literal["hello"] = "hello"
    version: str
    server_time: UtcDatetime
    heartbeat_interval_ms: int


class WsHeartbeatEngine(ApiModel):
    armed: bool
    trading_mode: TradingMode
    last_loop_at: UtcDatetime | None
    last_venue_read_at: UtcDatetime | None
    # Phase 4 (D-124): the arm and kill states, the lease and the status strip's counters.
    arm_state: ArmStateName
    kill_state: KillStateName
    lease_held: bool
    lease_lost: bool  # see EngineStatus
    kill_allowed: bool
    open_orders: int
    grids_running: int
    grids_total: int
    parked_exits: int
    rate_budget_remaining: int | None
    auto_resume: bool


class WsHeartbeat(ApiModel):
    type: Literal["heartbeat"] = "heartbeat"
    seq: int
    server_time: UtcDatetime
    engine: WsHeartbeatEngine
    venues: list[VenueHealth]


class WsPong(ApiModel):
    type: Literal["pong"] = "pong"
    id: str
    server_time: UtcDatetime


class WsError(ApiModel):
    type: Literal["error"] = "error"
    code: str
    message: str
    # The id of the client message this answers; null when the bad message had no readable
    # id. Always present in the JSON (Phase 2 contract §11.2).
    id: str | None = None


# --- market data streams (Phase 2 contract §11) ---

StreamChannelName = Literal["book", "trades", "candles", "ticker"]
BookLevelOut = tuple[DecimalStr, DecimalStr]  # [price, size]
DEFAULT_BOOK_DEPTH = 20
MAX_BOOK_DEPTH = 50


class WsSubscribed(ApiModel):
    type: Literal["subscribed"] = "subscribed"
    id: str
    channel: StreamChannelName
    venue: VenueId
    symbol: str
    timeframe: Timeframe | None


class WsUnsubscribed(ApiModel):
    type: Literal["unsubscribed"] = "unsubscribed"
    id: str
    channel: StreamChannelName
    venue: VenueId
    symbol: str
    timeframe: Timeframe | None


class WsBook(ApiModel):
    type: Literal["book"] = "book"
    venue: VenueId
    symbol: str
    seq: int | None
    ts: UtcDatetime
    received_at: UtcDatetime
    bids: list[BookLevelOut]  # best first, at most the subscription's depth
    asks: list[BookLevelOut]


class TradeOut(ApiModel):
    trade_id: str | None
    price: DecimalStr
    size: DecimalStr
    side: Side  # the taker's side
    ts: UtcDatetime


class WsTrades(ApiModel):
    type: Literal["trades"] = "trades"
    venue: VenueId
    symbol: str
    snapshot: bool  # true on the first message after a subscribe (the hub's recent trades)
    trades: list[TradeOut]  # oldest first


class WsCandle(ApiModel):
    type: Literal["candle"] = "candle"
    venue: VenueId
    symbol: str
    timeframe: Timeframe
    candle: CandleOut


class WsTickers(ApiModel):
    type: Literal["tickers"] = "tickers"
    tickers: list[MarketTicker]


# --- client -> server ---


def _check_timeframe(channel: str, timeframe: Timeframe | None) -> None:
    if channel == "candles" and timeframe is None:
        raise ValueError("candles need a timeframe")
    if channel != "candles" and timeframe is not None:
        raise ValueError("a timeframe is only allowed for candles")


class WsPing(ApiModel):
    """Client -> server: a ping (answered with a pong)."""

    type: Literal["ping"]
    id: str = Field(min_length=1, max_length=64)


class WsSubscribe(ApiModel):
    """Client -> server: start one stream (book, trades, candles or ticker)."""

    type: Literal["subscribe"]
    id: str = Field(min_length=1, max_length=64)
    channel: StreamChannelName
    venue: VenueId
    symbol: str  # canonical; normalised here (a symbol that does not parse is a bad message)
    timeframe: Timeframe | None = None  # required for candles, refused for the other channels
    depth: int | None = Field(default=None, strict=True)  # book only, 1-50 (default 20)

    @model_validator(mode="after")
    def _channel_rules(self) -> Self:
        _check_timeframe(self.channel, self.timeframe)
        if self.channel == "book":
            if self.depth is None:
                self.depth = DEFAULT_BOOK_DEPTH
            elif not 1 <= self.depth <= MAX_BOOK_DEPTH:
                raise ValueError(f"depth must be 1 to {MAX_BOOK_DEPTH}")
        else:
            self.depth = None  # ignored for the other channels
        self.symbol = normalize_symbol(self.symbol)
        return self


class WsUnsubscribe(ApiModel):
    """Client -> server: stop one stream."""

    type: Literal["unsubscribe"]
    id: str = Field(min_length=1, max_length=64)
    channel: StreamChannelName
    venue: VenueId
    symbol: str
    timeframe: Timeframe | None = None

    @model_validator(mode="after")
    def _channel_rules(self) -> Self:
        _check_timeframe(self.channel, self.timeframe)
        self.symbol = normalize_symbol(self.symbol)
        return self


# Every message a client may send, told apart by "type".
WsClientMessage = Annotated[WsPing | WsSubscribe | WsUnsubscribe, Field(discriminator="type")]


# --------------------------------------------------------------------------- Phase 4: orders
# The JSON shapes of the Phase 4 contract §11. Engine-computed money (sums of lots, average
# prices, PnL) goes out through ExactDecimalStr: the same plain-notation string as DecimalStr,
# minus the float fingerprint, which an exact binary fraction computed by Decimal maths could
# trip (D-105). Request bodies keep DecimalStr (input from outside).

OrderStateName = Literal[
    "pending", "resting", "partially_filled", "filled", "cancelled", "rejected"
]
TimeInForceName = Literal["gtc", "ioc", "fok", "post_only"]
OrderPurposeName = Literal["bid", "take_profit", "stop_exit"]
RunnerModeName = Literal[
    "stopped", "observe", "active", "rebalancing", "stop_exit", "stopping", "error"
]
RungPhaseName = Literal["idle", "bidding", "holding", "exiting", "parked", "dust", "settling"]


class OrderOut(ApiModel):
    venue: VenueId
    account: str
    mode: TradingMode
    symbol: str
    client_id: str
    venue_order_id: str | None
    side: Side
    price: ExactDecimalStr | None
    size: ExactDecimalStr
    filled_size: ExactDecimalStr
    avg_fill_price: ExactDecimalStr | None
    state: OrderStateName
    time_in_force: TimeInForceName
    post_only: bool
    reduce_only: bool
    reject_reason: str | None
    grid_id: int | None
    purpose: OrderPurposeName | None
    ladder_epoch: int | None
    rung_index: int | None
    created_at: UtcDatetime | None
    updated_at: UtcDatetime | None
    closed_at: UtcDatetime | None
    # Sent, but the venue's answer was unclear: it is looked up, never sent again (§6.8).
    unknown_outcome: bool
    cancel_requested: bool
    cancel_reason: str | None


class FillOut(ApiModel):
    venue: VenueId
    account: str
    mode: TradingMode
    symbol: str
    fill_id: str
    client_id: str | None
    side: Side
    price: ExactDecimalStr
    size: ExactDecimalStr
    fee: ExactDecimalStr
    fee_asset: str
    liquidity: Literal["maker", "taker"]
    grid_id: int | None
    purpose: OrderPurposeName | None
    rung_index: int | None
    ts: UtcDatetime


# --------------------------------------------------------------------- Phase 4: grid runtime


class GridRuntimeSummary(ApiModel):
    """A grid's live figures (§11.3); the grid runner builds them (``supervisor.summaries``)."""

    status: GridStatus
    status_reason: str | None
    mode: RunnerModeName
    open_orders: int
    rest_cap: int | None
    bids_live: int
    exits_live: int
    parked_exits: int
    settling_rungs: int
    inventory_size: ExactDecimalStr
    inventory_cost_usd: ExactDecimalStr
    inventory_value_usd: ExactDecimalStr | None
    avg_entry: ExactDecimalStr | None
    realised_pnl_usd: ExactDecimalStr
    unrealised_pnl_usd: ExactDecimalStr | None
    open_lot_fees_usd: ExactDecimalStr
    fees_usd: ExactDecimalStr
    funding_usd: ExactDecimalStr
    funding_estimate_usd: ExactDecimalStr  # Hyperliquid, Lighter: an estimate (D-107)
    funding_simulated: bool
    cycles: int
    volume_usd: ExactDecimalStr
    rebalance_count: int
    ladder_epoch: int
    range_min: ExactDecimalStr | None
    range_max: ExactDecimalStr | None
    dust_size: ExactDecimalStr
    stop_price: ExactDecimalStr | None
    stop_state: Literal["none", "exiting", "hit"]
    ref_price: ExactDecimalStr | None
    updated_at: UtcDatetime | None

    @classmethod
    def never_ran(cls, status: GridStatus, *, mode: RunnerModeName = "stopped") -> Self:
        """Zeros and nulls: the runtime of a grid with no runner (it never ran, or this engine
        does not run grids)."""
        zero = Decimal("0")
        return cls(
            status=status,
            status_reason=None,
            mode=mode,
            open_orders=0,
            rest_cap=None,
            bids_live=0,
            exits_live=0,
            parked_exits=0,
            settling_rungs=0,
            inventory_size=zero,
            inventory_cost_usd=zero,
            inventory_value_usd=None,
            avg_entry=None,
            realised_pnl_usd=zero,
            unrealised_pnl_usd=None,
            open_lot_fees_usd=zero,
            fees_usd=zero,
            funding_usd=zero,
            funding_estimate_usd=zero,
            funding_simulated=False,
            cycles=0,
            volume_usd=zero,
            rebalance_count=0,
            ladder_epoch=0,
            range_min=None,
            range_max=None,
            dust_size=zero,
            stop_price=None,
            stop_state="none",
            ref_price=None,
            updated_at=None,
        )


class RungRuntime(ApiModel):
    ladder_epoch: int
    index: int
    price: ExactDecimalStr
    tp_price: ExactDecimalStr
    size: ExactDecimalStr
    notional_usd: ExactDecimalStr
    phase: RungPhaseName
    in_plan: bool
    held: ExactDecimalStr
    parked: bool
    carry_over: bool
    retry_after: UtcDatetime | None
    bid: OrderOut | None
    exit: OrderOut | None


class GridRuntimeDetail(ApiModel):
    grid_id: int
    summary: GridRuntimeSummary
    rungs: list[RungRuntime]  # the current ladder
    carry_over: list[RungRuntime]  # earlier ladders' rungs that still hold inventory
    orders: list[OrderOut]  # live
    fills: list[FillOut]  # the last 20


# ------------------------------------------------------------------- Phase 4: engine control


class EngineArmRequest(ApiModel):
    confirm: str = Field(max_length=64)


class EngineSettingsUpdate(ApiModel):
    auto_rearm: bool | None = None
    park_far_exits_bps: DecimalStr | None = None

    @model_validator(mode="after")
    def _bps_rules(self) -> Self:
        bps = self.park_far_exits_bps
        if bps is not None:
            if not Decimal("0") <= bps <= Decimal("10000"):
                raise ValueError("park_far_exits_bps must be 0 to 10000")
            if bps != bps.quantize(Decimal("0.01")):
                raise ValueError("park_far_exits_bps may have at most 2 decimals")
        return self


class DiscordWebhookRequest(ApiModel):
    url: str = Field(max_length=512)


class DiscordTestResponse(ApiModel):
    ok: bool
    message: str


class LeaseOut(ApiModel):
    held: bool
    kind: Literal["postgres_advisory", "sqlite_file", "memory"]
    message: str | None  # the §10.2 sentence when the lease is not held
    lost: bool  # a lease this engine held is lost and being re-acquired


class KillAccountOut(ApiModel):
    venue: VenueId
    account: str
    state: Literal["cancelling", "done", "error"]
    open_orders: int
    in_flight: int
    unresolved: int
    last_error: str | None
    reason: str | None


class KillOut(ApiModel):
    state: KillStateName
    # False on an engine that never held the trading lease: its kill switch is refused (409
    # ``no_trading_lease``) because it cannot reach the trading engine's orders.
    kill_allowed: bool
    started_at: UtcDatetime | None
    finished_at: UtcDatetime | None
    accounts: list[KillAccountOut]


class DisarmOut(ApiModel):
    cancelling: int  # grid orders a disarm is still cancelling


class BootOut(ApiModel):
    reconciled: bool
    ok: bool | None
    reconciled_at: UtcDatetime | None
    orders_from_previous_run: int
    resumed: Literal["kill", "disarm"] | None


class RearmCheckOut(ApiModel):
    name: str
    ok: bool
    detail: str


class RearmThisStartOut(ApiModel):
    result: Literal["off", "pending", "rearmed", "stayed_disarmed"]
    decided_at: UtcDatetime | None
    reasons: list[str]
    checks: list[RearmCheckOut]


class AutoRearmOut(ApiModel):
    enabled: bool
    this_start: RearmThisStartOut | None


class DiscordLastTestOut(ApiModel):
    ok: bool
    at: UtcDatetime
    message: str


class DiscordOut(ApiModel):
    configured: bool
    source: Literal["settings", "env"] | None
    hint: str | None  # the webhook's last 4 characters, never more of the URL
    failing: bool
    last_test: DiscordLastTestOut | None


class PaperFeeOut(ApiModel):
    venue: VenueId
    market_type: MarketType
    maker_bps: DecimalStr
    taker_bps: DecimalStr
    overridden: bool
    below_default: bool


class PaperHaltOut(ApiModel):
    venue: VenueId
    reason: str
    since: UtcDatetime | None


class PaperEngineOut(ApiModel):
    fees: list[PaperFeeOut]
    halted: list[PaperHaltOut]
    # PAPER_LATENCY_MS, and whether it is below its 50 ms default: paper cancels and maker
    # activations then look faster than live (the engine also logs one warning at start).
    latency_ms: int
    latency_below_default: bool


class RateWindowUsedBy(ApiModel):
    orders: int
    cancels: int
    reads: int


class RateWindowOut(ApiModel):
    name: str
    window_seconds: int
    limit: int  # the engine's share
    venue_limit: int  # the venue's own limit
    used: int
    used_by: RateWindowUsedBy
    remaining: int


class RateBudgetOut(ApiModel):
    venue: VenueId
    account: str
    waiting: int
    oldest_wait_s: float | None
    windows: list[RateWindowOut]


class ArmReportEntry(ApiModel):
    grid_id: int
    started: bool
    mode: RunnerModeName | None
    reasons: list[str]
    warnings: list[str]


class EngineControlStatus(ApiModel):
    trading_mode: TradingMode
    arm_state: ArmStateName
    armed_since: UtcDatetime | None
    disarm_reason: str | None
    lease: LeaseOut
    kill: KillOut
    disarm: DisarmOut
    boot: BootOut
    auto_rearm: AutoRearmOut
    park_far_exits_bps: DecimalStr
    discord: DiscordOut
    paper: PaperEngineOut
    rate_budgets: list[RateBudgetOut]
    open_orders: int
    grids_running: int
    grids_total: int
    parked_exits: int
    arm_report: list[ArmReportEntry] | None  # only in the answer to POST /api/engine/arm
    server_time: UtcDatetime


# -------------------------------------------------------------------- Phase 4: trading views


class OrdersResponse(ApiModel):
    orders: list[OrderOut]
    server_time: UtcDatetime


class FillsResponse(ApiModel):
    fills: list[FillOut]
    server_time: UtcDatetime


class PaperBalanceOut(ApiModel):
    asset: str
    total: ExactDecimalStr
    available: ExactDecimalStr
    locked: ExactDecimalStr


class PaperPositionOut(ApiModel):
    symbol: str
    market_type: MarketType
    size: ExactDecimalStr
    entry_price: ExactDecimalStr | None
    mark_price: ExactDecimalStr | None
    unrealised_pnl: ExactDecimalStr | None
    realised_pnl: ExactDecimalStr
    funding_pnl: ExactDecimalStr
    funding_estimate_usd: ExactDecimalStr
    funding_simulated: bool
    funding_note: str | None
    grid_ids: list[int]


class PaperRateBudgetOut(ApiModel):
    limit: int
    remaining: int
    window_seconds: int


class PaperAccountOut(ApiModel):
    venue: VenueId
    account: str
    mode: TradingMode
    starting_balance: ExactDecimalStr
    reset_at: UtcDatetime | None
    halted: str | None
    balances: list[PaperBalanceOut]
    positions: list[PaperPositionOut]
    equity_usd: ExactDecimalStr | None
    equity_note: str | None
    realised_pnl_usd: ExactDecimalStr
    unrealised_pnl_usd: ExactDecimalStr | None
    funding_pnl_usd: ExactDecimalStr
    funding_estimate_usd: ExactDecimalStr
    fees_usd: ExactDecimalStr
    rate_budget: PaperRateBudgetOut | None


class PositionsResponse(ApiModel):
    accounts: list[PaperAccountOut]
    server_time: UtcDatetime


class PaperResetRequest(ApiModel):
    confirm: str = Field(max_length=64)
    venue: VenueId | None = None


class PaperResetResponse(ApiModel):
    accounts: list[PaperAccountOut]


class ReconcileRunOut(ApiModel):
    id: int
    venue: VenueId
    account: str
    trigger: Literal["boot", "interval", "reconnect", "anomaly", "manual"]
    started_at: UtcDatetime
    finished_at: UtcDatetime | None
    ok: bool | None
    mismatch_count: int
    error: str | None


class MismatchOut(ApiModel):
    id: int
    run_id: int
    venue: VenueId
    account: str
    kind: str
    severity: Literal["info", "warning", "error"]
    symbol: str | None
    client_id: str | None
    grid_ids: list[int]
    message: str
    created_at: UtcDatetime
    resolved_at: UtcDatetime | None


class ReconciliationResponse(ApiModel):
    runs: list[ReconcileRunOut]
    mismatches: list[MismatchOut]  # open ones first, then the newest
    server_time: UtcDatetime


class ReconcileStarted(ApiModel):
    started: bool


# --------------------------------------------------------------------------- Phase 4: WebSocket


class WsGridRuntimeEntry(ApiModel):
    id: int
    enabled: bool
    status: GridStatus
    runtime: GridRuntimeSummary


class WsGridsRuntime(ApiModel):
    """Every grid's summary: after ``hello``, then at most once a heartbeat when one changed."""

    type: Literal["grids_runtime"] = "grids_runtime"
    server_time: UtcDatetime
    grids: list[WsGridRuntimeEntry]


# --------------------------------------------------------------------------- grids (Phase 3)
# The JSON shapes of the Phase 3 contract §9.5. A grid's settings are a GridConfig (every
# decimal a string); the preview result is the maths' own PreviewResult (canonical strings).


class GridOut(ApiModel):
    id: int
    revision: int  # 1 on create, +1 on every update; an update must name the current one
    status: GridStatus  # written by the grid runner whenever it changes (Phase 4)
    enabled: bool  # the grid's ON switch
    created_at: UtcDatetime
    updated_at: UtcDatetime
    config: GridConfig
    # Phase 4: the grid's live figures; zeros and nulls for a grid that never ran.
    runtime: GridRuntimeSummary


class GridEnableOut(GridOut):
    """The answer of ``POST /api/grids/{id}/enable``: the grid, plus every warning of its arm
    check (leverage stored but not simulated, a paper fee below the venue's default, ...) and,
    when it is switched on but did not start trading, why. Empty when there is nothing to say.
    The same lines go to the grid's event log."""

    warnings: list[str] = Field(default_factory=list)


class GridListResponse(ApiModel):
    grids: list[GridOut]  # by id, ascending


class GridCreateRequest(ApiModel):
    config: GridConfig


class GridUpdateRequest(ApiModel):
    revision: Annotated[StrictInt, Field(ge=1)]
    config: GridConfig


# A preview request's prices stay inside the range a grid price may have (1E-12 to 1E+12,
# Phase 3 contract §6.2) and its sizes at most 1E+18 (far above any real book level), so the
# maths never meets a value that would need more than its 50 digits: an absurd hand-made
# request is a 422, not a 500.
MAX_PREVIEW_SIZE = Decimal("1E+18")
PreviewPrice = Annotated[DecimalStr, Field(ge=MIN_PRICE, le=MAX_PRICE)]
PreviewSize = Annotated[DecimalStr, Field(gt=0, le=MAX_PREVIEW_SIZE)]
BookLevelIn = tuple[PreviewPrice, PreviewSize]  # [price, size]


class PreviewBookIn(ApiModel):
    """A book for the preview: best level first on each side, at most 50 levels a side,
    strictly sorted, every price and size above 0, best bid below best ask (§7.1)."""

    bids: Annotated[list[BookLevelIn], Field(max_length=BOOK_DEPTH_MAX)]
    asks: Annotated[list[BookLevelIn], Field(max_length=BOOK_DEPTH_MAX)]

    @model_validator(mode="after")
    def _valid_book(self) -> Self:
        self.snapshot()  # raises ValueError (a 422) for an unsorted, crossed or empty level
        return self

    def snapshot(self) -> BookSnapshot:
        return BookSnapshot(
            bids=tuple((price, size) for price, size in self.bids),
            asks=tuple((price, size) for price, size in self.asks),
        )


class PreviewTickerIn(ApiModel):
    mid: PreviewPrice | None = None
    last: PreviewPrice | None = None
    mark: PreviewPrice | None = None

    def prices(self) -> TickerPrices:
        return TickerPrices(mid=self.mid, last=self.last, mark=self.mark)


class PreviewMarketIn(ApiModel):
    book: PreviewBookIn | None = None
    ticker: PreviewTickerIn | None = None


class GridPreviewRequest(ApiModel):
    config: GridConfig
    # Null or absent: the engine previews against its own live book and ticker.
    market: PreviewMarketIn | None = None


class GridPreviewResponse(ApiModel):
    source: Literal["request", "live"]
    result: PreviewResult
