"""never reuse ids of books and web novel imports

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-24 12:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


TABLES = ("books", "webnovel_imports")


def upgrade() -> None:
    # Written by hand: autogenerate does not see AUTOINCREMENT. It needs a new table.
    for table in TABLES:
        with op.batch_alter_table(
            table, recreate="always", table_kwargs={"sqlite_autoincrement": True}
        ):
            pass


def downgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table, recreate="always"):
            pass
