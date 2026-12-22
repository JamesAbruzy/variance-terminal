"""/api/grids: save, list, edit and delete grids, preview one, and run them (Phase 3 contract
§9.5, Phase 4 contract §11.3).

Saving a grid never sends an order by itself. Switching a grid ON (``/enable``) hands it to the
grid runner, which trades on PAPER only while the engine is also ARMED (both switches must be
on, spec safety rule 1). Switching it OFF (``/disable`` or ``/cancel``) cancels its open orders;
its position stays.

Save (create and update), in this order:
1. pydantic validates the request (422 ``validation_error`` with ``fields``);
2. update only: the grid exists (404), its venue, account, symbol and market type are
   unchanged (422 ``grid_identity_changed``) and the revision matches (409 ``grid_conflict``);
3. the market's rules must be loaded (503 / 404, the market-data errors);
4. the engine's own maths previews the grid without a book: any error issue (a rung below
   the venue's minimum, prices that collide, leverage above the market's maximum, a
   take-profit below the account's maker fee for this market type, ...) is a 422
   ``grid_invalid`` with every issue, so a grid the order gate would refuse is never saved
   (D-085, spec safety rule 8);
5. the row is written and the stored grid returned. A switched-on grid reloads at once: its
   bids are cancelled and re-placed from the new ladder, held positions keep their
   take-profits (D-127); while it finishes a stop loss or switches off: 409 ``grid_busy``.
   If the new settings would put its stop loss at or above the price while it holds
   inventory (the stop would fire and sell at market the moment they apply; the grid
   runner's own ``stop_check`` decides): 409 ``grid_stop_would_fire``, unless
   ``?confirm_stop=true`` (switching on a grid saved while off asks the same).

Delete refuses a grid that is ON, has open orders or fills still being applied (409
``grid_running``), and asks once more when it still holds inventory (409
``grid_has_inventory`` unless ``?confirm_inventory=true``).

The preview runs steps 1 and 3, then the maths against the request's book and ticker, or the
engine's live ones when the request has no ``market``. Issues never make a preview fail.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Request, Response

from app.api.schemas import (
    ErrorEnvelope,
    GridCreateRequest,
    GridEnableOut,
    GridListResponse,
    GridOut,
    GridPreviewRequest,
    GridPreviewResponse,
    GridRuntimeDetail,
    GridRuntimeSummary,
    GridUpdateRequest,
)
from app.api.trading import as_model, fill_out, order_out
from app.auth.deps import require_session
from app.core.errors import MSG_INTERNAL_ERROR, ApiError
from app.db.event_log import log_event
from app.db.models import GridRuntimeRow
from app.domain.enums import MarketType, TradingMode, VenueId
from app.domain.models import MarketMeta
from app.domain.symbols import parse_symbol
from app.engine.market_data.errors import (
    MSG_MARKET_DATA_DISABLED,
    MarketDataDisabled,
    UnknownMarket,
    VenueNotAvailable,
)
from app.engine.market_data.hub import MarketDataHub
from app.grid.config import GridConfig
from app.grid.maths import (
    BookSnapshot,
    MarketContext,
    PreviewResult,
    TickerPrices,
    blocking_issues,
    preview_grid,
)
from app.grid.numeric import canon
from app.grid.status import GridStatus
from app.grid.store import (
    GridConflict,
    GridIdentityChanged,
    GridNotFound,
    GridRecord,
    GridRowInvalid,
    count_grids,
    create_grid,
    delete_grid,
    get_grid,
    grid_label,
    list_grids,
    update_grid,
)
from app.orders.queries import recent_fills, recent_orders
from app.strategies.grid.stoploss import StopPriceUnknown
from app.venues.limits import maker_fee, max_open_orders_per_market
from app.venues.registry import get_venue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/grids", tags=["grids"], dependencies=[Depends(require_session)])

_ERRORS = {
    401: {"model": ErrorEnvelope},
    403: {"model": ErrorEnvelope},
    404: {"model": ErrorEnvelope},
    409: {"model": ErrorEnvelope},
    422: {"model": ErrorEnvelope},
    500: {"model": ErrorEnvelope},
    503: {"model": ErrorEnvelope},
}

MSG_GRID_INVALID = "This grid cannot be saved: {message}"
MSG_IDENTITY_CHANGED = (
    "A grid's venue, account, symbol and market type cannot change. Create a new grid instead."
)
MSG_LIVE_ENABLE = (
    "Switching a grid on is refused while TRADING_MODE=live: live trading arrives in Phase 5. "
    "Set TRADING_MODE=paper to trade on paper."
)
MSG_NO_LEASE = (
    "This engine does not hold the trading lease: another engine is running on this database, "
    "and only that engine can switch grids on or off or change a running grid."
)
MSG_CANNOT_START = "Grid {id} cannot start: {first}"
MSG_MARKET_BUSY = (
    "Grid {other} already trades {what} on {venue} with account {account}: one switched-on "
    "grid per market and account until per-grid sub-accounts (Phase 5)."
)
MSG_GRID_BUSY = "Grid {id} is {what}; save again once it has finished."
MSG_GRID_RUNNING = "Switch grid {id} off first; it has {n} open orders."
MSG_GRID_SETTLING = "Switch grid {id} off first; its last fills are still being applied."
MSG_HAS_INVENTORY = (
    "Grid {id} still holds {q} {base}: deleting it leaves that position unmanaged on the paper "
    "account."
)
MSG_NO_POSITION_MISMATCH = "Grid {id} has no open position mismatch: there is nothing to adopt."
MSG_ADOPT_REFUSED = "Grid {id} cannot adopt the account's position."
MSG_OPERATOR_OFF = "Switched off by the operator"
# A save (or switching on with saved changes) that would fire the stop loss at once: the grid
# would sell what it holds at market the moment the new settings apply (§9.8, §9.10). Whether
# it would is the runner's answer (``GridSupervisor.stop_check``, the stop rules a reload
# really applies); these sentences frame it, or stand in for it when it cannot tell.
MSG_STOP_ENABLE_LEAD = "Switching grid {id} on applies its saved settings. "
MSG_STOP_FIX = (
    " Move the range or the stop loss below the price, or {again} with confirm_stop=true to "
    "accept that."
)
MSG_STOP_NO_PRICE = (
    "Grid {id} holds {held} and there is no live price to check its new stop loss against: "
    "the stop could fire at once and sell that position at market."
)
MSG_STOP_NO_PRICE_FIX = " Wait for the price, or {again} with confirm_stop=true to accept that."
MSG_STOP_UNCHECKED = (
    "Grid {id} holds {held}, and whether its new stop loss would fire at once could not be "
    "checked ({error}): it could sell that position at market."
)
MSG_STOP_UNCHECKED_FIX = " Try again, or {again} with confirm_stop=true to accept that."
# The event log's record of a confirmed refusal ({reason}: the refusal's first part).
MSG_STOP_OVERRIDDEN = "Grid {id} {what} with confirm_stop=true, accepted by the operator: {reason}"

# Grid ids are database integers: anything outside 1..2^31-1 cannot exist (and would overflow
# a Postgres INTEGER), so it is a 422 before any query.
GridId = Annotated[int, Path(ge=1, le=2_147_483_647)]


# --------------------------------------------------------------------------- helpers


def _hub(request: Request) -> MarketDataHub:
    return request.app.state.market_data


def _venue_name(venue: VenueId | str) -> str:
    try:
        return get_venue(VenueId(venue)).name
    except ValueError:
        return str(venue)


def _not_found(grid_id: int) -> ApiError:
    return ApiError(404, "grid_not_found", f"Grid {grid_id} does not exist.")


def _conflict(exc: GridConflict) -> ApiError:
    return ApiError(409, "grid_conflict", str(exc))


def _row_invalid(exc: GridRowInvalid) -> ApiError:
    # One log line naming the grid; the browser gets the generic 500 (never stored values).
    logger.error("Grid %d cannot be read: %s", exc.grid_id, exc)
    return ApiError(500, "internal_error", MSG_INTERNAL_ERROR)


def _market_meta(request: Request, config: GridConfig) -> MarketMeta:
    """The market's rules from the market data hub, or the market-data error (Part 3)."""
    try:
        return _hub(request).market_meta(config.venue, config.symbol)
    except MarketDataDisabled:
        raise ApiError(503, "market_data_disabled", MSG_MARKET_DATA_DISABLED) from None
    except VenueNotAvailable as exc:
        raise ApiError(503, "venue_unavailable", str(exc)) from None
    except UnknownMarket as exc:
        raise ApiError(404, "unknown_market", str(exc)) from None


