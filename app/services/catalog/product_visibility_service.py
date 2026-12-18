from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.models import Designer, DesignerSourceName, Product, ProductListing, ProductPresentation, SourceSetting
from app.services.catalog.designer_support import normalize_designer_text
from app.services.catalog.showcase_state_cache import state_cache


class ProductVisibilityService:
    """Materialize public product visibility from independent causes.

    Причины скрытия товара независимы друг от друга:

    * `is_manually_hidden` — администратор скрыл товар вручную;
    * бренд выключен (`designer_source_names.is_enabled = false`);
    * дизайнер скрыт на сайте (`designers.is_enabled = false`);
    * источник скрывает товары (`hide_auto_added_products`);
    * `is_held_by_brand` / `is_held_by_designer` — товар остался скрытым,
      хотя группа уже включена (группу включили неявно, через раскрытие
      одного товара).
    """

    def __init__(self, db: Session) -> None:
        self.db = db

    @staticmethod
    def _effective_source_brand(product: Product) -> str:
        presentation = product.presentation
        listing = product.primary_listing
        return normalize_designer_text(
            getattr(presentation, "brand_override_name", None)
            or getattr(listing, "source_designer_raw", None)
        )

    def refresh_product_ids(self, product_ids: Iterable[int]) -> list[int]:
        normalized_ids = sorted({int(product_id) for product_id in product_ids if int(product_id) > 0})
        if not normalized_ids:
            return []

        self.db.flush()
        products = (
            self.db.query(Product)
            .options(joinedload(Product.primary_listing), joinedload(Product.presentation))
            .populate_existing()
            .filter(Product.id.in_(normalized_ids))
            .filter(Product.lifecycle_status == "active")
            .all()
        )
        source_ids = {int(product.primary_listing.source_id) for product in products if product.primary_listing is not None}
        hidden_source_ids = {
            int(source_id)
            for source_id, in (
                self.db.query(SourceSetting.source_id)
                .populate_existing()
                .filter(SourceSetting.source_id.in_(source_ids))
                .filter(SourceSetting.hide_auto_added_products.is_(True))
                .all()
            )
        }
        source_brands = {self._effective_source_brand(product) for product in products}
        source_brands.discard("")
        brand_rows = (
            self.db.query(
                DesignerSourceName.source_name,
                DesignerSourceName.is_enabled,
                DesignerSourceName.designer_id,
            )
            .filter(func.lower(DesignerSourceName.source_name).in_({name.lower() for name in source_brands}))
            .all()
        )
        brand_state: dict[str, tuple[bool, int | None]] = {
            normalize_designer_text(source_name).casefold(): (bool(is_enabled), designer_id)
            for source_name, is_enabled, designer_id in brand_rows
            if normalize_designer_text(source_name)
        }
        designer_ids = {int(designer_id) for _, designer_id in brand_state.values() if designer_id is not None}
        designer_ids.update(int(product.designer_id) for product in products if product.designer_id is not None)
        hidden_designer_ids: set[int] = set()
        if designer_ids:
            hidden_designer_ids = {
                int(designer_id)
                for designer_id, in (
                    self.db.query(Designer.id)
                    .filter(Designer.id.in_(designer_ids))
                    .filter(Designer.is_enabled.is_(False))
                    .all()
                )
            }

        changed_product_ids: list[int] = []
        for product in products:
            primary_listing = product.primary_listing
            is_hidden_by_source = primary_listing is not None and int(primary_listing.source_id) in hidden_source_ids
            brand_name = self._effective_source_brand(product).casefold()
            brand_enabled, brand_designer_id = brand_state.get(brand_name, (True, None))
            effective_designer_id = int(product.designer_id) if product.designer_id is not None else brand_designer_id
            is_hidden_by_designer = (
                effective_designer_id is not None and int(effective_designer_id) in hidden_designer_ids
            )
            is_hidden = (
                bool(product.is_manually_hidden)
                or is_hidden_by_source
                or not brand_enabled
                or is_hidden_by_designer
                or bool(product.is_held_by_brand)
                or bool(product.is_held_by_designer)
            )
            expected_status = "hidden" if is_hidden else "visible"
            if product.visibility_status != expected_status:
                product.visibility_status = expected_status
                changed_product_ids.append(int(product.id))
        self.db.flush()
        if changed_product_ids:
            state_cache().invalidate()
        return changed_product_ids

    def refresh_source_ids(self, source_ids: Iterable[int]) -> list[int]:
        normalized_ids = sorted({int(source_id) for source_id in source_ids if int(source_id) > 0})
        if not normalized_ids:
            return []
        product_ids = [
            int(product_id)
            for product_id, in (
                self.db.query(Product.id)
                .join(ProductListing, ProductListing.id == Product.primary_listing_id)
                .filter(ProductListing.source_id.in_(normalized_ids))
                .all()
            )
        ]
        return self.refresh_product_ids(product_ids)

    def refresh_source_brands(self, source_brands: Iterable[str]) -> list[int]:
        normalized_names = {normalize_designer_text(name) for name in source_brands}
        normalized_names.discard("")
        if not normalized_names:
            return []
        product_ids = [
            int(product_id)
            for product_id, in (
                self.db.query(Product.id)
                .join(ProductListing, ProductListing.id == Product.primary_listing_id)
                .outerjoin(ProductPresentation, ProductPresentation.product_id == Product.id)
                .filter(
                    func.lower(
                        func.coalesce(ProductPresentation.brand_override_name, ProductListing.source_designer_raw, "")
                    ).in_({name.lower() for name in normalized_names})
                )
                .all()
            )
        ]
        return self.refresh_product_ids(product_ids)

    def refresh_all(self) -> list[int]:
        product_ids = [int(product_id) for product_id in self.db.query(Product.id).filter(Product.lifecycle_status == "active").all()]
        return self.refresh_product_ids(product_ids)
