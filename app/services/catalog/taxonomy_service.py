"""Service for the new catalog taxonomy state."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.models import (
    CustomCatalog,
    CustomCatalogProduct,
    Filter,
    FilterLocalCategoryKeyword,
    FilterManualProduct,
    FilterNode,
    FilterTitleKeyword,
    ShowcaseCategory,
    ShowcaseCategoryAttachment,
    ShowcaseCategoryAttachmentHiddenNode,
)
from app.repositories.catalog_taxonomy import CatalogTaxonomyRepository, SHOWCASE_CATEGORY_ORDER
from app.schemas.taxonomy import (
    TaxonomyCustomCatalog,
    TaxonomyCustomCatalogWrite,
    TaxonomyFilterNode,
    TaxonomyFilterWriteNode,
    TaxonomyShowcaseAttachment,
    TaxonomyShowcaseAttachmentWrite,
    TaxonomyShowcaseCategory,
    TaxonomyShowcaseCategoryWrite,
    TaxonomyState,
    TaxonomyWriteState,
)
from app.services.catalog.filter_assignment_service import ProductFilterAssignmentService
from app.services.catalog.showcase_state_cache import state_cache


@dataclass(frozen=True, slots=True)
class _LeafFilterSnapshot:
    is_enabled: bool
    restrict_by_gender: bool
    local_keywords: tuple[str, ...]
    title_keywords: tuple[str, ...]
    manual_product_ids: tuple[int, ...]
    allowed_genders: tuple[str, ...]

    @property
    def active(self) -> bool:
        return bool(
            self.is_enabled
            and (self.local_keywords or self.title_keywords or self.manual_product_ids)
        )

    @property
    def has_keywords(self) -> bool:
        return bool(self.local_keywords or self.title_keywords)

    @property
    def match_signature(self) -> tuple:
        return (
            self.is_enabled,
            self.restrict_by_gender,
            self.local_keywords,
            self.title_keywords,
            self.allowed_genders if self.restrict_by_gender else (),
        )


@dataclass(frozen=True, slots=True)
class _FilterAssignmentUpdatePlan:
    filter_slugs: tuple[str, ...] = ()
    manual_product_ids: tuple[int, ...] = ()


class TaxonomyService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.repo = CatalogTaxonomyRepository(db)

    @classmethod
    def _slugify(cls, raw: str) -> str:
        translit = str.maketrans(
            {
                "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
                "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
                "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts",
                "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
            }
        )
        value = str(raw or "").strip().lower().translate(translit)
        value = re.sub(r"[^a-z0-9]+", "-", value).strip("-")
        return value[:255]

    @staticmethod
    def _clean_text_list(values: list[str]) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for raw_value in values:
            value = str(raw_value or "").strip()
            if not value or value in seen:
                continue
            seen.add(value)
            result.append(value)
        return result

    @staticmethod
    def _clean_int_list(values: list[int]) -> list[int]:
        result: list[int] = []
        seen: set[int] = set()
        for raw_value in values:
            value = int(raw_value)
            if value <= 0 or value in seen:
                continue
            seen.add(value)
            result.append(value)
        return result

    @staticmethod
    def _clean_optional_slug(value: object | None) -> str | None:
        normalized = str(value or "").strip()
        return normalized or None

    @staticmethod
    def _is_showcase_attachment_allowed(code: object, attachment_kind: object) -> bool:
        normalized_code = str(code or "").strip()
        normalized_kind = str(attachment_kind or "").strip()
        if normalized_code == "new":
            return normalized_kind == "custom_catalog"
        if normalized_code in {"men", "women"}:
            return normalized_kind == "filter"
        return False

    @classmethod
    def _sanitize_showcase_attachments(
        cls,
        code: object,
        attachments: list[TaxonomyShowcaseAttachment],
    ) -> list[TaxonomyShowcaseAttachment]:
        return [
            attachment
            for attachment in attachments
            if cls._is_showcase_attachment_allowed(code, attachment.kind)
        ]

    @staticmethod
    def _sort_showcase_categories(categories: list[TaxonomyShowcaseCategory]) -> list[TaxonomyShowcaseCategory]:
        order_index = {code: index for index, code in enumerate(SHOWCASE_CATEGORY_ORDER)}
        return sorted(
            categories,
            key=lambda category: (
                order_index.get(str(category.code or "").strip(), len(order_index)),
                str(category.code or "").strip(),
            ),
        )

    def _serialize_filter_tree(self) -> list[TaxonomyFilterNode]:
        filters = self.repo.list_filters()
        nodes = self.repo.list_filter_nodes()
        filters_by_id = {int(item.id): item for item in filters}
        node_by_filter_id = {int(item.filter_id): item for item in nodes}
        group_members_by_code: dict[str, list[str]] = {}
        for entity in filters:
            group_code = str(entity.mobile_menu_group_code or "").strip()
            slug = str(entity.slug or "").strip()
            if not group_code or not slug:
                continue
            group_members_by_code.setdefault(group_code, []).append(slug)
        mobile_pair_slug_by_slug: dict[str, str] = {}
        for slugs in group_members_by_code.values():
            unique_slugs = sorted({slug for slug in slugs if slug})
            if len(unique_slugs) != 2:
                continue
            left_slug, right_slug = unique_slugs
            mobile_pair_slug_by_slug[left_slug] = right_slug
            mobile_pair_slug_by_slug[right_slug] = left_slug
        children_by_parent: dict[int | None, list[FilterNode]] = {}
        for node in nodes:
            parent_id = int(node.parent_node_id) if node.parent_node_id is not None else None
            children_by_parent.setdefault(parent_id, []).append(node)
        for bucket in children_by_parent.values():
            bucket.sort(key=lambda item: (int(item.position), int(item.id)))

        def build(node: FilterNode) -> TaxonomyFilterNode:
            entity = filters_by_id[int(node.filter_id)]
            return TaxonomyFilterNode(
                slug=str(entity.slug),
                title=str(entity.title),
                display_title=(str(entity.display_title) if entity.display_title else None),
                mobile_pair_slug=mobile_pair_slug_by_slug.get(str(entity.slug)),
                default_weight_rule_id=(int(entity.default_weight_rule_id) if entity.default_weight_rule_id is not None else None),
                node_kind=str(entity.node_kind),
                is_enabled=bool(entity.is_enabled),
                restrict_by_gender=bool(getattr(entity, "restrict_by_gender", True)),
                local_category_keywords=[str(item.keyword) for item in sorted(entity.local_category_keywords, key=lambda value: int(value.id))],
                title_keywords=[str(item.keyword) for item in sorted(entity.title_keywords, key=lambda value: int(value.id))],
                manual_product_ids=[int(item.product_id) for item in sorted(entity.manual_products, key=lambda value: int(value.product_id))],
                children=[build(child) for child in children_by_parent.get(int(node.id), [])],
            )

        root_nodes = children_by_parent.get(None, [])
        orphan_roots = [
            node_by_filter_id[filter_id]
            for filter_id in sorted(node_by_filter_id.keys())
            if node_by_filter_id[filter_id].parent_node_id is None and node_by_filter_id[filter_id] not in root_nodes
        ]
        return [build(node) for node in [*root_nodes, *orphan_roots]]

    def get_state(self) -> TaxonomyState:
        nodes = self.repo.list_filter_nodes()
        filters = self.repo.list_filters()
        filter_slug_by_node_id = {
            int(node.id): str(next(item.slug for item in filters if int(item.id) == int(node.filter_id)))
            for node in nodes
        }
        showcase_categories: list[TaxonomyShowcaseCategory] = []
        for category in self.repo.list_showcase_categories():
            attachments: list[TaxonomyShowcaseAttachment] = []
            for attachment in sorted(category.attachments, key=lambda item: (int(item.position), int(item.id))):
                if not self._is_showcase_attachment_allowed(category.code, attachment.attachment_kind):
                    continue
                attachments.append(
                    TaxonomyShowcaseAttachment(
                        kind=str(attachment.attachment_kind),
                        filter_slug=(str(attachment.filter.slug) if attachment.filter is not None else None),
                        custom_catalog_slug=(str(attachment.custom_catalog.slug) if attachment.custom_catalog is not None else None),
                        hidden_filter_slugs=[
                            filter_slug_by_node_id[int(hidden.filter_node_id)]
                            for hidden in sorted(attachment.hidden_nodes, key=lambda item: int(item.filter_node_id))
                            if int(hidden.filter_node_id) in filter_slug_by_node_id
                        ],
                    )
                )
            showcase_categories.append(
                TaxonomyShowcaseCategory(
                    code=str(category.code),
                    title=str(category.title),
                    attachments=attachments,
                )
            )

        custom_catalogs = [
            TaxonomyCustomCatalog(
                slug=str(catalog.slug),
                title=str(catalog.title),
                description=(str(catalog.description) if catalog.description else None),
                is_enabled=bool(catalog.is_enabled),
                product_ids=[int(item.product_id) for item in sorted(catalog.products, key=lambda value: int(value.product_id))],
            )
            for catalog in self.repo.list_custom_catalogs()
        ]

        return TaxonomyState(
            filters=self._serialize_filter_tree(),
            custom_catalogs=custom_catalogs,
            showcase_categories=self._sort_showcase_categories(showcase_categories),
        )

    def _prepare_payload(
        self,
        payload: TaxonomyState,
    ) -> tuple[TaxonomyState, dict[str, str | None], dict[str, str | None]]:
        filter_slug_aliases: dict[str, str] = {}
        catalog_slug_aliases: dict[str, str] = {}
        filter_old_slug_by_new_slug: dict[str, str | None] = {}
        catalog_old_slug_by_new_slug: dict[str, str | None] = {}
        used_filter_slugs: set[str] = set()
        used_catalog_slugs: set[str] = set()

        def next_unique_slug(base: str, used: set[str]) -> str:
            candidate = base or "item"
            if candidate not in used:
                used.add(candidate)
                return candidate
            index = 2
            while f"{candidate}-{index}" in used:
                index += 1
            final = f"{candidate}-{index}"
            used.add(final)
            return final

        def rewrite_nodes(nodes: list[TaxonomyFilterNode]) -> list[TaxonomyFilterNode]:
            out: list[TaxonomyFilterNode] = []
            for node in nodes:
                old_slug = self._clean_optional_slug(node.slug)
                slug_seed = self._slugify(node.title)
                new_slug = next_unique_slug(slug_seed, used_filter_slugs)
                if old_slug:
                    filter_slug_aliases[old_slug] = new_slug
                filter_slug_aliases[new_slug] = new_slug
                filter_old_slug_by_new_slug[new_slug] = old_slug
                children = rewrite_nodes(node.children)
                is_multifilter = bool(children)
                out.append(
                    TaxonomyFilterNode(
                        slug=new_slug,
                        title=node.title,
                        display_title=node.display_title,
                        mobile_pair_slug=self._clean_optional_slug(node.mobile_pair_slug) if is_multifilter else None,
                        default_weight_rule_id=(int(node.default_weight_rule_id) if node.default_weight_rule_id is not None else None),
                        node_kind="multifilter" if is_multifilter else "filter",
                        is_enabled=node.is_enabled,
                        restrict_by_gender=node.restrict_by_gender,
                        local_category_keywords=[] if is_multifilter else node.local_category_keywords,
                        title_keywords=[] if is_multifilter else node.title_keywords,
                        manual_product_ids=[] if is_multifilter else node.manual_product_ids,
                        children=children,
                    )
                )
            return out

        def rewrite_mobile_pairs(nodes: list[TaxonomyFilterNode]) -> list[TaxonomyFilterNode]:
            return [
                TaxonomyFilterNode(
                    slug=node.slug,
                    title=node.title,
                    display_title=node.display_title,
                    mobile_pair_slug=(
                        filter_slug_aliases.get(
                            self._clean_optional_slug(node.mobile_pair_slug) or "",
                            self._clean_optional_slug(node.mobile_pair_slug) or "",
                        )
                        if self._clean_optional_slug(node.mobile_pair_slug)
                        else None
                    ),
                    default_weight_rule_id=(int(node.default_weight_rule_id) if node.default_weight_rule_id is not None else None),
                    node_kind=node.node_kind,
                    is_enabled=node.is_enabled,
                    restrict_by_gender=node.restrict_by_gender,
                    local_category_keywords=node.local_category_keywords,
                    title_keywords=node.title_keywords,
                    manual_product_ids=node.manual_product_ids,
                    children=rewrite_mobile_pairs(node.children),
                )
                for node in nodes
            ]

        prepared_filters = rewrite_mobile_pairs(rewrite_nodes(payload.filters))
        prepared_catalogs: list[TaxonomyCustomCatalog] = []
        for catalog in payload.custom_catalogs:
            old_slug = self._clean_optional_slug(catalog.slug)
            slug_seed = old_slug or self._slugify(catalog.title)
            new_slug = next_unique_slug(slug_seed, used_catalog_slugs)
            if old_slug:
                catalog_slug_aliases[old_slug] = new_slug
            catalog_slug_aliases[new_slug] = new_slug
            catalog_old_slug_by_new_slug[new_slug] = old_slug
            prepared_catalogs.append(
                TaxonomyCustomCatalog(
                    slug=new_slug,
                    title=catalog.title,
                    description=catalog.description,
                    is_enabled=catalog.is_enabled,
                    product_ids=catalog.product_ids,
                )
            )

        prepared_showcase: list[TaxonomyShowcaseCategory] = []
        for showcase_category in payload.showcase_categories:
            attachments = [
                TaxonomyShowcaseAttachment(
                    kind=attachment.kind,
                    filter_slug=filter_slug_aliases.get(str(attachment.filter_slug or "").strip()) if attachment.filter_slug else None,
                    custom_catalog_slug=catalog_slug_aliases.get(str(attachment.custom_catalog_slug or "").strip()) if attachment.custom_catalog_slug else None,
                    hidden_filter_slugs=[
                        filter_slug_aliases.get(str(hidden_slug).strip(), str(hidden_slug).strip())
                        for hidden_slug in attachment.hidden_filter_slugs
                    ],
                )
                for attachment in showcase_category.attachments
            ]
            prepared_showcase.append(
                TaxonomyShowcaseCategory(
                    code=showcase_category.code,
                    title=showcase_category.title,
                    attachments=self._sanitize_showcase_attachments(showcase_category.code, attachments),
                )
            )
        return (
            TaxonomyState(
                filters=prepared_filters,
                custom_catalogs=prepared_catalogs,
                showcase_categories=self._sort_showcase_categories(prepared_showcase),
            ),
            filter_old_slug_by_new_slug,
            catalog_old_slug_by_new_slug,
        )

    def _coerce_write_payload(self, payload: TaxonomyWriteState) -> TaxonomyState:
        def rewrite_nodes(nodes: list[TaxonomyFilterWriteNode]) -> list[TaxonomyFilterNode]:
            return [
                TaxonomyFilterNode(
                    slug=(str(node.ref_slug).strip() or None),
                    title=node.title,
                    display_title=node.display_title,
                    mobile_pair_slug=self._clean_optional_slug(node.mobile_pair_slug),
                    default_weight_rule_id=(int(node.default_weight_rule_id) if node.default_weight_rule_id is not None else None),
                    node_kind=node.node_kind,
                    is_enabled=node.is_enabled,
                    restrict_by_gender=node.restrict_by_gender,
                    local_category_keywords=node.local_category_keywords,
                    title_keywords=node.title_keywords,
                    manual_product_ids=node.manual_product_ids,
                    children=rewrite_nodes(node.children),
                )
                for node in nodes
            ]

        return TaxonomyState(
            filters=rewrite_nodes(payload.filters),
            custom_catalogs=[
                TaxonomyCustomCatalog(
                    slug=(str(catalog.ref_slug).strip() or None),
                    title=catalog.title,
                    description=catalog.description,
                    is_enabled=catalog.is_enabled,
                    product_ids=catalog.product_ids,
                )
                for catalog in payload.custom_catalogs
            ],
            showcase_categories=[
                TaxonomyShowcaseCategory(
                    code=category.code,
                    title=category.title,
                    attachments=self._sanitize_showcase_attachments(category.code, [
                        TaxonomyShowcaseAttachment(
                            kind=attachment.kind,
                            filter_slug=attachment.filter_slug,
                            custom_catalog_slug=attachment.custom_catalog_slug,
                            hidden_filter_slugs=attachment.hidden_filter_slugs,
                        )
                        for attachment in category.attachments
                    ]),
                )
                for category in payload.showcase_categories
            ],
        )

    @staticmethod
    def _build_mobile_menu_group_code(left_slug: str, right_slug: str) -> str:
        pair_key = "::".join(sorted([left_slug, right_slug]))
        return f"pair-{hashlib.sha1(pair_key.encode('utf-8')).hexdigest()[:16]}"

    def _validate_state(self, payload: TaxonomyState) -> tuple[dict[str, TaxonomyFilterNode], dict[str, TaxonomyCustomCatalog], dict[str, str]]:
        filters_by_slug: dict[str, TaxonomyFilterNode] = {}
        filter_child_parent_by_slug: dict[str, str | None] = {}
        filter_branch_slugs_by_slug: dict[str, set[str]] = {}

        def walk(nodes: list[TaxonomyFilterNode], parent_slug: str | None = None) -> None:
            for node in nodes:
                slug = str(node.slug).strip()
                if slug in filters_by_slug:
                    raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Duplicate filter slug: {slug}")
                if str(node.node_kind).strip() == "filter" and node.children:
                    raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Filter node cannot have children: {slug}")
                filters_by_slug[slug] = node
                filter_child_parent_by_slug[slug] = parent_slug
                walk(node.children, slug)

        walk(payload.filters)

        def collect_branch_slugs(node: TaxonomyFilterNode) -> set[str]:
            branch = {str(node.slug).strip()}
            for child in node.children:
                branch.update(collect_branch_slugs(child))
            filter_branch_slugs_by_slug[str(node.slug).strip()] = branch
            return branch

        for root in payload.filters:
            collect_branch_slugs(root)

        mobile_group_code_by_slug: dict[str, str] = {}
        for slug, node in filters_by_slug.items():
            mobile_pair_slug = str(node.mobile_pair_slug or "").strip()
            if not mobile_pair_slug:
                continue
            if filter_child_parent_by_slug.get(slug) is not None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Only root multifilters can be grouped in mobile menu: {slug}",
                )
            if str(node.node_kind).strip() != "multifilter":
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Only multifilters can be grouped in mobile menu: {slug}",
                )
            if mobile_pair_slug == slug:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Mobile menu pair cannot reference itself: {slug}",
                )
            target = filters_by_slug.get(mobile_pair_slug)
            if target is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Unknown mobile menu pair slug: {mobile_pair_slug}",
                )
            if filter_child_parent_by_slug.get(mobile_pair_slug) is not None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Mobile menu pair must point to another root multifilter: {mobile_pair_slug}",
                )
            if str(target.node_kind).strip() != "multifilter":
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Mobile menu pair must point to multifilter: {mobile_pair_slug}",
                )
            target_pair_slug = str(target.mobile_pair_slug or "").strip()
            if target_pair_slug != slug:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Mobile menu pair must be mutual between {slug} and {mobile_pair_slug}",
                )
            group_code = self._build_mobile_menu_group_code(slug, mobile_pair_slug)
            mobile_group_code_by_slug[slug] = group_code
            mobile_group_code_by_slug[mobile_pair_slug] = group_code

        catalogs_by_slug: dict[str, TaxonomyCustomCatalog] = {}
        for catalog in payload.custom_catalogs:
            slug = str(catalog.slug).strip()
            if slug in catalogs_by_slug:
                raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Duplicate custom catalog slug: {slug}")
            catalogs_by_slug[slug] = catalog

        allowed_showcase_codes = {
            str(category.code).strip()
            for category in self.repo.list_showcase_categories()
            if str(category.code or "").strip()
        }
        category_codes: set[str] = set()
        for showcase_category in payload.showcase_categories:
            code = str(showcase_category.code).strip()
            if code in category_codes:
                raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Duplicate showcase category code: {code}")
            if code not in allowed_showcase_codes:
                raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Unknown showcase category code: {code}")
            category_codes.add(code)
            for attachment in showcase_category.attachments:
                if attachment.kind == "filter":
                    if not attachment.filter_slug or attachment.custom_catalog_slug:
                        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Invalid filter attachment in showcase category: {code}")
                    if attachment.filter_slug not in filters_by_slug:
                        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Unknown filter slug in attachment: {attachment.filter_slug}")
                else:
                    if not attachment.custom_catalog_slug or attachment.filter_slug:
                        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Invalid custom catalog attachment in showcase category: {code}")
                    if attachment.custom_catalog_slug not in catalogs_by_slug:
                        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Unknown custom catalog slug in attachment: {attachment.custom_catalog_slug}")
                    if self._clean_text_list(attachment.hidden_filter_slugs):
                        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Custom catalog attachment cannot have hidden filter slugs: {code}")
                attachment_filter_slug = attachment.filter_slug if attachment.kind == "filter" else None
                for hidden_slug in self._clean_text_list(attachment.hidden_filter_slugs):
                    if hidden_slug not in filters_by_slug:
                        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Unknown hidden filter slug: {hidden_slug}")
                    if attachment_filter_slug is not None and hidden_slug not in filter_branch_slugs_by_slug.get(attachment_filter_slug, set()):
                        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Hidden filter slug must belong to the same filter branch: {hidden_slug}")

        product_ids: set[int] = set()
        for node in filters_by_slug.values():
            product_ids.update(self._clean_int_list(node.manual_product_ids))
        for catalog in catalogs_by_slug.values():
            product_ids.update(self._clean_int_list(catalog.product_ids))
        existing_product_ids = self.repo.get_existing_product_ids(product_ids)
        missing_product_ids = sorted(product_ids - existing_product_ids)
        if missing_product_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Unknown or inactive product ids: {', '.join(str(item) for item in missing_product_ids)}",
            )

        return filters_by_slug, catalogs_by_slug, mobile_group_code_by_slug

    @staticmethod
    def _leaf_rule_signatures_by_slug(state: TaxonomyState) -> dict[str, tuple]:
        result: dict[str, tuple] = {}

        def walk(nodes: list[TaxonomyFilterNode]) -> None:
            for node in nodes:
                slug = str(node.slug or "").strip()
                if not slug:
                    continue
                if not node.children:
                    result[slug] = (
                        bool(node.is_enabled),
                        bool(node.restrict_by_gender),
                        tuple(sorted(TaxonomyService._clean_text_list(node.local_category_keywords))),
                        tuple(sorted(TaxonomyService._clean_text_list(node.title_keywords))),
                        tuple(sorted(TaxonomyService._clean_int_list(node.manual_product_ids))),
                    )
                    continue
                walk(node.children)

        walk(list(state.filters))
        return result

    @staticmethod
    def _allowed_genders_by_leaf_slug(state: TaxonomyState) -> dict[str, tuple[str, ...]]:
        roots_by_slug = {
            str(node.slug or "").strip(): node
            for node in state.filters
            if str(node.slug or "").strip()
        }

        def collect_visible_leaf_slugs(
            *,
            node: TaxonomyFilterNode,
            hidden_slugs: set[str],
        ) -> list[str]:
            slug = str(node.slug or "").strip()
            if not slug or slug in hidden_slugs:
                return []
            if not node.children:
                return [slug]
            result: list[str] = []
            for child in node.children:
                result.extend(collect_visible_leaf_slugs(node=child, hidden_slugs=hidden_slugs))
            return result

        allowed_by_slug: dict[str, set[str]] = {}
        for category in state.showcase_categories:
            code = str(category.code or "").strip().lower()
            if code == "men":
                allowed_genders = {"male", "unisex"}
            elif code == "women":
                allowed_genders = {"female"}
            else:
                continue
            for attachment in category.attachments:
                if str(attachment.kind or "").strip() != "filter":
                    continue
                root_slug = str(attachment.filter_slug or "").strip()
                root_node = roots_by_slug.get(root_slug)
                if root_node is None:
                    continue
                hidden_slugs = set(TaxonomyService._clean_text_list(attachment.hidden_filter_slugs))
                for leaf_slug in collect_visible_leaf_slugs(node=root_node, hidden_slugs=hidden_slugs):
                    allowed_by_slug.setdefault(leaf_slug, set()).update(allowed_genders)
        return {
            slug: tuple(sorted(genders))
            for slug, genders in allowed_by_slug.items()
        }

    @classmethod
    def _leaf_filter_snapshots(cls, state: TaxonomyState) -> dict[str, _LeafFilterSnapshot]:
        rules_by_slug = cls._leaf_rule_signatures_by_slug(state)
        allowed_genders_by_slug = cls._allowed_genders_by_leaf_slug(state)
        snapshots: dict[str, _LeafFilterSnapshot] = {}
        for slug, signature in rules_by_slug.items():
            is_enabled, restrict_by_gender, local_keywords, title_keywords, manual_product_ids = signature
            snapshots[slug] = _LeafFilterSnapshot(
                is_enabled=bool(is_enabled),
                restrict_by_gender=bool(restrict_by_gender),
                local_keywords=tuple(local_keywords),
                title_keywords=tuple(title_keywords),
                manual_product_ids=tuple(manual_product_ids),
                allowed_genders=tuple(allowed_genders_by_slug.get(slug, ())),
            )
        return snapshots

    @classmethod
    def _build_filter_assignment_update_plan(
        cls,
        *,
        current_state: TaxonomyState,
        next_state: TaxonomyState,
    ) -> _FilterAssignmentUpdatePlan:
        current_snapshots = cls._leaf_filter_snapshots(current_state)
        next_snapshots = cls._leaf_filter_snapshots(next_state)
        dirty_filter_slugs: set[str] = set()
        immediate_manual_product_ids: set[int] = set()

        for slug in sorted(set(current_snapshots) | set(next_snapshots)):
            current = current_snapshots.get(slug)
            nxt = next_snapshots.get(slug)
            current_manual = set(current.manual_product_ids) if current is not None else set()
            next_manual = set(nxt.manual_product_ids) if nxt is not None else set()
            if current_manual != next_manual:
                immediate_manual_product_ids.update(current_manual)
                immediate_manual_product_ids.update(next_manual)

            current_active = bool(current is not None and current.active)
            next_active = bool(nxt is not None and nxt.active)
            if current is None:
                if nxt is not None and next_active and nxt.has_keywords:
                    dirty_filter_slugs.add(slug)
                continue
            if nxt is None:
                if current_active:
                    dirty_filter_slugs.add(slug)
                continue
            if current.match_signature != nxt.match_signature and (current_active or next_active):
                dirty_filter_slugs.add(slug)

        return _FilterAssignmentUpdatePlan(
            filter_slugs=tuple(sorted(dirty_filter_slugs)),
            manual_product_ids=tuple(sorted(immediate_manual_product_ids)),
        )

    def _schedule_filter_assignment_update(self, plan: _FilterAssignmentUpdatePlan) -> None:
        assignments = ProductFilterAssignmentService(self.db)
        runtime_state = assignments.get_runtime_state(for_update=False)
        applied_revision = int(getattr(runtime_state, "applied_revision", 0) or 0)
        if applied_revision <= 0:
            if plan.filter_slugs:
                assignments.schedule_filter_slugs(plan.filter_slugs)
            elif plan.manual_product_ids:
                assignments.request_full_rebuild()
            if plan.manual_product_ids and assignments.is_full_rebuild_running():
                assignments.enqueue_product_ids_after_commit(plan.manual_product_ids)
            return

        if plan.manual_product_ids:
            assignments.refresh_current_revision_product_ids(plan.manual_product_ids, commit=False)
            if assignments.is_full_rebuild_running():
                # Текущая ревизия обновится сразу для админки, а после
                # завершения полного пересчёта товар нужно обновить ещё раз.
                assignments.enqueue_product_ids_after_commit(plan.manual_product_ids)
        if plan.filter_slugs:
            assignments.schedule_filter_slugs(plan.filter_slugs)

    def replace_state(self, payload: TaxonomyState, *, commit: bool = True) -> TaxonomyState:
        """Replace editable taxonomy state within the caller's transaction."""
        current_state = self.get_state()
        prepared, filter_old_slug_by_new_slug, catalog_old_slug_by_new_slug = self._prepare_payload(payload)
        filter_assignment_update_plan = self._build_filter_assignment_update_plan(
            current_state=current_state,
            next_state=prepared,
        )
        filters_by_slug, catalogs_by_slug, mobile_group_code_by_slug = self._validate_state(prepared)
        try:
            current_default_weight_rule_id_by_slug = {
                str(item.slug): (int(item.default_weight_rule_id) if item.default_weight_rule_id is not None else None)
                for item in self.repo.list_filters()
                if str(item.slug or "").strip()
            }
            existing_filters = self.repo.list_filters()
            existing_filter_by_slug = {str(item.slug): item for item in existing_filters}
            existing_nodes_by_filter_id = {
                int(node.filter_id): node
                for node in self.repo.list_filter_nodes()
            }
            existing_catalogs = self.repo.list_custom_catalogs()
            existing_catalog_by_slug = {str(item.slug): item for item in existing_catalogs}
            seeded_categories = {
                str(category.code): category
                for category in self.repo.list_showcase_categories()
            }
            for showcase_category in prepared.showcase_categories:
                if str(showcase_category.code).strip() not in seeded_categories:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=f"Unknown showcase category code: {showcase_category.code}",
                    )

            filter_entries: list[tuple[str, str | None, int, TaxonomyFilterNode, Filter | None]] = []

            def collect_filter_entries(nodes: list[TaxonomyFilterNode], parent_slug: str | None) -> None:
                for position, node in enumerate(nodes, start=1):
                    slug = str(node.slug).strip()
                    old_slug = filter_old_slug_by_new_slug.get(slug)
                    entity = existing_filter_by_slug.get(old_slug) if old_slug else None
                    if entity is None:
                        # Фронтенд мог не успеть получить новый slug/id только
                        # что созданного фильтра — сохраняем сущность по slug.
                        entity = existing_filter_by_slug.get(slug)
                    filter_entries.append((slug, parent_slug, position, node, entity))
                    collect_filter_entries(node.children, slug)

            collect_filter_entries(prepared.filters, None)
            matched_filter_ids = {
                int(entity.id)
                for *_, entity in filter_entries
                if entity is not None
            }

            catalog_entries: list[tuple[str, TaxonomyCustomCatalog, CustomCatalog | None]] = []
            for catalog in prepared.custom_catalogs:
                slug = str(catalog.slug).strip()
                old_slug = catalog_old_slug_by_new_slug.get(slug)
                entity = existing_catalog_by_slug.get(old_slug) if old_slug else None
                if entity is None:
                    entity = existing_catalog_by_slug.get(slug)
                catalog_entries.append((slug, catalog, entity))
            matched_catalog_ids = {
                int(entity.id)
                for *_, entity in catalog_entries
                if entity is not None
            }

            # Связи витрины пересобираем целиком: их немного, а скрытые узлы
            # ссылаются на узлы фильтров, которые теперь сохраняют свои id.
            self.db.query(ShowcaseCategoryAttachmentHiddenNode).delete(synchronize_session=False)
            self.db.query(ShowcaseCategoryAttachment).delete(synchronize_session=False)
            self.db.flush()

            # Сначала отвязываем сохраняемые узлы, чтобы удаление старых
            # фильтров и перестановка позиций не нарушили уникальные ключи.
            for filter_id in matched_filter_ids:
                node_entity = existing_nodes_by_filter_id.get(filter_id)
                if node_entity is not None:
                    node_entity.parent_node_id = None
                    node_entity.position = -int(node_entity.id)
            self.db.flush()

            removed_filter_ids = [
                int(entity.id)
                for entity in existing_filters
                if int(entity.id) not in matched_filter_ids
            ]
            if removed_filter_ids:
                self.db.query(Filter).filter(Filter.id.in_(removed_filter_ids)).delete(synchronize_session=False)
            removed_catalog_ids = [
                int(entity.id)
                for entity in existing_catalogs
                if int(entity.id) not in matched_catalog_ids
            ]
            if removed_catalog_ids:
                self.db.query(CustomCatalog).filter(CustomCatalog.id.in_(removed_catalog_ids)).delete(
                    synchronize_session=False
                )
            self.db.flush()

            reserved_filter_slugs = set(existing_filter_by_slug) | {
                slug for slug, *_ in filter_entries
            }
            for slug, _, _, _, entity in filter_entries:
                if entity is None or str(entity.slug) == slug:
                    continue
                base = f"__tmp_filter_{int(entity.id)}"
                candidate = base
                index = 2
                while candidate in reserved_filter_slugs:
                    candidate = f"{base}_{index}"
                    index += 1
                reserved_filter_slugs.add(candidate)
                entity.slug = candidate
            reserved_catalog_slugs = set(existing_catalog_by_slug) | {
                slug for slug, _, _ in catalog_entries
            }
            for slug, _, entity in catalog_entries:
                if entity is None or str(entity.slug) == slug:
                    continue
                base = f"__tmp_catalog_{int(entity.id)}"
                candidate = base
                index = 2
                while candidate in reserved_catalog_slugs:
                    candidate = f"{base}_{index}"
                    index += 1
                reserved_catalog_slugs.add(candidate)
                entity.slug = candidate
            self.db.flush()

            filter_entity_by_slug: dict[str, Filter] = {}
            filter_node_by_slug: dict[str, FilterNode] = {}

            def sync_keyword_rows(
                existing_rows: list,
                model,
                *,
                filter_id: int,
                desired_values: list[str],
            ) -> None:
                desired = set(desired_values)
                existing_by_value = {str(row.keyword): row for row in existing_rows}
                for value, row in existing_by_value.items():
                    if value not in desired:
                        self.db.delete(row)
                for value in desired_values:
                    if value not in existing_by_value:
                        self.db.add(model(filter_id=filter_id, keyword=value))

            for slug, parent_slug, position, node, entity in filter_entries:
                is_new = entity is None
                if entity is None:
                    entity = Filter(
                        title=str(node.title).strip(),
                        display_title=(str(node.display_title).strip() if node.display_title else None),
                        slug=slug,
                        node_kind=str(node.node_kind).strip() or "filter",
                        mobile_menu_group_code=mobile_group_code_by_slug.get(slug),
                        default_weight_rule_id=(
                            int(node.default_weight_rule_id)
                            if node.default_weight_rule_id is not None
                            else current_default_weight_rule_id_by_slug.get(slug)
                        ),
                        is_enabled=bool(node.is_enabled),
                        restrict_by_gender=bool(node.restrict_by_gender),
                    )
                    self.repo.add(entity)
                    self.repo.flush()
                else:
                    entity.title = str(node.title).strip()
                    entity.display_title = (str(node.display_title).strip() if node.display_title else None)
                    entity.slug = slug
                    entity.node_kind = str(node.node_kind).strip() or "filter"
                    entity.mobile_menu_group_code = mobile_group_code_by_slug.get(slug)
                    if node.default_weight_rule_id is not None:
                        entity.default_weight_rule_id = int(node.default_weight_rule_id)
                    entity.is_enabled = bool(node.is_enabled)
                    entity.restrict_by_gender = bool(node.restrict_by_gender)
                filter_entity_by_slug[slug] = entity

                parent_node = filter_node_by_slug.get(parent_slug) if parent_slug else None
                node_entity = None if is_new else existing_nodes_by_filter_id.get(int(entity.id))
                if node_entity is None:
                    node_entity = FilterNode(
                        filter_id=int(entity.id),
                        parent_node_id=(int(parent_node.id) if parent_node is not None else None),
                        position=position,
                    )
                    self.repo.add(node_entity)
                else:
                    node_entity.parent_node_id = (int(parent_node.id) if parent_node is not None else None)
                    node_entity.position = position
                self.repo.flush()
                filter_node_by_slug[slug] = node_entity

                desired_local_keywords = self._clean_text_list(node.local_category_keywords)
                desired_title_keywords = self._clean_text_list(node.title_keywords)
                desired_manual_ids = self._clean_int_list(node.manual_product_ids)
                if is_new:
                    self.repo.add_all(
                        FilterLocalCategoryKeyword(filter_id=int(entity.id), keyword=keyword)
                        for keyword in desired_local_keywords
                    )
                    self.repo.add_all(
                        FilterTitleKeyword(filter_id=int(entity.id), keyword=keyword)
                        for keyword in desired_title_keywords
                    )
                    self.repo.add_all(
                        FilterManualProduct(filter_id=int(entity.id), product_id=product_id)
                        for product_id in desired_manual_ids
                    )
                else:
                    sync_keyword_rows(
                        list(entity.local_category_keywords),
                        FilterLocalCategoryKeyword,
                        filter_id=int(entity.id),
                        desired_values=desired_local_keywords,
                    )
                    sync_keyword_rows(
                        list(entity.title_keywords),
                        FilterTitleKeyword,
                        filter_id=int(entity.id),
                        desired_values=desired_title_keywords,
                    )
                    desired_manual_set = set(desired_manual_ids)
                    existing_manual_by_id = {
                        int(link.product_id): link
                        for link in entity.manual_products
                    }
                    for product_id, link in existing_manual_by_id.items():
                        if product_id not in desired_manual_set:
                            self.db.delete(link)
                    for product_id in desired_manual_ids:
                        if product_id not in existing_manual_by_id:
                            self.db.add(FilterManualProduct(filter_id=int(entity.id), product_id=product_id))

            custom_catalog_entity_by_slug: dict[str, CustomCatalog] = {}
            for slug, catalog, entity in catalog_entries:
                is_new = entity is None
                if entity is None:
                    entity = CustomCatalog(
                        title=str(catalog.title).strip(),
                        description=(str(catalog.description).strip() if catalog.description else None),
                        slug=slug,
                        is_enabled=bool(catalog.is_enabled),
                    )
                    self.repo.add(entity)
                    self.repo.flush()
                else:
                    entity.title = str(catalog.title).strip()
                    entity.description = (str(catalog.description).strip() if catalog.description else None)
                    entity.slug = slug
                    entity.is_enabled = bool(catalog.is_enabled)
                custom_catalog_entity_by_slug[slug] = entity
                desired_product_ids = self._clean_int_list(catalog.product_ids)
                if is_new:
                    self.repo.add_all(
                        CustomCatalogProduct(catalog_id=int(entity.id), product_id=product_id)
                        for product_id in desired_product_ids
                    )
                else:
                    desired_product_set = set(desired_product_ids)
                    existing_by_product_id = {
                        int(link.product_id): link
                        for link in entity.products
                    }
                    for product_id, link in existing_by_product_id.items():
                        if product_id not in desired_product_set:
                            self.db.delete(link)
                    for product_id in desired_product_ids:
                        if product_id not in existing_by_product_id:
                            self.db.add(CustomCatalogProduct(catalog_id=int(entity.id), product_id=product_id))

            for showcase_category in prepared.showcase_categories:
                category_entity = seeded_categories.get(str(showcase_category.code).strip())
                if category_entity is None:
                    raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Unknown showcase category code: {showcase_category.code}")
                category_entity.title = str(showcase_category.title).strip()
                for position, attachment in enumerate(showcase_category.attachments, start=1):
                    attachment_entity = ShowcaseCategoryAttachment(
                        showcase_category_id=int(category_entity.id),
                        attachment_kind=str(attachment.kind),
                        filter_id=(
                            int(filter_entity_by_slug[str(attachment.filter_slug)].id)
                            if attachment.kind == "filter" and attachment.filter_slug
                            else None
                        ),
                        custom_catalog_id=(
                            int(custom_catalog_entity_by_slug[str(attachment.custom_catalog_slug)].id)
                            if attachment.kind == "custom_catalog" and attachment.custom_catalog_slug
                            else None
                        ),
                        position=position,
                    )
                    self.repo.add(attachment_entity)
                    self.repo.flush()
                    self.repo.add_all(
                        ShowcaseCategoryAttachmentHiddenNode(
                            attachment_id=int(attachment_entity.id),
                            filter_node_id=int(filter_node_by_slug[hidden_slug].id),
                        )
                        for hidden_slug in self._clean_text_list(attachment.hidden_filter_slugs)
                    )

            self.repo.flush()
            # Сбрасываем загруженные коллекции, чтобы сервис назначений увидел
            # актуальные ручные товары и правила в этой же транзакции.
            self.db.expire_all()
            self._schedule_filter_assignment_update(filter_assignment_update_plan)
            # Таксономия изменилась — состояние витрины пересчитать заново.
            state_cache().invalidate()
            if commit:
                self.db.commit()
        except HTTPException:
            if commit:
                self.db.rollback()
            raise
        except Exception:
            if commit:
                self.db.rollback()
            raise
        return self.get_state()

    def replace_state_from_write(self, payload: TaxonomyWriteState) -> TaxonomyState:
        return self.replace_state(self._coerce_write_payload(payload))