def _account_market(
    request: Request,
    meta: MarketMeta,
    book: BookSnapshot | None,
    ticker: TickerPrices | None,
) -> MarketContext:
    """The market as THIS account sees it: the venue's open-order cap and the maker fee for
    this market type (``app.venues.limits``; in PAPER mode the paper fee, §10.14), with the
    given book and ticker. The browser takes the same values from ``GET /api/venues``."""
    settings = request.app.state.settings
    return MarketContext(
        meta=meta,
        book=book,
        ticker=ticker,
        venue_order_cap=max_open_orders_per_market(settings, meta.venue),
        maker_fee=maker_fee(settings, meta.venue, meta.market_type),
    )


def _check_savable(request: Request, config: GridConfig) -> PreviewResult:
    """Steps 3 and 4 of Save: the market's rules, then the maths without a book."""
    market = _account_market(request, _market_meta(request, config), None, None)
    result = preview_grid(config, market)
    errors = blocking_issues(result)
    if errors:
        raise ApiError(
            422,
            "grid_invalid",
            MSG_GRID_INVALID.format(message=errors[0].message),
            extra={"issues": [issue.model_dump(mode="json") for issue in result.issues]},
        )
    return result


def _supervisor(request: Request) -> Any:
    return request.app.state.supervisor


def runtime_summaries(supervisor: Any) -> dict[int, Any]:
    """Every grid's summary from the runner (one call), {} when it cannot report."""
    if supervisor is None:
        return {}
    try:
        return dict(supervisor.summaries())
    except Exception:
        logger.exception("The grid runner could not report its grids")
        return {}


