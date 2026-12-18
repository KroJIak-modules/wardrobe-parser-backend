from __future__ import annotations

from fastapi.testclient import TestClient
import pytest
from uuid import uuid4

import app.api.v1.auth as auth_module
from app.core.database import SessionLocal
from app.main import app
from app.models import CatalogPresenceState, Designer, DesignerSourceName, Product, ProductListing, ProductListingImage, ProductListingMember, ProductListingVariant, Source, SourceSetting
from app.services.catalog.admin_editor_service import AdminEditorService
from app.services.catalog.designer_catalog_sync_service import DesignerCatalogSyncService
from app.services.catalog.product_visibility_service import ProductVisibilityService
from app.services.catalog.product_write_service import ProductWriteService


def _create_source(db, *, key: str) -> Source:
    source = Source(
        key=key,
        name=key.replace("-", " ").title(),
        base_url=f"https://{key}.example.com",
        base_url_normalized=f"https://{key}.example.com",
    )
    db.add(source)
    db.flush()
    return source


def _create_sync_product(db, *, source: Source, brand: str, suffix: str, status: str = "orderable") -> tuple[Product, ProductListing]:
    product = Product(
        gender="unisex",
        availability_mode="by_order",
        lifecycle_status="active",
        visibility_status="visible",
    )
    db.add(product)
    db.flush()

    listing = ProductListing(
        source_id=int(source.id),
        url=f"https://{source.key}.example.com/products/{suffix}",
        url_normalized=f"https://{source.key}.example.com/products/{suffix}",
        host_normalized=f"{source.key}.example.com",
        handle=f"product-{suffix}",
        source_title=f"Product {suffix}",
        source_designer_raw=brand,
        orderability_status=status,
        ingest_mode="sync",
    )
    db.add(listing)
    db.flush()

    db.add(ProductListingMember(product_id=int(product.id), listing_id=int(listing.id)))
    db.add(
        ProductListingImage(
            listing_id=int(listing.id),
            position=0,
            url=f"https://{source.key}.example.com/images/{suffix}.jpg",
        )
    )
    db.flush()
    product.primary_listing_id = int(listing.id)
    product.site_sort_price_rub = 100
    db.flush()
    return product, listing


class DummyLimiter:
    def __init__(self) -> None:
        self.failed: dict[str, int] = {}

    def is_limited(self, client_key: str) -> bool:
        return self.failed.get(client_key, 0) >= 2

    def register_failed_attempt(self, client_key: str) -> None:
        self.failed[client_key] = self.failed.get(client_key, 0) + 1


def _authorized_client(monkeypatch) -> TestClient:
    monkeypatch.setattr(auth_module, "_login_rate_limiter", DummyLimiter())
    client = TestClient(app)
    login = client.post("/api/v1/auth/login", json={"login": "superadmin", "password": "Q7m2Lx9pRt"})
    assert login.status_code == 200
    return client


def test_designer_editor_state_sorts_final_designers_like_public_directory() -> None:
    db = SessionLocal()
    try:
        names = ["Zulu 10", "alpha 2", "Alpha 11"]
        db.add_all(Designer(name=name, slug=f"designer-sort-{index}") for index, name in enumerate(names))
        db.flush()

        state = AdminEditorService(db).list_designer_editor_state()
        ordered_names = [item["name"] for item in state["designers"] if item["name"] in names]

        assert ordered_names == ["Alpha 11", "alpha 2", "Zulu 10"]
    finally:
        db.rollback()
        db.close()


def test_active_source_brand_creates_catalog_designer_automatically() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-alpha")
        brand = "ZZ TEST 1017 ALYX 9SM"
        _create_sync_product(db, source=source, brand=brand, suffix="alyx")
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)

        result = AdminEditorService(db).list_designer_editor_state()

        row = next(item for item in result["rows"] if item["source_brand"] == brand)
        assert row["include_in_designers"] is True
        assert row["designer_name"] == brand
        assert row["source_product_count"] == 1
        assert row["source_non_public_product_count"] == 0
        assert row["source_public_product_count"] == 1

        persisted_mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        persisted_designer = db.query(Designer).filter(Designer.name == brand).one()

        assert persisted_mapping.is_enabled is True
        assert persisted_mapping.is_admin_touched is False
        assert persisted_mapping.designer_name == brand
        assert int(persisted_mapping.designer_id or 0) == int(persisted_designer.id)
        assert persisted_designer.origin_kind == "auto"
        assert persisted_designer.is_admin_touched is False
    finally:
        db.rollback()
        db.close()


