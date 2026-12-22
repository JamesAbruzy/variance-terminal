"""Discord webhooks: the URL rules and the client that posts one message (contract §10.11).

A webhook URL looks like ``https://discord.com/api/webhooks/<id>/<token>``. The token is the
secret part: whoever has the URL can post to the channel. So:

- ``validate_discord_url`` accepts only Discord's own hosts and that exact path shape (a URL
  pointing anywhere else is refused: the engine never posts alerts to a random server);
- ``mask_webhook`` shows "…" and the token's last 4 characters, the only part the browser,
  the logs and the event log ever see;
- ``DiscordClient`` never puts the URL (or an exception text that could contain it) into a
  result, a log line or an error: only the HTTP status or the exception's type name.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from typing import Any

import httpx2

logger = logging.getLogger(__name__)

__all__ = [
    "DISCORD_URL_PATTERN",
    "DiscordClient",
    "DiscordResult",
    "mask_webhook",
    "validate_discord_url",
]

DISCORD_URL_PATTERN = (
    r"^https://(discord\.com|discordapp\.com|ptb\.discord\.com|canary\.discord\.com)"
    r"/api/webhooks/[0-9]{5,30}/[A-Za-z0-9_-]{20,200}$"
)
_DISCORD_URL = re.compile(DISCORD_URL_PATTERN)

MAX_CONTENT = 2000  # Discord refuses a message longer than this
TIMEOUT_S = 5.0
USERNAME = "Terminal"


def validate_discord_url(url: str) -> bool:
    """True when ``url`` is exactly a Discord webhook URL (no query, no fragment, no spaces)."""
    return isinstance(url, str) and _DISCORD_URL.fullmatch(url) is not None


def mask_webhook(url: str) -> str:
    """ "…" + the token's last 4 characters, e.g. "…k9Zq". Never more of the URL."""
    token = url.rstrip("/").rsplit("/", 1)[-1] if isinstance(url, str) else ""
    return "…" + token[-4:] if len(token) >= 4 else "…"


@dataclass(frozen=True)
class DiscordResult:
    """What one POST did. ``status`` is the HTTP status (None: no answer). ``retry_after_s``
    is set on a 429. ``message`` is one sentence for the operator, never with the URL."""

    ok: bool
    status: int | None
    message: str
    retry_after_s: float | None = None

    @property
    def gone(self) -> bool:
        """401, 403 or 404: the webhook was deleted or its token is wrong. Sending more will
        never work until the operator replaces it."""
        return self.status in (401, 403, 404)

    @property
    def retryable(self) -> bool:
        """A timeout, a dropped connection or a 5xx: worth trying again a bit later."""
        return self.status is None or self.status >= 500


def _retry_after(response: httpx2.Response) -> float:
    """Discord's 429 answer: ``retry_after`` (seconds) in the JSON body, else the header."""
    value: Any = None
    try:
        body = response.json()
        if isinstance(body, dict):
            value = body.get("retry_after")
    except ValueError:
        value = None
    if value is None:
        value = response.headers.get("retry-after")
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return 2.0
    # Bounded: a broken answer must not park the sender for an hour.
    return min(60.0, seconds) if math.isfinite(seconds) and seconds >= 0 else 2.0


def _answer_message(status: int) -> str:
    if status == 404:
        return "Discord answered 404: the webhook was deleted."
    if status in (401, 403):
        return f"Discord answered {status}: the webhook's token is not valid."
    if status == 429:
        return "Discord answered 429: too many messages; try again in a few seconds."
    return f"Discord answered {status}."


class DropWebhookUrls(logging.Filter):
    """Drops log records that would print a webhook URL. httpx2 logs every request line
    ("HTTP Request: POST https://discord.com/api/webhooks/<id>/<token> ...") at INFO: with
    logging turned up, that would put the token into the log."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        return "/api/webhooks/" not in message


def _install_log_filter() -> None:
    for name in _HTTP_LOGGERS:
        http_logger = logging.getLogger(name)
        if not any(isinstance(f, DropWebhookUrls) for f in http_logger.filters):
            http_logger.addFilter(DropWebhookUrls())


_HTTP_LOGGERS = ("httpx2", "httpcore", "httpx")


class DiscordClient:
    """Posts one message to a webhook. One ``httpx2.AsyncClient`` for the life of the engine:
    5 s timeout, no redirects (a redirect could send the message somewhere else), and no proxy
    settings from the environment (``trust_env=False``). TLS uses httpx2's defaults, the same
    as the venues' REST clients. Tests pass an ``httpx2.MockTransport``."""

    def __init__(self, transport: httpx2.AsyncBaseTransport | None = None) -> None:
        _install_log_filter()
        self._transport = transport
        self._client: httpx2.AsyncClient | None = None  # created on first use (no I/O here)

    def _http(self) -> httpx2.AsyncClient:
        if self._client is None:
            self._client = httpx2.AsyncClient(
                transport=self._transport,
                timeout=TIMEOUT_S,
                follow_redirects=False,
                trust_env=False,
            )
        return self._client

    async def post(self, url: str, content: str) -> DiscordResult:
        """POST ``content`` (cut to 2000 characters). Never raises; never logs the URL."""
        if not validate_discord_url(url):
            return DiscordResult(False, None, "The Discord webhook URL is not valid.")
        if len(content) > MAX_CONTENT:
            content = content[: MAX_CONTENT - 1] + "…"
        payload = {
            "content": content,
            "username": USERNAME,
            # No @everyone, @here, role or user pings, whatever an alert's text contains.
            "allowed_mentions": {"parse": []},
        }
        try:
            response = await self._http().post(url, json=payload)
        except httpx2.TimeoutException:
            return DiscordResult(False, None, f"Discord did not answer within {TIMEOUT_S:g} s.")
        except Exception as exc:  # connection refused, DNS, TLS: the type name only
            return DiscordResult(False, None, f"Could not reach Discord ({type(exc).__name__}).")
        status = response.status_code
        if 200 <= status < 300:
            return DiscordResult(True, status, "Test message sent.")
        if status == 429:
            return DiscordResult(False, status, _answer_message(status), _retry_after(response))
        return DiscordResult(False, status, _answer_message(status))

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()
