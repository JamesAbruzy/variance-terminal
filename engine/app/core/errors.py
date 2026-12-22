"""The uniform error envelope: every non-2xx response is

    {"error": {"code": "<stable_code>", "message": "<human text>", ...}}

Codes are stable so the web client can branch on them; messages are what the UI shows.
See docs/ARCHITECTURE.md §5.2 for the full table.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shlex
import socket
import sys
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import InterfaceError, OperationalError, ProgrammingError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse
from starlette.websockets import WebSocket, WebSocketState

logger = logging.getLogger(__name__)

# --- Exact messages from the contract (the web client and tests rely on them) ---
# (The "noqa: S105" below: ruff mistakes a message that mentions "password" for a password.)
MSG_INVALID_PASSWORD = "Wrong password."  # noqa: S105
MSG_NOT_AUTHENTICATED = "Not signed in or session expired."
MSG_ORIGIN_NOT_ALLOWED = "Request origin is not allowed."
MSG_NOT_FOUND = "Not found."
MSG_METHOD_NOT_ALLOWED = "Method not allowed."
MSG_VALIDATION_ERROR = "Invalid request."
MSG_TOO_MANY_ATTEMPTS = "Too many failed sign-in attempts. Try again in {n} seconds."
MSG_INTERNAL_ERROR = "Internal server error."
# Not a bare "python -m ...": copied into PowerShell that runs the SYSTEM Python, which has
# none of the engine's packages. The README section gives the exact local and Docker commands.
_HASH_CMD = 'the hash-password command (README, "Troubleshooting sign-in")'
MSG_PASSWORD_NOT_CONFIGURED = (
    f"Operator password is not configured. Run {_HASH_CMD} and set OPERATOR_PASSWORD_HASH."
)
# Most likely cause on the VPS: the hash was pasted without single quotes, and Docker Compose
# replaced every "$name" in it with an empty string. Regenerating and pasting it the same way
# would fail again, so the quotes come first in the message.
MSG_PASSWORD_HASH_INVALID = (
    "OPERATOR_PASSWORD_HASH is not a valid argon2id hash. In .env the line must look like "
    "OPERATOR_PASSWORD_HASH='...' with single quotes (without them Docker Compose deletes parts "
    f"of the hash). If it already does, regenerate it with {_HASH_CMD}."
)
MSG_DATABASE_UNAVAILABLE = (
    "The engine cannot use its database: it is not reachable or its tables are missing "
    "(local dev: run alembic upgrade head with the engine's virtualenv Python from engine/, "
    "see README). See the engine log."
)

# A path made only of these characters can be pasted unquoted into PowerShell, cmd and bash.
_PLAIN_WINDOWS_PATH = re.compile(r"[A-Za-z0-9_.:\\/-]+")


def python_command(executable: str | None = None, *, windows: bool | None = None) -> str:
    """The Python running this engine, written so the operator can paste it into a shell.

    Used in server-log hints (DECISIONS D-035): in local dev ``sys.executable`` is the venv's
    Python, which has the engine's packages; a bare ``python`` may be the system one.

    Windows (the README's commands are PowerShell): a path with a space, such as
    ``C:\\Users\\me\\Terminal trade\\...``, needs PowerShell's call operator and single quotes,
    ``& 'C:\\...\\python.exe'``. A path that is only double-quoted is a plain string to
    PowerShell, and the next word then fails with "Unexpected token '-m'". Single quotes keep
    ``$`` and backticks literal; a ``'`` inside the path is doubled. A plain path stays bare,
    which also works in cmd. Linux/macOS: ``shlex.quote``.
    ``executable`` and ``windows`` exist for tests; by default they describe this process.
    """
    exe = sys.executable if executable is None else executable
    is_windows = os.name == "nt" if windows is None else windows
    if not exe:  # embedded interpreters may not know their own path
        return ".venv\\Scripts\\python" if is_windows else ".venv/bin/python"
    if is_windows:
        if _PLAIN_WINDOWS_PATH.fullmatch(exe):
            return exe
        return "& '" + exe.replace("'", "''") + "'"
    return shlex.quote(exe)


def migrate_command(executable: str | None = None, *, windows: bool | None = None) -> str:
    """The exact command that runs the migrations with this engine's Python (from engine/)."""
    return f"{python_command(executable, windows=windows)} -m alembic upgrade head"


# Errors that mean "the database is down, unreachable or not migrated". SQLAlchemy wraps
# driver errors (SQLite "no such table", asyncpg UndefinedTable, a dropped connection) in the
# first three; asyncpg connection failures arrive unwrapped as OS-level errors.
_DATABASE_ERRORS: tuple[type[Exception], ...] = (
    OperationalError,
    InterfaceError,
    ProgrammingError,
)
_CONNECT_ERRORS: tuple[type[Exception], ...] = (ConnectionError, socket.gaierror, TimeoutError)
# Modules whose frames in a traceback mean "this OS error happened while talking to the DB".
_DATABASE_MODULES = ("sqlalchemy", "asyncpg", "aiosqlite")


class ApiError(Exception):
    """Raise this from a route or dependency to return an error envelope."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        headers: dict[str, str] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers
        self.extra = extra or {}


def error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    headers: dict[str, str] | None = None,
    extra: dict[str, Any] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {"code": code, "message": message}
    body.update(extra or {})
    response = JSONResponse({"error": body}, status_code=status_code, headers=headers)
    # Errors are never cacheable. Set it here too because some responses (500s, the origin
    # middleware's 403) are produced outside the middleware that adds it to /api responses.
    response.headers["Cache-Control"] = "no-store"
    return response


async def _api_error_handler(_request: Request, exc: ApiError) -> JSONResponse:
    return error_response(
        exc.status_code, exc.code, exc.message, headers=exc.headers, extra=exc.extra
    )


async def _http_exception_handler(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    headers = dict(exc.headers) if exc.headers else None
    if exc.status_code == 404:
        return error_response(404, "not_found", MSG_NOT_FOUND, headers=headers)
    if exc.status_code == 405:
        # Keep Starlette's "Allow" header: it tells the client which methods exist.
        return error_response(405, "method_not_allowed", MSG_METHOD_NOT_ALLOWED, headers=headers)
    return error_response(exc.status_code, "http_error", str(exc.detail), headers=headers)


async def _validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    # Only "loc" and "msg": pydantic's "input" field would echo the submitted value back,
    # and for the login form that value is the password.
    fields = [
        {"loc": list(error.get("loc", ())), "msg": str(error.get("msg", ""))}
        for error in exc.errors()
    ]
    return error_response(422, "validation_error", MSG_VALIDATION_ERROR, extra={"fields": fields})


def is_database_error(exc: BaseException) -> bool:
    """True if ``exc`` means "the database is down, unreachable or not migrated".

    Such errors must be logged by type name only: their messages can echo connection details
    and driver text that repeats key values.
    """
    if isinstance(exc, _DATABASE_ERRORS):
        return True
    return isinstance(exc, _CONNECT_ERRORS) and _raised_by_database_layer(exc)


def _raised_by_database_layer(exc: BaseException) -> bool:
    """True if ``exc`` passed through SQLAlchemy or a DB driver on its way up.

    A connection error from a venue call (Phase 2+) must stay a 500 "internal error", not be
    reported as a database problem, so OS-level errors are classified by where they came from.
    """
    tb = exc.__traceback__
    while tb is not None:
        module = str(tb.tb_frame.f_globals.get("__name__", ""))
        if module.startswith(_DATABASE_MODULES):
            return True
        tb = tb.tb_next
    return False


def _method(conn: Request | WebSocket) -> str:
    # Starlette also runs these handlers for WebSocket routes, and a WebSocket has no method.
    return getattr(conn, "method", "WEBSOCKET")


async def _close_websocket(conn: WebSocket) -> None:
    """End a WebSocket with 1011 "server error" (an HTTP error response cannot be sent on it)."""
    with contextlib.suppress(Exception):
        if conn.application_state != WebSocketState.DISCONNECTED:
            await conn.close(code=1011, reason="server error")


async def _database_error_handler(conn: Request | WebSocket, exc: Exception) -> JSONResponse | None:
    if not is_database_error(exc):
        return await _unhandled_exception_handler(conn, exc)
    # One line, type name only: no traceback, and no driver message, because driver messages
    # can echo connection details (host, user, sometimes the DATABASE_URL itself). The command
    # names this engine's own Python, so it also works when copied in local dev (Docker runs
    # the migrations itself before the engine starts).
    logger.error(
        "Database unavailable on %s %s (%s): is it running and migrated? "
        "To migrate (local dev), run from engine/: %s",
        _method(conn),
        conn.url.path,
        type(exc).__name__,
        migrate_command(),
    )
    if isinstance(conn, WebSocket):
        await _close_websocket(conn)
        return None
    return error_response(503, "database_unavailable", MSG_DATABASE_UNAVAILABLE)


async def _unhandled_exception_handler(
    conn: Request | WebSocket, exc: Exception
) -> JSONResponse | None:
    # The traceback stays in the server log; the client only gets a generic message.
    logger.error(
        "Unhandled error on %s %s",
        _method(conn),
        conn.url.path,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    if isinstance(conn, WebSocket):
        await _close_websocket(conn)
        return None
    return error_response(500, "internal_error", MSG_INTERNAL_ERROR)


def register_exception_handlers(app: FastAPI) -> None:
    # Starlette types handlers as (Request, Exception); ours take the specific subclass.
    app.add_exception_handler(ApiError, _api_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    # Decided per request, so a database that comes back later simply starts working again.
    for exc_class in (*_DATABASE_ERRORS, *_CONNECT_ERRORS):
        app.add_exception_handler(exc_class, _database_error_handler)
    app.add_exception_handler(Exception, _unhandled_exception_handler)