@pytest.mark.parametrize(
    ("source_brand", "designer_name"),
    [
        ("ZZ TEST Source Brand", "ZZ TEST Final Designer"),
        ("ZZ TEST Source/Brand", "ZZ TEST Final/Designer"),
    ],
)
def test_delete_designer_unlinks_source_brands_and_restores_their_auto_designer(
    source_brand: str,
    designer_name: str,
) -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key=f"source-delete-designer-{uuid4().hex[:8]}")
        product, _ = _create_sync_product(
            db,
            source=source,
            brand=source_brand,
            suffix=f"delete-designer-{uuid4().hex[:8]}",
        )
        service = AdminEditorService(db)
        initial_state = service.list_designer_editor_state()
        row = next(item for item in initial_state["rows"] if item["source_brand"] == source_brand)
        row["designer_name"] = designer_name
        initial_state["designers"].append(
            {
                "id": "new-designer",
                "name": designer_name,
                "description": "",
            }
        )
        service.save_designer_editor_state(initial_state)

        deleted_designer = db.query(Designer).filter(Designer.name == designer_name).one()
        deleted_designer_id = int(deleted_designer.id)
        ProductWriteService(db).update_product(
            product_id=int(product.id),
            payload={"brand_override_name": designer_name},
        )
        db.refresh(product)
        assert product.presentation is not None
        assert product.presentation.brand_override_name == designer_name
        result = service.delete_designer(deleted_designer_id)

        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == source_brand).one()
        db.refresh(product)
        assert db.query(Designer).filter(Designer.id == deleted_designer_id).one_or_none() is None
        assert mapping.designer_name == source_brand
        assert mapping.is_admin_touched is False
        assert mapping.designer_id is not None
        assert int(mapping.designer_id) != deleted_designer_id
        assert product.designer_id == mapping.designer_id
        assert product.designer is not None
        assert product.designer.name == source_brand
        assert product.presentation is not None
        assert product.presentation.brand_override_name is None
        assert all(item["name"] != designer_name for item in result["designers"])
    finally:
        db.rollback()
        db.close()


def test_targeted_reconcile_does_not_relink_unrelated_products() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key=f"targeted-reconcile-{uuid4().hex[:8]}")
        first, _ = _create_sync_product(db, source=source, brand="ZZ Targeted One", suffix="one")
        second, _ = _create_sync_product(db, source=source, brand="ZZ Targeted Two", suffix="two")
        sync = DesignerCatalogSyncService(db)
        sync.reconcile(sync_product_links=True)
        first.designer_id = None
        second.designer_id = None
        db.flush()
        sync.reconcile(sync_product_links=True, product_link_source_brands={"ZZ Targeted One"})
        assert first.designer_id is not None
        assert second.designer_id is None
    finally:
        db.rollback()
        db.close()


def test_real_designer_brand_disappearance_and_return_produces_again() -> None:
    from app.repositories.catalog_again import AdminAgainViewRepository
    from app.services.catalog.admin_designer_view_service import AdminDesignerViewService

    db = SessionLocal()
    try:
        source = _create_source(db, key=f"again-designer-{uuid4().hex[:10]}")
        brand = f"Again Scenario {uuid4().hex[:10]}"
        _, listing = _create_sync_product(db, source=source, brand=brand, suffix="again")
        sync = DesignerCatalogSyncService(db)
        sync.reconcile(sync_product_links=True, track_reappearance=True)
        db.flush()
        listing.orderability_status = "sold_out"
        sync.reconcile(sync_product_links=True, track_reappearance=True)
        mapping = db.query(DesignerSourceName).filter_by(source_name=brand).one()
        assert mapping.is_enabled is False
        listing.orderability_status = "orderable"
        sync.reconcile(sync_product_links=True, track_reappearance=True)
        payload = AdminDesignerViewService(db, 1).apply_new_flags_to_editor_payload(
            AdminEditorService(db).list_designer_editor_state()
        )
        assert next(row for row in payload["rows"] if row["source_brand"] == brand)["is_again"] is True
        assert next(row for row in payload["designers"] if row["name"] == brand)["is_again"] is True
        views = AdminAgainViewRepository(db)
        views.mark_viewed(admin_user_id=1, entity_kind="brand", entity_key=brand)
        assert views.filter_again_keys(admin_user_id=1, entity_kind="brand", entity_keys=[brand]) == set()
        assert views.filter_again_keys(admin_user_id=1, entity_kind="designer", entity_keys=[brand]) == {brand}
    finally:
        db.rollback()
        db.close()


def test_designer_editor_counts_unavailable_products_separately_from_public_products() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-counts")
        brand = "ZZ TEST Availability Counts"
        _create_sync_product(db, source=source, brand=brand, suffix="available")
        _create_sync_product(db, source=source, brand=brand, suffix="sold-out", status="sold_out")
        _create_sync_product(db, source=source, brand=brand, suffix="unavailable", status="unavailable")

        state = AdminEditorService(db).list_designer_editor_state()
        row = next(item for item in state["rows"] if item["source_brand"] == brand)

        assert row["source_product_count"] == 3
        assert row["source_non_public_product_count"] == 2
        assert row["source_public_product_count"] == 1
    finally:
        db.rollback()
        db.close()


def test_untouched_designer_auto_disables_when_all_products_are_not_orderable_and_reenables() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-auto-availability")
        brand = "ZZ TEST Automatic Availability"
        _, listing = _create_sync_product(db, source=source, brand=brand, suffix="availability")
        sync = DesignerCatalogSyncService(db)

        sync.reconcile(sync_product_links=True)
        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        assert mapping.is_enabled is True

        listing.orderability_status = "sold_out"
        sync.reconcile(sync_product_links=True)
        assert mapping.is_enabled is False

        listing.orderability_status = "unavailable"
        sync.reconcile(sync_product_links=True)
        assert mapping.is_enabled is False

        listing.orderability_status = "orderable"
        sync.reconcile(sync_product_links=True)
        assert mapping.is_enabled is True
    finally:
        db.rollback()
        db.close()


