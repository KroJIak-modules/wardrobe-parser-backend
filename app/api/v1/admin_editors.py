from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.schemas.admin_editors import (
    AdminDesignerEditorPayload,
    AdminDesignerBrandActionRequest,
    AdminDesignerSourceEnabledPatch,
    AdminDesignerVisibilityPatch,
    AdminFilterAssignmentRebuildStartResponse,
    AdminFilterAssignmentRebuildStatus,
    AdminTaxonomyEditorPayload,
)
from app.services.auth.admin_auth_service import AdminAuthContext, require_permission
from app.services.catalog.admin_designer_view_service import AdminDesignerViewService
from app.services.catalog.admin_again_view_service import AdminAgainViewService
from app.services.catalog.admin_editor_service import AdminEditorService


router = APIRouter(tags=["admin-editors"])


@router.get("/admin/designers/editor", response_model=AdminDesignerEditorPayload)
def get_admin_designers_editor_state(
    admin: AdminAuthContext = Depends(require_permission("control.designers.read")),
    db: Session = Depends(get_db),
) -> dict:
    payload = AdminEditorService(db).list_designer_editor_state()
    return AdminDesignerViewService(db, admin.user_id).apply_new_flags_to_editor_payload(payload)


@router.post("/admin/designers/brands/mark-all-viewed")
def mark_all_admin_brand_views_viewed(
    admin: AdminAuthContext = Depends(require_permission("control.designers.edit")),
    db: Session = Depends(get_db),
) -> dict:
    result = AdminDesignerViewService(db, admin.user_id).mark_all_brands_viewed()
    return {"ok": True, **result}


@router.post("/admin/designers/brands/view")
def mark_admin_brand_viewed_by_payload(
    payload: AdminDesignerBrandActionRequest,
    admin: AdminAuthContext = Depends(require_permission("control.designers.read")),
    db: Session = Depends(get_db),
) -> dict:
    source_brand = payload.source_brand
    AdminDesignerViewService(db, admin.user_id).mark_brand_viewed(source_brand)
    return {"ok": True, "source_brand": source_brand}


@router.post("/admin/designers/brands/again-view")
def mark_admin_brand_again_viewed_by_payload(
    payload: AdminDesignerBrandActionRequest,
    admin: AdminAuthContext = Depends(require_permission("control.designers.read")),
    db: Session = Depends(get_db),
) -> dict:
    source_brand = payload.source_brand
    AdminAgainViewService(db, admin.user_id).mark_brand_viewed(source_brand)
    return {"ok": True, "source_brand": source_brand}


@router.post("/admin/designers/designers/mark-all-viewed")
def mark_all_admin_designer_views_viewed(
    admin: AdminAuthContext = Depends(require_permission("control.designers.edit")),
    db: Session = Depends(get_db),
) -> dict:
    result = AdminDesignerViewService(db, admin.user_id).mark_all_designers_viewed()
    return {"ok": True, **result}


@router.post("/admin/designers/designers/{designer_id}/view")
def mark_admin_designer_view_viewed(
    designer_id: int,
    admin: AdminAuthContext = Depends(require_permission("control.designers.read")),
    db: Session = Depends(get_db),
) -> dict:
    AdminDesignerViewService(db, admin.user_id).mark_designer_viewed(designer_id)
    return {"ok": True, "designer_id": int(designer_id)}


@router.post("/admin/designers/designers/{designer_id}/again-view")
def mark_admin_designer_again_viewed(
    designer_id: int,
    admin: AdminAuthContext = Depends(require_permission("control.designers.read")),
    db: Session = Depends(get_db),
) -> dict:
    AdminAgainViewService(db, admin.user_id).mark_designer_viewed(designer_id)
    return {"ok": True, "designer_id": int(designer_id)}


@router.put("/admin/designers/editor", response_model=AdminDesignerEditorPayload)
def save_admin_designers_editor_state(
    payload: AdminDesignerEditorPayload,
    admin: AdminAuthContext = Depends(require_permission("control.designers.edit")),
    db: Session = Depends(get_db),
) -> dict:
    result = AdminEditorService(db).save_designer_editor_state(payload.model_dump(exclude_unset=True))
    db.commit()
    return AdminDesignerViewService(db, admin.user_id).apply_new_flags_to_editor_payload(result)


@router.delete("/admin/designers/{designer_id}", response_model=AdminDesignerEditorPayload)
def delete_admin_designer(
    designer_id: int,
    admin: AdminAuthContext = Depends(require_permission("control.designers.edit")),
    db: Session = Depends(get_db),
) -> dict:
    result = AdminEditorService(db).delete_designer(designer_id)
    db.commit()
    return AdminDesignerViewService(db, admin.user_id).apply_new_flags_to_editor_payload(result)


