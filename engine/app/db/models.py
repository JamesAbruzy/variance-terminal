"""Database tables (Phase 1: sessions and the event log; Phase 3: grids; Phase 4: orders,
fills, reconciliation, grid runtime, engine runs and settings, the paper venue).

Any change here needs a new Alembic migration in ``alembic/versions/``.

Phase 4 rules (ARCHITECTURE Part 5 §7, D-102):
- Money, prices, sizes and fees are ``DecimalText`` (TEXT, read back exactly), never
  ``Numeric`` or ``Float`` (D-004). A test walks the metadata and fails on either.
- Every table with an autoincrement id never reuses one on SQLite either
  (``sqlite_autoincrement``, D-098).
- No foreign key is relied on for deletes (SQLite does not enforce them by default): code
  deletes dependent rows explicitly.
- Nullability: identity and key columns, and every column the contract marks "nn" or gives a
  default, are NOT NULL; the order manager's own tables (orders, fills, snapshots,
  reconciliation, client-id counters) are NOT NULL wherever a value always exists.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.types import DecimalText, UTCDateTime

# JSON columns store SQL NULL for None (not the JSON text 'null').
JSONType = JSON(none_as_null=True)


class SessionRow(Base):
    """One signed-in browser session.

    Only the SHA-256 of the cookie token is stored, so someone who reads the database
    (a backup, a leaked dump) cannot use it to sign in.
    """

    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Tag of the OPERATOR_PASSWORD_HASH this session was created under (migration 0002).
    # Changing the hash ends every older session (app.auth.sessions.password_fingerprint).
    pw_fingerprint: Mapped[str | None] = mapped_column(String(16), nullable=True)


class EventLogRow(Base):
    """Audit trail: startup, logins, and later arm/disarm, fills, mismatches, errors.

    ``data`` holds small structured details. It must never contain secrets.
    """

    __tablename__ = "event_log"

    # BIGINT on Postgres (the log grows forever); plain INTEGER on SQLite, because only an
    # "INTEGER PRIMARY KEY" column auto-increments there.
    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    ts: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    # none_as_null: no data is stored as SQL NULL, not as the JSON text 'null'.
    data: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True)


class GridRow(Base):
    """One saved grid (migration 0003, DECISIONS D-085).

    The whole configuration lives in ``config`` as JSON: ``GridConfig.model_dump(mode="json")``,
    so every price and amount is a STRING ("110.30"), never a float, and reads back exactly
    (D-004: money is never in a Numeric or Float column). The identity columns repeat what the
    config says so the list can be filtered without parsing JSON; app.grid.store writes them
    from the same validated config, in one place.
    """

    __tablename__ = "grids"
    # Never reuse a deleted grid's id, on SQLite too (Postgres sequences never do): a new grid
    # must not inherit a deleted one's draft, event log or (from Phase 4) orders and fills.
    __table_args__ = ({"sqlite_autoincrement": True},)  # a tuple: options go last

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    venue: Mapped[str] = mapped_column(String(16), nullable=False)
    account: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(48), nullable=False)
    market_type: Mapped[str] = mapped_column(String(8), nullable=False)
    grid_type: Mapped[str] = mapped_column(String(16), nullable=False)
    # Phase 3 stores only "stopped" and false: no grid runs before the paper engine (Phase 4).
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="stopped", server_default=text("'stopped'")
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    config: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    config_version: Mapped[int] = mapped_column(Integer, nullable=False)
    # 1 on create, +1 on every update: an update must name the revision it was based on.
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


# =========================================================================================
# Phase 4 (migration 0004). Each class says what it holds; nullability follows the module
# docstring's rule.

_ZERO_DEFAULT = text("0")
_ZERO_TEXT_DEFAULT = text("'0'")


def _id_column() -> Mapped[int]:
    return mapped_column(Integer, primary_key=True, autoincrement=True)


def _dec_zero() -> Mapped[Decimal]:
    """A NOT NULL money column that starts at 0 (written as the TEXT '0')."""
    return mapped_column(
        DecimalText, nullable=False, default=Decimal("0"), server_default=_ZERO_TEXT_DEFAULT
    )


def _int_zero() -> Mapped[int]:
    return mapped_column(Integer, nullable=False, default=0, server_default=_ZERO_DEFAULT)


def _flag(*, nullable: bool = False) -> Mapped[bool]:
    """A boolean that defaults to false."""
    return mapped_column(Boolean, nullable=nullable, default=False, server_default=false())


# --------------------------------------------------------------------------- order manager


class ClientIdCounterRow(Base):
    """The client-id counter of one (mode, venue, account) (D-041, D-118).

    ``reserved_until`` is the last id of the newest reserved block (0 = none yet). A block of 64
    is reserved with a compare-and-set UPDATE and committed BEFORE any id in it is used, and a
    boot skips the rest of the last block, so no id is ever handed out twice.
    """

    __tablename__ = "client_id_counters"

    mode: Mapped[str] = mapped_column(String(8), primary_key=True)
    venue: Mapped[str] = mapped_column(String(16), primary_key=True)
    account: Mapped[str] = mapped_column(String(32), primary_key=True)
    reserved_until: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=_ZERO_DEFAULT
    )
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class OrderRow(Base):
    """One order the engine placed (or tried to place), written BEFORE it is sent (D-118).

    ``state`` follows ``app.domain.order_state``; ``pending`` rows loaded at boot are treated as
    an unknown outcome and resolved by lookup, never re-sent (D-131). The owner columns say
    which grid rung it belongs to. Cancel requests are persisted here (D-130).
    """

    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint(
            "mode", "venue", "account", "client_id", name="uq_orders_mode_venue_account_client_id"
        ),
        Index("ix_orders_mode_venue_account_state", "mode", "venue", "account", "state"),
        Index("ix_orders_grid_id", "grid_id"),
        Index(
            "ix_orders_mode_venue_account_venue_order_id",
            "mode",
            "venue",
            "account",
            "venue_order_id",
        ),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = _id_column()
    mode: Mapped[str] = mapped_column(String(8), nullable=False)
    venue: Mapped[str] = mapped_column(String(16), nullable=False)
    account: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(48), nullable=False)
    client_id: Mapped[str] = mapped_column(String(15), nullable=False)
    venue_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    venue_client_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    side: Mapped[str] = mapped_column(String(4), nullable=False)
    order_type: Mapped[str] = mapped_column(String(8), nullable=False)
    time_in_force: Mapped[str] = mapped_column(String(12), nullable=False)
    post_only: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reduce_only: Mapped[bool] = mapped_column(Boolean, nullable=False)
    price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    size: Mapped[Decimal] = mapped_column(DecimalText, nullable=False)
    filled_size: Mapped[Decimal] = mapped_column(DecimalText, nullable=False)
    avg_fill_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    grid_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    ladder_epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rung_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    acked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    venue_updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    unknown_since: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    resolve_absent_after: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    cancel_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    cancel_attempts: Mapped[int] = _int_zero()
    last_cancel_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    amend_unconfirmed: Mapped[bool] = _flag()


class FillRow(Base):
    """One fill of this engine's accounts, unique per (mode, venue, account, fill_id).

    The owner columns stay NULL until the fill is attributed to one of our orders (by client
    id, or by venue order id once that is known: late attribution, D-112).
    """

    __tablename__ = "fills"
    __table_args__ = (
        UniqueConstraint(
            "mode", "venue", "account", "fill_id", name="uq_fills_mode_venue_account_fill_id"
        ),
        Index("ix_fills_grid_id", "grid_id"),
        Index("ix_fills_ts", "ts"),
        Index(
            "ix_fills_mode_venue_account_venue_order_id",
            "mode",
            "venue",
            "account",
            "venue_order_id",
        ),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = _id_column()
    mode: Mapped[str] = mapped_column(String(8), nullable=False)
    venue: Mapped[str] = mapped_column(String(16), nullable=False)
    account: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(48), nullable=False)
    fill_id: Mapped[str] = mapped_column(String(128), nullable=False)
    order_row_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    client_id: Mapped[str | None] = mapped_column(String(15), nullable=True)
    venue_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    side: Mapped[str] = mapped_column(String(4), nullable=False)
    price: Mapped[Decimal] = mapped_column(DecimalText, nullable=False)
    size: Mapped[Decimal] = mapped_column(DecimalText, nullable=False)
    fee: Mapped[Decimal] = mapped_column(DecimalText, nullable=False)
    fee_asset: Mapped[str] = mapped_column(String(20), nullable=False)
    liquidity: Mapped[str] = mapped_column(String(8), nullable=False)
    grid_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    purpose: Mapped[str | None] = mapped_column(String(16), nullable=True)
    ladder_epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rung_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ts: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)  # venue time
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    attributed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class PositionSnapshotRow(Base):
    """The venue's position per (mode, venue, account, symbol) at the last reconciliation."""

    __tablename__ = "position_snapshots"

    mode: Mapped[str] = mapped_column(String(8), primary_key=True)
    venue: Mapped[str] = mapped_column(String(16), primary_key=True)
    account: Mapped[str] = mapped_column(String(32), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(48), primary_key=True)
    size: Mapped[Decimal] = mapped_column(DecimalText, nullable=False)
    entry_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    mark_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    unrealized_pnl: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class BalanceSnapshotRow(Base):
    """The venue's balance per (mode, venue, account, asset) at the last reconciliation."""

    __tablename__ = "balance_snapshots"

    mode: Mapped[str] = mapped_column(String(8), primary_key=True)
    venue: Mapped[str] = mapped_column(String(16), primary_key=True)
    account: Mapped[str] = mapped_column(String(32), primary_key=True)
    asset: Mapped[str] = mapped_column(String(20), primary_key=True)
    total: Mapped[Decimal] = mapped_column(DecimalText, nullable=False)
    available: Mapped[Decimal] = mapped_column(DecimalText, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class ReconcileRunRow(Base):
    """One reconciliation run of one (mode, venue, account) (D-117)."""

    __tablename__ = "reconcile_runs"
    __table_args__ = (
        Index("ix_reconcile_runs_started_at", "started_at"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = _id_column()
    mode: Mapped[str] = mapped_column(String(8), nullable=False)
    venue: Mapped[str] = mapped_column(String(16), nullable=False)
    account: Mapped[str] = mapped_column(String(32), nullable=False)
    trigger: Mapped[str] = mapped_column(String(16), nullable=False)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    mismatch_count: Mapped[int] = mapped_column(Integer, nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class ReconcileMismatchRow(Base):
    """One disagreement a reconciliation run (or the runner, ``fills_missing``) found.

    Open while ``resolved_at`` is NULL; deduplicated by ``key`` per (venue, account).
    """

    __tablename__ = "reconcile_mismatches"
    __table_args__ = (
        Index("ix_reconcile_mismatches_resolved_at", "resolved_at"),
        Index("ix_reconcile_mismatches_venue_account_key", "venue", "account", "key"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = _id_column()
    run_id: Mapped[int] = mapped_column(Integer, nullable=False)
    mode: Mapped[str] = mapped_column(String(8), nullable=False)
    venue: Mapped[str] = mapped_column(String(16), nullable=False)
    account: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(8), nullable=False)
    key: Mapped[str] = mapped_column(String(160), nullable=False)
    symbol: Mapped[str | None] = mapped_column(String(48), nullable=True)
    client_id: Mapped[str | None] = mapped_column(String(15), nullable=True)
    venue_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    grid_ids: Mapped[list[int] | None] = mapped_column(JSONType, nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


# --------------------------------------------------------------------------- grid runtime


class GridRuntimeRow(Base):
    """The running state of one grid (the grid runner writes it). One row per grid."""

    __tablename__ = "grid_runtime"

    grid_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    config_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    ladder_epoch: Mapped[int] = _int_zero()
    range_min: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    range_max: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    rebalance_count: Mapped[int] = _int_zero()
    rebalance_day: Mapped[str | None] = mapped_column(String(10), nullable=True)
    rebalances_today: Mapped[int] = _int_zero()
    last_rebalance_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    outside_since: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_schedule_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_move_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    cycles: Mapped[int] = _int_zero()
    realized_pnl: Mapped[Decimal] = _dec_zero()
    fees_paid: Mapped[Decimal] = _dec_zero()
    volume_usd: Mapped[Decimal] = _dec_zero()
    funding_usd: Mapped[Decimal] = _dec_zero()
    funding_estimate_usd: Mapped[Decimal] = _dec_zero()
    stop_state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="none", server_default=text("'none'")
    )
    stop_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    stop_hit_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_ref_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    last_ref_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class GridEpochRow(Base):
    """One ladder epoch of a grid: the range and lowest rung it had (the stop loss is anchored
    to every epoch that still holds inventory, D-114)."""

    __tablename__ = "grid_epochs"

    grid_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    ladder_epoch: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    config_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    range_min: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    range_max: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    lowest_rung_price: Mapped[Decimal] = mapped_column(DecimalText, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class GridRungRow(Base):
    """Stored flags of one rung (held inventory, parked, carry-over or in a backoff); the rung's
    phase itself is always derived from orders, fills and lots (§9.3)."""

    __tablename__ = "grid_rungs"

    grid_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    ladder_epoch: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    rung_index: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    tp_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    size: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    carry_over: Mapped[bool] = _flag()
    parked: Mapped[bool] = _flag()
    parked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    retry_after: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    reject_streak: Mapped[int] = _int_zero()
    updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class GridLotRow(Base):
    """One bought lot of a grid rung, consumed FIFO by its sells (D-113). ``fill_row_id`` is
    None only for an adopted lot; ``fee_open`` is the part of the buy fee not yet charged to a
    sale."""

    __tablename__ = "grid_lots"
    __table_args__ = (
        Index("ix_grid_lots_grid_id_closed_at", "grid_id", "closed_at"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = _id_column()
    grid_id: Mapped[int] = mapped_column(Integer, nullable=False)
    ladder_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    rung_index: Mapped[int] = mapped_column(Integer, nullable=False)
    fill_row_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    adopted: Mapped[bool] = _flag()
    qty: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    qty_open: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    fee: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    fee_open: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    opened_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class GridFillAppliedRow(Base):
    """Marks one fill as applied to one grid: the primary key makes it exactly once (D-113)."""

    __tablename__ = "grid_fills_applied"

    grid_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    fill_row_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    applied_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class GridFundingRow(Base):
    """One funding time of a perp grid, exactly once per (grid, time) (D-107)."""

    __tablename__ = "grid_funding"

    grid_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    funding_time: Mapped[datetime] = mapped_column(UTCDateTime, primary_key=True)
    symbol: Mapped[str | None] = mapped_column(String(48), nullable=True)
    rate: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    mark: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    qty: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    amount: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    simulated: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


# --------------------------------------------------------------------------- engine


class EngineRunRow(Base):
    """One start of the engine: arm, disarm and kill intent are written here BEFORE they act,
    with an arm generation that drops stale writes (D-132)."""

    __tablename__ = "engine_runs"
    __table_args__ = (
        Index("ix_engine_runs_started_at", "started_at"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = _id_column()
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    last_alive_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    clean_shutdown: Mapped[bool] = _flag()
    lease_held: Mapped[bool] = _flag()
    armed: Mapped[bool] = _flag()
    arm_generation: Mapped[int] = _int_zero()
    last_arm_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_disarm_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    disarm_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    disarm_pending: Mapped[bool] = _flag()
    kill_pending: Mapped[bool] = _flag()
    kill_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    kill_finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    trading_mode: Mapped[str | None] = mapped_column(String(8), nullable=True)
    rearm: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)


class EngineSettingRow(Base):
    """An engine setting changed from the UI: ``auto_rearm``, ``park_far_exits_bps``,
    ``discord_webhook_url`` (never sent back to the browser beyond its last 4 characters)."""

    __tablename__ = "engine_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


# --------------------------------------------------------------------------- paper venue


class PaperAccountRow(Base):
    """One paper account. Its id sequences are consumed in the same transaction as the rows
    they number and are never reset, so ids are never reused."""

    __tablename__ = "paper_accounts"

    venue: Mapped[str] = mapped_column(String(16), primary_key=True)
    account: Mapped[str] = mapped_column(String(32), primary_key=True)
    starting_balance: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    reset_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    next_order_seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    next_fill_seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class PaperBalanceRow(Base):
    """One asset balance of a paper account (``locked`` = reserved by open orders)."""

    __tablename__ = "paper_balances"

    venue: Mapped[str] = mapped_column(String(16), primary_key=True)
    account: Mapped[str] = mapped_column(String(32), primary_key=True)
    asset: Mapped[str] = mapped_column(String(20), primary_key=True)
    total: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    locked: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class PaperPositionRow(Base):
    """One perp position (or spot holding's cost) of a paper account."""

    __tablename__ = "paper_positions"

    venue: Mapped[str] = mapped_column(String(16), primary_key=True)
    account: Mapped[str] = mapped_column(String(32), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(48), primary_key=True)
    size: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    entry_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    realized_pnl: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    funding_pnl: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    funding_estimate: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    fees_paid: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class PaperOrderRow(Base):
    """One order at the paper venue (its own view, keyed by the paper venue order id)."""

    __tablename__ = "paper_orders"
    __table_args__ = (
        Index("ix_paper_orders_venue_account_client_id", "venue", "account", "client_id"),
        Index("ix_paper_orders_venue_account_state", "venue", "account", "state"),
    )

    venue: Mapped[str] = mapped_column(String(16), primary_key=True)
    account: Mapped[str] = mapped_column(String(32), primary_key=True)
    venue_order_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    client_id: Mapped[str | None] = mapped_column(String(15), nullable=True)
    venue_client_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    symbol: Mapped[str | None] = mapped_column(String(48), nullable=True)
    side: Mapped[str | None] = mapped_column(String(4), nullable=True)
    time_in_force: Mapped[str | None] = mapped_column(String(12), nullable=True)
    post_only: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    reduce_only: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    size: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    filled_size: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    avg_fill_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    state: Mapped[str | None] = mapped_column(String(20), nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # None = the queue ahead of the order is unknown (beyond the visible book, no fresh book).
    queue_ahead: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    queue_book_ts: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    queue_wait_fresh: Mapped[bool] = _flag()
    accepted_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    due_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    live_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    cancel_due_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class PaperFillRow(Base):
    """One fill at the paper venue. ``trade_id`` is the public print that caused it (None for a
    taker walk through the book)."""

    __tablename__ = "paper_fills"

    venue: Mapped[str] = mapped_column(String(16), primary_key=True)
    account: Mapped[str] = mapped_column(String(32), primary_key=True)
    fill_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    venue_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    client_id: Mapped[str | None] = mapped_column(String(15), nullable=True)
    symbol: Mapped[str | None] = mapped_column(String(48), nullable=True)
    side: Mapped[str | None] = mapped_column(String(4), nullable=True)
    price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    size: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    fee: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    fee_asset: Mapped[str | None] = mapped_column(String(20), nullable=True)
    liquidity: Mapped[str | None] = mapped_column(String(8), nullable=True)
    trade_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ts: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class PaperFundingRow(Base):
    """One funding time of one paper position: credited (Binance) or an estimate only
    (Hyperliquid, Lighter: their unit is not confirmed, D-107)."""

    __tablename__ = "paper_funding"
    __table_args__ = (
        UniqueConstraint(
            "venue",
            "account",
            "symbol",
            "funding_time",
            name="uq_paper_funding_venue_account_symbol_funding_time",
        ),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = _id_column()
    venue: Mapped[str] = mapped_column(String(16), nullable=False)
    account: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(48), nullable=False)
    funding_time: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    rate: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    mark: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    position_size: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    payment: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    applied: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class PaperMarketRow(Base):
    """A paper market's high-water mark of matched prints: a print at or before it never
    fills again, so the trades venues replay on every subscribe cannot double a fill (D-106)."""

    __tablename__ = "paper_markets"

    venue: Mapped[str] = mapped_column(String(16), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(48), primary_key=True)
    hwm_ts: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    hwm_trade_ids: Mapped[list[str] | None] = mapped_column(JSONType, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