def summary_of(summaries: dict[int, Any], grid_id: int, status: Any) -> GridRuntimeSummary:
    """A grid's summary from ``runtime_summaries``, or zeros and nulls for one that never
    ran."""
    summary = summaries.get(grid_id)
    if summary is None:
        return GridRuntimeSummary.never_ran(GridStatus(status))
    return as_model(summary, GridRuntimeSummary)


def runtime_summary(supervisor: Any, grid_id: int, status: Any) -> GridRuntimeSummary:
    """The runner's summary of one grid, or zeros and nulls for one that never ran."""
    return summary_of(runtime_summaries(supervisor), grid_id, status)


def _out_fields(
    record: GridRecord, request: Request, summaries: dict[int, Any] | None = None
) -> dict[str, Any]:
    if summaries is None:
        summaries = runtime_summaries(_supervisor(request))
    runtime = summary_of(summaries, record.id, record.status)
    return {
        "id": record.id,
        "revision": record.revision,
        # The runner's live status when it reports the grid (the stored column is written on
        # its next tick, so right after a switch it still says the old state); the stored one
        # otherwise. The same rule as the WebSocket's grids_runtime, so the two agree.
        "status": runtime.status,
        "enabled": record.enabled,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "config": record.config,
        "runtime": runtime,
    }


def _out(record: GridRecord, request: Request, summaries: dict[int, Any] | None = None) -> GridOut:
    return GridOut(**_out_fields(record, request, summaries))


async def _load(request: Request, grid_id: int) -> GridRecord:
    try:
        return await get_grid(request.app.state.sessionmaker, grid_id)
    except GridNotFound:
        raise _not_found(grid_id) from None
    except GridRowInvalid as exc:
        raise _row_invalid(exc) from None


async def _refresh_total(request: Request) -> None:
    """``grids_total`` on the status strip: the number of saved grids."""
    request.app.state.engine_state.grids_total = await count_grids(request.app.state.sessionmaker)


async def _log(
    request: Request, grid_id: int, venue: str, symbol: str, message: str, level: str = "info"
) -> None:
    # Only the grid's id, venue and symbol in the data: never the config or anything else.
    await log_event(
        request.app.state.sessionmaker,
        level,
        f"grid:{grid_id}",
        message,
        {"grid_id": grid_id, "venue": venue, "symbol": symbol},
        now=request.app.state.clock(),
    )


