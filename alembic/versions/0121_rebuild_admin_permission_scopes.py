"""rebuild role permissions for the new admin permission scopes

The admin permission model now has one scope per admin screen:
"Витрина и товары" (the admin showcase and "Все товары"), "Источники",
"Синхронизация" and the rest. The duplicated scopes are gone:
"showcase" and "control.content" were the same rights, "control.sync" and
"control.sources" overlapped, and "control.settings" was a super key that
opened payments, content, site access, settings transfer and sync.

Existing roles keep the same effective access: every old key is expanded
into the new scopes it used to open.

Revision ID: 0121_rebuild_admin_permission_scopes
Revises: 0120_update_protocol_index_to_cafe24_v2
"""

from __future__ import annotations

import json

from alembic import op
import sqlalchemy as sa


revision = "0121_rebuild_admin_permission_scopes"
down_revision = "0120_update_protocol_index_to_cafe24_v2"
branch_labels = None
depends_on = None


# Старое право → новые права, которые оно раньше открывало.
_LEGACY_TO_NEW: dict[str, tuple[str, ...]] = {
    # Товары и витрина админки стали одним разделом «Витрина и товары».
    "control.products.read": ("control.showcase.read",),
    "control.products.edit": ("control.showcase.edit",),
    # Старое «showcase» открывало и витрину админки, и контент.
    "showcase.read": ("control.showcase.read", "control.content.read"),
    "showcase.edit": ("control.showcase.edit", "control.content.edit"),
    # «Системные настройки» были слепком на остальные разделы.
    "control.settings.read": (
        "control.payments.read",
        "control.content.read",
        "control.site_access.read",
        "control.settings_transfer.read",
        "control.sync.read",
    ),
    "control.settings.edit": (
        "control.payments.edit",
        "control.content.edit",
        "control.site_access.edit",
        "control.settings_transfer.edit",
        "control.sync.edit",
    ),
}

# Права, которые пережили переезд без изменений.
_KEPT_PERMISSIONS = (
    "control.showcase.read",
    "control.showcase.edit",
    "control.sources.read",
    "control.sources.edit",
    "control.sync.read",
    "control.sync.edit",
    "control.dedup.read",
    "control.dedup.edit",
    "control.categories.read",
    "control.categories.edit",
    "control.designers.read",
    "control.designers.edit",
    "control.pricing.read",
    "control.pricing.edit",
    "control.weight.read",
    "control.weight.edit",
    "control.payments.read",
    "control.payments.edit",
    "control.content.read",
    "control.content.edit",
    "control.site_access.read",
    "control.site_access.edit",
    "control.settings_transfer.read",
    "control.settings_transfer.edit",
)

_KEPT = set(_KEPT_PERMISSIONS)

_READ_KEYS = {
    "control.showcase.read",
    "control.sources.read",
    "control.sync.read",
    "control.dedup.read",
    "control.categories.read",
    "control.designers.read",
    "control.pricing.read",
    "control.weight.read",
    "control.payments.read",
    "control.content.read",
    "control.site_access.read",
    "control.settings_transfer.read",
}

_EDIT_TO_READ = {
    "control.showcase.edit": "control.showcase.read",
    "control.sources.edit": "control.sources.read",
    "control.sync.edit": "control.sync.read",
    "control.dedup.edit": "control.dedup.read",
    "control.categories.edit": "control.categories.read",
    "control.designers.edit": "control.designers.read",
    "control.pricing.edit": "control.pricing.read",
    "control.weight.edit": "control.weight.read",
    "control.payments.edit": "control.payments.read",
    "control.content.edit": "control.content.read",
    "control.site_access.edit": "control.site_access.read",
    "control.settings_transfer.edit": "control.settings_transfer.read",
}


def _role_permissions(bind) -> list[tuple[int, list[str]]]:
    rows = bind.execute(sa.text("SELECT id, permissions FROM admin_role")).mappings()
    result: list[tuple[int, list[str]]] = []
    for row in rows:
        raw_permissions = row["permissions"]
        permissions = raw_permissions if isinstance(raw_permissions, list) else []
        result.append((int(row["id"]), [str(item) for item in permissions if str(item).strip()]))
    return result


def _rebuild(permissions: list[str]) -> list[str]:
    merged: list[str] = []
    known: set[str] = set()
    for permission in permissions:
        for target in _LEGACY_TO_NEW.get(permission, (permission,)):
            if target in _KEPT and target not in known:
                merged.append(target)
                known.add(target)
    # Право «Редактирование» без «Просмотра» не выдаётся.
    return [permission for permission in merged if permission in _READ_KEYS or _EDIT_TO_READ.get(permission) in known]


def upgrade() -> None:
    bind = op.get_bind()
    for role_id, permissions in _role_permissions(bind):
        rebuilt = _rebuild(permissions)
        if rebuilt != permissions:
            bind.execute(
                sa.text("UPDATE admin_role SET permissions = CAST(:permissions AS jsonb) WHERE id = :role_id"),
                {"permissions": json.dumps(rebuilt), "role_id": role_id},
            )


def downgrade() -> None:
    # Старые права восстановить нельзя: часть разделов была объединена.
    return None
