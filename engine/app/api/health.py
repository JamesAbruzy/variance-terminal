"""GET /api/health: liveness probe. No auth and no database access, so it works even when
the operator password is not configured yet (and the Docker healthcheck can use it)."""

from __future__ import annotations

from fastapi import APIRouter

from app import __version__
from app.api.schemas import HealthResponse

router = APIRouter(prefix="/api", tags=["health"])


@router.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse(status="ok", version=__version__)
