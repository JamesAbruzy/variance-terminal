"""Sign-in, sign-out and "who am I".

POST /api/auth/login  - password -> session cookie (204)
POST /api/auth/logout - always 204, clears the cookie (idempotent)
GET  /api/auth/me     - session details (401 if not signed in)
"""

from __future__ import annotations

import asyncio
import threading
from datetime import timedelta

from fastapi import APIRouter, Depends, Request, Response

from app.api.schemas import ErrorEnvelope, LoginRequest, MeResponse
from app.auth.deps import require_session
from app.auth.passwords import is_argon2id_hash, verify_password
from app.auth.sessions import (
    SessionInfo,
    create_session,
    delete_session,
    purge_expired_sessions,
)
from app.core.config import Settings
from app.core.errors import (
    MSG_INVALID_PASSWORD,
    MSG_PASSWORD_HASH_INVALID,
    MSG_PASSWORD_NOT_CONFIGURED,
    MSG_TOO_MANY_ATTEMPTS,
    ApiError,
)
from app.db.event_log import log_event

router = APIRouter(prefix="/api/auth", tags=["auth"])

_ERRORS = {
    401: {"model": ErrorEnvelope},
    403: {"model": ErrorEnvelope},
    422: {"model": ErrorEnvelope},
    429: {"model": ErrorEnvelope},
    503: {"model": ErrorEnvelope},
}


# The login throttle uses ONE key for everybody, not the client IP. There is one operator,
# and behind the SSH tunnel every request has the same IP anyway. The client IP can also be
# chosen by the client (an X-Forwarded-For header) whenever uvicorn trusts proxy headers, for
# example with the plain dev command, so it must not decide who gets throttled.
_THROTTLE_KEY = "operator"

# Belt and braces for the memory cap: if a login request were cancelled while its argon2 check
# runs, the async login lock would be released but the worker thread would keep going. This
# lock keeps such threads in single file too.
_VERIFY_THREAD_LOCK = threading.Lock()


def _verify_one_at_a_time(password_hash: str, password: str) -> bool:
    with _VERIFY_THREAD_LOCK:
        return verify_password(password_hash, password)


def _client_ip(request: Request) -> str:
    # For the audit log and the sessions table only (information, not a security decision):
    # behind nginx it is the real browser IP, but a client can set it through
    # X-Forwarded-For whenever uvicorn trusts proxy headers.
    return request.client.host if request.client else "unknown"


def _operator_password_hash(settings: Settings) -> str:
    """The configured hash, or 503 if it is missing or not a usable argon2id hash."""
    secret = settings.operator_password_hash
    if secret is None:
        raise ApiError(503, "operator_password_not_configured", MSG_PASSWORD_NOT_CONFIGURED)
    value = secret.get_secret_value()
    if not is_argon2id_hash(value):
        raise ApiError(503, "operator_password_not_configured", MSG_PASSWORD_HASH_INVALID)
    return value


def _set_session_cookie(response: Response, name: str, token: str, settings: Settings) -> None:
    response.set_cookie(
        name,  # app.state.session_cookie: tt_session in prod, tt_session_dev in dev
        token,
        max_age=settings.session_ttl_hours * 3600,
        path="/",
        secure=settings.cookie_secure,
        httponly=True,  # JavaScript cannot read it, so an XSS bug cannot steal the session
        samesite="strict",  # never sent on requests started by other sites (CSRF)
    )


def _clear_session_cookie(response: Response, name: str, settings: Settings) -> None:
    response.delete_cookie(
        name,
        path="/",
        secure=settings.cookie_secure,
        httponly=True,
        samesite="strict",
    )


@router.post("/login", status_code=204, response_class=Response, responses=_ERRORS)
async def login(body: LoginRequest, request: Request) -> Response:
    # Check order (contract §5.3): origin (middleware) -> body (FastAPI) -> hash -> throttle
    # -> password.
    state = request.app.state
    settings: Settings = state.settings
    password_hash = _operator_password_hash(settings)
    client_ip = _client_ip(request)

    # One password check at a time (app.state.login_lock). The throttle check, the slow
    # argon2 verify and the recording of the result happen as ONE step, so parallel requests
    # cannot all slip past the throttle while an earlier check is still running. It also caps
    # argon2's memory at one 64 MiB check. One operator never needs parallel logins.
    async with state.login_lock:
        now = state.clock()  # read after waiting for the lock, so failure times are accurate
        retry_after = state.throttle.retry_after(_THROTTLE_KEY, now)
        report_throttle = retry_after is not None and state.throttle.claim_block_report(
            _THROTTLE_KEY, now
        )
        ok = False
        if retry_after is None:
            # argon2 is deliberately slow (~100 ms); run it in a thread so the event loop
            # (and the WebSocket heartbeats) keep running meanwhile.
            ok = await asyncio.to_thread(_verify_one_at_a_time, password_hash, body.password)
            if ok:
                state.throttle.reset(_THROTTLE_KEY)
            else:
                state.throttle.record_failure(_THROTTLE_KEY, now)

    if retry_after is not None:
        if report_throttle:  # once per block, so a flood cannot grow the event log forever
            await log_event(
                state.sessionmaker,
                "warning",
                "auth",
                "Login throttled",
                {"client_ip": client_ip},
                now=now,
            )
        raise ApiError(
            429,
            "too_many_attempts",
            MSG_TOO_MANY_ATTEMPTS.format(n=retry_after),
            headers={"Retry-After": str(retry_after)},
            extra={"retry_after": retry_after},
        )

    if not ok:
        await log_event(
            state.sessionmaker, "warning", "auth", "Login failed", {"client_ip": client_ip}, now=now
        )
        raise ApiError(401, "invalid_password", MSG_INVALID_PASSWORD)

    async with state.sessionmaker() as db:
        # Rotation: a new login always gets a new token; the old one stops working.
        await delete_session(db, request.cookies.get(state.session_cookie))
        await purge_expired_sessions(
            db,
            now=now,
            idle=timedelta(minutes=settings.session_idle_minutes),
            pw_fingerprint=state.pw_fingerprint,
        )
        token, _row = await create_session(
            db,
            now=now,
            ttl=timedelta(hours=settings.session_ttl_hours),
            client_ip=client_ip,
            user_agent=request.headers.get("user-agent"),
            pw_fingerprint=state.pw_fingerprint,
        )
        await db.commit()
    await log_event(
        state.sessionmaker, "info", "auth", "Login succeeded", {"client_ip": client_ip}, now=now
    )

    response = Response(status_code=204)
    _set_session_cookie(response, state.session_cookie, token, settings)
    return response


@router.post("/logout", status_code=204, response_class=Response, responses={403: _ERRORS[403]})
async def logout(request: Request) -> Response:
    # Idempotent: works (and clears a stale cookie) even when the session already expired.
    state = request.app.state
    token = request.cookies.get(state.session_cookie)
    if token:
        async with state.sessionmaker() as db:
            deleted = await delete_session(db, token)
            await db.commit()
        if deleted:
            await log_event(
                state.sessionmaker,
                "info",
                "auth",
                "Logged out",
                {"client_ip": _client_ip(request)},
                now=state.clock(),
            )
    response = Response(status_code=204)
    _clear_session_cookie(response, state.session_cookie, state.settings)
    return response


@router.get("/me", response_model=MeResponse, responses={401: _ERRORS[401]})
async def me(request: Request, session: SessionInfo = Depends(require_session)) -> MeResponse:
    return MeResponse(
        authenticated=True,
        session_expires_at=session.expires_at,
        idle_timeout_minutes=request.app.state.settings.session_idle_minutes,
    )