def test_untouched_designer_auto_availability_uses_public_candidate_rule() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-public-candidate")
        brand = "ZZ TEST Public Candidate"
        product, listing = _create_sync_product(db, source=source, brand=brand, suffix="public-candidate")
        sync = DesignerCatalogSyncService(db)

        sync.reconcile(sync_product_links=True)
        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        assert mapping.is_enabled is True

        product.is_manually_hidden = True
        sync.reconcile(sync_product_links=True)
        assert mapping.is_enabled is False

        product.is_manually_hidden = False
        sync.reconcile(sync_product_links=True)
        assert mapping.is_enabled is True

        setting = SourceSetting(source_id=int(source.id), hide_auto_added_products=True)
        db.add(setting)
        sync.reconcile(sync_product_links=True)
        assert mapping.is_enabled is False

        setting.hide_auto_added_products = False
        product.site_sort_price_rub = None
        sync.reconcile(sync_product_links=True)
        assert mapping.is_enabled is False

        product.site_sort_price_rub = 100
        db.query(ProductListingImage).filter(ProductListingImage.listing_id == int(listing.id)).delete(synchronize_session=False)
        sync.reconcile(sync_product_links=True)
        assert mapping.is_enabled is False

        db.add(ProductListingImage(listing_id=int(listing.id), position=0, url="https://example.com/restored.jpg"))
        sync.reconcile(sync_product_links=True)
        assert mapping.is_enabled is True
    finally:
        db.rollback()
        db.close()


def test_untouched_source_brand_is_disabled_when_all_products_become_unavailable() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-beta")
        brand = "ZZ TEST JULIUS"
        product, listing = _create_sync_product(db, source=source, brand=brand, suffix="julius")

        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)
        assert db.query(Designer).filter(Designer.name == brand).count() == 1
        assert int(db.query(Product).filter(Product.id == int(product.id)).one().designer_id or 0) > 0

        listing.orderability_status = "unavailable"
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)

        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        assert mapping.is_enabled is False
        assert db.query(Designer).filter(Designer.name == brand).count() == 1
        assert db.query(Product).filter(Product.id == int(product.id)).one().designer_id == mapping.designer_id
    finally:
        db.rollback()
        db.close()


def test_reenabling_source_brand_restores_product_designer_links() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-reenable-links")
        brand = "ZZ TEST Reenable Designer Links"
        product, _ = _create_sync_product(db, source=source, brand=brand, suffix="reenable-links")
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)
        assert db.query(Product).filter(Product.id == int(product.id)).one().designer_id is not None

        service = AdminEditorService(db)
        service.set_designer_source_enabled(source_brand=brand, include_in_designers=False)
        disabled = db.query(Product).filter(Product.id == int(product.id)).one()
        assert disabled.designer_id is not None
        assert disabled.visibility_status == "hidden"

        service.set_designer_source_enabled(source_brand=brand, include_in_designers=True)
        restored = db.query(Product).filter(Product.id == int(product.id)).one()
        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        assert restored.designer_id == mapping.designer_id
    finally:
        db.rollback()
        db.close()


def test_brand_visibility_preserves_manual_hidden_products() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-brand-visibility")
        brand = "ZZ TEST Brand Visibility"
        automatic_product, automatic_listing = _create_sync_product(db, source=source, brand=brand, suffix="automatic")
        manual_product, _ = _create_sync_product(db, source=source, brand=brand, suffix="manual")
        manual_product.is_manually_hidden = True
        sync = DesignerCatalogSyncService(db)
        sync.reconcile(sync_product_links=True)

        AdminEditorService(db).set_designer_source_enabled(source_brand=brand, include_in_designers=False)
        db.expire_all()
        assert db.query(Product).filter(Product.id == int(automatic_product.id)).one().visibility_status == "hidden"
        assert db.query(Product).filter(Product.id == int(manual_product.id)).one().visibility_status == "hidden"

        AdminEditorService(db).set_designer_source_enabled(source_brand=brand, include_in_designers=True)
        automatic_listing.orderability_status = "orderable"
        db.flush()
        ProductVisibilityService(db).refresh_product_ids([int(automatic_product.id)])
        db.expire_all()
        assert db.query(Product).filter(Product.id == int(automatic_product.id)).one().visibility_status == "visible"
        assert db.query(Product).filter(Product.id == int(manual_product.id)).one().visibility_status == "hidden"

        manual_product = db.query(Product).filter(Product.id == int(manual_product.id)).one()
        manual_product.is_manually_hidden = False
        ProductVisibilityService(db).refresh_product_ids([int(manual_product.id)])
        assert manual_product.visibility_status == "visible"
    finally:
        db.rollback()
        db.close()


def test_source_visibility_preserves_manual_hidden_products() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-visibility")
        visible_product, _ = _create_sync_product(db, source=source, brand="ZZ TEST Source Visibility", suffix="visible")
        manual_product, _ = _create_sync_product(db, source=source, brand="ZZ TEST Source Visibility", suffix="manual")
        manual_product.is_manually_hidden = True
        setting = SourceSetting(source_id=int(source.id), hide_auto_added_products=True)
        db.add(setting)
        visibility = ProductVisibilityService(db)
        visibility.refresh_source_ids([int(source.id)])
        db.expire_all()
        assert db.query(Product).filter(Product.id == int(visible_product.id)).one().visibility_status == "hidden"
        assert db.query(Product).filter(Product.id == int(manual_product.id)).one().visibility_status == "hidden"

        setting = db.query(SourceSetting).filter(SourceSetting.source_id == int(source.id)).one()
        setting.hide_auto_added_products = False
        visibility.refresh_source_ids([int(source.id)])
        db.expire_all()
        assert db.query(Product).filter(Product.id == int(visible_product.id)).one().visibility_status == "visible"
        assert db.query(Product).filter(Product.id == int(manual_product.id)).one().visibility_status == "hidden"
    finally:
        db.rollback()
        db.close()


