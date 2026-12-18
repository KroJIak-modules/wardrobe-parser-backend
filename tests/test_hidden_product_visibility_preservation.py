from __future__ import annotations

from uuid import uuid4

from app.core.database import SessionLocal
from app.models import Product, ProductDedupDecision, ProductListing, ProductListingImage, ProductListingMember, Source, SourceSetting
from app.services.catalog.dedup_service_v2 import DedupServiceV2
from app.services.catalog.designer_catalog_sync_service import DesignerCatalogSyncService
from app.services.catalog.product_ingest_service import ProductIngestService
from app.services.catalog.product_write_service import ProductWriteService


def _create_manual_product(db, *, title: str, designer_name: str) -> int:
    return ProductWriteService(db).create_manual_product(
        {
            "title": title,
            "description_text": "Visibility preservation test",
            "designer_name": designer_name,
            "source_category_name": "Category",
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


def _create_source(db, *, key: str) -> Source:
    source = Source(
        key=key,
        name=key.replace("-", " ").title(),
        base_url=f"https://{key}.example.com",
        base_url_normalized=f"https://{key}.example.com",
    )
    db.add(source)
    db.flush()
    db.add(SourceSetting(source_id=int(source.id)))
    db.flush()
    return source


def _attach_sync_listing(db, *, product_id: int, source: Source, suffix: str) -> int:
    ProductIngestService(db).apply_batch(
        source_id=int(source.id),
        items=[
            {
                "url": f"https://{source.key}.example.com/products/{suffix}",
                "handle": f"product-{suffix}",
                "title": f"Sync listing {suffix}",
                "description": "Sync listing description",
                "designer": "ZZ HIDDEN SYNC BRAND",
                "category": "Category",
                "tags": [],
                "gender": "unisex",
                "source_weight_grams": 500,
                "orderability_status": "orderable",
                "variants": [{"title": "Default", "price": 1000, "currency": "RUB", "available": True}],
                "images": [f"https://{source.key}.example.com/images/{suffix}.jpg"],
            }
        ],
        target_product_id=int(product_id),
    )
    db.flush()
    listing = (
        db.query(ProductListing)
        .filter(ProductListing.source_id == int(source.id), ProductListing.handle == f"product-{suffix}")
        .one()
    )
    return int(listing.id)


def test_combine_merge_and_undo_keep_manual_hidden_status() -> None:
    db = SessionLocal()
    marker = uuid4().hex[:8]
    try:
        designer_name = f"ZZ HIDDEN DEDUP {marker}"
        left_id = _create_manual_product(db, title=f"Hidden Left {marker}", designer_name=designer_name)
        right_id = _create_manual_product(db, title=f"Hidden Right {marker}", designer_name=designer_name)
        for product_id in (left_id, right_id):
            product = db.query(Product).filter(Product.id == int(product_id)).one()
            product.site_sort_price_rub = 1000
            db.add(
                ProductListingImage(
                    listing_id=int(product.primary_listing_id),
                    position=0,
                    url=f"https://images.example/{product_id}.jpg",
                )
            )
        db.flush()
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)
        ProductWriteService(db).update_product(product_id=left_id, payload={"visibility_status": "hidden"})
        db.flush()

        combined_id = DedupServiceV2(db).merge(
            product_ids=[left_id, right_id],
            primary_product_id=left_id,
            merge_mode="combine",
        )
        db.flush()
        db.expire_all()

        combined = db.query(Product).filter(Product.id == int(combined_id)).one()
        assert combined.is_manually_hidden is True
        assert combined.visibility_status == "hidden"

        decision = (
            db.query(ProductDedupDecision)
            .filter(ProductDedupDecision.created_product_id == int(combined_id))
            .one()
        )
        DedupServiceV2(db).undo(decision_id=int(decision.id))
        db.flush()
        db.expire_all()

        restored_left = db.query(Product).filter(Product.id == int(left_id)).one()
        restored_right = db.query(Product).filter(Product.id == int(right_id)).one()
        assert restored_left.is_manually_hidden is True
        assert restored_left.visibility_status == "hidden"
        assert restored_right.is_manually_hidden is False
        assert restored_right.visibility_status == "visible"
    finally:
        db.rollback()
        db.close()


def test_delete_manual_product_detached_sync_listing_keeps_hidden_status() -> None:
    db = SessionLocal()
    marker = uuid4().hex[:8]
    try:
        source = _create_source(db, key=f"hidden-delete-{marker}")
        product_id = _create_manual_product(
            db,
            title=f"Hidden Manual {marker}",
            designer_name=f"ZZ HIDDEN MANUAL {marker}",
        )
        sync_listing_id = _attach_sync_listing(db, product_id=product_id, source=source, suffix=f"delete-{marker}")
        ProductWriteService(db).update_product(product_id=product_id, payload={"visibility_status": "hidden"})
        db.flush()

        ProductWriteService(db).delete_manual_product(product_id=product_id)
        db.flush()
        db.expire_all()

        detached = (
            db.query(Product)
            .filter(Product.primary_listing_id == int(sync_listing_id))
            .one()
        )
        assert detached.is_manually_hidden is True
        assert detached.visibility_status == "hidden"
    finally:
        db.rollback()
        db.close()


def test_unbind_listing_detached_product_keeps_hidden_status() -> None:
    db = SessionLocal()
    marker = uuid4().hex[:8]
    try:
        source = _create_source(db, key=f"hidden-unbind-{marker}")
        product_id = _create_manual_product(
            db,
            title=f"Hidden Unbind {marker}",
            designer_name=f"ZZ HIDDEN UNBIND {marker}",
        )
        sync_listing_id = _attach_sync_listing(db, product_id=product_id, source=source, suffix=f"unbind-{marker}")
        ProductWriteService(db).update_product(product_id=product_id, payload={"visibility_status": "hidden"})
        db.flush()

        detached_id = ProductWriteService(db).unbind_listing(product_id=product_id, listing_id=sync_listing_id)
        db.flush()
        db.expire_all()

        detached = db.query(Product).filter(Product.id == int(detached_id)).one()
        assert detached.is_manually_hidden is True
        assert detached.visibility_status == "hidden"
        remaining = db.query(Product).filter(Product.id == int(product_id)).one()
        assert remaining.visibility_status == "hidden"
    finally:
        db.rollback()
        db.close()


def test_rebuilding_combine_tree_keeps_hidden_snapshot_status() -> None:
    db = SessionLocal()
    marker = uuid4().hex[:8]
    try:
        designer_name = f"ZZ HIDDEN REBUILD {marker}"
        left_id = _create_manual_product(db, title=f"Rebuild Left {marker}", designer_name=designer_name)
        middle_id = _create_manual_product(db, title=f"Rebuild Middle {marker}", designer_name=designer_name)
        right_id = _create_manual_product(db, title=f"Rebuild Right {marker}", designer_name=designer_name)
        combined_ab_id = DedupServiceV2(db).merge(product_ids=[left_id, middle_id], merge_mode="combine")
        combined_abc_id = DedupServiceV2(db).merge(product_ids=[combined_ab_id, right_id], merge_mode="combine")
        ProductWriteService(db).update_product(product_id=combined_abc_id, payload={"visibility_status": "hidden"})
        db.flush()

        ProductWriteService(db).delete_manual_product(product_id=left_id)
        db.flush()
        db.expire_all()

        middle = db.query(Product).filter(Product.id == int(middle_id)).one()
        rebuilt_id = int(middle.dedup_target_product_id)
        rebuilt = db.query(Product).filter(Product.id == rebuilt_id).one()
        assert rebuilt.is_manually_hidden is True
        assert rebuilt.visibility_status == "hidden"
    finally:
        db.rollback()
        db.close()
