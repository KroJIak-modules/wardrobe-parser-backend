from __future__ import annotations

from uuid import uuid4

from sqlalchemy import func

from app.core.database import SessionLocal
from app.models import (
    Filter,
    FilterAssignmentRuntimeState,
    FilterManualProduct,
    FilterNode,
    Product,
    ProductFilterAssignment,
    ProductListing,
    ProductListingMember,
    ProductPresentation,
    ShowcaseCategory,
    ShowcaseCategoryAttachment,
    Source,
    SourceSetting,
)
from app.schemas.taxonomy import TaxonomyState
from app.services.catalog.filter_assignment_service import ProductFilterAssignmentService
from app.services.catalog.product_ingest_service import ProductIngestService
from app.services.catalog.taxonomy_service import TaxonomyService


def _create_source(db, source_key: str) -> Source:
    source = Source(
        key=source_key,
        name=source_key,
        base_url=f"https://{source_key}",
        base_url_normalized=source_key,
    )
    db.add(source)
    db.flush()
    db.add(SourceSetting(source_id=int(source.id)))
    db.flush()
    return source


def _ingest_product(db, *, source_id: int, source_key: str, handle: str, title: str) -> Product:
    ProductIngestService(db).apply_batch(
        source_id=int(source_id),
        items=[
            {
                "url": f"https://{source_key}/products/{handle}",
                "handle": handle,
                "title": title,
                "description": "",
                "designer": "Manual Assignment Test Designer",
                "category": "misc",
                "tags": [],
                "gender": "unisex",
                "source_weight_grams": 500,
                "orderability_status": "orderable",
                "variants": [{"title": "UNI", "price": 120.0, "currency": "USD", "available": True}],
                "images": [],
            }
        ],
    )
    db.flush()
    listing = (
        db.query(ProductListing)
        .filter(ProductListing.source_id == int(source_id), ProductListing.handle == handle)
        .one()
    )
    return db.query(Product).filter(Product.primary_listing_id == int(listing.id)).one()


def _find_leaf(node, slug: str):
    if str(node.slug or "") == slug:
        return node
    for child in node.children:
        found = _find_leaf(child, slug)
        if found is not None:
            return found
    return None


def test_manual_only_plan_tracks_only_changed_manual_products() -> None:
    from app.schemas.taxonomy import TaxonomyFilterNode

    current = TaxonomyState(
        filters=[
            TaxonomyFilterNode(
                slug="root",
                title="Root",
                node_kind="multifilter",
                children=[
                    TaxonomyFilterNode(
                        slug="tops",
                        title="Tops",
                        node_kind="filter",
                        title_keywords=["tank"],
                        manual_product_ids=[1, 2],
                    )
                ],
            )
        ],
        custom_catalogs=[],
        showcase_categories=[],
    )
    next_state = TaxonomyState.model_validate(current.model_dump())
    next_state.filters[0].children[0].manual_product_ids = [2, 3]
    plan = TaxonomyService._build_filter_assignment_update_plan(  # noqa: SLF001
        current_state=current,
        next_state=next_state,
    )
    assert plan.mode == "partial"
    assert plan.manual_only is True
    assert plan.filter_slugs == ("tops",)
    assert plan.product_ids == (1, 2, 3)

    keyword_changed = TaxonomyState.model_validate(next_state.model_dump())
    keyword_changed.filters[0].children[0].title_keywords = ["tee"]
    keyword_plan = TaxonomyService._build_filter_assignment_update_plan(  # noqa: SLF001
        current_state=current,
        next_state=keyword_changed,
    )
    assert keyword_plan.mode == "partial"
    assert keyword_plan.manual_only is False