def test_product_write_manual_visibility_is_preserved_across_brand_toggle() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-product-write-visibility")
        brand = "ZZ TEST Product Write Visibility"
        product, listing = _create_sync_product(db, source=source, brand=brand, suffix="product-write")
        db.add(ProductListingVariant(listing_id=listing.id, position=0, title="One size", price_amount=100, currency_code="RUB", pricing_mode="fixed_final_rub"))
        sync = DesignerCatalogSyncService(db)
        sync.reconcile(sync_product_links=True)

        ProductWriteService(db).update_product(product_id=int(product.id), payload={"visibility_status": "hidden"})
        AdminEditorService(db).set_designer_source_enabled(source_brand=brand, include_in_designers=False)
        AdminEditorService(db).set_designer_source_enabled(source_brand=brand, include_in_designers=True)
        listing.orderability_status = "orderable"
        db.flush()
        ProductVisibilityService(db).refresh_product_ids([int(product.id)])
        db.expire_all()

        restored = db.query(Product).filter(Product.id == int(product.id)).one()
        assert restored.is_manually_hidden is True
        assert restored.visibility_status == "hidden"

        ProductWriteService(db).update_product(product_id=int(product.id), payload={"visibility_status": "visible"})
        assert db.query(Product).filter(Product.id == int(product.id)).one().visibility_status == "visible"
    finally:
        db.rollback()
        db.close()


def test_manually_disabled_designer_stays_disabled_when_products_return() -> None:
    """Ручное выключение админом главнее автоматического правила.

    Бренд выключили вручную, товары закончились и снова появились: бренд
    обязан остаться выключенным, а AGAIN у него появляться не должен.
    """
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-manual-disable")
        brand = "ZZ TEST Manual Disable"
        product, listing = _create_sync_product(db, source=source, brand=brand, suffix="manual-disable")
        sync = DesignerCatalogSyncService(db)

        sync.reconcile(sync_product_links=True, track_reappearance=True)
        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        assert mapping.is_enabled is True
        assert mapping.is_admin_touched is False

        # Ручное включение не блокирует правило «0 публичных товаров — выключить».
        AdminEditorService(db).set_designer_source_enabled(source_brand=brand, include_in_designers=True)
        assert mapping.is_admin_touched is False
        listing.orderability_status = "unavailable"
        sync.reconcile(sync_product_links=True)
        assert mapping.is_enabled is False
        assert mapping.is_admin_touched is False

        AdminEditorService(db).set_designer_source_enabled(source_brand=brand, include_in_designers=False)
        db.flush()
        assert mapping.is_enabled is False
        assert mapping.is_admin_touched is True
        product = db.query(Product).join(ProductListing, ProductListing.id == Product.primary_listing_id).filter(ProductListing.source_id == int(source.id)).one()
        assert product.designer_id is not None

        # Explicitly включили — ручной запрет снят, товары возвращаются к дизайнеру.
        AdminEditorService(db).set_designer_source_enabled(source_brand=brand, include_in_designers=True)
        listing.orderability_status = "orderable"
        ProductVisibilityService(db).refresh_product_ids([int(product.id)])
        assert mapping.is_admin_touched is False
        assert product.designer_id == mapping.designer_id

        # Включение при нуле товаров остаётся под автоматическим правилом.
        listing.orderability_status = "unavailable"
        sync.reconcile(sync_product_links=True, track_reappearance=True)
        assert mapping.is_enabled is False
        assert mapping.is_admin_touched is False

        # Явное ручное выключение сохраняется при возвращении товара.
        AdminEditorService(db).set_designer_source_enabled(source_brand=brand, include_in_designers=False)
        # Товары снова появились: ручное выключение всё ещё главнее.
        listing.orderability_status = "orderable"
        sync.reconcile(sync_product_links=True, track_reappearance=True)
        assert mapping.is_enabled is False
        assert mapping.is_admin_touched is True

        presence = (
            db.query(CatalogPresenceState)
            .filter(
                CatalogPresenceState.entity_kind == "brand",
                CatalogPresenceState.entity_key == brand,
            )
            .one_or_none()
        )
        assert presence is None or presence.last_reappeared_at is None
    finally:
        db.rollback()
        db.close()


def test_auto_disabled_designer_returns_with_again_badge() -> None:
    """Бренд без ручных правок возвращается сам и получает AGAIN."""
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-auto-return")
        brand = "ZZ TEST Auto Return"
        _, listing = _create_sync_product(db, source=source, brand=brand, suffix="auto-return")
        sync = DesignerCatalogSyncService(db)

        sync.reconcile(sync_product_links=True, track_reappearance=True)
        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        assert mapping.is_enabled is True

        listing.orderability_status = "unavailable"
        sync.reconcile(sync_product_links=True, track_reappearance=True)
        assert mapping.is_enabled is False

        listing.orderability_status = "orderable"
        sync.reconcile(sync_product_links=True, track_reappearance=True)
        assert mapping.is_enabled is True

        presence = (
            db.query(CatalogPresenceState)
            .filter(
                CatalogPresenceState.entity_kind == "brand",
                CatalogPresenceState.entity_key == brand,
            )
            .one()
        )
        assert presence.last_reappeared_at is not None
    finally:
        db.rollback()
        db.close()


