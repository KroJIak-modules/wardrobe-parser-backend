from __future__ import annotations

from collections import defaultdict

from sqlalchemy import func, inspect, or_
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.exceptions import NotFoundError, ValidationError
from app.models import (
    CustomCatalog,
    CustomCatalogProduct,
    Designer,
    DesignerSourceName,
    FilterAssignmentRuntimeState,
    Product,
    ProductFilterAssignment,
    ProductListing,
    ProductListingMember,
    ProductPresentation,
    ShowcaseCategory,
    Source,
)
from app.repositories.catalog_taxonomy import SHOWCASE_CATEGORY_ORDER
from app.schemas.taxonomy import TaxonomyWriteState
from app.services.catalog.designer_catalog_sync_service import DesignerCatalogSyncService
from app.services.catalog.designer_support import normalize_designer_text, slugify_designer_name
from app.services.catalog.designer_visibility_service import DesignerVisibilityService
from app.services.catalog.filter_assignment_service import ProductFilterAssignmentService
from app.services.catalog.product_query_service import ProductQueryService
from app.services.catalog.product_visibility_service import ProductVisibilityService
from app.services.catalog.showcase_state_cache import (
    TAXONOMY_STATE_CACHE_KEY,
    state_cache,
)
from app.services.catalog.taxonomy_service import TaxonomyService

TAXONOMY_MANUAL_PRODUCTS_PAGE_SIZE = 12


