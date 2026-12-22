"""Alerts (Phase 4 contract §10.11, DECISIONS D-122).

Every component sends alerts through one ``AlertSink`` (``app.orders.types``): the order
manager, the paper venue, the grid runners and the control layer. ``AlertService`` writes each
one to the event log and, when a Discord webhook is configured, posts it to Discord.

- ``discord``: the webhook URL rules (``validate_discord_url``, ``mask_webhook``) and the HTTP
  client that posts one message.
- ``service``: ``AlertService``, the queue, the rate limit, merging and deduplication.

The webhook URL is a credential (anyone holding it can post to the channel): it never leaves
the server, beyond its last 4 characters.
"""

from app.alerts.discord import (
    DISCORD_URL_PATTERN,
    DiscordClient,
    DiscordResult,
    mask_webhook,
    validate_discord_url,
)
from app.alerts.service import AlertService, DiscordStatus, DiscordTestRecord

__all__ = [
    "DISCORD_URL_PATTERN",
    "AlertService",
    "DiscordClient",
    "DiscordResult",
    "DiscordStatus",
    "DiscordTestRecord",
    "mask_webhook",
    "validate_discord_url",
]
