"""Trading strategies that run inside the engine.

Phase 4 has one: the grid runner (``app.strategies.grid``). Later phases add cross-venue
arbitrage (Phase 7) and latency arbitrage (Phase 8) as sibling packages.

This ``__init__`` imports nothing on purpose: import from the submodules.
"""