def test_reset_designer_manual_state_resets_designer_only() -> None:
    """Сброс дизайнера снимает его ручное выключение, но не трогает бренды."""
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-reset-manual")
        brand = "ZZ TEST Reset Manual"
        product, _ = _create_sync_product(db, source=source, brand=brand, suffix="reset-manual")
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)
        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        designer = db.query(Designer).filter(Designer.name == brand).one()
        service = AdminEditorService(db)

        service.set_designer_source_enabled(source_brand=brand, include_in_designers=False)
        service.set_designer_visible(designer_id=int(designer.id), is_visible=False)
        db.flush()
        assert designer.is_enabled is False
        assert designer.is_admin_touched is True
        assert mapping.is_enabled is False
        assert mapping.is_admin_touched is True

        result = service.reset_designer_manual_state(designer_id=int(designer.id))
        db.flush()
        assert designer.is_enabled is True
        assert designer.is_admin_touched is False
        assert mapping.is_enabled is False
        assert mapping.is_admin_touched is True
        assert db.query(Product).filter(Product.id == int(product.id)).one().visibility_status == "hidden"
        assert len(result["rows"]) == 1
        assert result["rows"][0]["source_brand"] == brand
        assert result["rows"][0]["is_disabled_by_designer"] is False
        assert result["rows"][0]["include_in_designers"] is False
    finally:
        db.rollback()
        db.close()


def test_reset_designer_manual_state_does_not_run_catalog_wide_reconcile(monkeypatch) -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-fast-reset")
        brand = "ZZ TEST Fast Reset"
        product, _ = _create_sync_product(db, source=source, brand=brand, suffix="fast-reset")
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)
        designer = db.query(Designer).filter(Designer.name == brand).one()
        AdminEditorService(db).set_designer_visible(designer_id=int(designer.id), is_visible=False)

        monkeypatch.setattr(
            DesignerCatalogSyncService,
            "reconcile",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("reset must not reconcile the entire catalog")),
        )
        result = AdminEditorService(db).reset_designer_manual_state(designer_id=int(designer.id))

        assert [row["source_brand"] for row in result["rows"]] == [brand]
        assert result["rows"][0]["is_disabled_by_designer"] is False
        assert result["rows"][0]["include_in_designers"] is True
        assert result["designers"][0]["is_enabled"] is True
        assert result["designers"][0]["is_admin_touched"] is False
        assert designer.is_enabled is True
        assert designer.is_admin_touched is False
        assert db.query(Product).filter(Product.id == int(product.id)).one().visibility_status == "visible"
    finally:
        db.rollback()
        db.close()


def test_source_enabled_patch_updates_case_variant_mappings(monkeypatch) -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-case-variants")
        _create_sync_product(db, source=source, brand="ZZ TEST Case Brand", suffix="case-variant")
        first = DesignerSourceName(
            source_name="ZZ TEST Case Brand",
            designer_name="ZZ TEST Case Brand",
            is_enabled=False,
            is_admin_touched=True,
        )
        second = DesignerSourceName(
            source_name="ZZ TEST CASE BRAND",
            designer_name="ZZ TEST CASE BRAND",
            is_enabled=True,
            is_admin_touched=False,
        )
        db.add_all([first, second])
        db.flush()

        monkeypatch.setattr(DesignerCatalogSyncService, "reconcile", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected reconcile")))
        result = AdminEditorService(db).set_designer_source_enabled(
            source_brand="ZZ TEST Case Brand",
            include_in_designers=True,
        )

        assert result == {"source_brand": "ZZ TEST Case Brand", "include_in_designers": True}
        assert first.is_enabled is True
        assert second.is_enabled is True
        assert first.is_admin_touched is False
        assert second.is_admin_touched is False
    finally:
        db.rollback()
        db.close()


def test_source_enabled_patch_updates_only_the_target_mapping(monkeypatch) -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-fast-toggle")
        brand = "ZZ TEST Fast Toggle"
        _create_sync_product(db, source=source, brand=brand, suffix="fast-toggle")
        sync = DesignerCatalogSyncService(db)
        sync.reconcile(sync_product_links=True)

        monkeypatch.setattr(DesignerCatalogSyncService, "reconcile", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected reconcile")))
        result = AdminEditorService(db).set_designer_source_enabled(source_brand=brand, include_in_designers=False)

        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        assert result == {"source_brand": brand, "include_in_designers": False}
        assert mapping.is_enabled is False
        assert mapping.is_admin_touched is True

        AdminEditorService(db).set_designer_source_enabled(source_brand=brand, include_in_designers=True)
        assert mapping.is_enabled is True
        assert mapping.is_admin_touched is False
        listing = db.query(ProductListing).filter(ProductListing.source_id == int(source.id)).one()
        monkeypatch.undo()
        listing.orderability_status = "unavailable"
        sync.reconcile(sync_product_links=True)
        assert mapping.is_enabled is False
        assert mapping.is_admin_touched is False
    finally:
        db.rollback()
        db.close()


def test_disabled_source_brand_is_excluded_from_public_designer_directory() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-disabled-directory")
        brand = "ZZ TEST Disabled Directory"
        _create_sync_product(db, source=source, brand=brand, suffix="disabled-directory")

        service = AdminEditorService(db)
        state = service.list_designer_editor_state()
        row = next(item for item in state["rows"] if item["source_brand"] == brand)
        row["include_in_designers"] = False
        service.save_designer_editor_state({"rows": state["rows"], "designers": state["designers"]})

        directory = service.list_taxonomy_editor_state()["designer_directory"]
        assert all(item["label"] != brand for item in directory)
    finally:
        db.rollback()
        db.close()


def test_source_brand_stays_after_admin_toggles_it() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-gamma")
        brand = "ZZ TEST Rick Owens DRKSHDW"
        _, listing = _create_sync_product(db, source=source, brand=brand, suffix="drkshdw")

        service = AdminEditorService(db)
        state = service.list_designer_editor_state()
        row = next(item for item in state["rows"] if item["source_brand"] == brand)
        row["include_in_designers"] = False

        service.save_designer_editor_state({"rows": state["rows"], "designers": state["designers"]})
        listing.orderability_status = "unavailable"
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)

        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        designer = db.query(Designer).filter(Designer.name == brand).one()
        assert mapping.is_admin_touched is True
        assert mapping.is_enabled is False
        assert designer.origin_kind == "auto"
        assert designer.is_admin_touched is False

        editor_state = AdminEditorService(db).list_designer_editor_state()
        row = next(item for item in editor_state["rows"] if item["source_brand"] == brand)
        assert row["source_product_count"] == 1
        assert row["source_non_public_product_count"] == 1
        assert row["source_public_product_count"] == 0
        assert any(item["name"] == brand for item in editor_state["designers"])
    finally:
        db.rollback()
        db.close()


def test_source_brand_stays_after_admin_changes_description() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-delta")
        brand = "ZZ TEST 424"
        _, listing = _create_sync_product(db, source=source, brand=brand, suffix="424")
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)

        service = AdminEditorService(db)
        state = service.list_designer_editor_state()
        designer = next(item for item in state["designers"] if item["name"] == brand)
        designer["description"] = "Los Angeles streetwear label"

        service.save_designer_editor_state({"rows": state["rows"], "designers": state["designers"]})
        listing.orderability_status = "unavailable"
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)

        persisted_designer = db.query(Designer).filter(Designer.name == brand).one()
        assert persisted_designer.description == "Los Angeles streetwear label"
        assert persisted_designer.is_admin_touched is True
        assert db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).count() == 1

        editor_state = AdminEditorService(db).list_designer_editor_state()
        row = next(item for item in editor_state["rows"] if item["source_brand"] == brand)
        assert row["source_product_count"] == 1
        assert row["source_non_public_product_count"] == 1
        assert row["source_public_product_count"] == 0
        assert any(item["name"] == brand for item in editor_state["designers"])
    finally:
        db.rollback()
        db.close()


