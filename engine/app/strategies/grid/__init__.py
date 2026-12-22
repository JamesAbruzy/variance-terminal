"""The grid runner (Phase 4 contract §9; DECISIONS D-110 to D-116, D-127, D-133, D-136).

One ``GridRunner`` per saved grid trades its ladder on paper through the order manager; one
``GridSupervisor`` owns every runner and is what the control layer and the API talk to.

What it does, in one breath: rest bids by the SAME resting rule the editor previews (Phase 3
§7.8), turn every filled bid into a take-profit, re-arm the rung when the take-profit fills,
and keep the risk rules (activation band, post-only cushion, order caps, position cap, park far
exits, stop loss) while fills, cancels and range moves arrive in any order.

The three properties it upholds, and where:

1. **One live order per rung, ever.** A rung's phase is derived from the order manager's
   records and the fills already applied (``rungs``); a rung whose fills are not all applied is
   SETTLING and places nothing; a rung with an action in flight is skipped (``runner``).
2. **Unclear means not done.** A cancel is "done" only when the order is terminal; a place that
   was refused or closed unfilled backs off; nothing is assumed from a missing answer.
3. **Intent before action.** The stop-loss decision is stored before the first stop-exit sale;
   every fill is applied to the grid exactly once, in one transaction (``store``).

Modules (pure ones first):
    protocols   what the runner needs from the control layer (engine state, fees, balances)
    rungs       the rung phases and how they are derived
    planner     the bid plan: Phase 3's resting rule plus runtime adjustments (D-111)
    prices      take-profit prices: the post-only floor and the lot floor (D-136)
    stoploss    the stop price anchored across ladders, and when it fires (D-114)
    dynamic     re-centring a dynamic grid, and when a move is due (D-116)
    inventory   lots, FIFO sells, realised and unrealised PnL (D-113)
    funding     per-grid funding at each funding time (D-107)
    status      the status column (D-087's legend order)
    checks      the arm check (§9.12)
    snapshot    the runtime summary and detail the API returns
    store       the grid runtime tables (lots, rungs, epochs, applied fills, funding)
    runner      one grid: its modes, its tick, its fills
    supervisor  every grid: enable, disable, reload, arm, disarm, kill, the gates for the
                trading permit and the risk engine

This ``__init__`` imports nothing heavy on purpose: import from the submodules.
"""
