"""The market data hub (Phase 2): the one owner of every venue's market data streams.

hub.py        MarketDataHub: venue lifecycle, pinned watchlist books, reference-counted
              subscriptions, throttled fan-out to sinks, tickers, status, candle history
streams.py    StreamKey, HubSink and the per-connection coalescing Outbox
tickers.py    the MarketTicker row (book vs ticker prices, spread, funding per hour)
watchlist.py  WATCHLIST_BASES and the watchlist's market order
config.py     HubConfig (throttles, grace periods, retry delays, freshness limits)
control.py    ControlBudget: the per-venue pace of subscribe / unsubscribe calls
errors.py     why the hub refused a subscription or a candle request
"""
