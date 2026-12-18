"""normalize legacy designer source flags

Раньше `is_admin_touched` означало «админ вообще трогал этот бренд», и у
части брендов остался флаг `true` при `is_enabled = true`. Сейчас флаг
означает только ручной запрет, поэтому такие строки — мусор: по ним
автоматическое правило могло превратить бренд в «выключен вручную».

Миграция снимает флаг у включённых брендов. Бренды с ручным запретом
(`is_admin_touched = true` и `is_enabled = false`) не трогаются.

Revision ID: 0123_normalize_legacy_designer_source_flags
Revises: 0122_restore_showcase_scope_rights
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0123_normalize_legacy_designer_source_flags"
down_revision = "0122_restore_showcase_scope_rights"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text(
            "UPDATE designer_source_names "
            "SET is_admin_touched = false "
            "WHERE is_admin_touched = true AND is_enabled = true"
        )
    )


def downgrade() -> None:
    return None
