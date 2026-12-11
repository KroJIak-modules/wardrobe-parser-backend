"""restore the showcase rights dropped by the scope rebuild

The previous migration expanded the old "showcase" and "control.products"
keys into "control.showcase", but its keep-list did not contain the new
showcase keys, so those rights were dropped from every role.

The old "showcase" key opened the showcase and the content endpoints at
once, so a role that kept both content rights had the showcase rights
before the rebuild: they are restored from the content rights.

Revision ID: 0122_restore_showcase_scope_rights
Revises: 0121_rebuild_admin_permission_scopes
"""

from __future__ import annotations

import json

from alembic import op
import sqlalchemy as sa


revision = "0122_restore_showcase_scope_rights"
down_revision = "0121_rebuild_admin_permission_scopes"
branch_labels = None
depends_on = None


_SHOWCASE_PAIRS = (
    ("control.showcase.read", "control.content.read"),
    ("control.showcase.edit", "control.content.edit"),
)


def _role_permissions(bind) -> list[tuple[int, list[str]]]:
    rows = bind.execute(sa.text("SELECT id, permissions FROM admin_role")).mappings()
    result: list[tuple[int, list[str]]] = []
    for row in rows:
        raw_permissions = row["permissions"]
        permissions = raw_permissions if isinstance(raw_permissions, list) else []
        result.append((int(row["id"]), [str(item) for item in permissions if str(item).strip()]))
    return result


def upgrade() -> None:
    bind = op.get_bind()
    for role_id, permissions in _role_permissions(bind):
        merged = list(permissions)
        # Права на витрину восстанавливаются только когда роль получила и
        # просмотр, и редактирование контента: раньше это давал ключ
        # «showcase», который открывал и витрину, и контент.
        if "control.content.read" in permissions and "control.content.edit" in permissions:
            for showcase_key, content_key in _SHOWCASE_PAIRS:
                if content_key in permissions and showcase_key not in merged:
                    merged.append(showcase_key)
        if merged != permissions:
            bind.execute(
                sa.text("UPDATE admin_role SET permissions = CAST(:permissions AS jsonb) WHERE id = :role_id"),
                {"permissions": json.dumps(merged), "role_id": role_id},
            )


def downgrade() -> None:
    return None
