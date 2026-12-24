"""measure the spine of books again that could not be read

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-24 20:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Data only. 0 means "can't be read", and a bad table of contents was enough for that. The next
    # scan fills in what is NULL (``library._measure_spines``).
    op.execute("UPDATE books SET spine_length = NULL WHERE spine_length = 0")


def downgrade() -> None:
    pass