async def _refresh_live_rows(request: Request) -> None:
    """After a switch ON or OFF: the engine loop re-reads the grid list now, so the next
    WebSocket ``grids_runtime`` push already carries the new ``enabled`` (it would otherwise
    lag up to a second behind this answer). A failure only costs that second."""
    refresh = getattr(getattr(request.app.state, "engine_loop", None), "refresh_grid_rows", None)
    if not callable(refresh):
        return
    try:
        await refresh()
    except Exception as exc:
        logger.warning("The grid list could not be refreshed (%s)", type(exc).__name__)


def _require_lease(request: Request) -> None:
    if not request.app.state.engine_control.lease_held():
        raise ApiError(409, "no_trading_lease", MSG_NO_LEASE)


def _base(config: GridConfig) -> str:
    return parse_symbol(config.symbol).base


def _market_busy(record: GridRecord, others: list[GridRecord]) -> ApiError | None:
    """D-110: another switched-on grid on the same market (spot: the same base asset) and
    account. Checked here for its own error code; the runner checks it again."""
    config = record.config
    for other in others:
        if other.id == record.id or not other.enabled:
            continue
        theirs = other.config
        if (theirs.venue, theirs.account) != (config.venue, config.account):
            continue
        if config.market_type == MarketType.SPOT and theirs.market_type == MarketType.SPOT:
            same = _base(theirs) == _base(config)
            what = f"{_base(config)} spot"
        else:
            same = theirs.symbol == config.symbol
            what = config.symbol
        if same:
            return ApiError(
                409,
                "grid_market_busy",
                MSG_MARKET_BUSY.format(
                    other=other.id,
                    what=what,
                    venue=_venue_name(config.venue),
                    account=config.account,
                ),
            )
    return None


def _is_grid_busy(exc: BaseException) -> bool:
    """The runner's ``GridBusy`` (§9.2), recognised by name so this module does not import
    the runner package."""
    return type(exc).__name__ == "GridBusy"


def _busy_what(request: Request, grid_id: int) -> str:
    summary = runtime_summary(_supervisor(request), grid_id, GridStatus.STOPPED)
    return "finishing its stop loss" if summary.mode == "stop_exit" else "switching off"


def _issue_json(issue: Any) -> dict[str, Any]:
    dump = getattr(issue, "model_dump", None)
    if callable(dump):
        return dict(dump(mode="json"))
    return {"code": "issue", "severity": "error", "message": str(issue)}


# --------------------------------------------------------------------------- stop-loss check


@dataclasses.dataclass(frozen=True)
class StopRefusal:
    """Why a save or a switch-on would (or might) fire the stop loss at once."""

    reason: str  # what the stop would do (the event log keeps it when the operator confirms)
    fix: str  # what the operator can do about it

    @property
    def message(self) -> str:
        """The 409 ``grid_stop_would_fire`` message."""
        return self.reason + self.fix


def stop_refusal(
    supervisor: Any, grid_id: int, record: GridRecord, *, enabling: bool
) -> StopRefusal | None:
    """Would applying ``record``'s settings fire the grid's stop loss at once? Saving a
    switched-on grid reloads it (§9.10), and switching a grid on applies the settings saved
    while it was off: a stop at or above the price then fires at once and sells what the grid
    holds at market, although the price did not move. The refusal when it would, or when that
    cannot be ruled out; else None.

    Whether it would is the runner's own answer (``stop_check``): the stop rules a reload
    really applies (a new ladder counts only once the price has reached it, a dynamic grid
    keeps the range it moved to, every older ladder still holding lots keeps anchoring the
    stop). A second copy of those rules here would disagree with the runner: it would refuse
    a range dragged above the price, which fires nothing, and could miss what does.

    Fail closed while the grid holds something: no price to compare with, or a check that
    could not run, asks for confirmation as well. A grid that holds nothing is not asked: a
    stop that fires then only cancels its bids and stops it, and sells nothing."""
    if record.config.risk.stop_loss_bps is None:
        return None
    again = "switch it on" if enabling else "save again"
    summary = runtime_summary(supervisor, grid_id, record.status)
    holding = summary.inventory_size > 0 or summary.settling_rungs > 0
    check = getattr(supervisor, "stop_check", None)
    try:
        if not callable(check):
            raise LookupError("the grid runner has no stop check")
        sentence = check(grid_id, record)
    except StopPriceUnknown:
        # The runner holds something and has no live price right now: nothing rules a firing
        # stop out (a switched-off grid's last price can be from before it was switched off).
        # The runner raises this only while it holds something, so it is asked whatever the
        # summary (which can lag the runner) says.
        return StopRefusal(
            MSG_STOP_NO_PRICE.format(id=grid_id, held=_held(summary, record.config)),
            MSG_STOP_NO_PRICE_FIX.format(again=again),
        )
    except Exception as exc:
        logger.exception("Grid %d: the stop-loss check could not run", grid_id)
        if not holding:
            return None
        return StopRefusal(
            MSG_STOP_UNCHECKED.format(
                id=grid_id, held=_held(summary, record.config), error=type(exc).__name__
            ),
            MSG_STOP_UNCHECKED_FIX.format(again=again),
        )
    if sentence:
        lead = MSG_STOP_ENABLE_LEAD.format(id=grid_id) if enabling else ""
        return StopRefusal(lead + str(sentence), MSG_STOP_FIX.format(again=again))
    if holding and summary.ref_price is None:
        # The runner has no price yet (its check needs one): nothing rules a firing stop out.
        return StopRefusal(
            MSG_STOP_NO_PRICE.format(id=grid_id, held=_held(summary, record.config)),
            MSG_STOP_NO_PRICE_FIX.format(again=again),
        )
    return None


