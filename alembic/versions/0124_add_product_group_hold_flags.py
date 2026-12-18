"""add product group hold flags

Скрытие товара из-за выключенного бренда или скрытого дизайнера — это
отдельная причина, а не ручное скрытие администратором. Раньше причина
вычислялась на лету из состояния группы, поэтому:

* раскрыть один товар группы было невозможно — пересчёт сразу возвращал
  его в скрытые;
* при неявном включении группы нельзя было оставить остальные товары
  скрытыми.

Теперь у товара есть две «удерживающие» метки:

* `is_held_by_brand` — товар остаётся скрытым, хотя бренд уже включён
  (бренд включили неявно, через раскрытие одного товара);
* `is_held_by_designer` — то же для дизайнера.

Ручное скрытие администратором остаётся отдельным флагом
(`products.is_manually_hidden`) и снимается только явным действием.

Revision ID: 0124_add_product_group_hold_flags
Revises: 0123_normalize_legacy_designer_source_flags
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0124_add_product_group_hold_flags"
down_revision = "0123_normalize_legacy_designer_source_flags"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text(
            "ALTER TABLE products "
            "ADD COLUMN IF NOT EXISTS is_held_by_brand boolean NOT NULL DEFAULT false"
        )
    )
    bind.execute(
        sa.text(
            "ALTER TABLE products "
            "ADD COLUMN IF NOT EXISTS is_held_by_designer boolean NOT NULL DEFAULT false"
        )
    )


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text("ALTER TABLE products DROP COLUMN IF EXISTS is_held_by_brand"))
    bind.execute(sa.text("ALTER TABLE products DROP COLUMN IF EXISTS is_held_by_designer"))
