"""Write audit entries to the ``event_log`` table (and mirror them to the Python log)."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import utc_now
from app.db.models import EventLogRow
from app.db.session import json_dumps

logger = logging.getLogger(__name__)

LEVELS = ("debug", "info", "warning", "error", "critical")


def _storable(message: str, data: dict[str, Any] | None) -> tuple[dict[str, Any] | None, str]:
    """``(what the JSON column stores, the same as JSON text for the log line)``.

    The stored data is ``data`` if the JSON column can store it, else a small placeholder.
    Checked before the insert so one odd value (an object, a naive datetime) cannot cost us
    the whole audit entry: the message, level and source are still saved.

    The log line uses the column's own encoder, never ``repr()``: a Decimal must read
    "0.0000006123" (plain notation, ARCHITECTURE §8.12), not "Decimal('6.123E-7')".
    """
    if data is None:
        return None, ""
    try:
        return data, json_dumps(data)
    except (TypeError, ValueError) as exc:
        logger.error(
            "Event log data for %r could not be stored (%s); saving the entry without it",
            message,
            type(exc).__name__,
        )
        placeholder = {"unserialisable_data": type(exc).__name__}
        return placeholder, json_dumps(placeholder)


async def log_event(
    sessionmaker: async_sessionmaker[AsyncSession],
    level: str,
    source: str,
    message: str,
    data: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> None:
    """Record one event. Never raises: a broken database must not break login or shutdown.

    ``data`` must never contain secrets (passwords, tokens, hashes, keys). Decimals in it are
    stored as plain-notation strings ("110.30") and datetimes as UTC "...Z" strings.
    """
    level_name = str(level).lower()
    if level_name not in LEVELS:
        level_name = "info"
    stored, data_text = _storable(message, data)
    logger.log(
        getattr(logging, level_name.upper()),
        "[%s] %s%s",
        source,
        message,
        f" {data_text}" if data else "",  # no suffix for None or an empty dict
    )
    try:
        async with sessionmaker() as session:
            session.add(
                EventLogRow(
                    ts=now or utc_now(),
                    level=level_name,
                    source=source,
                    message=message,
                    data=stored,
                )
            )
            await session.commit()
    except Exception as exc:
        # Log only the exception type: driver messages can echo connection details.
        logger.error("Could not write event log entry (%s)", type(exc).__name__)
