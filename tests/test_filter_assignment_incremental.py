from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from app.core.database import SessionLocal
from app.models import (
    Filter,
    FilterAssignmentRuntimeState,
    FilterTitleKeyword,
    ProductFilterAssignment,
)
from app.schemas.taxonomy import (
    TaxonomyFilterNode,
    TaxonomyState,
)
from app.services.catalog.filter_assignment_service import ProductFilterAssignmentService
from app.services.catalog.product_write_service import ProductWriteService
from app.services.catalog.taxonomy_service import TaxonomyService


def _create_manual_product(db, *, marker: str, title: str) -> int:
    return ProductWriteService(db).create_manual_product(
        {
            "title": title,
            "description_text": "Incremental filter assignment test",
            "designer_name": f"Incremental filter designer {marker}",
            "source_category_name": "Test category",
            "gender": "unisex",
            "availability_mode": "in_stock",
            "visibility_status": "visible",
            "orderability_status": "orderable",
            "variants": [{"title": "Default", "price": 1000, "currency": "RUB", "available": True}],
            "manual_image_asset_ids": [],
            "manual_weight_grams": 500,
            "filter_slugs": [],
            "custom_catalog_slugs": [],
        }
    )


def _capture_runtime_state(db) -> dict:
    state = db.query(FilterAssignmentRuntimeState).filter(FilterAssignmentRuntimeState.id == 1).one_or_none()
    if state is None:
        return {}
    return {
        "target_revision": int(state.target_revision or 0),
        "applied_revision": int(state.applied_revision or 0),
        "rebuild_total_products": int(state.rebuild_total_products or 0),
        "rebuild_processed_products": int(state.rebuild_processed_products or 0),
        "rebuild_requested_at": state.rebuild_requested_at,
        "rebuild_started_at": state.rebuild_started_at,
        "rebuild_completed_at": state.rebuild_completed_at,
        "last_error": state.last_error,
        "pending_filter_slugs": list(state.pending_filter_slugs or []),
    }


def _restore_runtime_state(db, previous: dict) -> None:
    state = db.query(FilterAssignmentRuntimeState).filter(FilterAssignmentRuntimeState.id == 1).one_or_none()
    if state is None:
        if not previous:
            return
        state = FilterAssignmentRuntimeState(id=1)
        db.add(state)
    if previous:
        for key, value in previous.items():
            setattr(state, key, value)
    else:
        state.target_revision = 0
        state.applied_revision = 0
        state.rebuild_total_products = 0
        state.rebuild_processed_products = 0
        state.rebuild_requested_at = None
        state.rebuild_started_at = None
        state.rebuild_completed_at = None
        state.last_error = None
        state.pending_filter_slugs = []
    db.commit()


def test_empty_filter_creation_does_not_request_rebuild(monkeypatch) -> None:
    db = SessionLocal()
    previous = _capture_runtime_state(db)
    try:
        state = db.query(FilterAssignmentRuntimeState).filter(FilterAssignmentRuntimeState.id == 1).one_or_none()
        if state is None:
            state = FilterAssignmentRuntimeState(id=1)
            db.add(state)
        state.target_revision = 0
        state.applied_revision = 0
        state.rebuild_started_at = None
        state.pending_filter_slugs = []
        db.commit()

        from app.services.catalog.taxonomy_service import _FilterAssignmentUpdatePlan

        plan = _FilterAssignmentUpdatePlan()
        full_rebuild_calls: list[str] = []
        monkeypatch.setattr(
            ProductFilterAssignmentService,
            "request_full_rebuild",
            lambda self: full_rebuild_calls.append("full") or 0,
        )
        TaxonomyService(db)._schedule_filter_assignment_update(plan)  # noqa: SLF001
        assert full_rebuild_calls == []
    finally:
        _restore_runtime_state(db, previous)
        db.close()


def test_empty_filter_creation_produces_no_recalculation_plan() -> None:
    current = TaxonomyState(
        filters=[
            TaxonomyFilterNode(
                slug="existing-coat",
                title="Existing Coat",
                node_kind="filter",
                title_keywords=["coat"],
            )
        ],
        custom_catalogs=[],
        showcase_categories=[],
    )
    next_state = TaxonomyState.model_validate(current.model_dump())
    next_state.filters.append(
        TaxonomyFilterNode(
            slug="empty-filter",
            title="Empty Filter",
            node_kind="filter",
        )
    )

    plan = TaxonomyService._build_filter_assignment_update_plan(  # noqa: SLF001
        current_state=current,
        next_state=next_state,
    )
    assert plan.filter_slugs == ()
    assert plan.manual_product_ids == ()

    with_keyword = TaxonomyState.model_validate(next_state.model_dump())
    with_keyword.filters[-1].title_keywords = ["jacket"]
    keyword_plan = TaxonomyService._build_filter_assignment_update_plan(  # noqa: SLF001
        current_state=current,
        next_state=with_keyword,
    )
    assert keyword_plan.filter_slugs == ("empty-filter",)
    assert keyword_plan.manual_product_ids == ()