def test_manual_product_add_and_remove_apply_immediately_in_current_revision(monkeypatch) -> None:
    db = SessionLocal()
    suffix = uuid4().hex[:10]
    source_key = f"manual-assignment-{suffix}.example"
    root_slug = f"manual-root-{suffix}"
    leaf_slug = f"manual-leaf-{suffix}"
    try:
        source = _create_source(db, source_key)
        product = _ingest_product(
            db,
            source_id=int(source.id),
            source_key=source_key,
            handle=f"manual-item-{suffix}",
            title="Plain unisex item",
        )

        state = db.query(FilterAssignmentRuntimeState).filter(FilterAssignmentRuntimeState.id == 1).one_or_none()
        if state is None:
            state = FilterAssignmentRuntimeState(id=1)
            db.add(state)
        if int(state.applied_revision or 0) <= 0:
            state.applied_revision = 1
        state.target_revision = int(state.applied_revision)
        state.rebuild_started_at = None
        db.flush()
        revision = int(state.applied_revision)

        root_filter = Filter(
            title=f"Manual Root {suffix}",
            slug=root_slug,
            node_kind="multifilter",
            is_enabled=True,
            restrict_by_gender=True,
        )
        leaf_filter = Filter(
            title=f"Manual Leaf {suffix}",
            slug=leaf_slug,
            node_kind="filter",
            is_enabled=True,
            restrict_by_gender=True,
        )
        db.add_all([root_filter, leaf_filter])
        db.flush()

        max_root_position = int(
            db.query(func.max(FilterNode.position))
            .filter(FilterNode.parent_node_id.is_(None))
            .scalar()
            or 0
        )
        root_node = FilterNode(
            filter_id=int(root_filter.id),
            parent_node_id=None,
            position=max_root_position + 1,
        )
        db.add(root_node)
        db.flush()
        leaf_node = FilterNode(
            filter_id=int(leaf_filter.id),
            parent_node_id=int(root_node.id),
            position=1,
        )
        db.add(leaf_node)
        db.flush()

        women_category = db.query(ShowcaseCategory).filter(ShowcaseCategory.code == "women").one()
        max_attachment_position = int(
            db.query(func.max(ShowcaseCategoryAttachment.position))
            .filter(ShowcaseCategoryAttachment.showcase_category_id == int(women_category.id))
            .scalar()
            or 0
        )
        db.add(
            ShowcaseCategoryAttachment(
                showcase_category_id=int(women_category.id),
                attachment_kind="filter",
                filter_id=int(root_filter.id),
                position=max_attachment_position + 1,
            )
        )
        db.flush()

        taxonomy = TaxonomyService(db)
        current_state = taxonomy.get_state()
        payload = TaxonomyState.model_validate(current_state.model_dump())
        leaf_payload = None
        for root in payload.filters:
            leaf_payload = _find_leaf(root, leaf_slug)
            if leaf_payload is not None:
                break
        assert leaf_payload is not None
        leaf_payload.manual_product_ids = [int(product.id)]

        enqueue_all_calls: list[int] = []
        full_rebuild_calls: list[str] = []
        monkeypatch.setattr(
            ProductFilterAssignmentService,
            "enqueue_all_active_product_ids_after_commit",
            lambda self, batch_size=5000: enqueue_all_calls.append(int(batch_size)) or 0,
        )
        monkeypatch.setattr(
            ProductFilterAssignmentService,
            "request_full_rebuild",
            lambda self: full_rebuild_calls.append("full") or revision,
        )

        taxonomy.replace_state(payload, commit=False)

        assignment = (
            db.query(ProductFilterAssignment)
            .filter(ProductFilterAssignment.product_id == int(product.id))
            .filter(ProductFilterAssignment.revision == revision)
            .one_or_none()
        )
        assert assignment is not None
        assert assignment.filter_slug == leaf_slug
        assert int(assignment.manual_rank or 0) == 1
        assert enqueue_all_calls == []
        assert full_rebuild_calls == []

        # Удаление ручного закрепления тоже сразу пересчитывает только этот товар.
        payload_after_remove = TaxonomyState.model_validate(current_state.model_dump())
        leaf_after_remove = None
        for root in payload_after_remove.filters:
            leaf_after_remove = _find_leaf(root, leaf_slug)
            if leaf_after_remove is not None:
                break
        assert leaf_after_remove is not None
        leaf_after_remove.manual_product_ids = []
        taxonomy.replace_state(payload_after_remove, commit=False)

        assert (
            db.query(ProductFilterAssignment)
            .filter(ProductFilterAssignment.product_id == int(product.id))
            .filter(ProductFilterAssignment.revision == revision)
            .one_or_none()
            is None
        )
        assert enqueue_all_calls == []
        assert full_rebuild_calls == []
    finally:
        db.rollback()
        db.close()


def test_replace_state_preserves_existing_filter_ids_without_commit() -> None:
    db = SessionLocal()
    try:
        taxonomy = TaxonomyService(db)
        original = taxonomy.get_state()
        if not original.filters:
            return
        before = {
            str(item.slug): int(item.id)
            for item in taxonomy.repo.list_filters()
        }
        payload = TaxonomyState.model_validate(original.model_dump())
        payload.filters[0].display_title = "Проверка сохранения id"
        saved = taxonomy.replace_state(payload, commit=False)
        after = {
            str(item.slug): int(item.id)
            for item in taxonomy.repo.list_filters()
        }
        assert before == after
        assert saved.filters[0].display_title == "Проверка сохранения id"
    finally:
        db.rollback()
        db.close()
