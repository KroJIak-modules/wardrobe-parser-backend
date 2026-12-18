from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Designer, DesignerSourceName, Product, ProductListing, ProductPresentation, SourceSetting
from app.services.catalog.designer_support import normalize_designer_text
from app.services.catalog.product_visibility_service import ProductVisibilityService


class DesignerVisibilityService:
    """Видимость бренда и дизайнера вместе с их товарами.

    Состояние группы и скрытие её товаров — разные вещи:

    * состояние группы: `designer_source_names.is_enabled` (бренд включён в
      подборку) и `designers.is_enabled` (дизайнер показан на сайте);
    * «удержание» товара: `products.is_held_by_brand` и
      `products.is_held_by_designer` — товар остаётся скрытым, хотя группа
      уже включена.

    Удержание нужно для ручного раскрытия одного товара: группа включается
    неявно, но остальные её товары остаются скрытыми. Явное включение группы
    снимает удержание со всех её товаров — кроме скрытых вручную.
    """

    def __init__(self, db: Session) -> None:
        self.db = db
        self.visibility = ProductVisibilityService(db)

    # --- товары группы ----------------------------------------------------

    def _product_brand_rows(self, source_brands: Iterable[str]) -> list[tuple[int, str]]:
        normalized = {normalize_designer_text(name).casefold() for name in source_brands}
        normalized.discard("")
        if not normalized:
            return []
        source_brand = func.coalesce(ProductPresentation.brand_override_name, ProductListing.source_designer_raw)
        rows = (
            self.db.query(Product.id, source_brand)
            .join(ProductListing, ProductListing.id == Product.primary_listing_id)
            .outerjoin(ProductPresentation, ProductPresentation.product_id == Product.id)
            .filter(func.lower(source_brand).in_(normalized))
            .all()
        )
        return [
            (int(product_id), normalize_designer_text(brand).casefold())
            for product_id, brand in rows
            if normalize_designer_text(brand)
        ]

    def product_ids_for_brands(self, source_brands: Iterable[str]) -> list[int]:
        return [product_id for product_id, _ in self._product_brand_rows(source_brands)]

    def product_ids_for_brand(self, source_brand: str) -> list[int]:
        return self.product_ids_for_brands([source_brand])

    def product_ids_for_designer(self, designer_id: int) -> list[int]:
        brand_names = [
            str(source_name)
            for source_name, in (
                self.db.query(DesignerSourceName.source_name)
                .filter(DesignerSourceName.designer_id == int(designer_id))
                .all()
            )
            if str(source_name or "").strip()
        ]
        product_ids = set(self.product_ids_for_brands(brand_names))
        product_ids.update(
            int(product_id)
            for product_id, in (
                self.db.query(Product.id)
                .filter(Product.designer_id == int(designer_id))
                .all()
            )
        )
        return sorted(product_ids)

    # --- удержание --------------------------------------------------------

    def hold_by_brand(self, product_ids: Iterable[int], *, held: bool) -> list[int]:
        return self._hold(product_ids, column="is_held_by_brand", held=held)

    def hold_by_designer(self, product_ids: Iterable[int], *, held: bool) -> list[int]:
        return self._hold(product_ids, column="is_held_by_designer", held=held)

    def _hold(self, product_ids: Iterable[int], *, column: str, held: bool) -> list[int]:
        normalized_ids = sorted({int(product_id) for product_id in product_ids if int(product_id) > 0})
        if not normalized_ids:
            return []
        attribute = getattr(Product, column)
        self.db.query(Product).filter(Product.id.in_(normalized_ids)).update(
            {attribute: bool(held)},
            synchronize_session="fetch",
        )
        self.db.flush()
        return normalized_ids

    # --- группы ------------------------------------------------------------

    def brand_mapping(self, source_brand: str) -> DesignerSourceName | None:
        normalized = normalize_designer_text(source_brand)
        if not normalized:
            return None
        return (
            self.db.query(DesignerSourceName)
            .filter(func.lower(DesignerSourceName.source_name) == normalized.lower())
            .order_by(DesignerSourceName.id.asc())
            .first()
        )

    def designer(self, designer_id: int) -> Designer | None:
        return self.db.query(Designer).filter(Designer.id == int(designer_id)).one_or_none()

    def effective_brand(self, product: Product) -> str:
        presentation = getattr(product, "presentation", None)
        listing = getattr(product, "primary_listing", None)
        return normalize_designer_text(
            getattr(presentation, "brand_override_name", None)
            or getattr(listing, "source_designer_raw", None)
        )

    def apply_brand_states(
        self,
        states: Iterable[tuple[DesignerSourceName, bool, bool]],
        *,
        extra_product_ids: Iterable[int] = (),
    ) -> list[int]:
        """Apply several brand states and recalculate their products in one pass.

        Explicitly enabled brands release brand holds. Manual product hiding
        stays intact because it lives in a separate flag.
        """
        items = [
            (mapping, bool(is_enabled), bool(is_admin_touched))
            for mapping, is_enabled, is_admin_touched in states
        ]
        if not items:
            return []

        all_brand_names: set[str] = set()
        enabled_brand_names: set[str] = set()
        for mapping, is_enabled, is_admin_touched in items:
            mapping.is_enabled = is_enabled
            mapping.is_admin_touched = is_admin_touched
            brand_name = normalize_designer_text(mapping.source_name).casefold()
            if not brand_name:
                continue
            all_brand_names.add(brand_name)
            if is_enabled:
                enabled_brand_names.add(brand_name)

        brand_rows = self._product_brand_rows(all_brand_names)
        product_ids = {product_id for product_id, _ in brand_rows}
        enabled_product_ids = [
            product_id
            for product_id, brand_name in brand_rows
            if brand_name in enabled_brand_names
        ]
        if enabled_product_ids:
            self.hold_by_brand(enabled_product_ids, held=False)
        extra_ids = [int(product_id) for product_id in extra_product_ids if int(product_id) > 0]
        product_ids.update(extra_ids)
        if product_ids:
            self.visibility.refresh_product_ids(sorted(product_ids))
        return sorted(product_ids)

    def apply_brand_state(
        self,
        mapping: DesignerSourceName,
        *,
        is_enabled: bool,
        is_admin_touched: bool,
    ) -> list[int]:
        """Применить состояние бренда и пересчитать видимость его товаров.

        Явное включение бренда снимает удержание со всех его товаров: после
        возврата бренда в подборку его товары снова видны. Ручное скрытие
        отдельного товара при этом сохраняется — оно живёт отдельным флагом.
        """
        return self.apply_brand_states([(mapping, is_enabled, is_admin_touched)])

    def apply_designer_state(self, designer: Designer, *, is_enabled: bool) -> list[int]:
        """Применить видимость дизайнера на сайте и пересчитать его товары.

        Включение дизайнера не меняет правила его брендов: бренды остаются
        при своих состояниях. При этом товары, скрытые самим выключением
        дизайнера, снова видны — кроме скрытых вручную.
        """
        designer.is_enabled = bool(is_enabled)
        designer.is_admin_touched = True
        product_ids = self.product_ids_for_designer(int(designer.id))
        if designer.is_enabled:
            self.hold_by_designer(product_ids, held=False)
        self.visibility.refresh_product_ids(product_ids)
        return product_ids

    def reset_designer_state(self, designer: Designer) -> list[int]:
        """Снять ручное выключение дизайнера и вернуть его на сайт."""
        designer.is_enabled = True
        designer.is_admin_touched = False
        product_ids = self.product_ids_for_designer(int(designer.id))
        if product_ids:
            self.hold_by_designer(product_ids, held=False)
            self.visibility.refresh_product_ids(product_ids)
        return product_ids

    def enable_brand(self, mapping: DesignerSourceName) -> list[int]:
        """Явное включение бренда администратором."""
        return self.apply_brand_state(mapping, is_enabled=True, is_admin_touched=False)

    def disable_brand(self, mapping: DesignerSourceName) -> list[int]:
        """Выключение бренда администратором."""
        return self.apply_brand_state(mapping, is_enabled=False, is_admin_touched=True)

    def enable_designer(self, designer_id: int) -> list[int]:
        """Явное включение дизайнера администратором."""
        designer = self.designer(designer_id)
        if designer is None:
            return []
        return self.apply_designer_state(designer, is_enabled=True)

    def disable_designer(self, designer_id: int) -> list[int]:
        """Выключение дизайнера администратором."""
        designer = self.designer(designer_id)
        if designer is None:
            return []
        return self.apply_designer_state(designer, is_enabled=False)

    # --- неявное включение группы через раскрытие товара -------------------

    def reveal_product(self, product: Product) -> dict:
        """Лично раскрыть один товар группы.

        Группа включается обратно (если это не нарушает другие правила), но
        остальные её товары остаются скрытыми: удержание снимается только с
        раскрытого товара.

        Возвращает, какие группы были включены неявно.
        """
        from app.services.catalog.designer_catalog_sync_service import DesignerCatalogSyncService

        product_id = int(product.id)
        enabled_brands: list[str] = []
        enabled_designers: list[int] = []

        # Раскрытие возможно, только если товар не скрыт источником:
        # иначе включение группы нарушило бы правило источника.
        can_reveal = self._can_be_public(product)

        mapping = self.brand_mapping(self.effective_brand(product))
        brand_off = mapping is not None and not bool(mapping.is_enabled)
        designer_off = False
        designer_id: int | None = None
        if product.designer_id is not None:
            designer_id = int(product.designer_id)
        elif mapping is not None and mapping.designer_id is not None:
            designer_id = int(mapping.designer_id)
        if designer_id is not None:
            designer = self.designer(designer_id)
            if designer is not None:
                designer_off = not bool(designer.is_enabled)
            else:
                designer_id = None

        if brand_off and mapping is not None and can_reveal:
            # Ручной запрет бренда снимается: бренд возвращается под
            # автоправило, но остальные товары бренда остаются скрытыми.
            mapping.is_enabled = True
            mapping.is_admin_touched = False
            enabled_brands.append(str(mapping.source_name or ""))
            others = [pid for pid in self.product_ids_for_brand(str(mapping.source_name or "")) if pid != product_id]
            self.hold_by_brand(others, held=True)

        if designer_off and designer_id is not None and can_reveal:
            designer = self.designer(designer_id)
            if designer is not None:
                designer.is_enabled = True
                designer.is_admin_touched = True
                enabled_designers.append(designer_id)
                others = [pid for pid in self.product_ids_for_designer(designer_id) if pid != product_id]
                self.hold_by_designer(others, held=True)

        self.hold_by_brand([product_id], held=False)
        self.hold_by_designer([product_id], held=False)

        affected_ids = {product_id}
        if enabled_brands:
            affected_ids.update(self.product_ids_for_brands(enabled_brands))
            DesignerCatalogSyncService(self.db).sync_product_links_for_source_brands(enabled_brands)
        if enabled_designers:
            for enabled_designer_id in enabled_designers:
                affected_ids.update(self.product_ids_for_designer(enabled_designer_id))

        self.visibility.refresh_product_ids(sorted(affected_ids))
        return {"enabled_brands": enabled_brands, "enabled_designers": enabled_designers}

    def _can_be_public(self, product: Product) -> bool:
        """Товар может стать публичным: он сам по себе соответствует правилам."""
        product_id = int(product.id)
        primary_listing_id = getattr(product, "primary_listing_id", None)
        if primary_listing_id is None:
            return False
        source_id = (
            self.db.query(ProductListing.source_id)
            .filter(ProductListing.id == int(primary_listing_id))
            .scalar()
        )
        if source_id is None:
            return False
        source_hides = bool(
            self.db.query(SourceSetting.source_id)
            .filter(SourceSetting.source_id == int(source_id))
            .filter(SourceSetting.hide_auto_added_products.is_(True))
            .scalar()
        )
        if source_hides:
            return False
        return bool(
            self.db.query(Product.id)
            .filter(Product.id == product_id)
            .filter(Product.lifecycle_status == "active")
            .filter(Product.dedup_status == "independent")
            .scalar()
        )
