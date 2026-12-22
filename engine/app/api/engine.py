"""/api/engine: arm, disarm, the kill switch, re-arm and park settings, Discord (contract §11.1).

Every route needs a session; the state-changing ones also pass the Origin check (the
middleware). Arming needs the exact text ``ARM`` and is refused in TRADING_MODE=live, without
the trading lease, while the kill switch runs, before the boot reconciliation finished, and
while an order with this engine's client id but no record is open (§10.7). The kill switch is
refused (409 ``no_trading_lease``) on an engine that never held the trading lease: it cannot
reach the trading engine's orders. The Discord webhook URL is accepted here but never sent
back: only its last 4 characters (D-122).

The re-arm, park-far-exits and Discord settings are refused (409 ``no_trading_lease``) on an
engine that does not hold the trading lease (review fix, round 2): the engine that trades reads
them once at its start, so a value saved from a second engine's page would look active there
while the trading engine kept its old webhook and defaults until its next restart.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.alerts.discord import mask_webhook, validate_discord_url
from app.api.schemas import (
    DiscordTestResponse,
    DiscordWebhookRequest,
    EngineArmRequest,
    EngineControlStatus,
    EngineSettingsUpdate,
    ErrorEnvelope,
)
from app.auth.deps import require_session, require_session_no_write
from app.core.errors import ApiError
from app.db.event_log import log_event
from app.engine.control import EngineController
from app.engine.state import ArmRefused, KillRefused
from app.grid.numeric import canon

router = APIRouter(prefix="/api/engine", tags=["engine"], dependencies=[Depends(require_session)])
# The kill switch has its own router: its session check only reads (no "last used" write), so
# a database that is slow to write never holds the emergency cancel back (§10.6).
kill_router = APIRouter(
    prefix="/api/engine", tags=["engine"], dependencies=[Depends(require_session_no_write)]
)

_ERRORS = {
    401: {"model": ErrorEnvelope},
    403: {"model": ErrorEnvelope},
    409: {"model": ErrorEnvelope},
    422: {"model": ErrorEnvelope},
    503: {"model": ErrorEnvelope},
}

MSG_DISCORD_INVALID = "Paste a Discord webhook URL (https://discord.com/api/webhooks/…)."
MSG_DISCORD_NOT_CONFIGURED = "No Discord webhook is set: paste one first."
MSG_OPERATOR_DISARM = "Disarmed by the operator"
MSG_NO_LEASE_SETTINGS = (
    "This engine does not hold the trading lease: another engine is running on this database, "
    "and only that engine uses the re-arm, park-far-exits and Discord settings. Change them on "
    "the engine that holds the lease (this one would not apply them until it restarts)."
)
# The same refusal on an engine that held the lease and lost it (it is trying to get it back):
# "another engine is running" may not be true there, so it gets its own sentence.
MSG_LEASE_LOST_SETTINGS = (
    "This engine lost its trading lease and is trying to get it back. Change the re-arm, "
    "park-far-exits and Discord settings once it holds the lease again (see the engine status)."
)

# The HTTP status of every arm refusal (§11.1).
_ARM_STATUS = {
    "arm_confirm_mismatch": 422,
    "market_data_disabled": 503,
}


def _controller(request: Request) -> EngineController:
    return request.app.state.engine_control


def _require_lease(controller: EngineController) -> None:
    """409 ``no_trading_lease`` unless this engine holds the trading lease (also while a lease
    it held is lost): its settings would not reach the engine that trades."""
    if not controller.lease_held():
        message = MSG_LEASE_LOST_SETTINGS if controller.lease_lost else MSG_NO_LEASE_SETTINGS
        raise ApiError(409, "no_trading_lease", message)


def arm_error(exc: ArmRefused) -> ApiError:
    """The envelope of an arm refusal, with every reason."""
    return ApiError(
        _ARM_STATUS.get(exc.code, 409),
        exc.code,
        exc.message,
        extra={"reasons": list(exc.reasons)},
    )


async def _log(request: Request, level: str, message: str) -> None:
    await log_event(
        request.app.state.sessionmaker, level, "engine", message, now=request.app.state.clock()
    )


@router.get("", response_model=EngineControlStatus, responses=_ERRORS)
async def engine_status(request: Request) -> EngineControlStatus:
    return _controller(request).status()


@router.post("/arm", response_model=EngineControlStatus, responses=_ERRORS)
async def arm(request: Request, body: EngineArmRequest) -> EngineControlStatus:
    controller = _controller(request)
    try:
        report = await controller.arm(body.confirm, by="operator")
    except ArmRefused as exc:
        raise arm_error(exc) from None
    return controller.status(arm_report=report)


@router.post("/disarm", response_model=EngineControlStatus, responses=_ERRORS)
async def disarm(request: Request) -> EngineControlStatus:
    controller = _controller(request)
    await controller.disarm(MSG_OPERATOR_DISARM, by="operator")
    return controller.status()


@kill_router.post("/kill", status_code=202, response_model=EngineControlStatus, responses=_ERRORS)
async def kill(request: Request) -> EngineControlStatus:
    """The kill switch. 409 ``no_trading_lease`` on an engine that never held the trading
    lease: it cannot reach the trading engine's orders (use the kill switch there)."""
    controller = _controller(request)
    try:
        await controller.kill(by="operator")
    except KillRefused as exc:
        raise ApiError(409, exc.code, exc.message) from None
    return controller.status()


