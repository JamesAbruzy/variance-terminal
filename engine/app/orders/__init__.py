"""The order manager (Phase 4 contract §5.7, §6; DECISIONS D-112, D-117 to D-119, D-129 to D-132).

Everything that sends, cancels or tracks an order goes through ``OrderManager``
(``app.orders.manager``). The three properties it upholds, and where:

1. One live order per rung, ever: an order's row is committed (``pending``) before it is sent,
   a ``pending`` order is never re-sent, and the runner never places a second order on a rung
   that has a live one (``records``, ``manager``, ``unknown``).
2. Unclear means not done: an unclear answer never becomes "filled", "cancelled", "allowed" or
   "absent". A cancel is kept until the order is terminal; the kill switch finishes only when
   nothing can still rest (``cancels``, ``unknown``, ``kill``).
3. Intent is persisted before action: the order row before the send, the client-id block before
   any id in it, the cancel request before the first attempt (``client_ids``, ``worker``).

Modules:
    types        shared vocabulary (purposes, priorities, request kinds, owners, intents,
                 the alert sink and the risk-check interface)
    context      the order context the paper trading permit checks
    client_ids   the venue encoding of client ids and the block allocator
    limits       rate windows per venue and open-order caps
    records      ManagedOrder / FillRecord and their database rows
    merge        the pinned merge rule for venue updates
    worker       one serial writer per (venue, account)
    store        the database side of the worker's jobs
    rate         the rate gate per (venue, account)
    cancels      the cancel keeper (re-sends a cancel until the order is terminal)
    unknown      resolving orders whose outcome is unknown
    reconcile    reconciliation (the venue is the truth)
    kill         the kill switch's cancel-and-confirm loop
    queries      database reads for the API
    manager      OrderManager, which ties them together

This package's ``__init__`` imports nothing heavy on purpose: import from the submodules.
"""
