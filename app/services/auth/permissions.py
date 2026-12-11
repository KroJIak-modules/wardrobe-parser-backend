"""Permission catalog and normalization helpers."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PermissionScope:
    key: str
    read: str
    edit: str


# Каждый раздел соответствует своему экрану админки и двум правам:
# «Просмотр» открывает экран, «Редактирование» разрешает менять его.
# Право «Редактирование» без «Просмотра» бессмысленно и не выдаётся.
PERMISSION_SCOPES: tuple[PermissionScope, ...] = (
    PermissionScope(key="control.showcase", read="control.showcase.read", edit="control.showcase.edit"),
    PermissionScope(key="control.sources", read="control.sources.read", edit="control.sources.edit"),
    PermissionScope(key="control.sync", read="control.sync.read", edit="control.sync.edit"),
    PermissionScope(key="control.dedup", read="control.dedup.read", edit="control.dedup.edit"),
    PermissionScope(key="control.categories", read="control.categories.read", edit="control.categories.edit"),
    PermissionScope(key="control.designers", read="control.designers.read", edit="control.designers.edit"),
    PermissionScope(key="control.pricing", read="control.pricing.read", edit="control.pricing.edit"),
    PermissionScope(key="control.weight", read="control.weight.read", edit="control.weight.edit"),
    PermissionScope(key="control.payments", read="control.payments.read", edit="control.payments.edit"),
    PermissionScope(key="control.content", read="control.content.read", edit="control.content.edit"),
    PermissionScope(key="control.site_access", read="control.site_access.read", edit="control.site_access.edit"),
    PermissionScope(
        key="control.settings_transfer",
        read="control.settings_transfer.read",
        edit="control.settings_transfer.edit",
    ),
)

ALL_PERMISSION_KEYS = {scope.read for scope in PERMISSION_SCOPES} | {scope.edit for scope in PERMISSION_SCOPES}

# Соответствие «экран → право на просмотр»: используется админкой и на сервере,
# чтобы один раз описать, кто куда попадает.
SCOPE_READ_KEYS: dict[str, str] = {scope.key: scope.read for scope in PERMISSION_SCOPES}
SCOPE_EDIT_KEYS: dict[str, str] = {scope.key: scope.edit for scope in PERMISSION_SCOPES}


def normalize_permission_list(raw: object) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw if isinstance(raw, list) else []:
        key = str(item or "").strip()
        if not key or key not in ALL_PERMISSION_KEYS or key in seen:
            continue
        normalized.append(key)
        seen.add(key)
    return normalized


def drop_edits_without_read(raw: object) -> list[str]:
    """Убирает права «Редактирование» у разделов без «Просмотра»."""
    permissions = normalize_permission_list(raw)
    granted = set(permissions)
    scope_by_permission = {
        permission: scope
        for scope in PERMISSION_SCOPES
        for permission in (scope.read, scope.edit)
    }
    return [
        permission
        for permission in permissions
        if scope_by_permission[permission].read in granted
    ]