class AdminEditorService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.taxonomy = TaxonomyService(db)
        self.products = ProductQueryService(db)
        self._designer_editor_state_cache: dict | None = None

    @staticmethod
    def _normalize_text(value: object | None) -> str:
        return normalize_designer_text(value)

    @staticmethod
    def _normalize_optional_positive_int(value: object | None) -> int | None:
        if value is None:
            return None
        raw = str(value).strip()
        if not raw:
            return None
        try:
            candidate = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValidationError("Некорректный идентификатор изображения") from exc
        if candidate <= 0:
            raise ValidationError("Некорректный идентификатор изображения")
        return candidate

    @staticmethod
    def _category_behavior(code: str) -> tuple[str, str | None]:
        normalized = str(code or "").strip().lower()
        if normalized == "new":
            return "new", None
        if normalized == "designers":
            return "designers", None
        if normalized in {"men", "women"}:
            return "gender", normalized
        return "sale", None

    @staticmethod
    def _is_showcase_attachment_allowed(category_code: object, attachment_kind: object) -> bool:
        normalized_code = str(category_code or "").strip()
        normalized_kind = str(attachment_kind or "").strip()
        if normalized_code == "new":
            return normalized_kind == "custom_catalog"
        if normalized_code in {"men", "women"}:
            return normalized_kind == "filter"
        return False

    @staticmethod
    def _sort_category_payloads(categories: list[dict]) -> list[dict]:
        order_index = {code: index for index, code in enumerate(SHOWCASE_CATEGORY_ORDER)}
        return sorted(
            categories,
            key=lambda category: (
                order_index.get(str(category.get("slug") or "").strip(), len(order_index)),
                str(category.get("slug") or "").strip(),
            ),
        )

    def _filter_product_counts_by_slug(self) -> dict[str, int]:
        state = (
            self.db.query(FilterAssignmentRuntimeState)
            .filter(FilterAssignmentRuntimeState.id == 1)
            .one_or_none()
        )
        revision = int(getattr(state, "applied_revision", 0) or 0)
        if revision <= 0:
            return {}
        return {
            str(slug): int(count)
            for slug, count in (
                self.db.query(
                    ProductFilterAssignment.filter_slug,
                    func.count(func.distinct(ProductFilterAssignment.product_id)).label("product_count"),
                )
                .filter(ProductFilterAssignment.revision == revision)
                .group_by(ProductFilterAssignment.filter_slug)
                .all()
            )
            if str(slug or "").strip()
        }

    @staticmethod
    def _serialize_manual_product_payload(payload: dict) -> dict | None:
        if payload is None:
            return None
        image_urls = payload.get("image_urls") or []
        return {
            "product_id": int(payload["id"]),
            "source_name": str(payload.get("source_name") or "").strip(),
            "url": str(payload.get("url") or "").strip(),
            "designer_name": str(payload.get("designer_name") or payload.get("source_designer_name") or "").strip(),
            "title": str(payload.get("title") or "").strip(),
            "image_url": str(image_urls[0]).strip() if image_urls else None,
            "visibility_status": "hidden" if str(payload.get("visibility_status") or "").strip().lower() == "hidden" else "visible",
            # Ручное скрытие отличается от скрытия брендом или источником:
            # только ручное скрытие снимается из структуры витрины.
            "is_manually_hidden": bool(payload.get("is_manually_hidden")),
            "orderability_status": str(payload.get("orderability_status") or "").strip().lower() or "unavailable",
            "status_reason": str(payload.get("status_reason") or "").strip() or None,
            "assigned_filter_titles": [str(item).strip() for item in payload.get("internal_category_names") or [] if str(item).strip()],
        }

    def _custom_catalog_titles_by_product_ids(self, product_ids: list[int]) -> dict[int, list[str]]:
        if not product_ids:
            return {}
        rows = (
            self.db.query(CustomCatalogProduct.product_id, CustomCatalog.title)
            .join(CustomCatalog, CustomCatalog.id == CustomCatalogProduct.catalog_id)
            .filter(CustomCatalogProduct.product_id.in_(product_ids))
            .order_by(CustomCatalogProduct.product_id.asc(), CustomCatalog.title.asc(), CustomCatalog.id.asc())
            .all()
        )
        result: dict[int, list[str]] = defaultdict(list)
        for product_id, title in rows:
            normalized_title = self._normalize_text(title)
            if normalized_title and normalized_title not in result[int(product_id)]:
                result[int(product_id)].append(normalized_title)
        return result

    def _admin_product_payload_index(self, product_ids: list[int] | None = None) -> dict[int, dict]:
        if product_ids is not None and not product_ids:
            return {}
        query = (
            self.db.query(Product)
            .options(
                # Связи-множества грузятся отдельными запросами: совместный
                # JOIN размножил бы строки по числу картинок, вариантов и
                # листингов, а это десятки тысяч строк на одну выдачу.
                joinedload(Product.designer),
                joinedload(Product.presentation),
                joinedload(Product.primary_listing).joinedload(ProductListing.source).joinedload(Source.setting),
                joinedload(Product.primary_listing).selectinload(ProductListing.images),
                joinedload(Product.primary_listing).selectinload(ProductListing.variants),
                selectinload(Product.gallery_images),
                selectinload(Product.memberships).selectinload(ProductListingMember.listing).joinedload(ProductListing.source).joinedload(Source.setting),
                selectinload(Product.memberships).selectinload(ProductListingMember.listing).selectinload(ProductListing.images),
                selectinload(Product.memberships).selectinload(ProductListingMember.listing).selectinload(ProductListing.variants),
            )
            .filter(Product.lifecycle_status == "active")
        )
        if product_ids is not None:
            query = query.filter(Product.id.in_(product_ids))
        products = query.order_by(Product.id.asc()).all()
        product_ids = [int(product.id) for product in products]
        catalog_titles_by_product_id = self._custom_catalog_titles_by_product_ids(product_ids)
        assigned_labels_by_product_id = self.products._assigned_filter_labels_by_product_ids(product_ids)
        result: dict[int, dict] = {}
        for product in products:
            primary_listing = self.products._resolved_primary_listing(product)
            effective_orderability_status, effective_status_reason = self.products._effective_orderability_state(product, primary_listing)
            image_url = None
            if primary_listing is not None and primary_listing.images:
                first_image = sorted(primary_listing.images, key=lambda item: int(item.position or 0))[0]
                image_url = str(first_image.url or "").strip() or None
            assigned_label = assigned_labels_by_product_id.get(int(product.id), "")
            assigned_titles = [assigned_label] if assigned_label else []
            for title in catalog_titles_by_product_id.get(int(product.id), []):
                if title not in assigned_titles:
                    assigned_titles.append(title)
            result[int(product.id)] = {
                "id": int(product.id),
                "source_name": (
                    str(getattr(getattr(primary_listing, "source", None), "name", "") or "") or None
                    if primary_listing is not None and self.products._is_business_source_listing(primary_listing)
                    else None
                ),
                "url": (
                    str(primary_listing.url)
                    if primary_listing is not None and self.products._is_business_source_listing(primary_listing)
                    else None
                ),
                "designer_name": (
                    self._normalize_text(getattr(product.designer, "name", None))
                    or self._normalize_text(getattr(product.presentation, "brand_override_name", None))
                    or self._normalize_text(getattr(primary_listing, "source_designer_raw", None))
                    or None
                ),
                "title": self.products._effective_title(product, primary_listing),
                "image_urls": ([image_url] if image_url else []),
                "visibility_status": str(product.visibility_status or "visible"),
                # Ручное скрытие отличается от скрытия брендом или источником:
                # только ручное скрытие снимается из структуры витрины.
                "is_manually_hidden": bool(getattr(product, "is_manually_hidden", False)),
                "orderability_status": effective_orderability_status,
                "status_reason": effective_status_reason,
                "internal_category_names": assigned_titles,
            }
        return result

    def _search_taxonomy_product_ids(self, query: str, limit: int) -> list[int]:
        normalized = self._normalize_text(query)
        if not normalized:
            return []
        pattern = f"%{normalized.casefold()}%"
        rows = (
            self.db.query(Product.id)
            .outerjoin(Product.designer)
            .outerjoin(Product.presentation)
            .outerjoin(Product.primary_listing)
            .outerjoin(Source, Source.id == ProductListing.source_id)
            .filter(Product.lifecycle_status == "active")
            .filter(
                or_(
                    func.lower(func.coalesce(Designer.name, "")).like(pattern),
                    func.lower(func.coalesce(ProductPresentation.brand_override_name, ProductListing.source_designer_raw, "")).like(pattern),
                    func.lower(func.coalesce(ProductListing.source_title, "")).like(pattern),
                    func.lower(func.coalesce(Source.name, "")).like(pattern),
                )
            )
            .order_by(Product.id.asc())
            .limit(limit)
            .all()
        )
        return [int(product_id) for product_id, in rows]

    def search_taxonomy_product_library(self, query: str, limit: int = 12) -> list[dict]:
        product_ids = self._search_taxonomy_product_ids(query=query, limit=limit)
        payloads_by_product_id = self._admin_product_payload_index(product_ids)
        return self._serialize_manual_products(product_ids, payloads_by_product_id)

    def list_taxonomy_manual_products(
        self,
        *,
        scope: str,
        node_id: int,
        offset: int = 0,
        limit: int = TAXONOMY_MANUAL_PRODUCTS_PAGE_SIZE,
    ) -> dict:
        normalized_scope = str(scope or "").strip().lower()
        normalized_offset = max(0, int(offset or 0))
        normalized_limit = max(1, min(int(limit or TAXONOMY_MANUAL_PRODUCTS_PAGE_SIZE), 50))
        if normalized_scope == "filter":
            row = next(
                (item for item in self.taxonomy.repo.list_filters() if int(item.id) == int(node_id)),
                None,
            )
            if row is None:
                raise NotFoundError("Фильтр не найден")
            product_ids = [
                int(item.product_id)
                for item in sorted(row.manual_products, key=lambda value: int(value.product_id))
            ]
        elif normalized_scope == "custom_catalog":
            row = next(
                (item for item in self.taxonomy.repo.list_custom_catalogs() if int(item.id) == int(node_id)),
                None,
            )
            if row is None:
                raise NotFoundError("Кастомный каталог не найден")
            product_ids = [
                int(item.product_id)
                for item in sorted(row.products, key=lambda value: int(value.product_id))
            ]
        else:
            raise ValidationError("Неизвестный тип списка товаров")

        page_ids = product_ids[normalized_offset:normalized_offset + normalized_limit]
        payloads_by_product_id = self._admin_product_payload_index(page_ids)
        items = self._serialize_manual_products(page_ids, payloads_by_product_id)
        return {
            "items": items,
            "total": len(product_ids),
            "offset": normalized_offset,
            "limit": normalized_limit,
            "has_more": normalized_offset + len(page_ids) < len(product_ids),
        }

    def _serialize_manual_product(self, product_id: int, payloads_by_product_id: dict[int, dict] | None = None) -> dict | None:
        payload = (
            payloads_by_product_id.get(int(product_id))
            if payloads_by_product_id is not None
            else self.products.get_product_payload(int(product_id), audience="admin")
        )
        if payload is None:
            return None
        return self._serialize_manual_product_payload(payload)

    def _serialize_manual_products(self, product_ids: list[int], payloads_by_product_id: dict[int, dict] | None = None) -> list[dict]:
        items: list[dict] = []
        for product_id in product_ids:
            payload = self._serialize_manual_product(int(product_id), payloads_by_product_id)
            if payload is not None:
                items.append(payload)
        return items

    def _serialize_designers(self, designers: list[Designer] | None = None) -> list[dict]:
        designer_rows = designers if designers is not None else self.db.query(Designer).all()
        return sorted(
            (
                {
                    "id": str(designer.id),
                    "name": self._normalize_text(designer.name),
                    "description": str(designer.description or "").strip(),
                    # Тумблер дизайнера — видимость дизайнера на сайте.
                    # Пока он выключен, его бренды тоже считаются выключенными.
                    "is_enabled": bool(getattr(designer, "is_enabled", True)),
                    "is_admin_touched": bool(getattr(designer, "is_admin_touched", False)),
                }
                for designer in designer_rows
            ),
            key=lambda item: (str(item["name"]).casefold(), str(item["id"])),
        )

    def list_designer_editor_state(self, *, reconcile: bool = False) -> dict:
        sync = DesignerCatalogSyncService(self.db)
        if reconcile:
            sync.reconcile(sync_product_links=False)
        count_by_source_name = sync.source_brand_product_counts()
        mapping_rows = self.db.query(DesignerSourceName).all()
        mapping_by_source_name = {
            self._normalize_text(row.source_name): row
            for row in mapping_rows
            if self._normalize_text(row.source_name)
        }

        all_source_names = sorted(set(count_by_source_name), key=lambda item: item)

        designer_rows = self.db.query(Designer).all()
        designer_enabled_by_id = {
            int(designer.id): bool(getattr(designer, "is_enabled", True))
            for designer in designer_rows
        }
        result_rows: list[dict] = []
        for source_name in all_source_names:
            mapping = mapping_by_source_name.get(source_name)
            public_count, total_count, unavailable_count = count_by_source_name.get(source_name, (0, 0, 0))
            mapped_designer_name = self._normalize_text(getattr(mapping, "designer_name", None)) if mapping is not None else ""
            designer_id = int(mapping.designer_id) if mapping is not None and mapping.designer_id is not None else None
            is_disabled_by_designer = bool(
                designer_id is not None
                and not designer_enabled_by_id.get(designer_id, True)
            )
            result_rows.append(
                {
                    "source_brand": source_name,
                    "source_product_count": total_count,
                    "source_non_public_product_count": unavailable_count,
                    "source_public_product_count": public_count,
                    "designer_name": mapped_designer_name or source_name,
                    "include_in_designers": bool(True if mapping is None else getattr(mapping, "is_enabled", True)),
                    "is_disabled_by_designer": is_disabled_by_designer,
                    "is_admin_touched": bool(
                        False
                        if mapping is None
                        else getattr(mapping, "is_admin_touched", False) and not getattr(mapping, "is_enabled", True)
                    ),
                }
            )

        return {"rows": result_rows, "designers": self._serialize_designers(designer_rows)}

    def _brand_reset_rows(
        self,
        *,
        mappings: list[DesignerSourceName],
        names: list[str],
    ) -> list[dict]:
        counts = DesignerCatalogSyncService(self.db).source_brand_reset_counts_for_brands(names)
        mapping_by_name: dict[str, DesignerSourceName] = {}
        designer_ids: set[int] = set()
        for mapping in mappings:
            if mapping.source_name and mapping.source_name not in mapping_by_name:
                mapping_by_name[mapping.source_name] = mapping
            if mapping.designer_id is not None:
                designer_ids.add(int(mapping.designer_id))
        designer_enabled_by_id: dict[int, bool] = {}
        if designer_ids:
            designer_enabled_by_id = {
                int(designer_id): bool(is_enabled)
                for designer_id, is_enabled in (
                    self.db.query(Designer.id, Designer.is_enabled)
                    .filter(Designer.id.in_(designer_ids))
                    .all()
                )
            }
        rows: list[dict] = []
        for name in names:
            mapping = mapping_by_name.get(name)
            total_count, public_count, _ = counts.get(self._normalize_text(name), (0, 0, 0))
            designer_id = int(mapping.designer_id) if mapping is not None and mapping.designer_id is not None else None
            rows.append(
                {
                    "source_brand": name,
                    "source_product_count": total_count,
                    "source_non_public_product_count": max(0, total_count - public_count),
                    "source_public_product_count": public_count,
                    "designer_name": (mapping.designer_name or name) if mapping is not None else name,
                    "include_in_designers": bool(mapping.is_enabled) if mapping is not None else False,
                    "is_disabled_by_designer": bool(
                        designer_id is not None
                        and not designer_enabled_by_id.get(designer_id, True)
                    ),
                    "is_admin_touched": bool(
                        mapping is not None
                        and mapping.is_admin_touched
                        and not mapping.is_enabled
                    ),
                }
            )
        return rows

    def designer_editor_reset_state(self, *, designer_id: int) -> dict:
        """Return editor payload for one designer without recounting all brands."""
        designer = self.db.query(Designer).filter(Designer.id == int(designer_id)).one_or_none()
        if designer is None:
            raise NotFoundError("Дизайнер не найден")
        mappings = (
            self.db.query(DesignerSourceName)
            .options(joinedload(DesignerSourceName.designer))
            .filter(DesignerSourceName.designer_id == int(designer.id))
            .all()
        )
        return self._designer_reset_payload(designer=designer, mappings=mappings)

    def _designer_reset_payload(
        self,
        *,
        designer: Designer,
        mappings: list[DesignerSourceName],
    ) -> dict:
        names = list(dict.fromkeys(mapping.source_name for mapping in mappings if mapping.source_name))
        return {
            "rows": self._brand_reset_rows(mappings=mappings, names=names),
            "designers": [{
                "id": str(designer.id),
                "name": self._normalize_text(designer.name),
                "description": str(designer.description or ""),
                "is_enabled": bool(getattr(designer, "is_enabled", True)),
                "is_admin_touched": bool(getattr(designer, "is_admin_touched", False)),
            }],
        }

    def save_designer_editor_state(self, payload: dict) -> dict:
        rows = payload.get("rows") if isinstance(payload.get("rows"), list) else []
        designers = payload.get("designers") if isinstance(payload.get("designers"), list) else []

        existing_designers = {
            int(row.id): row
            for row in self.db.query(Designer).order_by(Designer.id.asc()).all()
        }
        used_slugs = {
            str(row.slug).strip()
            for row in existing_designers.values()
            if str(row.slug or "").strip()
        }

        def next_slug(name: str) -> str:
            base = slugify_designer_name(name)
            if base not in used_slugs:
                used_slugs.add(base)
                return base
            index = 2
            while f"{base}-{index}" in used_slugs:
                index += 1
            slug = f"{base}-{index}"
            used_slugs.add(slug)
            return slug

        desired_designer_ids: set[int] = set()
        for raw_designer in designers:
            if not isinstance(raw_designer, dict):
                continue
            designer_name = self._normalize_text(raw_designer.get("name"))
            if not designer_name:
                continue
            raw_id = self._normalize_text(raw_designer.get("id"))
            entity: Designer | None = None
            if raw_id.isdigit():
                entity = existing_designers.get(int(raw_id))
            if entity is None:
                entity = Designer(
                    name=designer_name,
                    slug=next_slug(designer_name),
                    origin_kind="manual",
                    is_admin_touched=False,
                    is_enabled=True,
                )
                self.db.add(entity)
                self.db.flush()
                existing_designers[int(entity.id)] = entity
            next_description = str(raw_designer.get("description") or "").strip() or None
            if self._normalize_text(entity.name) != designer_name or (entity.description or None) != next_description:
                entity.is_admin_touched = True
            entity.name = designer_name
            entity.description = next_description
            desired_designer_ids.add(int(entity.id))

        designers_by_name = {
            normalize_designer_text(designer.name): designer
            for designer in existing_designers.values()
            if normalize_designer_text(designer.name)
        }

        def ensure_designer(name: str, current: Designer | None) -> Designer:
            normalized_name = normalize_designer_text(name)
            if current is not None and normalize_designer_text(current.name) == normalized_name:
                return current
            existing = designers_by_name.get(normalized_name)
            if existing is not None:
                return existing
            created = Designer(
                name=normalized_name,
                slug=next_slug(normalized_name),
                origin_kind="auto",
                is_admin_touched=False,
                is_enabled=True,
            )
            self.db.add(created)
            self.db.flush()
            existing_designers[int(created.id)] = created
            designers_by_name[normalized_name] = created
            return created

        existing_source_mappings = {
            self._normalize_text(row.source_name): row
            for row in self.db.query(DesignerSourceName).order_by(DesignerSourceName.id.asc()).all()
            if self._normalize_text(row.source_name)
        }
        seen_source_names: set[str] = set()
        visibility_source_names: set[str] = set()
        link_source_brands: set[str] = set()
        changed_mappings: dict[str, DesignerSourceName] = {}
        visibility_service = DesignerVisibilityService(self.db)
        for raw_row in rows:
            if not isinstance(raw_row, dict):
                continue
            source_name = self._normalize_text(raw_row.get("source_brand"))
            if not source_name or source_name in seen_source_names:
                continue
            seen_source_names.add(source_name)
            include_in_designers = bool(raw_row.get("include_in_designers"))
            designer_name = self._normalize_text(raw_row.get("designer_name"))
            mapping = existing_source_mappings.get(source_name)
            is_new_mapping = mapping is None
            if mapping is None:
                mapping = DesignerSourceName(
                    source_name=source_name,
                    designer_name=source_name,
                    is_enabled=True,
                    is_admin_touched=False,
                )
                self.db.add(mapping)
                existing_source_mappings[source_name] = mapping
            old_designer_name = normalize_designer_text(mapping.designer_name) or source_name
            old_designer_id = int(mapping.designer_id) if mapping.designer_id is not None else None
            was_enabled = bool(mapping.is_enabled)
            next_designer_name = designer_name or source_name
            if was_enabled != include_in_designers:
                mapping.is_admin_touched = not include_in_designers
                visibility_source_names.add(source_name)
                link_source_brands.add(source_name)
            mapping.designer_name = next_designer_name
            mapping.is_enabled = include_in_designers
            if include_in_designers and not was_enabled:
                # Явное включение бренда снимает удержания с его товаров.
                visibility_service.hold_by_brand(
                    visibility_service.product_ids_for_brand(source_name),
                    held=False,
                )
            target_name = normalize_designer_text(next_designer_name) or source_name
            current_designer = (
                existing_designers.get(old_designer_id)
                if old_designer_id is not None
                else mapping.designer
            )
            linked = ensure_designer(target_name, current_designer)
            mapping.designer_id = int(linked.id)
            mapping.designer = linked
            if is_new_mapping or old_designer_id != int(linked.id) or old_designer_name != target_name:
                link_source_brands.add(source_name)
                visibility_source_names.add(source_name)
            if (
                is_new_mapping
                or old_designer_id != int(linked.id)
                or old_designer_name != target_name
                or was_enabled != include_in_designers
            ):
                changed_mappings[source_name] = mapping

        self.db.flush()
        if link_source_brands:
            DesignerCatalogSyncService(self.db).sync_product_links_for_source_brands(
                sorted(link_source_brands)
            )
        if visibility_source_names:
            ProductVisibilityService(self.db).refresh_source_brands(visibility_source_names)

        referenced_designer_ids = {
            int(designer_id)
            for designer_id, in (
                self.db.query(Product.designer_id)
                .filter(Product.designer_id.is_not(None))
                .distinct()
                .all()
            )
        }
        referenced_designer_ids.update(
            int(mapping.designer_id)
            for mapping in existing_source_mappings.values()
            if mapping.designer_id is not None
        )
        for designer_id, entity in list(existing_designers.items()):
            if inspect(entity).deleted:
                existing_designers.pop(designer_id, None)
                continue
            is_auto_untouched = str(entity.origin_kind or "manual") == "auto" and not bool(entity.is_admin_touched)
            if not is_auto_untouched and designer_id in desired_designer_ids:
                continue
            if designer_id in referenced_designer_ids:
                continue
            self.db.delete(entity)
            existing_designers.pop(designer_id, None)

        self.db.flush()
        self._designer_editor_state_cache = None
        state_cache().invalidate()
        changed_names = list(changed_mappings)
        return {
            "rows": self._brand_reset_rows(
                mappings=list(changed_mappings.values()),
                names=changed_names,
            ),
            "designers": self._serialize_designers(),
        }

    def delete_designer(self, designer_id: int) -> dict:
        designer = self.db.query(Designer).filter(Designer.id == int(designer_id)).one_or_none()
        if designer is None:
            raise NotFoundError("Дизайнер не найден")

        designer_name = self._normalize_text(designer.name)
        linked_mappings = (
            self.db.query(DesignerSourceName)
            .filter(DesignerSourceName.designer_id == int(designer.id))
            .all()
        )
        affected_source_brands = {
            self._normalize_text(mapping.source_name)
            for mapping in linked_mappings
            if self._normalize_text(mapping.source_name)
        }

        for mapping in linked_mappings:
            source_name = self._normalize_text(mapping.source_name)
            mapping.designer_id = None
            mapping.designer = None
            mapping.designer_name = source_name or None
            # Ручной запрет бренда принадлежит бренду, а не дизайнеру:
            # удаление дизайнера не должно молча его снимать.

        affected_products = (
            self.db.query(Product.id, ProductListing.source_designer_raw)
            .outerjoin(ProductListing, ProductListing.id == Product.primary_listing_id)
            .filter(Product.designer_id == int(designer.id))
            .all()
        )
        affected_ids = [int(product_id) for product_id, _ in affected_products]
        affected_source_brands.update(self._normalize_text(name) for _, name in affected_products if self._normalize_text(name))
        if affected_ids:
            (self.db.query(ProductPresentation)
                .filter(ProductPresentation.product_id.in_(affected_ids))
                .filter(func.regexp_replace(func.trim(ProductPresentation.brand_override_name), r"\s+", " ", "g") == designer_name)
                .update({ProductPresentation.brand_override_name: None}, synchronize_session="fetch"))
            self.db.query(Product).filter(Product.id.in_(affected_ids)).update({Product.designer_id: None}, synchronize_session="fetch")

        self.db.flush()
        self.db.delete(designer)
        self.db.flush()

        DesignerCatalogSyncService(self.db).reconcile(sync_product_links=True, product_link_source_brands=affected_source_brands)
        ProductVisibilityService(self.db).refresh_source_brands(affected_source_brands)
        self.db.flush()
        self._designer_editor_state_cache = None
        state_cache().invalidate()
        return self.list_designer_editor_state(reconcile=False)

    def set_designer_source_enabled(self, *, source_brand: str, include_in_designers: bool) -> dict:
        normalized_source_brand = self._normalize_text(source_brand)
        if not normalized_source_brand:
            raise ValidationError("Не указан бренд-источник")

        mappings = (
            self.db.query(DesignerSourceName)
            .options(joinedload(DesignerSourceName.designer))
            .filter(func.lower(DesignerSourceName.source_name) == normalized_source_brand.lower())
            .order_by(DesignerSourceName.id.asc())
            .all()
        )
        if not mappings:
            raise ValidationError("Бренд-источник не найден")

        source_names = [mapping.source_name for mapping in mappings if mapping.source_name]
        public_counts = DesignerCatalogSyncService(self.db).source_brand_counts_for_brands(
            source_names,
            public_candidates_only=True,
        )
        visibility_service = DesignerVisibilityService(self.db)
        for mapping in mappings:
            # Включение бренда снимает ручной запрет и возвращает автоправило:
            # без публичных товаров бренд остаётся выключенным, но уже по
            # автопричине.
            should_enable = bool(include_in_designers) and int(public_counts.get(self._normalize_text(mapping.source_name), 0) or 0) > 0
            visibility_service.apply_brand_state(
                mapping,
                is_enabled=should_enable,
                is_admin_touched=not bool(include_in_designers),
            )
        sync = DesignerCatalogSyncService(self.db)
        enabled_source_names = [mapping.source_name for mapping in mappings if mapping.is_enabled and mapping.source_name]
        if enabled_source_names:
            sync.sync_product_links_for_source_brands(enabled_source_names)
        self.db.flush()
        if isinstance(self._designer_editor_state_cache, dict):
            names_set = set(source_names)
            next_rows = [
                {**row,
                 "include_in_designers": bool(include_in_designers) and int(public_counts.get(self._normalize_text(row.get("source_brand")), 0) or 0) > 0,
                 "is_admin_touched": not bool(include_in_designers) and row.get("source_brand") in names_set} if row.get("source_brand") in names_set else row
                for row in self._designer_editor_state_cache.get("rows", [])
            ]
            self._designer_editor_state_cache = {**self._designer_editor_state_cache, "rows": next_rows}
        return {
            "source_brand": normalized_source_brand,
            "include_in_designers": any(bool(mapping.is_enabled) for mapping in mappings),
        }

    def set_designer_visible(self, *, designer_id: int, is_visible: bool) -> dict:
        """Включить или выключить дизайнера на сайте.

        Тумблер дизайнера — это видимость дизайнера на сайте, а не общий
        выключатель его брендов: бренды остаются при своих правилах.
        Выключенный дизайнер скрывает свои товары — они помечаются как
        скрытые и ждут либо включения дизайнера, либо личного раскрытия
        отдельного товара.
        """
        designer = self.db.query(Designer).filter(Designer.id == int(designer_id)).one_or_none()
        if designer is None:
            raise NotFoundError("Дизайнер не найден")

        visibility_service = DesignerVisibilityService(self.db)
        visibility_service.apply_designer_state(designer, is_enabled=bool(is_visible))
        self.db.flush()
        self._designer_editor_state_cache = None
        state_cache().invalidate()
        return self.list_designer_editor_state(reconcile=False)

    def reset_designer_source(self, *, source_brand: str) -> dict:
        """Снять ручной запрет одного бренда.

        После сброса снова действует автоматическое правило: бренд с
        публичными товарами включён, бренд без товаров выключен.
        """
        normalized_source_brand = self._normalize_text(source_brand)
        if not normalized_source_brand:
            raise ValidationError("Не указан бренд-источник")

        mappings = (
            self.db.query(DesignerSourceName)
            .filter(func.lower(DesignerSourceName.source_name) == normalized_source_brand.lower())
            .order_by(DesignerSourceName.id.asc())
            .all()
        )
        if not mappings:
            raise ValidationError("Бренд-источник не найден")

        source_names = list(dict.fromkeys(mapping.source_name for mapping in mappings if mapping.source_name))
        sync = DesignerCatalogSyncService(self.db)
        counts = sync.source_brand_reset_counts_for_brands(source_names)
        states: list[tuple[DesignerSourceName, bool, bool]] = []
        newly_enabled: list[str] = []
        for mapping in mappings:
            _, _, public_candidate_count = counts.get(self._normalize_text(mapping.source_name), (0, 0, 0))
            next_enabled = public_candidate_count > 0
            was_enabled = bool(mapping.is_enabled)
            states.append((mapping, next_enabled, False))
            if next_enabled and not was_enabled and mapping.source_name:
                newly_enabled.append(mapping.source_name)

        DesignerVisibilityService(self.db).apply_brand_states(states)
        if newly_enabled:
            sync.sync_product_links_for_source_brands(newly_enabled)
        self.db.flush()
        self._designer_editor_state_cache = None
        state_cache().invalidate()
        return {
            "rows": self._brand_reset_rows(mappings=mappings, names=source_names),
            "designers": [],
        }

    def reset_designer_manual_state(self, *, designer_id: int) -> dict:
        """Сбрасывает ручное выключение самого дизайнера.

        Ручные запреты его брендов не трогаются: у каждого бренда своя
        кнопка сброса. После сброса дизайнер снова виден на сайте, а бренды
        возвращаются к своим правилам.
        """
        designer = self.db.query(Designer).filter(Designer.id == int(designer_id)).one_or_none()
        if designer is None:
            raise NotFoundError("Дизайнер не найден")

        DesignerVisibilityService(self.db).reset_designer_state(designer)
        self.db.flush()
        mappings = (
            self.db.query(DesignerSourceName)
            .options(joinedload(DesignerSourceName.designer))
            .filter(DesignerSourceName.designer_id == int(designer.id))
            .all()
        )
        self._designer_editor_state_cache = None
        state_cache().invalidate()
        return self._designer_reset_payload(designer=designer, mappings=mappings)

    def list_taxonomy_editor_state(self) -> dict:
        cached = state_cache().get(TAXONOMY_STATE_CACHE_KEY)
        if isinstance(cached, dict):
            taxonomy_payload = cached
        else:
            taxonomy_payload = self._build_taxonomy_payload()
            state_cache().set(TAXONOMY_STATE_CACHE_KEY, taxonomy_payload)
        return self._with_designer_directory(taxonomy_payload)

    def _build_taxonomy_payload(self) -> dict:
        """Таксономия витрины: разделы, категории, каталоги и скрытые товары.

        Считается один раз на процесс: сборка стоит около двух секунд,
        а витрина запрашивает её в каждом HTTP-запросе. Меняется только
        при правках в админке, которые сбрасывают кэш.
        """
        filters_state = self.taxonomy.get_state()
        filter_assignment_rebuild = ProductFilterAssignmentService(self.db).get_rebuild_status()
        filter_rows = self.taxonomy.repo.list_filters()
        filter_by_slug = {str(row.slug): row for row in filter_rows}
        product_counts_by_slug = self._filter_product_counts_by_slug()
        custom_catalog_rows = self.taxonomy.repo.list_custom_catalogs()
        custom_catalog_by_slug = {str(row.slug): row for row in custom_catalog_rows}
        showcase_rows = {
            str(row.code): row
            for row in self.taxonomy.repo.list_showcase_categories()
        }

        referenced_product_ids: set[int] = set()

        def collect_first_page_product_ids(product_ids: list[int]) -> None:
            referenced_product_ids.update(int(product_id) for product_id in product_ids[:TAXONOMY_MANUAL_PRODUCTS_PAGE_SIZE])

        def collect_filter_product_ids(nodes: list[dict]) -> None:
            for node in nodes:
                collect_first_page_product_ids([int(product_id) for product_id in node.manual_product_ids])
                collect_filter_product_ids(list(node.children or []))

        collect_filter_product_ids(list(filters_state.filters))
        for custom_catalog in filters_state.custom_catalogs:
            collect_first_page_product_ids([int(product_id) for product_id in custom_catalog.product_ids])
        product_payloads = self._admin_product_payload_index(sorted(referenced_product_ids))

        def serialize_filter_nodes(nodes: list[dict]) -> list[dict]:
            serialized: list[dict] = []
            for node in nodes:
                slug = str(node.slug or "").strip()
                entity = filter_by_slug.get(slug)
                manual_product_ids = [int(item) for item in node.manual_product_ids]
                manual_products = self._serialize_manual_products(
                    manual_product_ids[:TAXONOMY_MANUAL_PRODUCTS_PAGE_SIZE],
                    product_payloads,
                )
                serialized.append(
                    {
                        "id": int(entity.id) if entity is not None else 0,
                        "slug": slug,
                        "label": str(node.title),
                        "display_label": str(node.display_title or ""),
                        "mobile_pair_root_id": (
                            int(filter_by_slug[str(node.mobile_pair_slug)].id)
                            if str(node.mobile_pair_slug or "").strip() and str(node.mobile_pair_slug) in filter_by_slug
                            else None
                        ),
                        "node_kind": str(node.node_kind),
                        "is_enabled": bool(node.is_enabled),
                        "restrict_by_gender": bool(node.restrict_by_gender),
                        "product_count": int(product_counts_by_slug.get(slug, 0)),
                        "rules": {
                            "local_category_keywords": [str(item) for item in node.local_category_keywords],
                            "title_keywords": [str(item) for item in node.title_keywords],
                            "manual_product_ids": manual_product_ids,
                            "manual_products": manual_products,
                        },
                        "children": serialize_filter_nodes(list(node.children or [])),
                    }
                )
            return serialized

        filters_payload = serialize_filter_nodes(list(filters_state.filters))
        custom_catalogs_payload = []
        for item in filters_state.custom_catalogs:
            entity = custom_catalog_by_slug.get(str(item.slug))
            manual_product_ids = [int(product_id) for product_id in item.product_ids]
            custom_catalogs_payload.append(
                {
                    "id": int(entity.id) if entity is not None else 0,
                    "slug": str(item.slug),
                    "label": str(item.title),
                    "description": str(item.description or "").strip(),
                    "is_enabled": bool(item.is_enabled),
                    "manual_product_ids": manual_product_ids,
                    "manual_products": self._serialize_manual_products(
                        manual_product_ids[:TAXONOMY_MANUAL_PRODUCTS_PAGE_SIZE],
                        product_payloads,
                    ),
                }
            )

        filter_id_by_slug = {
            str(item["slug"]): int(item["id"])
            for item in self._flatten_filter_payload(filters_payload)
            if str(item.get("slug") or "").strip() and int(item.get("id") or 0) > 0
        }

        categories_payload = []
        for item in filters_state.showcase_categories:
            behavior, system_filter_value = self._category_behavior(str(item.code))
            entity = showcase_rows.get(str(item.code))
            attachments_payload = []
            if entity is not None:
                for attachment in sorted(entity.attachments, key=lambda value: (int(value.position), int(value.id))):
                    attachment_kind = str(attachment.attachment_kind)
                    if not self._is_showcase_attachment_allowed(item.code, attachment_kind):
                        continue
                    hidden_filter_ids = [
                        int(hidden.filter_node.filter_id)
                        for hidden in sorted(attachment.hidden_nodes, key=lambda value: int(value.filter_node_id))
                        if hidden.filter_node is not None
                    ]
                    attachments_payload.append(
                        {
                            "id": f"attachment-{int(attachment.id)}",
                            "kind": attachment_kind,
                            "ref_id": (
                                int(attachment.filter_id)
                                if attachment.filter_id is not None
                                else int(attachment.custom_catalog_id)
                            ),
                            "hidden_node_ids": hidden_filter_ids,
                        }
                    )
            else:
                for index, attachment in enumerate(item.attachments, start=1):
                    if not self._is_showcase_attachment_allowed(item.code, attachment.kind):
                        continue
                    fallback_catalog = (
                        custom_catalog_by_slug.get(str(attachment.custom_catalog_slug or "").strip())
                        if attachment.kind == "custom_catalog"
                        else None
                    )
                    attachments_payload.append(
                        {
                            "id": f"{item.code}-{index}",
                            "kind": str(attachment.kind),
                            "ref_id": (
                                int(filter_id_by_slug.get(str(attachment.filter_slug or ""), 0))
                                if attachment.kind == "filter"
                                else int(fallback_catalog.id) if fallback_catalog is not None else 0
                            ),
                            "hidden_node_ids": [
                                int(filter_id_by_slug.get(str(slug or ""), 0))
                                for slug in attachment.hidden_filter_slugs
                                if int(filter_id_by_slug.get(str(slug or ""), 0)) > 0
                            ],
                        }
                    )
            categories_payload.append(
                {
                    "id": int(entity.id) if entity is not None else 0,
                    "slug": str(item.code),
                    "label": str(item.title),
                    "behavior": behavior,
                    "system_filter_value": system_filter_value,
                    "attachments": attachments_payload,
                    "children": [],
                }
            )

        categories_payload = self._sort_category_payloads(categories_payload)

        return {
            "filters": filters_payload,
            "categories": categories_payload,
            "custom_catalogs": custom_catalogs_payload,
            "filter_assignment_rebuild": filter_assignment_rebuild,
            # Скрытые вручную товары: только они управляются из структуры витрины.
            # Товары, скрытые брендом или источником, живут по своим правилам,
            # поэтому в список ручных скрытий не попадают.
            "hidden_product_ids": [
                int(product_id)
                for product_id, in (
                    self.db.query(Product.id)
                    .filter(Product.lifecycle_status == "active")
                    .filter(Product.is_manually_hidden.is_(True))
                    .order_by(Product.id.asc())
                    .all()
                )
            ],
        }

    def _with_designer_directory(self, taxonomy_payload: dict) -> dict:
        """Дополнить таксономию каталогом дизайнеров.

        Счётчики по брендам считаются заново: новый бренд должен появиться
        в списке сразу, а не после истечения срока кэша.
        """
        designer_state = self.list_designer_editor_state()
        product_count_by_designer = defaultdict(int)
        for row in designer_state["rows"]:
            if not row.get("include_in_designers"):
                continue
            designer_name = self._normalize_text(row.get("designer_name"))
            if designer_name:
                product_count_by_designer[designer_name] += int(row.get("source_public_product_count") or 0)
        enabled_designers = set()
        for row in designer_state["rows"]:
            if row.get("include_in_designers"):
                name = self._normalize_text(row.get("designer_name"))
                if name:
                    enabled_designers.add(name)
        designer_directory = [
            {
                "id": str(item["id"]),
                "label": str(item["name"]),
                "product_count": int(product_count_by_designer.get(str(item["name"]), 0)),
            }
            for item in designer_state["designers"]
            if str(item.get("name") or "").strip()
            and str(item.get("name")) in enabled_designers
            and int(product_count_by_designer.get(str(item["name"]), 0)) > 0
            # Скрытый на сайте дизайнер не попадает в каталог и фильтры.
            and bool(item.get("is_enabled", True))
        ]
        designer_directory.sort(key=lambda item: (str(item["label"]), str(item["id"])))

        return {
            **taxonomy_payload,
            "designer_directory": designer_directory,
        }

    def get_filter_assignment_rebuild_status(self) -> dict:
        return ProductFilterAssignmentService(self.db).get_rebuild_status()

    def request_filter_assignment_rebuild(self) -> tuple[bool, dict]:
        return ProductFilterAssignmentService(self.db).request_full_rebuild_once()

    @staticmethod
    def _flatten_filter_payload(nodes: list[dict]) -> list[dict]:
        flattened: list[dict] = []
        for node in nodes:
            flattened.append(node)
            flattened.extend(AdminEditorService._flatten_filter_payload(list(node.get("children") or [])))
        return flattened

    def save_taxonomy_editor_state(self, payload: dict) -> dict:
        filters = payload.get("filters") if isinstance(payload.get("filters"), list) else []
        categories = payload.get("categories") if isinstance(payload.get("categories"), list) else []
        custom_catalogs = payload.get("custom_catalogs") if isinstance(payload.get("custom_catalogs"), list) else []
        hidden_product_ids = payload.get("hidden_product_ids") if isinstance(payload.get("hidden_product_ids"), list) else []

        current_catalogs = {
            int(row.id): row
            for row in self.db.query(CustomCatalog).order_by(CustomCatalog.id.asc()).all()
        }
        current_filters = {
            int(row.id): row
            for row in self.taxonomy.repo.list_filters()
        }
        current_showcase_categories = {
            int(row.id): row
            for row in self.taxonomy.repo.list_showcase_categories()
        }
        filter_ref_slug_by_id: dict[int, str] = {}
        custom_catalog_ref_slug_by_id: dict[int, str] = {}
        used_temp_filter_refs: set[str] = set()
        used_temp_catalog_refs: set[str] = set()

        def next_temp_ref(prefix: str, node_id: int, label: object, used: set[str]) -> str:
            base = TaxonomyService._slugify(self._normalize_text(label) or prefix)
            candidate = f"draft-{prefix}-{node_id or len(used) + 1}-{base}".strip("-")
            if candidate not in used:
                used.add(candidate)
                return candidate
            index = 2
            while f"{candidate}-{index}" in used:
                index += 1
            final = f"{candidate}-{index}"
            used.add(final)
            return final

        def build_filter_node(node: dict) -> dict:
            children = node.get("children") if isinstance(node.get("children"), list) else []
            rules = node.get("rules") if isinstance(node.get("rules"), dict) else {}
            raw_manual_product_ids = rules.get("manual_product_ids")
            if isinstance(raw_manual_product_ids, list):
                manual_product_ids = [
                    int(item)
                    for item in raw_manual_product_ids
                    if int(item or 0) > 0
                ]
            else:
                manual_products = rules.get("manual_products") if isinstance(rules.get("manual_products"), list) else []
                manual_product_ids = [
                    int(item.get("product_id"))
                    for item in manual_products
                    if int(item.get("product_id") or 0) > 0
                ]
            local_keywords = rules.get("local_category_keywords") if isinstance(rules.get("local_category_keywords"), list) else []
            title_keywords = rules.get("title_keywords") if isinstance(rules.get("title_keywords"), list) else []
            mobile_pair_root_id = int(node.get("mobile_pair_root_id") or 0)
            node_id = int(node.get("id") or 0)
            persisted_filter = current_filters.get(node_id)
            ref_slug = (
                str(persisted_filter.slug).strip()
                if persisted_filter is not None and str(getattr(persisted_filter, "slug", "")).strip()
                else next_temp_ref("filter", node_id, node.get("label"), used_temp_filter_refs)
            )
            if node_id > 0:
                filter_ref_slug_by_id[node_id] = ref_slug
            return {
                "ref_slug": ref_slug,
                "title": self._normalize_text(node.get("label")) or "Без названия",
                "display_title": self._normalize_text(node.get("display_label")) or None,
                "mobile_pair_slug": None,
                "node_kind": (
                    "multifilter"
                    if children
                    else (
                        str(node.get("node_kind") or "").strip()
                        if str(node.get("node_kind") or "").strip() in {"filter", "multifilter"}
                        else "filter"
                    )
                ),
                "is_enabled": bool(node.get("is_enabled", True)),
                "restrict_by_gender": bool(node.get("restrict_by_gender", True)),
                "local_category_keywords": [self._normalize_text(item) for item in local_keywords if self._normalize_text(item)],
                "title_keywords": [self._normalize_text(item) for item in title_keywords if self._normalize_text(item)],
                "manual_product_ids": manual_product_ids,
                "children": [build_filter_node(child) for child in children if isinstance(child, dict)],
                "_mobile_pair_root_id": mobile_pair_root_id if mobile_pair_root_id > 0 else None,
            }

        def apply_mobile_pair_refs(nodes: list[dict]) -> list[dict]:
            normalized: list[dict] = []
            for node in nodes:
                raw_pair_root_id = int(node.pop("_mobile_pair_root_id") or 0)
                normalized_node = dict(node)
                normalized_node["mobile_pair_slug"] = filter_ref_slug_by_id.get(raw_pair_root_id) if raw_pair_root_id > 0 else None
                normalized_node["children"] = apply_mobile_pair_refs(list(node.get("children") or []))
                normalized.append(normalized_node)
            return normalized

        filter_payload_nodes = apply_mobile_pair_refs([build_filter_node(node) for node in filters if isinstance(node, dict)])

        custom_catalog_payloads: list[dict] = []
        for catalog in custom_catalogs:
            if not isinstance(catalog, dict):
                continue
            catalog_id = int(catalog.get("id") or 0)
            raw_manual_product_ids = catalog.get("manual_product_ids")
            if isinstance(raw_manual_product_ids, list):
                product_ids = [
                    int(item)
                    for item in raw_manual_product_ids
                    if int(item or 0) > 0
                ]
            else:
                product_ids = [
                    int(item.get("product_id"))
                    for item in (catalog.get("manual_products") if isinstance(catalog.get("manual_products"), list) else [])
                    if int(item.get("product_id") or 0) > 0
                ]
            existing = current_catalogs.get(catalog_id)
            ref_slug = (
                str(existing.slug).strip()
                if existing is not None and str(getattr(existing, "slug", "")).strip()
                else next_temp_ref("catalog", catalog_id, catalog.get("label"), used_temp_catalog_refs)
            )
            custom_catalog_ref_slug_by_id[catalog_id] = ref_slug
            custom_catalog_payloads.append(
                {
                    "ref_slug": ref_slug,
                    "title": self._normalize_text(catalog.get("label")) or "Без названия",
                    "description": self._normalize_text(catalog.get("description")) or None,
                    "is_enabled": bool(catalog.get("is_enabled", True)),
                    "product_ids": product_ids,
                }
            )

        showcase_payloads: list[dict] = []
        for category in categories:
            if not isinstance(category, dict):
                continue
            category_id = int(category.get("id") or 0)
            category_entity = current_showcase_categories.get(category_id)
            category_code = (
                str(category_entity.code).strip()
                if category_entity is not None and str(getattr(category_entity, "code", "")).strip()
                else str(category.get("slug") or category.get("behavior") or "").strip()
            )
            attachments_payload: list[dict] = []
            for attachment in (category.get("attachments") if isinstance(category.get("attachments"), list) else []):
                if not isinstance(attachment, dict):
                    continue
                kind = str(attachment.get("kind") or "").strip()
                ref_id = int(attachment.get("ref_id") or 0)
                if not self._is_showcase_attachment_allowed(category_code, kind):
                    continue
                if kind == "filter":
                    filter_ref_slug = filter_ref_slug_by_id.get(ref_id)
                    if not filter_ref_slug:
                        continue
                    hidden_slugs = [
                        ref_slug
                        for hidden_id in (attachment.get("hidden_node_ids") if isinstance(attachment.get("hidden_node_ids"), list) else [])
                        if (ref_slug := filter_ref_slug_by_id.get(int(hidden_id or 0)))
                    ]
                    attachments_payload.append(
                        {
                            "kind": "filter",
                            "filter_slug": filter_ref_slug,
                            "custom_catalog_slug": None,
                            "hidden_filter_slugs": hidden_slugs,
                        }
                    )
                elif kind == "custom_catalog":
                    catalog_ref_slug = custom_catalog_ref_slug_by_id.get(ref_id)
                    if not catalog_ref_slug:
                        continue
                    attachments_payload.append(
                        {
                            "kind": "custom_catalog",
                            "filter_slug": None,
                            "custom_catalog_slug": catalog_ref_slug,
                            "hidden_filter_slugs": [],
                        }
                    )
            showcase_payloads.append(
                {
                    "code": category_code,
                    "title": self._normalize_text(category.get("label")) or "Без названия",
                    "attachments": attachments_payload,
                }
            )

        taxonomy_payload = {
            "filters": filter_payload_nodes,
            "custom_catalogs": custom_catalog_payloads,
            "showcase_categories": showcase_payloads,
        }
        self.taxonomy.replace_state_from_write(TaxonomyWriteState.model_validate(taxonomy_payload))

        normalized_hidden_ids = sorted({int(product_id) for product_id in hidden_product_ids if int(product_id or 0) > 0})
        requested_hidden_set = set(normalized_hidden_ids)
        current_manual_ids = {
            int(product_id)
            for product_id, in (
                self.db.query(Product.id)
                .filter(Product.lifecycle_status == "active")
                .filter(Product.is_manually_hidden.is_(True))
                .all()
            )
        }
        to_hide = [product_id for product_id in normalized_hidden_ids if product_id not in current_manual_ids]
        to_show = [product_id for product_id in current_manual_ids if product_id not in requested_hidden_set]

        # Ручное скрытие живёт отдельным флагом: иначе следующий пересчёт
        # видимости вернул бы товар на витрину.
        if to_show:
            (
                self.db.query(Product)
                .filter(Product.id.in_(to_show))
                .update({Product.is_manually_hidden: False}, synchronize_session=False)
            )
            self.db.flush()
            visibility_service = DesignerVisibilityService(self.db)
            for product in (
                self.db.query(Product)
                .options(joinedload(Product.primary_listing), joinedload(Product.presentation))
                .filter(Product.id.in_(to_show))
                .all()
            ):
                # Личное раскрытие товара включает его группу обратно, но
                # остальные товары группы остаются скрытыми.
                visibility_service.reveal_product(product)
        if to_hide:
            (
                self.db.query(Product)
                .filter(Product.id.in_(to_hide))
                .update({Product.is_manually_hidden: True}, synchronize_session=False)
            )
        self.db.flush()
        # Итоговую видимость считаем по всем причинам: скрытие брендом или
        # источником сохраняется, а ручное скрытие остаётся стойким.
        if to_hide:
            ProductVisibilityService(self.db).refresh_product_ids(to_hide)
        # Скрытие товаров меняет публичные счётчики брендов.
        self._designer_editor_state_cache = None
        state_cache().invalidate()
        return self.list_taxonomy_editor_state()