def test_product_brand_override_survives_reconcile_and_creates_designer_if_missing() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-override")
        raw_brand = "ZZ TEST Raw Brand"
        override_brand = "ZZ TEST Manual Override"
        product, listing = _create_sync_product(db, source=source, brand=raw_brand, suffix="override")

        ProductWriteService(db).update_product(
            product_id=int(product.id),
            payload={"brand_override_name": override_brand},
        )

        db.refresh(product)
        db.refresh(listing)
        assert product.presentation is not None
        assert product.presentation.brand_override_name == override_brand
        assert db.query(Designer).filter(Designer.name == override_brand).count() == 1

        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)
        db.refresh(product)
        assert product.presentation is not None
        assert product.presentation.brand_override_name == override_brand
        assert db.query(Designer).filter(Designer.name == override_brand).count() == 1
    finally:
        db.rollback()
        db.close()


def test_manual_designer_stays_without_source_brands() -> None:
    db = SessionLocal()
    try:
        designer_name = "ZZ TEST Manual Maison Margiela"
        service = AdminEditorService(db)
        result = service.save_designer_editor_state(
            {
                "rows": [],
                "designers": [
                    {
                        "id": "designer-manual",
                        "name": designer_name,
                        "description": "Manual catalog designer",
                    }
                ],
            }
        )

        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)

        persisted_designer = db.query(Designer).filter(Designer.name == designer_name).one()
        assert persisted_designer.origin_kind == "manual"
        assert persisted_designer.is_admin_touched is True
        assert any(item["name"] == designer_name for item in result["designers"])
    finally:
        db.rollback()
        db.close()


def test_admin_designer_editor_endpoint_returns_200(monkeypatch) -> None:
    client = _authorized_client(monkeypatch)

    response = client.get("/api/v1/admin/designers/editor")

    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload.get("rows"), list)
    assert isinstance(payload.get("designers"), list)


def test_multiple_source_brands_can_share_one_designer_and_unused_auto_designer_is_removed(monkeypatch) -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-zeta")
        main_brand = "ZZ TEST 424"
        collab_brand = "ZZ TEST 424 x Hoorsenbuhs"
        _create_sync_product(db, source=source, brand=main_brand, suffix="424-main")
        collab_product, _ = _create_sync_product(db, source=source, brand=collab_brand, suffix="424-collab")

        service = AdminEditorService(db)
        state = service.list_designer_editor_state()
        for row in state["rows"]:
            if row["source_brand"] == collab_brand:
                row["designer_name"] = main_brand

        monkeypatch.setattr(
            DesignerCatalogSyncService,
            "reconcile",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("brand rename must not reconcile the entire catalog")
            ),
        )
        result = service.save_designer_editor_state({"rows": state["rows"], "designers": state["designers"]})
        monkeypatch.undo()
        rows_by_brand = {row["source_brand"]: row for row in result["rows"]}
        assert rows_by_brand[collab_brand]["designer_name"] == main_brand
        assert any(item["name"] == main_brand for item in result["designers"])

        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == collab_brand).one()
        shared_designer = db.query(Designer).filter(Designer.name == main_brand).one()
        assert int(mapping.designer_id or 0) == int(shared_designer.id)
        assert mapping.is_admin_touched is False
        assert db.query(Designer).filter(Designer.name == collab_brand).count() == 0
        assert int(db.query(Product).filter(Product.id == int(collab_product.id)).one().designer_id or 0) == int(shared_designer.id)

        collab_listing = (
            db.query(ProductListing)
            .filter(ProductListing.source_id == int(source.id))
            .filter(ProductListing.source_designer_raw == collab_brand)
            .one()
        )
        collab_listing.orderability_status = "unavailable"
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)

        assert db.query(Designer).filter(Designer.name == main_brand).count() == 1
        assert db.query(DesignerSourceName).filter(DesignerSourceName.source_name == collab_brand).count() == 1
    finally:
        db.rollback()
        db.close()


