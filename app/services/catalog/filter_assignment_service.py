from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Literal

from sqlalchemy.orm import Session

from app.models import FilterAssignmentRuntimeState, ProductFilterAssignment
from app.repositories.catalog_filter_assignments import CatalogFilterAssignmentRepository
from app.repositories.catalog_products import (
    CatalogProductRepository,
    FilterAssignmentProductRow,
)
from app.repositories.catalog_taxonomy import CatalogTaxonomyRepository
from app.services.catalog.filter_assignment_matcher import (
    FilterAssignmentResult,
    FilterKeywordSpec,
    FilterSpec,
    FilterSpecIndex,
    ProductFilterInput,
    filter_spec_matches_product,
    resolve_filter_assignment,
)
from app.services.catalog.filter_assignment_queue import ProductFilterAssignmentQueue
from app.services.catalog.source_gender_policy import source_gender_overrides
from app.services.settings.weight_rule_matcher import normalize_haystack


LOGGER = logging.getLogger(__name__)
_ALLOWED_GENDERS = {"male", "female", "unisex"}


class ProductFilterAssignmentService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.assignments = CatalogFilterAssignmentRepository(db)
        self.products = CatalogProductRepository(db)
        self.taxonomy = CatalogTaxonomyRepository(db)
        self.queue = ProductFilterAssignmentQueue()

    @staticmethod
    def _utcnow() -> datetime:
        return datetime.now(timezone.utc)

    @staticmethod
    def _progress_percent(*, processed: int, total: int) -> int:
        normalized_total = max(0, int(total))
        normalized_processed = max(0, int(processed))
        if normalized_total <= 0:
            return 0
        return max(0, min(100, (normalized_processed * 100) // normalized_total))

    @staticmethod
    def _normalize_slugs(raw_slugs: object) -> list[str]:
        if not isinstance(raw_slugs, list):
            return []
        return sorted({str(slug or "").strip() for slug in raw_slugs if str(slug or "").strip()})

    @staticmethod
    def _serialize_rebuild_state(state: FilterAssignmentRuntimeState | None) -> dict:
        target_revision = int(getattr(state, "target_revision", 0) or 0)
        applied_revision = int(getattr(state, "applied_revision", 0) or 0)
        rebuild_total_products = int(getattr(state, "rebuild_total_products", 0) or 0)
        rebuild_processed_products = int(getattr(state, "rebuild_processed_products", 0) or 0)
        rebuild_started_at = getattr(state, "rebuild_started_at", None)
        pending_slugs = ProductFilterAssignmentService._normalize_slugs(
            getattr(state, "pending_filter_slugs", None)
        )
        status: Literal["idle", "queued", "running"] = "idle"
        if rebuild_started_at is not None:
            status = "running"
        elif target_revision > applied_revision or pending_slugs:
            status = "queued"
        return {
            "state": status,
            "target_revision": target_revision,
            "applied_revision": applied_revision,
            "rebuild_total_products": rebuild_total_products,
            "rebuild_processed_products": rebuild_processed_products,
            "progress_percent": ProductFilterAssignmentService._progress_percent(
                processed=rebuild_processed_products,
                total=rebuild_total_products,
            ),
            "rebuild_requested_at": getattr(state, "rebuild_requested_at", None),
            "rebuild_started_at": rebuild_started_at,
            "rebuild_completed_at": getattr(state, "rebuild_completed_at", None),
            "last_error": str(getattr(state, "last_error", "") or "").strip() or None,
        }

    def get_runtime_state(self, *, for_update: bool = False) -> FilterAssignmentRuntimeState:
        return self.assignments.get_or_create_runtime_state(for_update=for_update)

    def get_rebuild_status(self) -> dict:
        state = self.assignments.get_runtime_state(for_update=False)
        return self._serialize_rebuild_state(state)

    def is_full_rebuild_running(self) -> bool:
        state = self.assignments.get_runtime_state(for_update=False)
        return bool(getattr(state, "rebuild_started_at", None))

    def _request_full_rebuild_on_state(self, state: FilterAssignmentRuntimeState) -> int:
        target_revision = int(state.target_revision or 0)
        applied_revision = int(state.applied_revision or 0)
        if state.rebuild_started_at is not None or target_revision > applied_revision:
            return target_revision
        state.rebuild_total_products = self.products.count_active_products()
        state.rebuild_processed_products = 0
        state.target_revision = max(target_revision, applied_revision) + 1
        state.rebuild_requested_at = self._utcnow()
        state.last_error = None
        return int(state.target_revision)

    def request_full_rebuild(self) -> int:
        state = self.assignments.get_or_create_runtime_state(for_update=True)
        target_revision = self._request_full_rebuild_on_state(state)
        self.db.flush()
        return target_revision

    def request_full_rebuild_once(self) -> tuple[bool, dict]:
        state = self.assignments.get_or_create_runtime_state(for_update=True)
        target_revision = int(state.target_revision or 0)
        applied_revision = int(state.applied_revision or 0)
        if state.rebuild_started_at is not None or target_revision > applied_revision:
            return False, self._serialize_rebuild_state(state)
        self._request_full_rebuild_on_state(state)
        self.db.flush()
        return True, self._serialize_rebuild_state(state)

    def enqueue_product_ids_after_commit(self, product_ids: set[int] | list[int] | tuple[int, ...]) -> None:
        self.queue.enqueue_product_ids_after_commit(self.db, product_ids)

    def schedule_filter_slugs(self, filter_slugs: Iterable[str]) -> None:
        normalized = sorted({str(slug or "").strip() for slug in filter_slugs if str(slug or "").strip()})
        if not normalized:
            return
        state = self.assignments.get_or_create_runtime_state(for_update=True)
        existing = self._normalize_slugs(state.pending_filter_slugs)
        merged = sorted(set(existing) | set(normalized))
        if merged != existing:
            state.pending_filter_slugs = merged
            state.rebuild_requested_at = self._utcnow()
            state.last_error = None
        applied_revision = int(state.applied_revision or 0)
        if applied_revision <= 0:
            self._request_full_rebuild_on_state(state)
        self.db.flush()

    def _filter_allowed_genders_by_slug(self, filters: list | None = None) -> dict[str, set[str]]:
        filter_entities = filters if filters is not None else self.taxonomy.list_filters()
        filters_by_id = {int(entity.id): entity for entity in filter_entities}
        nodes = self.taxonomy.list_filter_nodes()
        node_by_filter_id = {int(node.filter_id): node for node in nodes}
        children_by_parent: dict[int | None, list] = {}
        for node in nodes:
            parent_id = int(node.parent_node_id) if node.parent_node_id is not None else None
            children_by_parent.setdefault(parent_id, []).append(node)
        for bucket in children_by_parent.values():
            bucket.sort(key=lambda item: (int(item.position), int(item.id)))

        def collect_visible_leaf_slugs(*, root_filter_id: int, hidden_node_ids: set[int]) -> list[str]:
            root_node = node_by_filter_id.get(int(root_filter_id))
            if root_node is None:
                return []
            result: list[str] = []

            def walk(node) -> None:
                node_id = int(node.id)
                if node_id in hidden_node_ids:
                    return
                visible_children = [
                    child
                    for child in children_by_parent.get(node_id, [])
                    if int(child.id) not in hidden_node_ids
                ]
                if not visible_children:
                    entity = filters_by_id.get(int(node.filter_id))
                    if entity is None or str(entity.node_kind or "").strip() != "filter":
                        return
                    slug = str(entity.slug or "").strip()
                    if slug:
                        result.append(slug)
                    return
                for child in visible_children:
                    walk(child)

            walk(root_node)
            return result

        allowed_genders_by_slug: dict[str, set[str]] = {}
        for category in self.taxonomy.list_showcase_categories():
            scope = str(getattr(category, "code", "") or "").strip().lower()
            if scope == "men":
                allowed_genders = {"male", "unisex"}
            elif scope == "women":
                allowed_genders = {"female"}
            else:
                continue
            for attachment in category.attachments:
                if str(getattr(attachment, "attachment_kind", "") or "").strip() != "filter":
                    continue
                filter_id = int(attachment.filter_id or 0)
                if filter_id <= 0:
                    continue
                hidden_node_ids = {
                    int(hidden.filter_node_id)
                    for hidden in attachment.hidden_nodes
                    if int(hidden.filter_node_id or 0) > 0
                }
                for slug in collect_visible_leaf_slugs(
                    root_filter_id=filter_id,
                    hidden_node_ids=hidden_node_ids,
                ):
                    allowed_genders_by_slug.setdefault(slug, set()).update(allowed_genders)
        return allowed_genders_by_slug

    def _enabled_filter_specs(self) -> list[FilterSpec]:
        filter_entities = self.taxonomy.list_filters()
        allowed_genders_by_slug = self._filter_allowed_genders_by_slug(filter_entities)
        specs: list[FilterSpec] = []
        for entity in filter_entities:
            slug = str(entity.slug or "").strip()
            if not slug or not bool(entity.is_enabled):
                continue
            local_keywords = tuple(
                keyword
                for row in entity.local_category_keywords
                if (keyword := FilterKeywordSpec.from_raw(row.keyword)) is not None
            )
            title_keywords = tuple(
                keyword
                for row in entity.title_keywords
                if (keyword := FilterKeywordSpec.from_raw(row.keyword)) is not None
            )
            manual_product_ids = frozenset(
                int(link.product_id)
                for link in entity.manual_products
                if int(link.product_id or 0) > 0
            )
            # Пустой фильтр не может ничего сопоставить, поэтому не участвует
            # в проходе по каталогу. Ручные товары — единственное его правило.
            if not local_keywords and not title_keywords and not manual_product_ids:
                continue
            label = str(entity.display_title or entity.title or "").strip()
            specs.append(
                FilterSpec(
                    id=int(entity.id),
                    slug=slug,
                    label=label or slug,
                    local_keywords=local_keywords,
                    title_keywords=title_keywords,
                    manual_product_ids=manual_product_ids,
                    restrict_by_gender=bool(getattr(entity, "restrict_by_gender", True)),
                    allowed_genders=(
                        frozenset(allowed_genders_by_slug.get(slug, set()))
                        if slug in allowed_genders_by_slug
                        else None
                    ),
                )
            )
        return specs

    @staticmethod
    def _dedupe_texts(values: Iterable[str]) -> tuple[str, ...]:
        result: list[str] = []
        seen: set[str] = set()
        for value in values:
            if not value or value in seen:
                continue
            seen.add(value)
            result.append(value)
        return tuple(result)

    @classmethod
    def _build_product_input(cls, row: FilterAssignmentProductRow) -> ProductFilterInput:
        title_texts: list[str] = []
        local_texts: list[str] = []
        for listing in row.listings:
            title = normalize_haystack(str(listing.source_title or ""))
            if title:
                title_texts.append(title)
            category = normalize_haystack(str(listing.source_category_raw or ""))
            if category:
                local_texts.append(category)
            raw_tags = listing.source_tags if isinstance(listing.source_tags, list) else []
            for tag in raw_tags:
                normalized_tag = normalize_haystack(str(tag or ""))
                if normalized_tag:
                    local_texts.append(normalized_tag)
        deduped_titles = cls._dedupe_texts(title_texts)
        deduped_locals = cls._dedupe_texts(local_texts)
        source_key = row.primary_source_key
        if source_key is None:
            source_key = next((listing.source_key for listing in row.listings if listing.source_key), None)
        gender = source_gender_overrides().get(str(source_key or "").strip().lower(), row.gender or "unisex")
        if gender not in _ALLOWED_GENDERS:
            gender = "unisex"
        return ProductFilterInput(
            product_id=int(row.product_id),
            gender=gender,
            title_texts=deduped_titles,
            local_texts=deduped_locals,
            title_search_text=" | ".join(deduped_titles),
            local_search_text=" | ".join(deduped_locals),
        )

    def _load_product_inputs(self, product_ids: Iterable[int]) -> list[ProductFilterInput]:
        rows = self.products.list_filter_assignment_product_rows_by_ids(product_ids)
        return [self._build_product_input(row) for row in rows]

    @staticmethod
    def _build_assignment_rows(
        *,
        inputs: list[ProductFilterInput],
        index: FilterSpecIndex,
        revision: int,
    ) -> tuple[list[dict], dict[int, str | None]]:
        rows: list[dict] = []
        slug_by_product_id: dict[int, str | None] = {}
        for product in inputs:
            assignment: FilterAssignmentResult | None = resolve_filter_assignment(product, index)
            slug_by_product_id[int(product.product_id)] = assignment.filter_slug if assignment else None
            if assignment is None:
                continue
            rows.append(
                {
                    "product_id": int(assignment.product_id),
                    "revision": int(revision),
                    "filter_slug": assignment.filter_slug,
                    "filter_label": assignment.filter_label,
                    "manual_rank": int(assignment.manual_rank),
                    "match_score": int(assignment.match_score),
                    "matched_local_keywords": list(assignment.matched_local_keywords),
                    "matched_title_keywords": list(assignment.matched_title_keywords),
                }
            )
        return rows, slug_by_product_id

    def _write_assignments_for_product_ids(
        self,
        *,
        revision: int,
        product_ids: Iterable[int],
        specs: list[FilterSpec],
        index: FilterSpecIndex,
        inputs: list[ProductFilterInput] | None = None,
        delete_existing: bool = True,
    ) -> tuple[int, dict[int, str | None]]:
        normalized_ids = sorted({int(product_id) for product_id in product_ids if int(product_id) > 0})
        if delete_existing:
            self.assignments.delete_revision_for_product_ids(
                revision=int(revision),
                product_ids=normalized_ids,
            )
        if not normalized_ids:
            self.db.flush()
            return 0, {}
        resolved_inputs = inputs if inputs is not None else self._load_product_inputs(normalized_ids)
        rows, slug_by_product_id = self._build_assignment_rows(
            inputs=resolved_inputs,
            index=index,
            revision=revision,
        )
        self.assignments.insert_assignments(rows)
        self.db.flush()
        return len(rows), slug_by_product_id

    def _replace_revision_assignments_for_product_ids(
        self,
        *,
        revision: int,
        product_ids: list[int],
        filter_specs: list[FilterSpec] | None = None,
    ) -> int:
        specs = filter_specs if filter_specs is not None else self._enabled_filter_specs()
        index = FilterSpecIndex.from_specs(specs)
        applied, _ = self._write_assignments_for_product_ids(
            revision=int(revision),
            product_ids=product_ids,
            specs=specs,
            index=index,
            delete_existing=True,
        )
        return applied

    def _apply_inputs_to_applied_revision(
        self,
        *,
        revision: int,
        product_ids: list[int],
        inputs: list[ProductFilterInput],
        specs: list[FilterSpec],
        index: FilterSpecIndex,
    ) -> set[int]:
        if not product_ids:
            return set()
        old_slugs = self.assignments.get_filter_slugs_by_product_ids(
            revision=int(revision),
            product_ids=product_ids,
        )
        _, new_slugs = self._write_assignments_for_product_ids(
            revision=int(revision),
            product_ids=product_ids,
            specs=specs,
            index=index,
            inputs=inputs,
            delete_existing=True,
        )
        return {
            int(product.product_id)
            for product in inputs
            if old_slugs.get(int(product.product_id)) != new_slugs.get(int(product.product_id))
        }

    def _enqueue_weight_recalc_for_product_ids(self, product_ids: Iterable[int]) -> None:
        normalized = sorted({int(product_id) for product_id in product_ids if int(product_id) > 0})
        if not normalized:
            return
        from app.services.settings.weight_rule_service import WeightRuleService

        WeightRuleService(self.db).enqueue_product_ids(normalized)

    def refresh_current_revision_product_ids(
        self,
        product_ids: set[int] | list[int] | tuple[int, ...],
        *,
        commit: bool = True,
    ) -> int:
        normalized_ids = sorted({int(product_id) for product_id in product_ids if int(product_id) > 0})
        state = self.assignments.get_or_create_runtime_state(for_update=True)
        current_revision = int(state.applied_revision or 0)
        if current_revision <= 0:
            self.db.flush()
            return 0
        specs = self._enabled_filter_specs()
        index = FilterSpecIndex.from_specs(specs)
        applied, _ = self._write_assignments_for_product_ids(
            revision=current_revision,
            product_ids=normalized_ids,
            specs=specs,
            index=index,
            delete_existing=True,
        )
        if commit:
            self.db.commit()
            self._enqueue_weight_recalc_for_product_ids(normalized_ids)
            return applied
        self.db.flush()
        if normalized_ids:
            from app.core.session_hooks import register_after_commit

            register_after_commit(
                self.db,
                lambda ids=tuple(normalized_ids): self._enqueue_weight_recalc_for_product_ids(ids),
            )
        return applied

    def _finish_incremental_filter_recalculation(
        self,
        *,
        total_products: int,
        processed_products: int,
        changed_weight_ids: set[int],
    ) -> None:
        state = self.assignments.get_or_create_runtime_state(for_update=True)
        state.rebuild_started_at = None
        state.rebuild_completed_at = self._utcnow()
        state.rebuild_total_products = max(0, int(total_products))
        state.rebuild_processed_products = max(0, int(processed_products))
        state.last_error = None
        self.db.commit()
        self._enqueue_weight_recalc_for_product_ids(changed_weight_ids)

    def process_pending_filter_changes(self, *, batch_size: int) -> int:
        state = self.assignments.get_or_create_runtime_state(for_update=True)
        target_revision = int(state.target_revision or 0)
        applied_revision = int(state.applied_revision or 0)
        if state.rebuild_started_at is not None or target_revision > applied_revision:
            self.db.rollback()
            return 0
        dirty_slugs = self._normalize_slugs(state.pending_filter_slugs)
        if not dirty_slugs:
            self.db.rollback()
            return 0
        if applied_revision <= 0:
            state.pending_filter_slugs = []
            self._request_full_rebuild_on_state(state)
            self.db.commit()
            return 0

        state.pending_filter_slugs = []
        state.rebuild_started_at = self._utcnow()
        state.rebuild_total_products = self.products.count_active_products()
        state.rebuild_processed_products = 0
        state.last_error = None
        self.db.commit()

        safe_batch_size = max(1, int(batch_size))
        changed_weight_ids: set[int] = set()
        processed_products = 0
        try:
            specs = self._enabled_filter_specs()
            index = FilterSpecIndex.from_specs(specs)
            specs_by_slug = {spec.slug: spec for spec in specs}
            dirty_specs = tuple(specs_by_slug[slug] for slug in dirty_slugs if slug in specs_by_slug)
            dirty_keyword_specs = tuple(spec for spec in dirty_specs if spec.has_keywords)
            current_assigned_ids = set(
                self.assignments.list_product_ids_by_filter_slugs(
                    revision=applied_revision,
                    filter_slugs=dirty_slugs,
                )
            )
            manual_ids = {
                int(product_id)
                for spec in dirty_specs
                for product_id in spec.manual_product_ids
            }

            if not dirty_keyword_specs:
                # Удалённый, выключенный или ручной фильтр не требует прохода
                # по всему каталогу: меняются только его текущие/ручные товары.
                affected_ids = sorted(current_assigned_ids | manual_ids)
                total_products = len(affected_ids)
                state = self.assignments.get_or_create_runtime_state(for_update=True)
                state.rebuild_total_products = total_products
                state.rebuild_processed_products = 0
                self.db.commit()
                for start in range(0, total_products, safe_batch_size):
                    batch_ids = affected_ids[start:start + safe_batch_size]
                    inputs = self._load_product_inputs(batch_ids)
                    changed_weight_ids.update(
                        self._apply_inputs_to_applied_revision(
                            revision=applied_revision,
                            product_ids=batch_ids,
                            inputs=inputs,
                            specs=specs,
                            index=index,
                        )
                    )
                    processed_products += len(batch_ids)
                    state = self.assignments.get_or_create_runtime_state(for_update=True)
                    state.rebuild_processed_products = min(total_products, processed_products)
                    self.db.commit()
                self._finish_incremental_filter_recalculation(
                    total_products=total_products,
                    processed_products=processed_products,
                    changed_weight_ids=changed_weight_ids,
                )
                return processed_products

            total_products = max(0, int(state.rebuild_total_products or 0))
            last_product_id = 0
            while True:
                product_ids = self.products.list_active_product_ids_after(
                    last_product_id=last_product_id,
                    limit=safe_batch_size,
                )
                if not product_ids:
                    break
                inputs = self._load_product_inputs(product_ids)
                affected_inputs = [
                    product
                    for product in inputs
                    if (
                        product.product_id in current_assigned_ids
                        or product.product_id in manual_ids
                        or any(
                            filter_spec_matches_product(product, spec)
                            for spec in dirty_keyword_specs
                        )
                    )
                ]
                if affected_inputs:
                    changed_weight_ids.update(
                        self._apply_inputs_to_applied_revision(
                            revision=applied_revision,
                            product_ids=[int(product.product_id) for product in affected_inputs],
                            inputs=affected_inputs,
                            specs=specs,
                            index=index,
                        )
                    )
                processed_products += len(product_ids)
                last_product_id = int(product_ids[-1])
                state = self.assignments.get_or_create_runtime_state(for_update=True)
                state.rebuild_processed_products = min(max(0, total_products), processed_products)
                self.db.commit()

            self._finish_incremental_filter_recalculation(
                total_products=total_products,
                processed_products=processed_products,
                changed_weight_ids=changed_weight_ids,
            )
            return processed_products
        except Exception as exc:
            LOGGER.exception("Filter assignment incremental recalculation failed: %s", exc)
            self.db.rollback()
            state = self.assignments.get_or_create_runtime_state(for_update=True)
            state.rebuild_started_at = None
            state.rebuild_processed_products = 0
            state.last_error = str(exc)[:2048]
            existing_slugs = self._normalize_slugs(state.pending_filter_slugs)
            state.pending_filter_slugs = sorted(set(existing_slugs) | set(dirty_slugs))
            self.db.commit()
            raise

    def rebuild_pending_revision(self, *, batch_size: int) -> int:
        state = self.assignments.get_or_create_runtime_state(for_update=True)
        target_revision = int(state.target_revision or 0)
        applied_revision = int(state.applied_revision or 0)
        if target_revision <= applied_revision:
            self.db.rollback()
            return 0
        if state.rebuild_started_at is not None:
            self.db.rollback()
            return 0

        pending_before_rebuild = self._normalize_slugs(state.pending_filter_slugs)
        state.rebuild_started_at = self._utcnow()
        if int(state.rebuild_total_products or 0) <= 0:
            state.rebuild_total_products = self.products.count_active_products()
        state.rebuild_processed_products = 0
        state.pending_filter_slugs = []
        state.last_error = None
        self.db.commit()

        safe_batch_size = max(1, int(batch_size))
        changed_weight_ids: set[int] = set()
        processed_products = 0
        try:
            self.assignments.delete_revision(target_revision)
            self.db.commit()

            specs = self._enabled_filter_specs()
            index = FilterSpecIndex.from_specs(specs)
            last_product_id = 0
            while True:
                product_ids = self.products.list_active_product_ids_after(
                    last_product_id=last_product_id,
                    limit=safe_batch_size,
                )
                if not product_ids:
                    break
                inputs = self._load_product_inputs(product_ids)
                old_slugs = (
                    self.assignments.get_filter_slugs_by_product_ids(
                        revision=applied_revision,
                        product_ids=product_ids,
                    )
                    if applied_revision > 0
                    else {}
                )
                rows, new_slugs = self._build_assignment_rows(
                    inputs=inputs,
                    index=index,
                    revision=target_revision,
                )
                self.assignments.insert_assignments(rows)
                for product in inputs:
                    product_id = int(product.product_id)
                    if old_slugs.get(product_id) != new_slugs.get(product_id):
                        changed_weight_ids.add(product_id)
                processed_products += len(product_ids)
                last_product_id = int(product_ids[-1])
                state = self.assignments.get_or_create_runtime_state(for_update=True)
                state.rebuild_processed_products = min(
                    max(0, int(state.rebuild_total_products or 0)),
                    processed_products,
                )
                self.db.commit()

            state = self.assignments.get_or_create_runtime_state(for_update=True)
            if int(state.target_revision or 0) != target_revision:
                self.assignments.delete_revision(target_revision)
                state.rebuild_started_at = None
                state.rebuild_processed_products = 0
                self.db.commit()
                return 0
            state.applied_revision = target_revision
            state.rebuild_processed_products = max(0, int(state.rebuild_total_products or 0))
            state.rebuild_completed_at = self._utcnow()
            state.rebuild_started_at = None
            state.last_error = None
            self.assignments.delete_other_revisions(keep_revision=target_revision)
            self.db.commit()
            self._enqueue_weight_recalc_for_product_ids(changed_weight_ids)
            return target_revision
        except Exception as exc:
            LOGGER.exception("Filter assignment rebuild failed: %s", exc)
            self.db.rollback()
            state = self.assignments.get_or_create_runtime_state(for_update=True)
            state.rebuild_started_at = None
            state.rebuild_processed_products = 0
            state.last_error = str(exc)[:2048]
            existing_slugs = self._normalize_slugs(state.pending_filter_slugs)
            state.pending_filter_slugs = sorted(set(existing_slugs) | set(pending_before_rebuild))
            self.db.commit()
            raise