def _held(summary: GridRuntimeSummary, config: GridConfig) -> str:
    """What the grid holds, for the stop sentences ("0.4 SOL")."""
    if summary.inventory_size > 0:
        return f"{canon(summary.inventory_size)} {_base(config)}"
    return f"the {_base(config)} it bought whose fills are still being applied"


async def _pending_revision(request: Request, record: GridRecord) -> bool:
    """True when the grid last ran with an older revision of its settings than the stored
    one (it was saved while switched off): switching it on applies the new settings."""
    async with request.app.state.sessionmaker() as session:
        runtime = await session.get(GridRuntimeRow, record.id)
    return runtime is not None and runtime.config_revision != record.revision


# --------------------------------------------------------------------------- routes


@router.get("", response_model=GridListResponse, responses=_ERRORS)
async def list_all(request: Request) -> GridListResponse:
    try:
        records = await list_grids(request.app.state.sessionmaker)
    except GridRowInvalid as exc:
        raise _row_invalid(exc) from None
    summaries = runtime_summaries(_supervisor(request))
    return GridListResponse(grids=[_out(record, request, summaries) for record in records])


@router.post("", status_code=201, response_model=GridOut, responses=_ERRORS)
async def create(request: Request, body: GridCreateRequest) -> GridOut:
    config = body.config
    result = _check_savable(request, config)
    record = await create_grid(request.app.state.sessionmaker, config, request.app.state.clock())
    await _refresh_total(request)
    await _log(
        request,
        record.id,
        config.venue.value,
        config.symbol,
        f"Grid {record.id} created: {config.symbol} on {_venue_name(config.venue)}, "
        f"{config.grid_type}, {result.ladder.rungs} rungs, ${canon(config.total_usd)}",
    )
    return _out(record, request)


# Declared before the /{grid_id} routes so "preview" is never read as a grid id.
@router.post("/preview", response_model=GridPreviewResponse, responses=_ERRORS)
async def preview(request: Request, body: GridPreviewRequest) -> GridPreviewResponse:
    config = body.config
    meta = _market_meta(request, config)
    book: BookSnapshot | None
    ticker: TickerPrices | None
    if body.market is None:
        # The engine's own live data, with the hub's "only live data" rules (D-071).
        hub = _hub(request)
        live_book = hub.live_book(config.venue, config.symbol)
        live_ticker = hub.live_ticker(config.venue, config.symbol)
        book = None if live_book is None else BookSnapshot.from_order_book(live_book)
        ticker = (
            None
            if live_ticker is None
            else TickerPrices(mid=live_ticker.mid, last=live_ticker.last, mark=live_ticker.mark)
        )
        source = "live"
    else:
        book = None if body.market.book is None else body.market.book.snapshot()
        ticker = None if body.market.ticker is None else body.market.ticker.prices()
        source = "request"
    market = _account_market(request, meta, book, ticker)
    return GridPreviewResponse(source=source, result=preview_grid(config, market))