def test_untouched_source_brand_reenables_after_an_orderable_product_returns() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key="source-theta")
        brand = "ZZ TEST Visvim"
        _, listing = _create_sync_product(db, source=source, brand=brand, suffix="visvim")

        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)
        listing.orderability_status = "unavailable"
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)

        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        designer = db.query(Designer).filter(Designer.name == brand).one()
        assert mapping.is_enabled is False
        assert designer.origin_kind == "auto"

        listing.orderability_status = "orderable"
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)

        assert mapping.is_enabled is True
        assert mapping.is_admin_touched is False
    finally:
        db.rollback()
        db.close()


def test_designer_toggle_controls_site_visibility_without_changing_brands() -> None:
    """R4: выключенный дизайнер скрывает и себя, и бренды, сохраняя их правила."""
    db = SessionLocal()
    try:
        source = _create_source(db, key=f"designer-toggle-{uuid4().hex[:8]}")
        brand = f"ZZ TEST Designer Toggle {uuid4().hex[:8]}"
        first, _ = _create_sync_product(db, source=source, brand=brand, suffix="toggle-one")
        second, _ = _create_sync_product(db, source=source, brand=brand, suffix="toggle-two")
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)

        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        designer = db.query(Designer).filter(Designer.name == brand).one()
        service = AdminEditorService(db)

        service.set_designer_visible(designer_id=int(designer.id), is_visible=False)
        db.flush()
        assert mapping.is_enabled is True
        assert designer.is_enabled is False
        assert db.query(Product).filter(Product.id == int(first.id)).one().visibility_status == "hidden"
        assert db.query(Product).filter(Product.id == int(second.id)).one().visibility_status == "hidden"
        assert all(item["label"] != brand for item in service.list_taxonomy_editor_state()["designer_directory"])
        from app.services.catalog.site_query_service import SiteQueryService
        assert all(entry.label != brand for entry in SiteQueryService(db).designers().entries)
        editor_state = service.list_designer_editor_state()
        designer_entry = next(item for item in editor_state["designers"] if item["id"] == str(designer.id))
        assert designer_entry["is_enabled"] is False
        brand_row = next(item for item in editor_state["rows"] if item["source_brand"] == brand)
        assert brand_row["include_in_designers"] is True
        assert brand_row["is_disabled_by_designer"] is True

        service.set_designer_visible(designer_id=int(designer.id), is_visible=True)
        db.flush()
        assert mapping.is_enabled is True
        assert designer.is_enabled is True
        assert db.query(Product).filter(Product.id == int(first.id)).one().visibility_status == "visible"
        assert db.query(Product).filter(Product.id == int(second.id)).one().visibility_status == "visible"
        assert any(item["label"] == brand for item in service.list_taxonomy_editor_state()["designer_directory"])
        brand_row = next(
            item for item in service.list_designer_editor_state()["rows"] if item["source_brand"] == brand
        )
        assert brand_row["is_disabled_by_designer"] is False
    finally:
        db.rollback()
        db.close()


def test_revealing_one_brand_product_enables_brand_but_holds_other_products() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key=f"brand-reveal-{uuid4().hex[:8]}")
        brand = f"ZZ TEST Brand Reveal {uuid4().hex[:8]}"
        revealed, _ = _create_sync_product(db, source=source, brand=brand, suffix="reveal-one")
        held, _ = _create_sync_product(db, source=source, brand=brand, suffix="reveal-two")
        manual, _ = _create_sync_product(db, source=source, brand=brand, suffix="reveal-manual")
        manual.is_manually_hidden = True
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)
        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        service = AdminEditorService(db)

        service.set_designer_source_enabled(source_brand=brand, include_in_designers=False)
        db.flush()
        assert db.query(Product).filter(Product.id == int(revealed.id)).one().visibility_status == "hidden"

        ProductWriteService(db).update_product(
            product_id=int(revealed.id),
            payload={"visibility_status": "visible"},
        )
        db.flush()
        db.expire_all()
        assert mapping.is_enabled is True
        assert mapping.is_admin_touched is False
        assert db.query(Product).filter(Product.id == int(revealed.id)).one().visibility_status == "visible"
        held_after_reveal = db.query(Product).filter(Product.id == int(held.id)).one()
        assert held_after_reveal.visibility_status == "hidden"
        assert held_after_reveal.is_held_by_brand is True
        assert db.query(Product).filter(Product.id == int(manual.id)).one().visibility_status == "hidden"

        service.set_designer_source_enabled(source_brand=brand, include_in_designers=True)
        db.flush()
        db.expire_all()
        assert db.query(Product).filter(Product.id == int(revealed.id)).one().visibility_status == "visible"
        held_after_enable = db.query(Product).filter(Product.id == int(held.id)).one()
        assert held_after_enable.visibility_status == "visible"
        assert held_after_enable.is_held_by_brand is False
        manual_after_enable = db.query(Product).filter(Product.id == int(manual.id)).one()
        assert manual_after_enable.visibility_status == "hidden"
        assert manual_after_enable.is_manually_hidden is True
    finally:
        db.rollback()
        db.close()


