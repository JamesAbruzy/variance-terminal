"""Engine settings changed from the UI, stored in ``engine_settings`` (contract §7, §10.1).

Three keys, each one row (``key`` -> ``value`` text):

- ``auto_rearm``: ``true`` / ``false``. Re-arm after a restart (§10.10). Default false.
- ``park_far_exits_bps``: a canonical decimal ("0", "800", "12.5"). The engine-wide default
  for parking far take-profits (D-115); 0 (off) by default. A grid's own value wins.
- ``discord_webhook_url``: the webhook set on the list page. It wins over the
  ``DISCORD_WEBHOOK_URL`` environment variable and never leaves the server (D-122).

The values are cached in memory after ``load()`` and after every successful write, so readers
(the risk engine, the runners, the API) never wait for the database. Fail closed: a missing
table, an unreadable row or a corrupt value means the default (re-arm OFF, parking off, no
webhook), with one log line that never contains the stored value.

``EngineAccountFees`` is the runners' view of fees, caps and the park default (§9.1).
"""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.config import Settings
from app.db.models import EngineSettingRow
from app.domain.enums import MarketType, VenueId
from app.grid.numeric import canon
from app.venues.limits import maker_fee, max_open_orders_per_market

logger = logging.getLogger(__name__)

__all__ = [
    "KEY_AUTO_REARM",
    "KEY_DISCORD_WEBHOOK_URL",
    "KEY_PARK_FAR_EXITS_BPS",
    "EngineAccountFees",
    "EngineSettingsStore",
    "valid_park_bps",
]

KEY_AUTO_REARM = "auto_rearm"
KEY_PARK_FAR_EXITS_BPS = "park_far_exits_bps"
KEY_DISCORD_WEBHOOK_URL = "discord_webhook_url"

MAX_PARK_BPS = Decimal("10000")
CENT = Decimal("0.01")


def valid_park_bps(value: Decimal) -> bool:
    """0 to 10000 bps with at most 2 decimals (the API's rule, §11.1)."""
    try:
        return (
            value.is_finite()
            and Decimal("0") <= value <= MAX_PARK_BPS
            and value == value.quantize(CENT)
        )
    except InvalidOperation:
        return False


class EngineSettingsStore:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], clock: Clock) -> None:
        self._sessionmaker = sessionmaker
        self._clock = clock
        self._auto_rearm = False
        self._park_bps = Decimal("0")
        self._webhook: str | None = None
        self.loaded = False

    # ------------------------------------------------------------------ reads (memory)

    @property
    def auto_rearm(self) -> bool:
        return self._auto_rearm

    @property
    def park_far_exits_bps(self) -> Decimal:
        return self._park_bps

    @property
    def discord_webhook_url(self) -> str | None:
        return self._webhook

    # ------------------------------------------------------------------ load

    async def load(self) -> None:
        """Read every key once at startup. Any failure keeps the safe defaults."""
        try:
            async with self._sessionmaker() as session:
                rows = (await session.scalars(select(EngineSettingRow))).all()
        except Exception as exc:
            logger.error(
                "Could not read the engine settings (%s): re-arm after restart stays OFF, "
                "parking far exits stays off and no Discord webhook is set from the UI",
                type(exc).__name__,
            )
            return
        values = {row.key: row.value for row in rows}
        self._auto_rearm = self._parse_bool(values.get(KEY_AUTO_REARM))
        self._park_bps = self._parse_bps(values.get(KEY_PARK_FAR_EXITS_BPS))
        self._webhook = self._parse_webhook(values.get(KEY_DISCORD_WEBHOOK_URL))
        self.loaded = True

    @staticmethod
    def _parse_bool(text: str | None) -> bool:
        if text is None:
            return False
        if text in ("true", "false"):
            return text == "true"
        logger.error("The stored auto_rearm setting is not true/false: re-arm stays OFF")
        return False

    @staticmethod
    def _parse_bps(text: str | None) -> Decimal:
        if text is None:
            return Decimal("0")
        try:
            value = Decimal(text)
        except InvalidOperation:
            value = Decimal("-1")
        if not valid_park_bps(value):
            logger.error("The stored park_far_exits_bps is not valid: parking far exits is off")
            return Decimal("0")
        return value

    @staticmethod
    def _parse_webhook(text: str | None) -> str | None:
        # Imported here: app.alerts imports nothing from the engine, but keep the dependency
        # one-way and obvious.
        from app.alerts.discord import validate_discord_url

        if text is None or text == "":
            return None
        if not validate_discord_url(text):
            logger.error("The stored Discord webhook is not a Discord webhook URL: ignored")
            return None
        return text

    # ------------------------------------------------------------------ writes

    async def _write(self, key: str, value: str | None) -> None:
        """Insert, update or delete one row in one transaction (raises on failure: the caller
        answers the API request with the error, and the cache keeps the old value)."""
        now: datetime = self._clock()
        async with self._sessionmaker() as session:
            row = await session.get(EngineSettingRow, key)
            if value is None:
                if row is not None:
                    await session.delete(row)
            elif row is None:
                session.add(EngineSettingRow(key=key, value=value, updated_at=now))
            else:
                row.value = value
                row.updated_at = now
            await session.commit()

    async def set_auto_rearm(self, value: bool) -> None:
        await self._write(KEY_AUTO_REARM, "true" if value else "false")
        self._auto_rearm = bool(value)

    async def set_park_far_exits_bps(self, value: Decimal) -> None:
        if not valid_park_bps(value):
            raise ValueError("park_far_exits_bps must be 0 to 10000 with at most 2 decimals")
        await self._write(KEY_PARK_FAR_EXITS_BPS, canon(value))
        self._park_bps = Decimal(canon(value))

    async def set_discord_webhook_url(self, url: str | None) -> None:
        if url is not None:
            from app.alerts.discord import validate_discord_url

            if not validate_discord_url(url):
                raise ValueError("not a Discord webhook URL")
        await self._write(KEY_DISCORD_WEBHOOK_URL, url)
        self._webhook = url


class EngineAccountFees:
    """``AccountFees`` for the grid runner (§9.1): the account's maker fee for a market type
    (in PAPER mode the paper fee, §10.14), the preview's per-market order cap, and the
    engine-wide park-far-exits default from the list page."""

    def __init__(self, settings: Settings, store: EngineSettingsStore) -> None:
        self._settings = settings
        self._store = store

    def maker_fee(self, venue: VenueId, market_type: MarketType) -> Decimal | None:
        return maker_fee(self._settings, venue, market_type)

    def venue_order_cap(self, venue: VenueId) -> int | None:
        return max_open_orders_per_market(self._settings, venue)

    def park_far_exits_default_bps(self) -> Decimal:
        return self._store.park_far_exits_bps
