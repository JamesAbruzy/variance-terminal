"""FastAPI dependencies that protect routes: ``session = Depends(require_session)``.

``require_session_no_write`` is the kill switch's: the same check, but it only reads. The kill
must never wait behind a database write (contract Part 5 §10.6), and marking the session as
used is a write that can sit in SQLite's busy timeout, or a Postgres pool, while the database
is in trouble, which is exactly when the kill switch is needed."""

from __future__ import annotations

from datetime import timedelta

from fastapi import Request

from app.auth.sessions import SessionInfo, get_valid_session, to_info
from app.core.errors import MSG_NOT_AUTHENTICATED, ApiError


async def require_session(request: Request) -> SessionInfo:
    """Return the current session, or raise 401 ``not_authenticated``.

    Every successful call marks the session as used now, which resets the idle timer.
    """
    state = request.app.state
    token = request.cookies.get(state.session_cookie)  # name depends on APP_ENV
    if not token:
        raise ApiError(401, "not_authenticated", MSG_NOT_AUTHENTICATED)
    async with state.sessionmaker() as db:
        row = await get_valid_session(
            db,
            token,
            now=state.clock(),
            idle=timedelta(minutes=state.settings.session_idle_minutes),
            touch=True,
            pw_fingerprint=state.pw_fingerprint,
        )
        info = to_info(row) if row is not None else None
        await db.commit()  # saves the new last_seen_at, or the deletion of an expired row
    if info is None:
        raise ApiError(401, "not_authenticated", MSG_NOT_AUTHENTICATED)
    return info


async def require_session_no_write(request: Request) -> SessionInfo:
    """Like ``require_session`` (401 ``not_authenticated`` for a missing, expired or foreign
    session), but read-only: it does not mark the session as used and does not delete an
    expired row (the next normal request does both). Nothing is committed, so it never waits
    for the database's write lock."""
    state = request.app.state
    token = request.cookies.get(state.session_cookie)
    if not token:
        raise ApiError(401, "not_authenticated", MSG_NOT_AUTHENTICATED)
    async with state.sessionmaker() as db:
        row = await get_valid_session(
            db,
            token,
            now=state.clock(),
            idle=timedelta(minutes=state.settings.session_idle_minutes),
            touch=False,
            pw_fingerprint=state.pw_fingerprint,
        )
        info = to_info(row) if row is not None else None
        await db.rollback()  # an expired row's deletion is not written here
    if info is None:
        raise ApiError(401, "not_authenticated", MSG_NOT_AUTHENTICATED)
    return info
