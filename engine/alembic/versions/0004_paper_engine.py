"""paper engine: orders, fills, reconciliation, grid runtime, engine runs, paper venue

Revision ID: 0004
Revises: 0003
Create Date: 2026-10-11

Every Phase 4 table in one migration (ARCHITECTURE Part 5 §7, DECISIONS D-102):

- the order manager: client-id counters, orders, fills, position and balance snapshots,
  reconciliation runs and mismatches;
- the grid runner: runtime, ladder epochs, rung flags, lots, applied-fill markers, funding;
- the engine: runs (arm / disarm / kill intent) and settings;
- the paper venue: accounts, balances, positions, orders, fills, funding, market high-water
  marks.

Money, prices, sizes and fees are TEXT here: the app reads and writes them through its
``DecimalText`` type (plain-notation strings, read back exactly), never ``Numeric`` or
``Float`` (D-004). Timestamps are ``DateTime(timezone=True)``, as in 0001 to 0003. Tables with
an autoincrement id never reuse one on SQLite either (``sqlite_autoincrement``, D-098). No
foreign keys: SQLite does not enforce them by default, so the code deletes dependent rows
itself.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# Short column builders, so each table below reads like the contract's table.
def _str(name: str, length: int, *, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.String(length=length), nullable=nullable)


def _dec(name: str, *, nullable: bool = True, zero: bool = False) -> sa.Column:
    """A Decimal stored as TEXT; ``zero`` = NOT NULL with the default '0'."""
    if zero:
        return sa.Column(name, sa.Text(), server_default=sa.text("'0'"), nullable=False)
    return sa.Column(name, sa.Text(), nullable=nullable)


def _ts(name: str, *, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _int(name: str, *, nullable: bool = True, zero: bool = False) -> sa.Column:
    if zero:
        return sa.Column(name, sa.Integer(), server_default=sa.text("0"), nullable=False)
    return sa.Column(name, sa.Integer(), nullable=nullable)


def _flag(name: str) -> sa.Column:
    """A NOT NULL boolean that defaults to false."""
    return sa.Column(name, sa.Boolean(), server_default=sa.false(), nullable=False)


def _bool(name: str, *, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.Boolean(), nullable=nullable)


def _json(name: str) -> sa.Column:
    return sa.Column(name, sa.JSON(none_as_null=True), nullable=True)


def _id() -> sa.Column:
    return sa.Column("id", sa.Integer(), autoincrement=True, nullable=False)


def upgrade() -> None:
    # ----------------------------------------------------------------- order manager
    op.create_table(
        "client_id_counters",
        _str("mode", 8, nullable=False),
        _str("venue", 16, nullable=False),
        _str("account", 32, nullable=False),
        sa.Column("reserved_until", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        _ts("updated_at", nullable=False),
        sa.PrimaryKeyConstraint("mode", "venue", "account", name=op.f("pk_client_id_counters")),
    )

    op.create_table(
        "orders",
        _id(),
        _str("mode", 8, nullable=False),
        _str("venue", 16, nullable=False),
        _str("account", 32, nullable=False),
        _str("symbol", 48, nullable=False),
        _str("client_id", 15, nullable=False),
        _str("venue_order_id", 128),
        _str("venue_client_id", 80),
        _str("side", 4, nullable=False),
        _str("order_type", 8, nullable=False),
        _str("time_in_force", 12, nullable=False),
        _bool("post_only", nullable=False),
        _bool("reduce_only", nullable=False),
        _dec("price"),
        _dec("size", nullable=False),
        _dec("filled_size", nullable=False),
        _dec("avg_fill_price"),
        _str("state", 20, nullable=False),
        sa.Column("reject_reason", sa.Text(), nullable=True),
        _int("grid_id"),
        _str("purpose", 16, nullable=False),
        _int("ladder_epoch"),
        _int("rung_index"),
        _ts("created_at", nullable=False),
        _ts("sent_at", nullable=False),
        _ts("acked_at"),
        _ts("closed_at"),
        _ts("updated_at", nullable=False),
        _ts("venue_updated_at"),
        _ts("unknown_since"),
        _ts("resolve_absent_after"),
        _ts("cancel_requested_at"),
        _str("cancel_reason", 16),
        _int("cancel_attempts", zero=True),
        _ts("last_cancel_at"),
        _flag("amend_unconfirmed"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_orders")),
        sa.UniqueConstraint(
            "mode", "venue", "account", "client_id", name="uq_orders_mode_venue_account_client_id"
        ),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "ix_orders_mode_venue_account_state", "orders", ["mode", "venue", "account", "state"]
    )
    op.create_index("ix_orders_grid_id", "orders", ["grid_id"])
    op.create_index(
        "ix_orders_mode_venue_account_venue_order_id",
        "orders",
        ["mode", "venue", "account", "venue_order_id"],
    )

    op.create_table(
        "fills",
        _id(),
        _str("mode", 8, nullable=False),
        _str("venue", 16, nullable=False),
        _str("account", 32, nullable=False),
        _str("symbol", 48, nullable=False),
        _str("fill_id", 128, nullable=False),
        _int("order_row_id"),
        _str("client_id", 15),
        _str("venue_order_id", 128),
        _str("side", 4, nullable=False),
        _dec("price", nullable=False),
        _dec("size", nullable=False),
        _dec("fee", nullable=False),
        _str("fee_asset", 20, nullable=False),
        _str("liquidity", 8, nullable=False),
        _int("grid_id"),
        _str("purpose", 16),
        _int("ladder_epoch"),
        _int("rung_index"),
        _ts("ts", nullable=False),
        _ts("received_at", nullable=False),
        _ts("attributed_at"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fills")),
        sa.UniqueConstraint(
            "mode", "venue", "account", "fill_id", name="uq_fills_mode_venue_account_fill_id"
        ),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_fills_grid_id", "fills", ["grid_id"])
    op.create_index("ix_fills_ts", "fills", ["ts"])
    op.create_index(
        "ix_fills_mode_venue_account_venue_order_id",
        "fills",
        ["mode", "venue", "account", "venue_order_id"],
    )

    op.create_table(
        "position_snapshots",
        _str("mode", 8, nullable=False),
        _str("venue", 16, nullable=False),
        _str("account", 32, nullable=False),
        _str("symbol", 48, nullable=False),
        _dec("size", nullable=False),
        _dec("entry_price"),
        _dec("mark_price"),
        _dec("unrealized_pnl"),
        _ts("updated_at", nullable=False),
        sa.PrimaryKeyConstraint(
            "mode", "venue", "account", "symbol", name=op.f("pk_position_snapshots")
        ),
    )

    op.create_table(
        "balance_snapshots",
        _str("mode", 8, nullable=False),
        _str("venue", 16, nullable=False),
        _str("account", 32, nullable=False),
        _str("asset", 20, nullable=False),
        _dec("total", nullable=False),
        _dec("available", nullable=False),
        _ts("updated_at", nullable=False),
        sa.PrimaryKeyConstraint(
            "mode", "venue", "account", "asset", name=op.f("pk_balance_snapshots")
        ),
    )

    op.create_table(
        "reconcile_runs",
        _id(),
        _str("mode", 8, nullable=False),
        _str("venue", 16, nullable=False),
        _str("account", 32, nullable=False),
        _str("trigger", 16, nullable=False),
        _ts("started_at", nullable=False),
        _ts("finished_at"),
        _bool("ok"),
        _int("mismatch_count", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reconcile_runs")),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_reconcile_runs_started_at", "reconcile_runs", ["started_at"])

    op.create_table(
        "reconcile_mismatches",
        _id(),
        _int("run_id", nullable=False),
        _str("mode", 8, nullable=False),
        _str("venue", 16, nullable=False),
        _str("account", 32, nullable=False),
        _str("kind", 32, nullable=False),
        _str("severity", 8, nullable=False),
        _str("key", 160, nullable=False),
        _str("symbol", 48),
        _str("client_id", 15),
        _str("venue_order_id", 128),
        _json("grid_ids"),
        sa.Column("message", sa.Text(), nullable=False),
        _json("detail"),
        _ts("created_at", nullable=False),
        _ts("resolved_at"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reconcile_mismatches")),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "ix_reconcile_mismatches_resolved_at", "reconcile_mismatches", ["resolved_at"]
    )
    op.create_index(
        "ix_reconcile_mismatches_venue_account_key",
        "reconcile_mismatches",
        ["venue", "account", "key"],
    )

    # ----------------------------------------------------------------- grid runtime
    op.create_table(
        "grid_runtime",
        sa.Column("grid_id", sa.Integer(), autoincrement=False, nullable=False),
        _int("config_revision", nullable=False),
        _int("ladder_epoch", zero=True),
        _dec("range_min"),
        _dec("range_max"),
        _int("rebalance_count", zero=True),
        _str("rebalance_day", 10),
        _int("rebalances_today", zero=True),
        _ts("last_rebalance_at"),
        _ts("outside_since"),
        _ts("last_schedule_at"),
        sa.Column("last_move_error", sa.Text(), nullable=True),
        _int("cycles", zero=True),
        _dec("realized_pnl", zero=True),
        _dec("fees_paid", zero=True),
        _dec("volume_usd", zero=True),
        _dec("funding_usd", zero=True),
        _dec("funding_estimate_usd", zero=True),
        sa.Column(
            "stop_state", sa.String(length=16), server_default=sa.text("'none'"), nullable=False
        ),
        _dec("stop_price"),
        _ts("stop_hit_at"),
        sa.Column("error", sa.Text(), nullable=True),
        _dec("last_ref_price"),
        _ts("last_ref_at"),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("grid_id", name=op.f("pk_grid_runtime")),
    )

    op.create_table(
        "grid_epochs",
        sa.Column("grid_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("ladder_epoch", sa.Integer(), autoincrement=False, nullable=False),
        _int("config_revision", nullable=False),
        _dec("range_min"),
        _dec("range_max"),
        _dec("lowest_rung_price", nullable=False),
        _ts("created_at", nullable=False),
        sa.PrimaryKeyConstraint("grid_id", "ladder_epoch", name=op.f("pk_grid_epochs")),
    )

    op.create_table(
        "grid_rungs",
        sa.Column("grid_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("ladder_epoch", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("rung_index", sa.Integer(), autoincrement=False, nullable=False),
        _dec("price"),
        _dec("tp_price"),
        _dec("size"),
        _flag("carry_over"),
        _flag("parked"),
        _ts("parked_at"),
        _ts("retry_after"),
        _int("reject_streak", zero=True),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint(
            "grid_id", "ladder_epoch", "rung_index", name=op.f("pk_grid_rungs")
        ),
    )

    op.create_table(
        "grid_lots",
        _id(),
        _int("grid_id", nullable=False),
        _int("ladder_epoch", nullable=False),
        _int("rung_index", nullable=False),
        _int("fill_row_id"),
        _flag("adopted"),
        _dec("qty"),
        _dec("qty_open"),
        _dec("price"),
        _dec("fee"),
        _dec("fee_open"),
        _ts("opened_at"),
        _ts("closed_at"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_grid_lots")),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_grid_lots_grid_id_closed_at", "grid_lots", ["grid_id", "closed_at"])

    op.create_table(
        "grid_fills_applied",
        sa.Column("grid_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("fill_row_id", sa.Integer(), autoincrement=False, nullable=False),
        _ts("applied_at"),
        sa.PrimaryKeyConstraint("grid_id", "fill_row_id", name=op.f("pk_grid_fills_applied")),
    )

    op.create_table(
        "grid_funding",
        sa.Column("grid_id", sa.Integer(), autoincrement=False, nullable=False),
        _ts("funding_time", nullable=False),
        _str("symbol", 48),
        _dec("rate"),
        _dec("mark"),
        _dec("qty"),
        _dec("amount"),
        _bool("simulated", nullable=False),
        _ts("created_at"),
        sa.PrimaryKeyConstraint("grid_id", "funding_time", name=op.f("pk_grid_funding")),
    )

    # ----------------------------------------------------------------- engine
    op.create_table(
        "engine_runs",
        _id(),
        _ts("started_at", nullable=False),
        _ts("last_alive_at", nullable=False),
        _ts("ended_at"),
        _flag("clean_shutdown"),
        _flag("lease_held"),
        _flag("armed"),
        _int("arm_generation", zero=True),
        _ts("last_arm_at"),
        _ts("last_disarm_at"),
        sa.Column("disarm_reason", sa.Text(), nullable=True),
        _flag("disarm_pending"),
        _flag("kill_pending"),
        _ts("kill_started_at"),
        _ts("kill_finished_at"),
        _str("version", 16),
        _str("trading_mode", 8),
        _json("rearm"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_engine_runs")),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_engine_runs_started_at", "engine_runs", ["started_at"])

    op.create_table(
        "engine_settings",
        _str("key", 64, nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_engine_settings")),
    )

    # ----------------------------------------------------------------- paper venue
    op.create_table(
        "paper_accounts",
        _str("venue", 16, nullable=False),
        _str("account", 32, nullable=False),
        _dec("starting_balance"),
        _ts("created_at"),
        _ts("reset_at"),
        sa.Column("next_order_seq", sa.BigInteger(), nullable=True),
        sa.Column("next_fill_seq", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("venue", "account", name=op.f("pk_paper_accounts")),
    )

    op.create_table(
        "paper_balances",
        _str("venue", 16, nullable=False),
        _str("account", 32, nullable=False),
        _str("asset", 20, nullable=False),
        _dec("total"),
        _dec("locked"),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("venue", "account", "asset", name=op.f("pk_paper_balances")),
    )

    op.create_table(
        "paper_positions",
        _str("venue", 16, nullable=False),
        _str("account", 32, nullable=False),
        _str("symbol", 48, nullable=False),
        _dec("size"),
        _dec("entry_price"),
        _dec("realized_pnl"),
        _dec("funding_pnl"),
        _dec("funding_estimate"),
        _dec("fees_paid"),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("venue", "account", "symbol", name=op.f("pk_paper_positions")),
    )

    op.create_table(
        "paper_orders",
        _str("venue", 16, nullable=False),
        _str("account", 32, nullable=False),
        _str("venue_order_id", 128, nullable=False),
        _str("client_id", 15),
        _str("venue_client_id", 80),
        _str("symbol", 48),
        _str("side", 4),
        _str("time_in_force", 12),
        _bool("post_only"),
        _bool("reduce_only"),
        _dec("price"),
        _dec("size"),
        _dec("filled_size"),
        _dec("avg_fill_price"),
        _str("state", 20),
        sa.Column("reject_reason", sa.Text(), nullable=True),
        _dec("queue_ahead"),
        _ts("queue_book_ts"),
        _flag("queue_wait_fresh"),
        _ts("accepted_at"),
        _ts("due_at"),
        _ts("live_at"),
        _ts("cancel_due_at"),
        _ts("closed_at"),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint(
            "venue", "account", "venue_order_id", name=op.f("pk_paper_orders")
        ),
    )
    op.create_index(
        "ix_paper_orders_venue_account_client_id",
        "paper_orders",
        ["venue", "account", "client_id"],
    )
    op.create_index(
        "ix_paper_orders_venue_account_state", "paper_orders", ["venue", "account", "state"]
    )

    op.create_table(
        "paper_fills",
        _str("venue", 16, nullable=False),
        _str("account", 32, nullable=False),
        _str("fill_id", 128, nullable=False),
        _str("venue_order_id", 128),
        _str("client_id", 15),
        _str("symbol", 48),
        _str("side", 4),
        _dec("price"),
        _dec("size"),
        _dec("fee"),
        _str("fee_asset", 20),
        _str("liquidity", 8),
        _str("trade_id", 64),
        _ts("ts"),
        sa.PrimaryKeyConstraint("venue", "account", "fill_id", name=op.f("pk_paper_fills")),
    )

    op.create_table(
        "paper_funding",
        _id(),
        _str("venue", 16, nullable=False),
        _str("account", 32, nullable=False),
        _str("symbol", 48, nullable=False),
        _ts("funding_time", nullable=False),
        _dec("rate"),
        _dec("mark"),
        _dec("position_size"),
        _dec("payment"),
        _bool("applied", nullable=False),
        _ts("created_at"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_paper_funding")),
        sa.UniqueConstraint(
            "venue",
            "account",
            "symbol",
            "funding_time",
            name="uq_paper_funding_venue_account_symbol_funding_time",
        ),
        sqlite_autoincrement=True,
    )

    op.create_table(
        "paper_markets",
        _str("venue", 16, nullable=False),
        _str("symbol", 48, nullable=False),
        _ts("hwm_ts"),
        _json("hwm_trade_ids"),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("venue", "symbol", name=op.f("pk_paper_markets")),
    )


# Every table this migration creates, in creation order (downgrade drops them in reverse; their
# indexes go with them).
TABLES = (
    "client_id_counters",
    "orders",
    "fills",
    "position_snapshots",
    "balance_snapshots",
    "reconcile_runs",
    "reconcile_mismatches",
    "grid_runtime",
    "grid_epochs",
    "grid_rungs",
    "grid_lots",
    "grid_fills_applied",
    "grid_funding",
    "engine_runs",
    "engine_settings",
    "paper_accounts",
    "paper_balances",
    "paper_positions",
    "paper_orders",
    "paper_fills",
    "paper_funding",
    "paper_markets",
)


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_table(table)