@router.get("/{grid_id}", response_model=GridOut, responses=_ERRORS)
async def read(request: Request, grid_id: GridId) -> GridOut:
    return _out(await _load(request, grid_id), request)


@router.put("/{grid_id}", response_model=GridOut, responses=_ERRORS)
async def replace(
    request: Request,
    grid_id: GridId,
    body: GridUpdateRequest,
    confirm_stop: Annotated[bool, Query()] = False,
) -> GridOut:
    """Save a grid's settings. A switched-on grid reloads at once; if that would put its stop
    loss at or above the price while it holds inventory (the stop would fire and sell at
    market), 409 ``grid_stop_would_fire`` unless ``confirm_stop=true``."""
    config = body.config
    current = await _load(request, grid_id)
    old, new = current.config, config
    if (old.venue, old.account, old.symbol, old.market_type) != (
        new.venue,
        new.account,
        new.symbol,
        new.market_type,
    ):
        raise ApiError(422, "grid_identity_changed", MSG_IDENTITY_CHANGED)
    if current.revision != body.revision:
        raise _conflict(GridConflict(grid_id, current.revision))
    _check_savable(request, config)
    if current.enabled:
        # A running grid reloads at once (D-127): only the engine that runs it can do that.
        _require_lease(request)
    supervisor = _supervisor(request)
    overridden: str | None = None  # the refusal the operator confirmed past
    try:
        # The guard refuses (GridBusy) while the grid finishes a stop loss or switches off,
        # and waits while a range move holds the runner. Switching on and off take the same
        # lock, so whether the grid is on cannot change from here to the reload, and the
        # runner the stop check reads cannot move meanwhile.
        async with supervisor.reload_guard(grid_id):
            stored = await _load(request, grid_id)
            if stored.enabled:
                refusal = stop_refusal(
                    supervisor, grid_id, dataclasses.replace(stored, config=config), enabling=False
                )
                if refusal is not None:
                    if not confirm_stop:
                        raise ApiError(409, "grid_stop_would_fire", refusal.message)
                    overridden = refusal.reason
            record = await _write_update(request, grid_id, body.revision, config)
            if record.enabled:
                await supervisor.reload(grid_id, record)
    except ApiError:
        raise
    except Exception as exc:
        if _is_grid_busy(exc):
            raise ApiError(
                409,
                "grid_busy",
                MSG_GRID_BUSY.format(id=grid_id, what=_busy_what(request, grid_id)),
            ) from None
        raise
    await _log(
        request,
        grid_id,
        config.venue.value,
        config.symbol,
        f"Grid {grid_id} updated (revision {record.revision})",
    )
    if overridden is not None:
        await _log(
            request,
            grid_id,
            config.venue.value,
            config.symbol,
            MSG_STOP_OVERRIDDEN.format(id=grid_id, what="saved", reason=overridden),
            level="warning",
        )
    return _out(record, request)


async def _write_update(
    request: Request, grid_id: int, revision: int, config: GridConfig
) -> GridRecord:
    try:
        return await update_grid(
            request.app.state.sessionmaker,
            grid_id,
            revision,
            config,
            request.app.state.clock(),
        )
    except GridNotFound:
        raise _not_found(grid_id) from None
    except GridIdentityChanged:
        raise ApiError(422, "grid_identity_changed", MSG_IDENTITY_CHANGED) from None
    except GridConflict as exc:  # another tab saved between the check and the write
        raise _conflict(exc) from None
    except GridRowInvalid as exc:
        raise _row_invalid(exc) from None


