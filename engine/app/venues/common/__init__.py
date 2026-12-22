"""Building blocks shared by every venue adapter (Phase 2 contract §7.3-7.4).

Import each helper from its own module; this package file imports nothing, so no import cycle
can start here.

    transport.py    Transport: the network (HTTP, WebSocket, clocks, randomness) as one
                    injectable object, so tests run the real adapter code without a network.
    jsonparse.py    loads / dec / opt_dec / quantize_step / ms_to_dt / us_to_dt / s_to_dt:
                    venue JSON straight to Decimal (never through float) and explicit time units.
    backoff.py      Backoff (0.5 s doubling to 30 s, with jitter) and AttemptLimiter.
    link.py         WsLink: one supervised WebSocket with pings, latency, dead detection and
                    reconnects; LinkHealth: its health record.
    rest.py         RestClient: budgeted REST calls with one error mapping for every venue.
    budget.py       WeightBudget: a sliding-window request-weight budget.
    book.py         L2Book (a local order book from snapshots and diffs) and ResyncGuard.
    symbol_map.py   MarketRef and SymbolMap: canonical <-> venue market names.
    candles.py      VenueClock, Alignment, bar_open, is_closed, resample (candle rules, D-062).
    readonly.py     ReadOnlyTradingMixin: every trading/account method of a read-only adapter.
    logthrottle.py  ThrottledLog: a warning at most once a minute per key.
"""