def test_schedule_filter_slugs_does_not_restart_running_full_rebuild() -> None:
    db = SessionLocal()
    previous = _capture_runtime_state(db)
    try:
        state = db.query(FilterAssignmentRuntimeState).filter(FilterAssignmentRuntimeState.id == 1).one_or_none()
        if state is None:
            state = FilterAssignmentRuntimeState(id=1)
            db.add(state)
        state.target_revision = 2
        state.applied_revision = 1
        state.rebuild_started_at = datetime.now(timezone.utc)
        state.pending_filter_slugs = []
        db.commit()

        service = ProductFilterAssignmentService(db)
        service.schedule_filter_slugs(["coat"])
        assert service.request_full_rebuild() == 2
        db.commit()

        db.expire_all()
        refreshed = db.query(FilterAssignmentRuntimeState).filter(FilterAssignmentRuntimeState.id == 1).one()
        assert int(refreshed.target_revision or 0) == 2
        assert int(refreshed.applied_revision or 0) == 1
        assert refreshed.rebuild_started_at is not None
        assert list(refreshed.pending_filter_slugs or []) == ["coat"]
    finally:
        _restore_runtime_state(db, previous)
        db.close()


def test_keyword_change_updates_only_affected_products_and_skips_empty_filter(monkeypatch) -> None:
    db = SessionLocal()
    previous = _capture_runtime_state(db)
    marker = uuid4().hex[:8]
    product_ids: list[int] = []
    filter_ids: list[int] = []
    try:
        product_a = _create_manual_product(db, marker=marker, title="Alpha Jacket")
        product_b = _create_manual_product(db, marker=marker, title="Beta Shirt")
        product_c = _create_manual_product(db, marker=marker, title="Gamma Coat")
        product_ids = [product_a, product_b, product_c]

        filter_a = Filter(
            title="Alpha",
            slug=f"alpha-{marker}",
            node_kind="filter",
            is_enabled=True,
            restrict_by_gender=False,
        )
        filter_b = Filter(
            title="Beta",
            slug=f"beta-{marker}",
            node_kind="filter",
            is_enabled=True,
            restrict_by_gender=False,
        )
        empty_filter = Filter(
            title="Empty",
            slug=f"empty-{marker}",
            node_kind="filter",
            is_enabled=True,
            restrict_by_gender=False,
        )
        db.add_all([filter_a, filter_b, empty_filter])
        db.flush()
        filter_ids = [int(filter_a.id), int(filter_b.id), int(empty_filter.id)]
        keyword_a = FilterTitleKeyword(filter_id=int(filter_a.id), keyword="alpha")
        db.add_all(
            [
                keyword_a,
                FilterTitleKeyword(filter_id=int(filter_b.id), keyword="beta"),
            ]
        )

        state = db.query(FilterAssignmentRuntimeState).filter(FilterAssignmentRuntimeState.id == 1).one_or_none()
        if state is None:
            state = FilterAssignmentRuntimeState(id=1)
            db.add(state)
        state.target_revision = 1
        state.applied_revision = 1
        state.rebuild_started_at = None
        state.rebuild_processed_products = 0
        state.rebuild_total_products = 0
        state.pending_filter_slugs = []
        db.commit()

        service = ProductFilterAssignmentService(db)
        service._replace_revision_assignments_for_product_ids(  # noqa: SLF001
            revision=1,
            product_ids=product_ids,
        )
        db.commit()
        assert [
            row.filter_slug
            for row in db.query(ProductFilterAssignment)
            .filter(ProductFilterAssignment.revision == 1)
            .filter(ProductFilterAssignment.product_id == product_a)
            .all()
        ] == [f"alpha-{marker}"]
        assert [
            row.filter_slug
            for row in db.query(ProductFilterAssignment)
            .filter(ProductFilterAssignment.revision == 1)
            .filter(ProductFilterAssignment.product_id == product_b)
            .all()
        ] == [f"beta-{marker}"]
        assert (
            db.query(ProductFilterAssignment)
            .filter(ProductFilterAssignment.revision == 1)
            .filter(ProductFilterAssignment.product_id == product_c)
            .one_or_none()
            is None
        )

        specs = service._enabled_filter_specs()  # noqa: SLF001
        assert f"empty-{marker}" not in {spec.slug for spec in specs}

        keyword_a.keyword = "gamma"
        db.flush()
        service.schedule_filter_slugs([f"alpha-{marker}"])
        db.commit()

        affected_batches: list[list[int]] = []
        original_apply = service._apply_inputs_to_applied_revision  # noqa: SLF001

        def capture_apply(**kwargs):
            affected_batches.append([int(product_id) for product_id in kwargs["product_ids"]])
            return original_apply(**kwargs)

        weight_enqueued: list[int] = []
        monkeypatch.setattr(service, "_apply_inputs_to_applied_revision", capture_apply)
        monkeypatch.setattr(
            ProductFilterAssignmentService,
            "_enqueue_weight_recalc_for_product_ids",
            staticmethod(lambda product_ids: weight_enqueued.extend(sorted(int(item) for item in product_ids))),
        )

        processed = service.process_pending_filter_changes(batch_size=1)

        assert processed >= 3
        affected_product_ids = {product_id for batch in affected_batches for product_id in batch}
        assert product_a in affected_product_ids
        assert product_c in affected_product_ids
        assert product_b not in affected_product_ids

        db.expire_all()
        assignments_by_product_id = {
            int(row.product_id): str(row.filter_slug)
            for row in db.query(ProductFilterAssignment)
            .filter(ProductFilterAssignment.revision == 1)
            .filter(ProductFilterAssignment.product_id.in_(product_ids))
            .all()
        }
        assert product_a not in assignments_by_product_id
        assert assignments_by_product_id[product_b] == f"beta-{marker}"
        assert assignments_by_product_id[product_c] == f"alpha-{marker}"
        assert product_a in weight_enqueued
        assert product_c in weight_enqueued
        assert product_b not in weight_enqueued

        refreshed = db.query(FilterAssignmentRuntimeState).filter(FilterAssignmentRuntimeState.id == 1).one()
        assert refreshed.rebuild_started_at is None
        assert list(refreshed.pending_filter_slugs or []) == []
        assert service.get_rebuild_status()["state"] == "idle"
    finally:
        for filter_id in filter_ids:
            db.query(ProductFilterAssignment).filter(ProductFilterAssignment.filter_slug.like(f"%{marker}%")).delete(synchronize_session=False)
            db.query(FilterTitleKeyword).filter(FilterTitleKeyword.filter_id == filter_id).delete(synchronize_session=False)
            db.query(Filter).filter(Filter.id == filter_id).delete(synchronize_session=False)
        for product_id in product_ids:
            db.query(ProductFilterAssignment).filter(ProductFilterAssignment.product_id == product_id).delete(synchronize_session=False)
        db.commit()
        for product_id in product_ids:
            ProductWriteService(db).delete_manual_product(product_id=product_id)
        db.commit()
        _restore_runtime_state(db, previous)
        db.close()