@router.delete("/{grid_id}", status_code=204, response_class=Response, responses=_ERRORS)
async def remove(
    request: Request,
    grid_id: GridId,
    confirm_inventory: Annotated[bool, Query()] = False,
) -> Response:
    """Delete a grid that is OFF, with no open order and no fill still being applied. A grid
    that still holds inventory needs ``confirm_inventory=true``: that position then stays on
    the paper account with nobody managing it. A row whose config no longer validates can
    still be deleted (its identity columns are enough)."""
    sessionmaker = request.app.state.sessionmaker
    try:
        venue, symbol = await grid_label(sessionmaker, grid_id)
    except GridNotFound:
        raise _not_found(grid_id) from None
    try:
        record: GridRecord | None = await get_grid(sessionmaker, grid_id)
    except GridRowInvalid:
        record = None
    except GridNotFound:
        raise _not_found(grid_id) from None
    status = record.status if record is not None else GridStatus.STOPPED
    summary = runtime_summary(_supervisor(request), grid_id, status)
    # From the database, not memory: also right in an engine without the trading lease.
    open_orders = await recent_orders(sessionmaker, state="open", grid_id=grid_id, limit=500)
    if (record is not None and record.enabled) or open_orders:
        raise ApiError(409, "grid_running", MSG_GRID_RUNNING.format(id=grid_id, n=len(open_orders)))
    if summary.settling_rungs > 0:
        raise ApiError(409, "grid_running", MSG_GRID_SETTLING.format(id=grid_id))
    if summary.inventory_size > 0 and not confirm_inventory:
        raise ApiError(
            409,
            "grid_has_inventory",
            MSG_HAS_INVENTORY.format(
                id=grid_id, q=canon(summary.inventory_size), base=parse_symbol(symbol).base
            ),
        )
    try:
        await delete_grid(sessionmaker, grid_id)
    except GridNotFound:
        raise _not_found(grid_id) from None
    # The runner stops following the deleted grid (its lots no longer count as expected).
    forget = getattr(_supervisor(request), "forget", None)
    if callable(forget):
        await forget(grid_id)
    await _refresh_total(request)
    left = f" (it still held {canon(summary.inventory_size)})" if summary.inventory_size else ""
    await _log(
        request,
        grid_id,
        venue,
        symbol,
        f"Grid {grid_id} deleted: {symbol} on {_venue_name(venue)}{left}",
    )
    return Response(status_code=204)


# --------------------------------------------------------------------------- running grids


@router.post("/{grid_id}/enable", response_model=GridEnableOut, responses=_ERRORS)
async def enable(
    request: Request,
    grid_id: GridId,
    confirm_stop: Annotated[bool, Query()] = False,
) -> GridEnableOut:
    """Switch a grid ON. It trades only while the engine is ARMED too (status ``disarmed``
    until then). The answer's ``warnings`` lists what the arm check warned about (leverage not
    simulated, a paper fee below the venue's default, ...) and, when the grid did not start
    trading, why; each is also written to the grid's event log.

    A grid saved while switched off applies those settings now: if that would put its stop at
    or above the price while it holds inventory, 409 ``grid_stop_would_fire`` unless
    ``confirm_stop=true``."""
    record = await _load(request, grid_id)
    if request.app.state.engine_state.trading_mode == TradingMode.LIVE:
        raise ApiError(409, "live_mode_not_supported", MSG_LIVE_ENABLE)
    _require_lease(request)
    busy = _market_busy(record, await list_grids(request.app.state.sessionmaker))
    if busy is not None:
        raise busy
    config = record.config
    overridden: str | None = None  # the refusal the operator confirmed past
    if await _pending_revision(request, record):
        refusal = stop_refusal(_supervisor(request), grid_id, record, enabling=True)
        if refusal is not None:
            if not confirm_stop:
                raise ApiError(409, "grid_stop_would_fire", refusal.message)
            overridden = refusal.reason
    result = await _supervisor(request).enable(grid_id)
    if not getattr(result, "ok", False):
        reasons = [str(r) for r in getattr(result, "reasons", ())]
        issues = [_issue_json(i) for i in getattr(result, "issues", ())]
        first = reasons[0] if reasons else (issues[0].get("message") if issues else "refused")
        raise ApiError(
            409,
            "grid_cannot_start",
            MSG_CANNOT_START.format(id=grid_id, first=first),
            extra={"reasons": reasons, "issues": issues},
        )
    venue, symbol = config.venue.value, config.symbol
    await _log(request, grid_id, venue, symbol, f"Grid {grid_id} switched ON")
    if overridden is not None:
        await _log(
            request,
            grid_id,
            venue,
            symbol,
            MSG_STOP_OVERRIDDEN.format(id=grid_id, what="switched ON", reason=overridden),
            level="warning",
        )
    # Switched on: what the arm check warned about, and (switched on but not trading) why.
    warnings = [str(w) for w in getattr(result, "warnings", ())]
    not_started = [str(r) for r in getattr(result, "reasons", ())]
    for text in warnings:
        await _log(request, grid_id, venue, symbol, f"Grid {grid_id}: {text}", level="warning")
    if not_started:
        await _log(
            request,
            grid_id,
            venue,
            symbol,
            f"Grid {grid_id} is switched ON but did not start trading: {'; '.join(not_started)}",
            level="warning",
        )
    await _refresh_live_rows(request)
    fields = _out_fields(await _load(request, grid_id), request)
    return GridEnableOut(**fields, warnings=[*warnings, *not_started])


