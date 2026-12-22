"""The paper venue: a simulated exchange per venue, where Phase 4 grids trade (ARCHITECTURE
Part 5 §8). No order ever leaves the process.

config.py    PaperConfig (starting balance, latency, fee overrides, timings) and venue constants
fees.py      paper fees per venue and tier, PAPER_FEES overrides and the fee table (D-108)
latency.py   simulated latency per venue: Lighter's speed bumps, Hyperliquid's ~380 ms (D-137)
matching.py  the book view, the queue model and print matching (D-106), pure
impact.py    taker walks and the market impact they leave (D-137), pure
ledger.py    balances, positions, reservations, marks and equity, pure
funding.py   funding amounts: Binance applied, Hyperliquid and Lighter estimated (D-107)
state.py     the immutable venue state (orders, fills, accounts, markets)
exchange.py  the matching engine as one pure function: step(state, input) -> result
store.py     the paper_* tables (SqlPaperStore) or memory (MemoryPaperStore)
worker.py    one serial worker per venue: compute, commit, swap, emit; halt on failure (D-109)
adapter.py   the paper VenueAdapters (they take only a PaperPermit, D-104)
broker.py    PaperBroker: builds the venues, feeds them from the hub, account views, reset
replay.py    the deterministic replay harness (recorded or synthetic tapes, virtual time)
recorder.py  records a venue's public books and trades into a replay tape
"""
