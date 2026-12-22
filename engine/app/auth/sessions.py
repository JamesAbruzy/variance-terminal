"""Server-side sessions.

The browser holds a random token in the session cookie (``tt_session`` in prod,
``tt_session_dev`` in dev, see ``session_cookie_name``); the database holds only its
SHA-256. A session is valid while ALL of these hold:
- it has not reached its absolute expiry (``SESSION_TTL_HOURS`` after login),
- it was used within the idle window (``SESSION_IDLE_MINUTES``), and
- it was created under the password hash that is configured NOW (``pw_fingerprint``), so
  changing ``OPERATOR_PASSWORD_HASH`` signs out every older session, including an attacker's.
Invalid rows are deleted as soon as they are found.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import AppEnv
from app.db.models import SessionRow

SESSION_COOKIE_PROD = "tt_session"
SESSION_COOKIE_DEV = "tt_session_dev"
_USER_AGENT_MAX = 255


def session_cookie_name(app_env: AppEnv) -> str:
    """The cookie that carries the session token in this mode.

    WHY two names: browsers keep cookies per host, not per port. The dev UI
    (127.0.0.1:5173) and the VPS tunnel (127.0.0.1:8080) are the same host, so with one name
    signing in to one would overwrite (and sign you out of) the other, and each engine would
    receive the other's token.
    """
    return SESSION_COOKIE_PROD if app_env == AppEnv.PROD else SESSION_COOKIE_DEV


@dataclass(frozen=True)
class SessionInfo:
    """What route handlers get to know about the current session (no token, no hash)."""

    id: int
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime


def new_token() -> str:
    """32 random bytes, URL-safe text. Goes to the browser only."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def password_fingerprint(password_hash: str | None) -> str | None:
    """A short tag for the configured password hash, stored with each session.

    Safe to keep in the database: it is a SHA-256 of the argon2 hash string, and without the
    argon2 salt (which lives only in .env) it cannot be used to test password guesses.
    ``None`` when no hash is configured, which makes every session invalid.
    """
    if not password_hash:
        return None
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:16]


def to_info(row: SessionRow) -> SessionInfo:
    return SessionInfo(
        id=row.id,
        created_at=row.created_at,
        last_seen_at=row.last_seen_at,
        expires_at=row.expires_at,
    )


def is_session_valid(
    row: SessionRow, now: datetime, idle: timedelta, pw_fingerprint: str | None
) -> bool:
    if pw_fingerprint is None or row.pw_fingerprint != pw_fingerprint:
        return False  # made under another (or no) password hash
    return now < row.expires_at and (now - row.last_seen_at) < idle


async def create_session(
    db: AsyncSession,
    *,
    now: datetime,
    ttl: timedelta,
    client_ip: str | None,
    user_agent: str | None,
    pw_fingerprint: str,
) -> tuple[str, SessionRow]:
    """Insert a new session row. Returns ``(token, row)``; the token is never stored."""
    token = new_token()
    row = SessionRow(
        token_hash=hash_token(token),
        created_at=now,
        last_seen_at=now,
        expires_at=now + ttl,
        client_ip=client_ip,
        user_agent=user_agent[:_USER_AGENT_MAX] if user_agent else None,
        pw_fingerprint=pw_fingerprint,
    )
    db.add(row)
    await db.flush()
    return token, row


async def get_valid_session(
    db: AsyncSession,
    token: str | None,
    *,
    now: datetime,
    idle: timedelta,
    touch: bool,
    pw_fingerprint: str | None,
) -> SessionRow | None:
    """Look up the session for a cookie token.

    Returns ``None`` if there is no such session, or it has expired or was made under another
    password hash (the row is then deleted). Pass ``app.state.pw_fingerprint``.
    ``touch=True`` marks it as used now (every authenticated HTTP request); WebSocket checks
    pass ``touch=False`` so an open socket alone does not keep a session alive.
    The caller commits.
    """
    if not token:
        return None
    result = await db.execute(select(SessionRow).where(SessionRow.token_hash == hash_token(token)))
    row = result.scalar_one_or_none()
    if row is None:
        return None
    if not is_session_valid(row, now, idle, pw_fingerprint):
        await db.delete(row)
        return None
    if touch:
        row.last_seen_at = now
    return row


async def delete_session(db: AsyncSession, token: str | None) -> bool:
    """Delete the session for ``token`` if it exists. Returns True if a row was deleted."""
    if not token:
        return False
    result = await db.execute(delete(SessionRow).where(SessionRow.token_hash == hash_token(token)))
    return bool(result.rowcount)


async def purge_expired_sessions(
    db: AsyncSession, *, now: datetime, idle: timedelta, pw_fingerprint: str | None
) -> int:
    """Delete every session that is expired, idle too long or made under another password."""
    conditions = [SessionRow.expires_at <= now, SessionRow.last_seen_at <= now - idle]
    if pw_fingerprint is None:
        conditions.append(true())  # no password configured: no session can be valid
    else:
        # In SQL, "NULL != 'x'" is not true, so rows without a fingerprint need their own test.
        conditions.append(SessionRow.pw_fingerprint.is_(None))
        conditions.append(SessionRow.pw_fingerprint != pw_fingerprint)
    result = await db.execute(delete(SessionRow).where(or_(*conditions)))
    return int(result.rowcount or 0)
