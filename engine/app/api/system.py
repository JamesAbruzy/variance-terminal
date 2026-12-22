"""GET /api/system/status: engine state, venue health and server time."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app import __version__
from app.api.schemas import ErrorEnvelope, SystemStatus
from app.auth.deps import require_session
from app.engine.state import EngineState
from app.venues.base import main_account_adapters

router = APIRouter(prefix="/api/system", tags=["system"], dependencies=[Depends(require_session)])


@router.get("/status", response_model=SystemStatus, responses={401: {"model": ErrorEnvelope}})
async def system_status(request: Request) -> SystemStatus:
    state = request.app.state
    engine_state: EngineState = state.engine_state
    return SystemStatus(
        version=__version__,
        app_env=state.settings.app_env,
        trading_mode=engine_state.trading_mode,
        engine=engine_state.snapshot(),
        venues=[adapter.health() for adapter in main_account_adapters(state.adapters)],
        server_time=state.clock(),
    )
