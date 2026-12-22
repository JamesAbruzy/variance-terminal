"""The alert service: the event log for every alert, Discord when a webhook is set (§10.11).

``alert(...)`` is called from everywhere (order workers, the paper venue, the runners, the
control layer), often from code that must not wait: it only puts the alert in two queues and
returns at once. It never raises.

- **Event log**: every alert, in order, written by one background task (source ``alerts``).
- **Discord** (only with a webhook): one background sender, at most one message every 2 s
  (Discord allows 5 per 2 s). Alerts that queue up meanwhile are merged into one message of
  at most 10 lines ("… and {n} more"). The queue holds 200; when full, the oldest ``info``
  alert is dropped first. Every line starts with ``[PAPER]`` (or ``[LIVE]``) and the severity.
- **Deduplication** (Discord only): the same ``key`` at most once per 10 minutes. Stop-loss,
  kill switch and lease alerts are never deduplicated: each one matters.
- **Failures**: 429 waits Discord's ``retry_after`` and retries; a timeout or 5xx retries
  after 1, 2 and 5 s, then drops that message; 401, 403 or 404 marks the webhook ``failing``
  and nothing more is sent until it is replaced or a test succeeds.

Where the webhook comes from: the one set on the list page (``engine_settings``, source
``settings``), else a valid ``DISCORD_WEBHOOK_URL`` (source ``env``). An invalid environment
value logs one warning (without the value) and counts as unset. The URL is never logged,
stored in the event log, or sent to the browser beyond its last 4 characters.

The sender uses real time (``asyncio.sleep``): the contract lets the alert sender do that.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import httpx2
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.alerts.discord import DiscordClient, DiscordResult, mask_webhook, validate_discord_url
from app.core.clock import Clock
from app.core.config import Settings
from app.db.event_log import log_event
from app.domain.enums import TradingMode
from app.engine.settings_store import EngineSettingsStore

logger = logging.getLogger(__name__)

__all__ = ["AlertService", "DiscordStatus", "DiscordTestRecord"]

Severity = Literal["info", "warning", "error"]

MIN_SEND_INTERVAL_S = 2.0  # at most one Discord message every 2 s
MAX_LINES = 10  # lines merged into one message
QUEUE_CAP = 200
DEDUPE_S = 600.0  # the same key at most once per 10 minutes
RETRY_DELAYS_S = (1.0, 2.0, 5.0)  # timeouts and 5xx
MAX_429_RETRIES = 5
# Never deduplicated: every stop loss, kill switch step and lease change is sent.
NEVER_DEDUPED: frozenset[str] = frozenset(
    {
        "grid_stop_loss",
        "kill_started",
        "kill_slow",
        "kill_done",
        "kill_resumed",
        "lease_lost",
        "lease_regained",
    }
)
TEST_MESSAGE = "Test message from the trading terminal: alerts reach this channel."
MSG_NOT_CONFIGURED = "No Discord webhook is set."


@dataclass(frozen=True)
class _Alert:
    kind: str
    severity: Severity
    title: str
    detail: str
    key: str | None
    grid_id: int | None
    at: datetime


@dataclass(frozen=True)
class DiscordTestRecord:
    ok: bool
    at: datetime
    message: str


@dataclass(frozen=True)
class DiscordStatus:
    configured: bool
    source: Literal["settings", "env"] | None
    hint: str | None  # "…k9Zq"
    failing: bool
    last_test: DiscordTestRecord | None


def _severity(value: Any) -> Severity:
    return value if value in ("info", "warning", "error") else "warning"


class AlertService:
    """Implements ``AlertSink`` (``app.orders.types``)."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: EngineSettingsStore,
        clock: Clock,
        mode: TradingMode,
        sessionmaker: async_sessionmaker[AsyncSession],
        transport: httpx2.AsyncBaseTransport | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self._store = store
        self._clock = clock
        self._prefix = "[LIVE]" if TradingMode(mode) == TradingMode.LIVE else "[PAPER]"
        self._sessionmaker = sessionmaker
        self._client = DiscordClient(transport)
        self._monotonic = monotonic
        self._sleep = sleep
        # The environment's webhook, only if it is a real Discord webhook URL.
        self._env_url: str | None = None
        secret = settings.discord_webhook_url
        if secret is not None:
            value = secret.get_secret_value().strip()
            if validate_discord_url(value):
                self._env_url = value
            elif value:
                logger.warning(
                    "DISCORD_WEBHOOK_URL is not a Discord webhook URL "
                    "(https://discord.com/api/webhooks/...): it is ignored"
                )
        self._log_queue: deque[_Alert] = deque()
        self._log_wakeup = asyncio.Event()
        self._discord: deque[_Alert] = deque()
        self._discord_wakeup = asyncio.Event()
        self._sent_keys: dict[str, float] = {}
        self._last_send = float("-inf")
        self._failing_for: str | None = None  # the URL that answered 401/403/404
        # The last test and the URL it tested: the result describes THAT webhook only, so it
        # is shown only while that URL is still the one in use (a new or removed webhook must
        # never show "Test message sent." for a URL nobody tested).
        self._last_test: DiscordTestRecord | None = None
        self._last_test_url: str | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._send_lock = asyncio.Lock()
        self._log_busy = False  # an event-log write is in progress
        self._sending = False  # a Discord batch is being sent
        self.dropped = 0  # alerts dropped from a full Discord queue (System Monitoring, tests)
        self.sent_messages = 0

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        if self._tasks:
            return
        self._tasks = [
            asyncio.create_task(self._log_loop(), name="alerts:event-log"),
            asyncio.create_task(self._discord_loop(), name="alerts:discord"),
        ]

    async def stop(self, flush_timeout_s: float = 2.0) -> None:
        """Give the queues ``flush_timeout_s`` to drain (shutdown), then stop."""
        deadline = time.monotonic() + flush_timeout_s
        while self._busy() and time.monotonic() < deadline:  # noqa: ASYNC110 - shutdown only
            await asyncio.sleep(0.02)
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        await self._client.aclose()

    def _busy(self) -> bool:
        return bool(self._log_queue or self._log_busy or self._discord_pending() or self._sending)

    def _discord_ready(self) -> bool:
        return self._webhook() is not None and not self._failing()

    def _discord_pending(self) -> bool:
        return bool(self._discord) and self._discord_ready()

    # ------------------------------------------------------------------ AlertSink

    def alert(
        self,
        kind: str,
        severity: Severity,
        title: str,
        detail: str,
        *,
        key: str | None = None,
        grid_id: int | None = None,
    ) -> None:
        """Queue one alert; returns at once and never raises."""
        try:
            item = _Alert(
                kind=str(kind),
                severity=_severity(severity),
                title=str(title),
                detail=str(detail),
                key=key,
                grid_id=grid_id,
                at=self._clock(),
            )
            self._log_queue.append(item)
            self._log_wakeup.set()
            # Discord only while a working webhook is set: alerts from before a webhook was
            # configured are not replayed into the channel later.
            if self._discord_ready() and self._wanted_on_discord(item):
                self._enqueue_discord(item)
        except Exception:  # an alert must never break the code that raised it
            logger.exception("Could not queue an alert")

    def _wanted_on_discord(self, item: _Alert) -> bool:
        if item.key is None or item.kind in NEVER_DEDUPED:
            return True
        now = self._monotonic()
        last = self._sent_keys.get(item.key)
        if last is not None and now - last < DEDUPE_S:
            return False
        self._sent_keys[item.key] = now
        return True

    def _enqueue_discord(self, item: _Alert) -> None:
        if len(self._discord) >= QUEUE_CAP:
            # Drop the oldest info alert first; with none, the oldest alert.
            victim = next((a for a in self._discord if a.severity == "info"), None)
            if victim is not None:
                self._discord.remove(victim)
            else:
                self._discord.popleft()
            self.dropped += 1
        self._discord.append(item)
        self._discord_wakeup.set()

    # ------------------------------------------------------------------ the webhook

    def _webhook(self) -> str | None:
        stored = self._store.discord_webhook_url
        return stored if stored is not None else self._env_url

    def _failing(self) -> bool:
        url = self._webhook()
        return url is not None and self._failing_for == url

    def status(self) -> DiscordStatus:
        stored = self._store.discord_webhook_url
        url = self._webhook()
        source: Literal["settings", "env"] | None
        if stored is not None:
            source = "settings"
        elif self._env_url is not None:
            source = "env"
        else:
            source = None
        return DiscordStatus(
            configured=url is not None,
            source=source,
            hint=mask_webhook(url) if url is not None else None,
            failing=self._failing(),
            last_test=self._last_test if url is not None and url == self._last_test_url else None,
        )

    def webhook_changed(self) -> None:
        """The operator set or removed the webhook: a new URL starts without ``failing`` and
        without a test result (the previous result was about another webhook)."""
        url = self._webhook()
        if self._failing_for != url:
            self._failing_for = None
        if self._last_test_url != url:
            self._last_test = None
            self._last_test_url = None
        self._discord_wakeup.set()

    async def test(self) -> tuple[bool, str]:
        """Send a test message now. Clears ``failing`` when it works."""
        url = self._webhook()
        if url is None:
            return False, MSG_NOT_CONFIGURED
        result = await self._post(url, self._line("info", "Test", TEST_MESSAGE))
        if result.ok:
            self._failing_for = None
            self._discord_wakeup.set()
        elif result.gone:
            self._failing_for = url
        self._last_test = DiscordTestRecord(result.ok, self._clock(), result.message)
        self._last_test_url = url
        return result.ok, result.message

    # ------------------------------------------------------------------ loops

    async def _log_loop(self) -> None:
        while True:
            while not self._log_queue:
                self._log_wakeup.clear()
                await self._log_wakeup.wait()
            item = self._log_queue.popleft()
            self._log_busy = True
            data: dict[str, Any] = {"kind": item.kind}
            if item.key is not None:
                data["key"] = item.key
            if item.grid_id is not None:
                data["grid_id"] = item.grid_id
            await log_event(
                self._sessionmaker,
                item.severity,
                "alerts",
                f"{item.title}: {item.detail}" if item.detail else item.title,
                data,
                now=item.at,
            )
            self._log_busy = False

    async def _discord_loop(self) -> None:
        while True:
            while not self._discord_pending():
                self._discord_wakeup.clear()
                await self._discord_wakeup.wait()
            wait = self._last_send + MIN_SEND_INTERVAL_S - self._monotonic()
            if wait > 0:
                await self._sleep(wait)
                continue  # the queue may have changed (or the webhook gone) meanwhile
            batch = list(self._discord)
            self._discord.clear()
            self._sending = True
            try:
                await self._send_batch(batch)
            finally:
                self._sending = False

    def _line(self, severity: Severity, title: str, detail: str) -> str:
        text = f"{title}: {detail}" if detail else title
        return f"{self._prefix} {severity.upper()} {text}"

    def _content(self, batch: list[_Alert]) -> str:
        lines = [self._line(a.severity, a.title, a.detail) for a in batch[:MAX_LINES]]
        if len(batch) > MAX_LINES:
            lines.append(f"… and {len(batch) - MAX_LINES} more")
        return "\n".join(lines)

    async def _send_batch(self, batch: list[_Alert]) -> None:
        url = self._webhook()
        if url is None or not batch:
            return
        content = self._content(batch)
        retries = 0
        limited = 0
        while True:
            result = await self._post(url, content)
            if result.ok:
                return
            if result.gone:
                self._failing_for = url
                logger.error("Discord alerts stopped: %s Replace or re-test it.", result.message)
                return
            if result.status == 429 and limited < MAX_429_RETRIES:
                limited += 1
                await self._sleep(result.retry_after_s or MIN_SEND_INTERVAL_S)
                continue
            if result.retryable and retries < len(RETRY_DELAYS_S):
                await self._sleep(RETRY_DELAYS_S[retries])
                retries += 1
                continue
            logger.warning("A Discord alert message was not delivered: %s", result.message)
            return

    async def _post(self, url: str, content: str) -> DiscordResult:
        async with self._send_lock:
            wait = self._last_send + MIN_SEND_INTERVAL_S - self._monotonic()
            if wait > 0:
                await self._sleep(wait)
            result = await self._client.post(url, content)
            self._last_send = self._monotonic()
            if result.ok:
                self.sent_messages += 1
            return result

    # ------------------------------------------------------------------ tests

    async def drain(self, timeout_s: float = 2.0) -> None:
        """Wait until both queues are empty (tests)."""
        deadline = time.monotonic() + timeout_s
        while self._busy():
            if time.monotonic() > deadline:
                raise TimeoutError("alerts did not drain")
            await asyncio.sleep(0.01)
