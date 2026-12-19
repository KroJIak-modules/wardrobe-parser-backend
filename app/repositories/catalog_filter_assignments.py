from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import FilterAssignmentRuntimeState, ProductFilterAssignment


class CatalogFilterAssignmentRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get_runtime_state(self, *, for_update: bool = False) -> FilterAssignmentRuntimeState | None:
        query = self.session.query(FilterAssignmentRuntimeState).filter(FilterAssignmentRuntimeState.id == 1)
        if for_update:
            query = query.with_for_update()
        return query.one_or_none()

    def get_or_create_runtime_state(self, *, for_update: bool = False) -> FilterAssignmentRuntimeState:
        state = self.get_runtime_state(for_update=for_update)
        if state is not None:
            return state
        state = FilterAssignmentRuntimeState(id=1)
        self.session.add(state)
        self.session.flush()
        if for_update:
            return self.get_runtime_state(for_update=True) or state
        return state

    def delete_revision(self, revision: int) -> None:
        (
            self.session.query(ProductFilterAssignment)
            .filter(ProductFilterAssignment.revision == int(revision))
            .delete(synchronize_session=False)
        )

    def delete_revision_for_product_ids(self, *, revision: int, product_ids: list[int]) -> None:
        if not product_ids:
            return
        (
            self.session.query(ProductFilterAssignment)
            .filter(ProductFilterAssignment.revision == int(revision))
            .filter(ProductFilterAssignment.product_id.in_(product_ids))
            .delete(synchronize_session=False)
        )

    def delete_other_revisions(self, *, keep_revision: int) -> None:
        (
            self.session.query(ProductFilterAssignment)
            .filter(ProductFilterAssignment.revision != int(keep_revision))
            .delete(synchronize_session=False)
        )

    def insert_assignments(self, rows: list[dict]) -> None:
        if rows:
            self.session.bulk_insert_mappings(ProductFilterAssignment, rows)

    def get_filter_slugs_by_product_ids(self, *, revision: int, product_ids: list[int]) -> dict[int, str]:
        normalized_ids = sorted({int(product_id) for product_id in product_ids if int(product_id) > 0})
        if revision <= 0 or not normalized_ids:
            return {}
        rows = (
            self.session.query(
                ProductFilterAssignment.product_id,
                ProductFilterAssignment.filter_slug,
            )
            .filter(ProductFilterAssignment.revision == int(revision))
            .filter(ProductFilterAssignment.product_id.in_(normalized_ids))
            .all()
        )
        return {
            int(product_id): str(filter_slug)
            for product_id, filter_slug in rows
            if str(filter_slug or "").strip()
        }

    def list_product_ids_by_filter_slugs(self, *, revision: int, filter_slugs: list[str]) -> list[int]:
        normalized = sorted({str(slug or "").strip() for slug in filter_slugs if str(slug or "").strip()})
        if not normalized:
            return []
        return [
            int(product_id)
            for product_id, in (
                self.session.query(ProductFilterAssignment.product_id)
                .filter(ProductFilterAssignment.revision == int(revision))
                .filter(ProductFilterAssignment.filter_slug.in_(normalized))
                .distinct()
                .order_by(ProductFilterAssignment.product_id.asc())
                .all()
            )
        ]
