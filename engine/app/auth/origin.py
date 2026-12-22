"""CSRF defence: refuse state-changing requests sent from pages we do not serve.

Browsers attach an ``Origin`` header to cross-site POSTs. If it is present and not one of
``ALLOWED_ORIGINS``, the request came from someone else's page and gets 403. A *missing*
Origin is allowed, because non-browser clients (curl, tests) do not send one, and browsers
always send it on cross-origin POSTs. Together with ``SameSite=Strict`` cookies this covers
CSRF without extra tokens.
"""

from __future__ import annotations

from collections.abc import Collection

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import normalize_origin
from app.core.errors import MSG_ORIGIN_NOT_ALLOWED, error_response

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def origin_allowed(origin: str | None, allowed: Collection[str]) -> bool:
    """Exact match after normalising. ``None``, empty and the literal "null" never match."""
    if origin is None:
        return False
    normalized = normalize_origin(origin)
    if not normalized or normalized == "null":
        return False
    return normalized in allowed


class OriginCheckMiddleware:
    """Pure ASGI middleware (HTTP only; the WebSocket handler checks Origin itself)."""

    def __init__(self, app: ASGIApp, allowed_origins: Collection[str]) -> None:
        self.app = app
        self.allowed = frozenset(normalize_origin(item) for item in allowed_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] in UNSAFE_METHODS:
            origins = Headers(scope=scope).getlist("origin")
            if origins and not all(origin_allowed(o, self.allowed) for o in origins):
                response = error_response(403, "origin_not_allowed", MSG_ORIGIN_NOT_ALLOWED)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
