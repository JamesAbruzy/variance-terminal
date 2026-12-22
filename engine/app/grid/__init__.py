"""Grid trading: the configuration, the authoritative grid maths and grid storage (Phase 3).

- ``numeric``: the 50-digit decimal context and the rounding helpers every grid formula uses.
- ``config``: ``GridConfig`` (schema version 1), its limits and the "N set" count.
- ``status``: the 13 grid statuses, most serious first.
- ``maths``: rung prices, take-profits, capital, sizes, issues, the resting rule and the
  preview stats. The browser mirrors it in ``web/src/lib/grid/``; the golden vectors in
  ``shared/grid-vectors/`` prove the two agree to the last digit (DECISIONS D-079, D-080).
- ``store``: the ``grids`` table repository.

Nothing in this package places, amends or cancels an order: grids start running in Phase 4.
"""
