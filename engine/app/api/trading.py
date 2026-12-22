"""Trading views: orders, fills, paper positions, reconciliation, paper reset (contract §11.4).

Orders and fills are read from the database (newest first), so they also show history that
left the order manager's memory, and they work in an engine without the trading lease. The
paper accounts come from the paper venue's memory (balances, positions valued at the live
marks). Every number is the engine's own Decimal, sent as a string; the browser never does
arithmetic on it (D-063).

The converters (``order_out``, ``fill_out``, ``paper_account_out``) are shared with the grid
routes and the WebSocket.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Annotated, Any, Literal, TypeVar

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from app.api.schemas import (
    ErrorEnvelope,
    FillOut,
    FillsResponse,
    MismatchOut,
    OrderOut,
    OrdersResponse,
    PaperAccountOut,
    PaperBalanceOut,
    PaperPositionOut,
    PaperRateBudgetOut,
    PaperResetRequest,
    PaperResetResponse,
    PositionsResponse,
    ReconcileRunOut,
    ReconcileStarted,
    ReconciliationResponse,
)
from app.auth.deps import require_session
from app.core.errors import ApiError
from app.db.event_log import log_event
from app.domain.enums import MarketType, OrderState, TradingMode, VenueId
from app.domain.symbols import parse_symbol
from app.engine.control import EngineController
from app.engine.state import ArmState, KillState
from app.grid.numeric import fixed2
from app.grid.store import GridRecord, list_grids
from app.orders.queries import mismatches as stored_mismatches
from app.orders.queries import recent_fills, recent_orders, reconcile_runs
from app.orders.records import FillRecord, ManagedOrder
from app.paper.worker import PaperResetRefused
from app.venues.errors import VenueUnavailable
from app.venues.registry import get_venue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["trading"], dependencies=[Depends(require_session)])

_ERRORS = {
    401: {"model": ErrorEnvelope},
    403: {"model": ErrorEnvelope},
    409: {"model": ErrorEnvelope},
    422: {"model": ErrorEnvelope},
}

GridIdQuery = Annotated[int | None, Query(ge=1, le=2_147_483_647)]

MSG_RESET_CONFIRM = "Type RESET (in capitals) to reset the paper accounts."
MSG_RESET_REFUSED = "The paper accounts cannot be reset now."
MSG_NOT_PAPER = "Paper accounts exist only in PAPER mode (TRADING_MODE=paper)."
MSG_NO_LEASE = (
    "This engine does not hold the trading lease: another engine is running on this database."
)
MSG_NO_PAPER = "This engine has no paper accounts (market data is off or no venue is enabled)."
MSG_RESET_HALTED = "Paper venue {venue} is halted: {reason}."
MSG_RESET_UNAVAILABLE = "Paper venue {venue} is not available."
MSG_RESET_INCOMPLETE = "The paper reset did not finish: some venues were reset, others were not."
MSG_RESET_PARTIAL = "Reset: {done}. Not reset: {not_done}."
MSG_RESET_GRIDS_FAILED = (
    "The paper accounts on {venue} were reset, but its grids' inventory could not be ({error}): "
    "reset {venue} again."
)

_M = TypeVar("_M", bound=BaseModel)


# --------------------------------------------------------------------------- converters


def order_out(record: ManagedOrder) -> OrderOut:
    owner = record.owner
    return OrderOut(
        venue=record.venue,
        account=record.account,
        mode=record.mode,
        symbol=record.symbol,
        client_id=record.client_id,
        venue_order_id=record.venue_order_id,
        side=record.side,
        price=record.price,
        size=record.size,
        filled_size=record.filled_size,
        avg_fill_price=record.avg_fill_price,
        state=record.state.value,
        time_in_force=record.time_in_force.value,
        post_only=record.post_only,
        reduce_only=record.reduce_only,
        reject_reason=record.reject_reason,
        grid_id=owner.grid_id,
        purpose=owner.purpose.value,
        ladder_epoch=owner.ladder_epoch,
        rung_index=owner.rung_index,
        created_at=record.created_at,
        updated_at=record.updated_at,
        closed_at=record.closed_at,
        unknown_outcome=record.state == OrderState.PENDING and record.unknown_since is not None,
        cancel_requested=record.cancel_requested_at is not None,
        cancel_reason=record.cancel_reason.value if record.cancel_reason is not None else None,
    )


def fill_out(fill: FillRecord) -> FillOut:
    owner = fill.owner
    return FillOut(
        venue=fill.venue,
        account=fill.account,
        mode=fill.mode,
        symbol=fill.symbol,
        fill_id=fill.fill_id,
        client_id=fill.client_id,
        side=fill.side,
        price=fill.price,
        size=fill.size,
        fee=fill.fee,
        fee_asset=fill.fee_asset,
        liquidity=fill.liquidity.value,
        grid_id=owner.grid_id if owner is not None else None,
        purpose=owner.purpose.value if owner is not None else None,
        rung_index=owner.rung_index if owner is not None else None,
        ts=fill.ts,
    )


def as_model(value: Any, model: type[_M]) -> _M:
    """``value`` (the runner's pydantic object, or any object with the same fields) as our
    own response model, validated through JSON so enums and decimals arrive as plain text."""
    if isinstance(value, model):
        return value
    if isinstance(value, BaseModel):
        return model.model_validate(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        return model.model_validate(dict(value))
    return model.model_validate(value, from_attributes=True)


def _grid_ids_for(
    venue: VenueId,
    account: str,
    symbol: str,
    market_type: MarketType,
    grids: Iterable[GridRecord],
    inventory: Mapping[int, Decimal],
) -> list[int]:
    """The grids that hold inventory on this position, or are switched on there."""
    found: list[int] = []
    base = parse_symbol(symbol).base if market_type == MarketType.SPOT else None
    for grid in grids:
        config = grid.config
        if (VenueId(config.venue), config.account) != (VenueId(venue), account):
            continue
        if MarketType(config.market_type) != MarketType(market_type):
            continue
        same = (
            parse_symbol(config.symbol).base == base
            if base is not None
            else config.symbol == symbol
        )
        if same and (grid.enabled or inventory.get(grid.id, Decimal("0")) > 0):
            found.append(grid.id)
    return found


def paper_account_out(
    view: Any,
    *,
    mode: TradingMode,
    grids: Iterable[GridRecord] = (),
    inventory: Mapping[int, Decimal] | None = None,
) -> PaperAccountOut:
    grids = list(grids)
    inventory = inventory or {}
    budget = view.rate_budget
    return PaperAccountOut(
        venue=view.venue,
        account=view.account,
        mode=mode,
        starting_balance=view.starting_balance,
        reset_at=view.reset_at,
        halted=view.halted,
        balances=[
            PaperBalanceOut(asset=b.asset, total=b.total, available=b.available, locked=b.locked)
            for b in view.balances
        ],
        positions=[
            PaperPositionOut(
                symbol=p.symbol,
                market_type=p.market_type,
                size=p.size,
                entry_price=p.entry_price,
                mark_price=p.mark_price,
                unrealised_pnl=p.unrealised_pnl,
                realised_pnl=p.realised_pnl,
                funding_pnl=p.funding_pnl,
                funding_estimate_usd=p.funding_estimate_usd,
                funding_simulated=p.funding_simulated,
                funding_note=p.funding_note,
                grid_ids=_grid_ids_for(
                    view.venue, view.account, p.symbol, p.market_type, grids, inventory
                ),
            )
            for p in view.positions
        ],
        equity_usd=view.equity_usd,
        equity_note=view.equity_note,
        realised_pnl_usd=view.realised_pnl_usd,
        unrealised_pnl_usd=view.unrealised_pnl_usd,
        funding_pnl_usd=view.funding_pnl_usd,
        funding_estimate_usd=view.funding_estimate_usd,
        fees_usd=view.fees_usd,
        rate_budget=None
        if budget is None
        else PaperRateBudgetOut(
            limit=budget.limit, remaining=budget.remaining, window_seconds=budget.window_seconds
        ),
    )


def grid_inventory(supervisor: Any) -> dict[int, Decimal]:
    """Each grid's open quantity from the runner's summaries (0 when unknown)."""
    found: dict[int, Decimal] = {}
    for grid_id, summary in supervisor.summaries().items():
        try:
            found[int(grid_id)] = Decimal(getattr(summary, "inventory_size", 0) or 0)
        except Exception:
            found[int(grid_id)] = Decimal("0")
    return found


async def paper_accounts(request: Request) -> list[PaperAccountOut]:
    state = request.app.state
    broker = getattr(state, "paper", None)
    if broker is None:
        return []
    grids = await list_grids(state.sessionmaker)
    inventory = grid_inventory(state.supervisor)
    mode = state.engine_state.trading_mode
    return [
        paper_account_out(view, mode=mode, grids=grids, inventory=inventory)
        for view in broker.accounts()
    ]


# --------------------------------------------------------------------------- routes


@router.get("/orders", response_model=OrdersResponse, responses=_ERRORS)
async def orders(
    request: Request,
    state: Annotated[Literal["open", "recent"], Query()] = "open",
    venue: Annotated[VenueId | None, Query()] = None,
    grid_id: GridIdQuery = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> OrdersResponse:
    records = await recent_orders(
        request.app.state.sessionmaker, state=state, venue=venue, grid_id=grid_id, limit=limit
    )
    return OrdersResponse(
        orders=[order_out(r) for r in records], server_time=request.app.state.clock()
    )


@router.get("/fills", response_model=FillsResponse, responses=_ERRORS)
async def fills(
    request: Request,
    venue: Annotated[VenueId | None, Query()] = None,
    grid_id: GridIdQuery = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> FillsResponse:
    records = await recent_fills(
        request.app.state.sessionmaker, venue=venue, grid_id=grid_id, limit=limit
    )
    return FillsResponse(
        fills=[fill_out(f) for f in records], server_time=request.app.state.clock()
    )


@router.get("/positions", response_model=PositionsResponse, responses=_ERRORS)
async def positions(request: Request) -> PositionsResponse:
    return PositionsResponse(
        accounts=await paper_accounts(request), server_time=request.app.state.clock()
    )


@router.get("/reconciliation", response_model=ReconciliationResponse, responses=_ERRORS)
async def reconciliation(
    request: Request, limit: Annotated[int, Query(ge=1, le=200)] = 50
) -> ReconciliationResponse:
    sessionmaker = request.app.state.sessionmaker
    runs = await reconcile_runs(sessionmaker, limit=limit)
    rows = await stored_mismatches(sessionmaker, open_only=False, limit=200)
    # Open mismatches first, then the newest.
    rows = sorted(rows, key=lambda m: (m.resolved_at is not None, -m.id))
    return ReconciliationResponse(
        runs=[
            ReconcileRunOut(
                id=r.id,
                venue=r.venue,
                account=r.account,
                trigger=r.trigger,  # type: ignore[arg-type]
                started_at=r.started_at,
                finished_at=r.finished_at,
                ok=r.ok,
                mismatch_count=r.mismatch_count,
                error=r.error,
            )
            for r in runs
        ],
        mismatches=[
            MismatchOut(
                id=m.id,
                run_id=m.run_id,
                venue=m.venue,
                account=m.account,
                kind=m.kind,
                severity=m.severity,  # type: ignore[arg-type]
                symbol=m.symbol,
                client_id=m.client_id,
                grid_ids=list(m.grid_ids),
                message=m.message,
                created_at=m.created_at,
                resolved_at=m.resolved_at,
            )
            for m in rows
        ],
        server_time=request.app.state.clock(),
    )


@router.post(
    "/reconciliation/run", status_code=202, response_model=ReconcileStarted, responses=_ERRORS
)
async def run_reconciliation(request: Request) -> ReconcileStarted:
    om = request.app.state.orders
    keys = list(om.trading_adapters())
    for venue, account in keys:
        om.request_reconcile(venue, account, "manual")
    return ReconcileStarted(started=bool(keys))


@router.post("/paper/reset", response_model=PaperResetResponse, responses=_ERRORS)
async def paper_reset(request: Request, body: PaperResetRequest) -> PaperResetResponse:
    """Reset the paper accounts (all venues, or one): DISARMED, every grid off, no live order
    record (unknown outcomes included), and no halted paper venue among them. Keeps the order
    and fill history and the id sequences (D-123).

    Venue by venue: each venue's paper accounts, then the grids' inventory on that venue. If a
    venue fails half-way (it halted meanwhile, its store failed), the venues before it stay
    reset WITH their grids, the rest are untouched, and the 409 names both lists."""
    state = request.app.state
    controller: EngineController = state.engine_control
    if body.confirm != "RESET":
        raise ApiError(422, "reset_confirm_mismatch", MSG_RESET_CONFIRM)
    if state.engine_state.trading_mode != TradingMode.PAPER:
        raise ApiError(409, "not_paper_mode", MSG_NOT_PAPER)
    if not controller.lease_held():
        raise ApiError(409, "no_trading_lease", MSG_NO_LEASE)
    broker = state.paper
    reasons: list[str] = []
    if broker is None:
        reasons.append(MSG_NO_PAPER)
    engine = state.engine_state
    if engine.arm_state != ArmState.DISARMED or engine.kill_state == KillState.RUNNING:
        reasons.append("The engine must be DISARMED.")
    grids = await list_grids(state.sessionmaker)
    if any(grid.enabled for grid in grids):
        reasons.append("Switch every grid off first.")
    live = len(state.orders.open_orders())
    if live:
        reasons.append(f"{live} orders are still open or have an unknown outcome.")
    venues: list[VenueId] = []
    if broker is not None:
        venues = [VenueId(body.venue)] if body.venue is not None else list(broker.venues)
        # A halted venue cannot reset (its worker refuses every job): say so up front rather
        # than reset the venues before it and then fail half-way.
        halted = broker.halted()
        reasons.extend(
            MSG_RESET_HALTED.format(venue=_venue_name(venue), reason=halted[venue])
            for venue in venues
            if venue in halted
        )
    if reasons:
        raise ApiError(409, "paper_reset_refused", MSG_RESET_REFUSED, extra={"reasons": reasons})
    # One venue at a time, each with its grids: the paper accounts of a venue and the grids'
    # inventory on it are reset together, so a failure (or a crash) never leaves the grids
    # describing positions their paper account no longer has (they are separate transactions:
    # the gap is at most one venue, and the answer names it).
    done: list[VenueId] = []
    equity_before = Decimal("0")
    realized_before = Decimal("0")
    failure: list[str] = []
    for venue in venues:
        try:
            report = await broker.reset(venue)
        except PaperResetRefused as exc:
            failure = list(exc.reasons)
            break
        except VenueUnavailable as exc:  # halted (or stopped) meanwhile
            failure = [str(exc) or MSG_RESET_UNAVAILABLE.format(venue=_venue_name(venue))]
            break
        done.append(venue)  # its paper accounts are reset from here on
        equity_before += report.equity_before_usd
        realized_before += report.realized_before_usd
        try:
            await state.supervisor.reset_inventory(venue)
        except Exception as exc:
            logger.exception("Paper reset: the grids on %s could not be reset", venue.value)
            failure = [
                MSG_RESET_GRIDS_FAILED.format(venue=_venue_name(venue), error=type(exc).__name__)
            ]
            break
    if done:
        # The paper ledger's realised PnL is before fees (the grids' is after them): say so.
        message = (
            f"Paper accounts reset ({_names(done)}): equity before ${fixed2(equity_before)}, "
            f"realised before fees ${fixed2(realized_before)}"
        )
        await log_event(state.sessionmaker, "warning", "engine", message, now=state.clock())
        controller.alerts.alert("paper_reset", "info", "Paper accounts reset", message)
    if failure:
        not_done = [venue for venue in venues if venue not in done]
        if done:
            failure.append(MSG_RESET_PARTIAL.format(done=_names(done), not_done=_names(not_done)))
        raise ApiError(
            409,
            "paper_reset_refused",
            MSG_RESET_INCOMPLETE if done else MSG_RESET_REFUSED,
            extra={"reasons": failure},
        )
    return PaperResetResponse(accounts=await paper_accounts(request))


def _venue_name(venue: VenueId) -> str:
    return get_venue(VenueId(venue)).name


def _names(venues: Iterable[VenueId]) -> str:
    return ", ".join(_venue_name(venue) for venue in venues) or "none"