def test_revealing_one_designer_product_enables_designer_but_holds_other_products() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key=f"designer-reveal-{uuid4().hex[:8]}")
        brand = f"ZZ TEST Designer Reveal {uuid4().hex[:8]}"
        revealed, _ = _create_sync_product(db, source=source, brand=brand, suffix="designer-reveal-one")
        held, _ = _create_sync_product(db, source=source, brand=brand, suffix="designer-reveal-two")
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)
        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        designer = db.query(Designer).filter(Designer.name == brand).one()
        service = AdminEditorService(db)

        service.set_designer_visible(designer_id=int(designer.id), is_visible=False)
        db.flush()
        assert mapping.is_enabled is True

        ProductWriteService(db).update_product(
            product_id=int(revealed.id),
            payload={"visibility_status": "visible"},
        )
        db.flush()
        db.expire_all()
        assert designer.is_enabled is True
        assert mapping.is_enabled is True
        assert db.query(Product).filter(Product.id == int(revealed.id)).one().visibility_status == "visible"
        held_after_reveal = db.query(Product).filter(Product.id == int(held.id)).one()
        assert held_after_reveal.visibility_status == "hidden"
        assert held_after_reveal.is_held_by_designer is True

        service.set_designer_visible(designer_id=int(designer.id), is_visible=True)
        db.flush()
        db.expire_all()
        held_after_enable = db.query(Product).filter(Product.id == int(held.id)).one()
        assert held_after_enable.visibility_status == "visible"
        assert held_after_enable.is_held_by_designer is False
    finally:
        db.rollback()
        db.close()


def test_reset_single_source_brand_keeps_other_manual_bans() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key=f"reset-single-{uuid4().hex[:8]}")
        first_brand = f"ZZ TEST Reset One {uuid4().hex[:8]}"
        second_brand = f"ZZ TEST Reset Two {uuid4().hex[:8]}"
        first_product, _ = _create_sync_product(db, source=source, brand=first_brand, suffix="reset-one")
        second_product, _ = _create_sync_product(db, source=source, brand=second_brand, suffix="reset-two")
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)
        service = AdminEditorService(db)
        service.set_designer_source_enabled(source_brand=first_brand, include_in_designers=False)
        service.set_designer_source_enabled(source_brand=second_brand, include_in_designers=False)

        result = service.reset_designer_source(source_brand=first_brand)
        db.flush()
        assert [row["source_brand"] for row in result["rows"]] == [first_brand]
        assert result["rows"][0]["include_in_designers"] is True
        assert result["rows"][0]["is_admin_touched"] is False
        first_mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == first_brand).one()
        second_mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == second_brand).one()
        assert first_mapping.is_enabled is True
        assert first_mapping.is_admin_touched is False
        assert second_mapping.is_enabled is False
        assert second_mapping.is_admin_touched is True
        assert db.query(Product).filter(Product.id == int(first_product.id)).one().visibility_status == "visible"
        assert db.query(Product).filter(Product.id == int(second_product.id)).one().visibility_status == "hidden"
    finally:
        db.rollback()
        db.close()


def test_delete_designer_preserves_manual_brand_ban() -> None:
    """R9: удаление дизайнера не снимает ручные запреты его брендов."""
    db = SessionLocal()
    try:
        source = _create_source(db, key=f"delete-manual-ban-{uuid4().hex[:8]}")
        brand = f"ZZ TEST Delete Manual Ban {uuid4().hex[:8]}"
        _create_sync_product(db, source=source, brand=brand, suffix="delete-manual-ban")
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)
        service = AdminEditorService(db)
        service.set_designer_source_enabled(source_brand=brand, include_in_designers=False)
        designer = db.query(Designer).filter(Designer.name == brand).one()

        service.delete_designer(int(designer.id))
        db.flush()
        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        assert mapping.is_enabled is False
        assert mapping.is_admin_touched is True
    finally:
        db.rollback()
        db.close()


def test_revealing_product_hidden_by_source_does_not_enable_brand() -> None:
    db = SessionLocal()
    try:
        source = _create_source(db, key=f"source-blocks-reveal-{uuid4().hex[:8]}")
        brand = f"ZZ TEST Source Blocks Reveal {uuid4().hex[:8]}"
        product, _ = _create_sync_product(db, source=source, brand=brand, suffix="source-blocks-reveal")
        DesignerCatalogSyncService(db).reconcile(sync_product_links=True)
        mapping = db.query(DesignerSourceName).filter(DesignerSourceName.source_name == brand).one()
        service = AdminEditorService(db)
        service.set_designer_source_enabled(source_brand=brand, include_in_designers=False)
        db.add(SourceSetting(source_id=int(source.id), hide_auto_added_products=True))
        db.flush()
        ProductVisibilityService(db).refresh_product_ids([int(product.id)])

        ProductWriteService(db).update_product(
            product_id=int(product.id),
            payload={"visibility_status": "visible"},
        )
        db.flush()
        db.expire_all()
        assert mapping.is_enabled is False
        assert mapping.is_admin_touched is True
        assert db.query(Product).filter(Product.id == int(product.id)).one().visibility_status == "hidden"
    finally:
        db.rollback()
        db.close()