async def _switch_off(request: Request, grid_id: int, what: str) -> GridOut:
    record = await _load(request, grid_id)
    _require_lease(request)
    await _supervisor(request).disable(grid_id, reason=MSG_OPERATOR_OFF)
    config = record.config
    await _log(request, grid_id, config.venue.value, config.symbol, f"Grid {grid_id} {what}")
    await _refresh_live_rows(request)
    return _out(await _load(request, grid_id), request)


@router.post("/{grid_id}/disable", response_model=GridOut, responses=_ERRORS)
async def disable(request: Request, grid_id: GridId) -> GridOut:
    """Switch a grid OFF: its open orders are cancelled (status ``stopping``, then
    ``stopped``); its position stays."""
    return await _switch_off(request, grid_id, "switched OFF")


@router.post("/{grid_id}/cancel", response_model=GridOut, responses=_ERRORS)
async def cancel(request: Request, grid_id: GridId) -> GridOut:
    """The list page's Cancel: the same as switching the grid off."""
    return await _switch_off(request, grid_id, "cancelled (switched OFF)")


@router.post("/{grid_id}/adopt-position", response_model=GridOut, responses=_ERRORS)
async def adopt_position(request: Request, grid_id: GridId) -> GridOut:
    """Make the grid's inventory equal the account's position after a confirmed position
    mismatch (§9.13)."""
    record = await _load(request, grid_id)
    _require_lease(request)
    om = request.app.state.orders
    if not om.open_mismatches(grid_id=grid_id, kinds=frozenset({"position_mismatch"})):
        raise ApiError(409, "no_position_mismatch", MSG_NO_POSITION_MISMATCH.format(id=grid_id))
    try:
        await _supervisor(request).adopt_position(grid_id)
    except Exception as exc:
        if type(exc).__name__ == "NoPositionMismatch":  # resolved meanwhile (the runner's)
            raise ApiError(
                409, "no_position_mismatch", MSG_NO_POSITION_MISMATCH.format(id=grid_id)
            ) from None
        reasons = getattr(exc, "reasons", None)
        if reasons is None and not isinstance(exc, ValueError | LookupError):
            raise
        listed = [str(r) for r in reasons] if reasons is not None else [str(exc)]
        raise ApiError(
            409, "adopt_refused", MSG_ADOPT_REFUSED.format(id=grid_id), extra={"reasons": listed}
        ) from None
    config = record.config
    await _log(
        request,
        grid_id,
        config.venue.value,
        config.symbol,
        f"Grid {grid_id} adopted the account's position",
    )
    return _out(await _load(request, grid_id), request)


@router.get("/{grid_id}/runtime", response_model=GridRuntimeDetail, responses=_ERRORS)
async def runtime(request: Request, grid_id: GridId) -> GridRuntimeDetail:
    """The grid's rungs, orders and fills now (the editor's live rung states)."""
    record = await _load(request, grid_id)
    try:
        detail = _supervisor(request).detail(grid_id)
    except LookupError:
        detail = None
    if detail is not None:
        return as_model(detail, GridRuntimeDetail)
    # A grid with no runner: its stored orders and fills, no rungs.
    sessionmaker = request.app.state.sessionmaker
    orders = await recent_orders(sessionmaker, state="open", grid_id=grid_id, limit=500)
    fills = await recent_fills(sessionmaker, grid_id=grid_id, limit=20)
    return GridRuntimeDetail(
        grid_id=grid_id,
        summary=runtime_summary(_supervisor(request), grid_id, record.status),
        rungs=[],
        carry_over=[],
        orders=[order_out(o) for o in orders],
        fills=[fill_out(f) for f in fills],
    )
