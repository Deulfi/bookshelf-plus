"""add book file updated at

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-23 10:11:42.037781
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("books") as batch:
        batch.add_column(sa.Column("file_updated_at", sa.DateTime(), nullable=True))
        batch.create_index("ix_books_user_file_updated", ["user_id", "file_updated_at"])


def downgrade() -> None:
    with op.batch_alter_table("books") as batch:
        batch.drop_index("ix_books_user_file_updated")
        batch.drop_column("file_updated_at")
