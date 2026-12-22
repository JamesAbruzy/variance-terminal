"""Timing and size knobs of the market data hub. Tests pass shorter values."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class HubConfig:
    # Fan-out throttles per browser connection and stream (D-065): a browser cannot use 20
    # book updates a second, and a slow tab must get the newest state, not a growing queue.
    book_push_s: float = 0.25
    trades_push_s: float = 0.25
    candle_push_s: float = 0.5  # the forming bar; a closed bar goes out at once
    ticker_push_s: float = 1.0
    # Keep a venue stream this long after its last subscriber leaves, so switching pages does
    # not churn the venue subscription.
    unsubscribe_grace_s: float = 30.0
    markets_refresh_s: float = 300.0
    candle_cache_s: float = 5.0  # identical REST candle requests share one venue call
    # A book is "fresh" (preferred over the ticker's bid/ask in a market row) when its venue is
    # connected and it arrived less than this long ago. (Book subscribers get the hub's book
    # while the venue is connected and the adapter has not reset it: no age limit there.)
    book_fresh_s: float = 5.0
    # Tickers come from polls. When polls keep failing, the last good ones stop counting after
    # max(ticker_stale_polls x the adapter's poll interval, ticker_stale_min_s): a dead feed's
    # prices are never shown as current. A single ticker older than ticker_max_age_s (by its
    # own venue time) is never used either, whatever the poll says.
    ticker_stale_polls: int = 3
    ticker_stale_min_s: float = 10.0
    ticker_max_age_s: float = 300.0
    # The sliding window of each venue's control-message budget (control.py); tests shorten it.
    control_window_s: float = 60.0
    connect_retry_initial_s: float = 5.0  # first retry after a failed connect, then doubling
    connect_retry_max_s: float = 300.0  # also the wait after HTTP 451 ("blocked in this region")
    hub_book_depth: int = 50  # what the hub asks the adapters for
    # Not in the contract's list, added with defaults (tests shorten them):
    health_check_s: float = 1.0  # how often venue health and REST budgets are sampled
    event_debounce_s: float = 30.0  # at most one connected/disconnected log entry per venue