@router.post("/admin/designers/editor/designers/{designer_id}/reset", response_model=AdminDesignerEditorPayload)
def reset_admin_designer_manual_state(
    designer_id: int,
    admin: AdminAuthContext = Depends(require_permission("control.designers.edit")),
    db: Session = Depends(get_db),
) -> dict:
    result = AdminEditorService(db).reset_designer_manual_state(designer_id=designer_id)
    db.commit()
    return AdminDesignerViewService(db, admin.user_id).apply_new_flags_to_editor_payload(result)


@router.patch(
    "/admin/designers/editor/designers/{designer_id}/visible",
    response_model=AdminDesignerEditorPayload,
)
def set_admin_designer_visible(
    designer_id: int,
    payload: AdminDesignerVisibilityPatch,
    admin: AdminAuthContext = Depends(require_permission("control.designers.edit")),
    db: Session = Depends(get_db),
) -> dict:
    result = AdminEditorService(db).set_designer_visible(
        designer_id=designer_id,
        is_visible=bool(payload.is_visible),
    )
    db.commit()
    return AdminDesignerViewService(db, admin.user_id).apply_new_flags_to_editor_payload(result)


@router.post(
    "/admin/designers/editor/sources/reset",
    response_model=AdminDesignerEditorPayload,
)
def reset_admin_designer_source(
    payload: AdminDesignerBrandActionRequest,
    admin: AdminAuthContext = Depends(require_permission("control.designers.edit")),
    db: Session = Depends(get_db),
) -> dict:
    result = AdminEditorService(db).reset_designer_source(source_brand=payload.source_brand)
    db.commit()
    return AdminDesignerViewService(db, admin.user_id).apply_new_flags_to_editor_payload(result)


@router.patch(
    "/admin/designers/editor/sources/enabled",
    response_model=AdminDesignerSourceEnabledPatch,
    dependencies=[Depends(require_permission("control.designers.edit"))],
)
def set_admin_designer_source_enabled_by_payload(
    payload: AdminDesignerSourceEnabledPatch,
    db: Session = Depends(get_db),
) -> dict:
    result = AdminEditorService(db).set_designer_source_enabled(
        source_brand=payload.source_brand,
        include_in_designers=payload.include_in_designers,
    )
    db.commit()
    return result


@router.get("/admin/taxonomy/editor", dependencies=[Depends(require_permission("control.categories.read"))])
def get_admin_taxonomy_editor_state(db: Session = Depends(get_db)) -> dict:
    return AdminEditorService(db).list_taxonomy_editor_state()


@router.get("/admin/taxonomy/editor/product-library", dependencies=[Depends(require_permission("control.categories.read"))])
def search_admin_taxonomy_editor_product_library(
    q: str = Query(default="", max_length=255),
    limit: int = Query(default=12, ge=1, le=50),
    db: Session = Depends(get_db),
) -> dict:
    return {"items": AdminEditorService(db).search_taxonomy_product_library(query=q, limit=limit)}


@router.get("/admin/taxonomy/editor/manual-products", dependencies=[Depends(require_permission("control.categories.read"))])
def list_admin_taxonomy_editor_manual_products(
    scope: str = Query(..., pattern="^(filter|custom_catalog)$"),
    node_id: int = Query(..., ge=1),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=12, ge=1, le=50),
    db: Session = Depends(get_db),
) -> dict:
    return AdminEditorService(db).list_taxonomy_manual_products(
        scope=scope,
        node_id=node_id,
        offset=offset,
        limit=limit,
    )


@router.put("/admin/taxonomy/editor", dependencies=[Depends(require_permission("control.categories.edit"))])
def save_admin_taxonomy_editor_state(payload: AdminTaxonomyEditorPayload, db: Session = Depends(get_db)) -> dict:
    result = AdminEditorService(db).save_taxonomy_editor_state(payload.model_dump(exclude_unset=True))
    db.commit()
    return result


@router.get(
    "/admin/taxonomy/editor/filter-assignment-rebuild",
    response_model=AdminFilterAssignmentRebuildStatus,
    dependencies=[Depends(require_permission("control.categories.read"))],
)
def get_admin_taxonomy_filter_assignment_rebuild_status(db: Session = Depends(get_db)) -> dict:
    return AdminEditorService(db).get_filter_assignment_rebuild_status()


@router.post(
    "/admin/taxonomy/editor/filter-assignment-rebuild",
    response_model=AdminFilterAssignmentRebuildStartResponse,
    dependencies=[Depends(require_permission("control.categories.edit"))],
)
def request_admin_taxonomy_filter_assignment_rebuild(db: Session = Depends(get_db)) -> dict:
    started, status = AdminEditorService(db).request_filter_assignment_rebuild()
    db.commit()
    return {"ok": True, "started": started, "status": status}