def test_removed_filter_recalculation_does_not_scan_catalog(monkeypatch) -> None:
    db = SessionLocal()
    previous = _capture_runtime_state(db)
    marker = uuid4().hex[:8]
    product_ids: list[int] = []
    removed_slug = f"removed-{marker}"
    try:
        product_id = _create_manual_product(db, marker=marker, title="Removed Filter Product")
        product_ids = [product_id]
        state = db.query(FilterAssignmentRuntimeState).filter(FilterAssignmentRuntimeState.id == 1).one_or_none()
        if state is None:
            state = FilterAssignmentRuntimeState(id=1)
            db.add(state)
        state.target_revision = 1
        state.applied_revision = 1
        state.rebuild_started_at = None
        state.rebuild_processed_products = 0
        state.rebuild_total_products = 0
        state.pending_filter_slugs = [removed_slug]
        db.add(
            ProductFilterAssignment(
                product_id=product_id,
                revision=1,
                filter_slug=removed_slug,
                filter_label="Removed",
                manual_rank=0,
                match_score=1,
                matched_local_keywords=[],
                matched_title_keywords=[],
            )
        )
        db.commit()

        service = ProductFilterAssignmentService(db)

        def fail_scan(*, last_product_id: int, limit: int) -> list[int]:
            raise AssertionError("removed filter recalculation must not scan all active products")

        monkeypatch.setattr(service.products, "list_active_product_ids_after", fail_scan)
        monkeypatch.setattr(
            ProductFilterAssignmentService,
            "_enqueue_weight_recalc_for_product_ids",
            staticmethod(lambda product_ids: None),
        )

        processed = service.process_pending_filter_changes(batch_size=10)

        assert processed == 1
        db.expire_all()
        assert (
            db.query(ProductFilterAssignment)
            .filter(ProductFilterAssignment.product_id == product_id)
            .filter(ProductFilterAssignment.revision == 1)
            .one_or_none()
            is None
        )
        refreshed = db.query(FilterAssignmentRuntimeState).filter(FilterAssignmentRuntimeState.id == 1).one()
        assert list(refreshed.pending_filter_slugs or []) == []
        assert refreshed.rebuild_started_at is None
    finally:
        for product_id in product_ids:
            db.query(ProductFilterAssignment).filter(ProductFilterAssignment.product_id == product_id).delete(synchronize_session=False)
        db.commit()
        for product_id in product_ids:
            ProductWriteService(db).delete_manual_product(product_id=product_id)
        db.commit()
        _restore_runtime_state(db, previous)
        db.close()
