"""sessions.pw_fingerprint: changing the operator password ends older sessions

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-09

Each session remembers a tag of the OPERATOR_PASSWORD_HASH it was created under; a session
whose tag no longer matches the configured hash is refused and deleted.

Existing sessions cannot be matched to a password, so the upgrade deletes them: the operator
simply signs in again once.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DELETE FROM sessions")
    # batch_alter_table: SQLite cannot alter most things in place, so Alembic copies the table.
    with op.batch_alter_table("sessions") as batch:
        batch.add_column(sa.Column("pw_fingerprint", sa.String(length=16), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("sessions") as batch:
        batch.drop_column("pw_fingerprint")
