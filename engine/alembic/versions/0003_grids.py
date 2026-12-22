"""grids: saved grid configurations

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-11

One row per grid; an id is never reused, on SQLite too (AUTOINCREMENT). The whole
configuration is one JSON column (every price and amount a string, never a float: DECISIONS
D-004, D-085); the identity columns repeat what it says.
Phase 3 only stores grids: status is always "stopped" and enabled false until Phase 4.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "grids",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("venue", sa.String(length=16), nullable=False),
        sa.Column("account", sa.String(length=32), nullable=False),
        sa.Column("symbol", sa.String(length=48), nullable=False),
        sa.Column("market_type", sa.String(length=8), nullable=False),
        sa.Column("grid_type", sa.String(length=16), nullable=False),
        sa.Column(
            "status", sa.String(length=24), server_default=sa.text("'stopped'"), nullable=False
        ),
        sa.Column("enabled", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("config_version", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_grids")),
        # SQLite only (Postgres ignores it; its SERIAL sequence never reuses an id): without
        # AUTOINCREMENT, SQLite gives a new row max(id) + 1, so deleting the newest grid and
        # creating another reuses its id. Its stored draft, event-log entries and (from Phase 4)
        # orders and fills would then belong to a different grid.
        sqlite_autoincrement=True,
    )


def downgrade() -> None:
    op.drop_table("grids")