@router.put("/settings", response_model=EngineControlStatus, responses=_ERRORS)
async def update_settings(request: Request, body: EngineSettingsUpdate) -> EngineControlStatus:
    controller = _controller(request)
    _require_lease(controller)
    store = controller.store
    if body.auto_rearm is not None:
        if not body.auto_rearm:
            # Intent first (D-132): this start's re-arm is cancelled in memory BEFORE the
            # write, so a slow or failing write can never let the re-arm task arm meanwhile.
            # The stored setting (and the status) follows the database: a failed write answers
            # an error and keeps saying ON, because a restart would read ON.
            controller.cancel_rearm_by_setting()
        await store.set_auto_rearm(body.auto_rearm)
        await _log(
            request,
            "info",
            f"Re-arm after restart switched {'on' if body.auto_rearm else 'off'}",
        )
    if body.park_far_exits_bps is not None:
        await store.set_park_far_exits_bps(body.park_far_exits_bps)
        await _log(request, "info", f"Park far exits set to {canon(body.park_far_exits_bps)} bps")
    return controller.status()


@router.put("/discord", response_model=EngineControlStatus, responses=_ERRORS)
async def set_discord(request: Request, body: DiscordWebhookRequest) -> EngineControlStatus:
    controller = _controller(request)
    _require_lease(controller)
    url = body.url.strip()
    if not validate_discord_url(url):
        # Never echo the value back: it may be a real webhook with a typo.
        raise ApiError(422, "discord_url_invalid", MSG_DISCORD_INVALID)
    await controller.store.set_discord_webhook_url(url)
    controller.alerts.webhook_changed()
    await _log(request, "info", f"Discord webhook set ({mask_webhook(url)})")
    return controller.status()


@router.delete("/discord", response_model=EngineControlStatus, responses=_ERRORS)
async def remove_discord(request: Request) -> EngineControlStatus:
    controller = _controller(request)
    _require_lease(controller)
    await controller.store.set_discord_webhook_url(None)
    controller.alerts.webhook_changed()
    await _log(request, "info", "Discord webhook removed (the environment's, if any, applies)")
    return controller.status()


@router.post("/discord/test", response_model=DiscordTestResponse, responses=_ERRORS)
async def test_discord(request: Request) -> DiscordTestResponse:
    controller = _controller(request)
    _require_lease(controller)
    alerts = controller.alerts
    if not alerts.status().configured:
        raise ApiError(409, "discord_not_configured", MSG_DISCORD_NOT_CONFIGURED)
    ok, message = await alerts.test()
    return DiscordTestResponse(ok=ok, message=message)
