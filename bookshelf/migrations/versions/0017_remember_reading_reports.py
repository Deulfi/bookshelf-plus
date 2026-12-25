"""remember reading reports

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-25 20:56:56.028303
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0017'
down_revision: str | None = '0016'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('reading_reports',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('key', sa.String(length=64), nullable=False),
    sa.Column('received_at', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'key')
    )
    op.create_index('ix_reading_reports_received_at', 'reading_reports', ['received_at'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_reading_reports_received_at', table_name='reading_reports')
    op.drop_table('reading_reports')
