from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy.orm import Session

from app.models import Filter, FilterAssignmentRuntimeState, FilterNode, ProductFilterAssignment


class ProductCategoryGroupService:
    """Раздел товара для сопоставления похожих товаров.

    Товары сравниваются по родителю конечной категории из структуры витрины:
    «Рубашки и поло» и «Футболки и топы» относятся к разделу «Верх», а
    «Шорты» — к «Низ». Сравнение только по конечной категории слишком
    узкое (алгоритм мог ошибиться), а по самой верхней — слишком широкое:
    так в пару попали бы и юбки, и футболки.
    """

    def __init__(self, db: Session) -> None:
        self.db = db
        self._group_by_filter_slug: dict[str, str] | None = None

    def applied_revision(self) -> int:
        state = (
            self.db.query(FilterAssignmentRuntimeState)
            .filter(FilterAssignmentRuntimeState.id == 1)
            .one_or_none()
        )
        return int(getattr(state, "applied_revision", 0) or 0)

    def group_slug_by_filter_slug(self) -> dict[str, str]:
        """Раздел каждой категории: родитель категории, иначе она сама."""
        if self._group_by_filter_slug is not None:
            return self._group_by_filter_slug
        filters = self.db.query(Filter).all()
        nodes = self.db.query(FilterNode).all()
        slug_by_filter_id = {
            int(entity.id): str(entity.slug or "").strip()
            for entity in filters
        }
        node_by_id = {int(node.id): node for node in nodes}
        node_by_filter_id = {int(node.filter_id): node for node in nodes}
        group: dict[str, str] = {}
        for filter_id, slug in slug_by_filter_id.items():
            if not slug:
                continue
            node = node_by_filter_id.get(filter_id)
            parent_filter_id: int | None = None
            if node is not None and node.parent_node_id is not None:
                parent_node = node_by_id.get(int(node.parent_node_id))
                if parent_node is not None and int(parent_node.filter_id) != filter_id:
                    parent_filter_id = int(parent_node.filter_id)
            parent_slug = slug_by_filter_id.get(parent_filter_id) if parent_filter_id is not None else None
            group[slug] = parent_slug or slug
        self._group_by_filter_slug = group
        return group

    def category_info_by_product_ids(
        self,
        product_ids: Iterable[int] | None = None,
    ) -> dict[int, dict[str, str]]:
        """Категория товара и её раздел.

        Раздел — родитель конечной категории: «Рубашки и поло» и «Футболки и
        топы» относятся к разделу «Верх», а «Шорты» — к «Низ».

        Без product_ids отдаёт категории для всех товаров с назначенной
        категорией — так дедубликация читает их одним запросом.
        """
        revision = self.applied_revision()
        if revision <= 0:
            return {}
        query = (
            self.db.query(
                ProductFilterAssignment.product_id,
                ProductFilterAssignment.filter_slug,
                ProductFilterAssignment.filter_label,
            )
            .filter(ProductFilterAssignment.revision == revision)
        )
        if product_ids is not None:
            normalized_ids = sorted({int(product_id) for product_id in product_ids if int(product_id) > 0})
            if not normalized_ids:
                return {}
            query = query.filter(ProductFilterAssignment.product_id.in_(normalized_ids))
        rows = query.all()
        group_by_slug = self.group_slug_by_filter_slug()
        result: dict[int, dict[str, str]] = {}
        for product_id, filter_slug, filter_label in rows:
            slug = str(filter_slug or "").strip()
            if product_id is None or not slug:
                continue
            result[int(product_id)] = {
                "slug": slug,
                "label": str(filter_label or "").strip() or slug,
                "group": group_by_slug.get(slug, slug),
            }
        return result

    def group_slug_by_product_ids(
        self,
        product_ids: Iterable[int] | None = None,
    ) -> dict[int, str]:
        """Раздел товара по действующей категории."""
        return {
            int(product_id): str(info["group"])
            for product_id, info in self.category_info_by_product_ids(product_ids).items()
        }
