"""add pending filter slugs for incremental assignment recalculation

Revision ID: 0125_add_filter_assignment_pending_slugs
Revises: 0124_add_product_group_hold_flags
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0125_add_filter_assignment_pending_slugs"
down_revision = "0124_add_product_group_hold_flags"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text(
            "ALTER TABLE filter_assignment_runtime_state "
            "ADD COLUMN IF NOT EXISTS pending_filter_slugs jsonb NOT NULL DEFAULT '[]'::jsonb"
        )
    )


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text(
            "ALTER TABLE filter_assignment_runtime_state "
            "DROP COLUMN IF EXISTS pending_filter_slugs"
        )
    )
