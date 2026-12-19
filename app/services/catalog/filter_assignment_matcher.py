"""Pure product-to-filter matching rules."""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.services.settings.weight_rule_matcher import keyword_pattern, normalize_keyword


LOCAL_KEYWORD_SCORE = 1
TITLE_KEYWORD_SCORE = 2


@dataclass(slots=True)
class FilterKeywordSpec:
    text: str
    pattern: re.Pattern[str]

    @classmethod
    def from_raw(cls, raw: object) -> FilterKeywordSpec | None:
        text = normalize_keyword(str(raw or "").strip())
        if not text:
            return None
        return cls(text=text, pattern=keyword_pattern(text))


@dataclass(slots=True)
class FilterSpec:
    id: int
    slug: str
    label: str
    local_keywords: tuple[FilterKeywordSpec, ...]
    title_keywords: tuple[FilterKeywordSpec, ...]
    manual_product_ids: frozenset[int]
    restrict_by_gender: bool
    allowed_genders: frozenset[str] | None

    @property
    def has_keywords(self) -> bool:
        return bool(self.local_keywords or self.title_keywords)


@dataclass(slots=True)
class ProductFilterInput:
    product_id: int
    gender: str
    title_texts: tuple[str, ...]
    local_texts: tuple[str, ...]
    title_search_text: str
    local_search_text: str


@dataclass(slots=True)
class FilterSpecIndex:
    keyword_specs: tuple[FilterSpec, ...]
    manual_specs_by_product_id: dict[int, tuple[FilterSpec, ...]]

    @classmethod
    def from_specs(cls, specs: list[FilterSpec] | tuple[FilterSpec, ...]) -> FilterSpecIndex:
        keyword_specs: list[FilterSpec] = []
        manual_lists: dict[int, list[FilterSpec]] = {}
        for spec in specs:
            if spec.has_keywords:
                keyword_specs.append(spec)
            for product_id in spec.manual_product_ids:
                manual_lists.setdefault(int(product_id), []).append(spec)
        return cls(
            keyword_specs=tuple(keyword_specs),
            manual_specs_by_product_id={
                product_id: tuple(items)
                for product_id, items in manual_lists.items()
            },
        )


@dataclass(slots=True)
class FilterAssignmentResult:
    product_id: int
    filter_slug: str
    filter_label: str
    manual_rank: int
    match_score: int
    title_tail_distance: int | None
    matched_local_keywords: list[str]
    matched_title_keywords: list[str]


def _keyword_matches_text(keyword: FilterKeywordSpec, text: str) -> bool:
    return bool(text and keyword.pattern.search(text))


def _best_title_tail_distance(
    matched_keywords: list[FilterKeywordSpec],
    title_texts: tuple[str, ...],
) -> int | None:
    best_distance: int | None = None
    for keyword in matched_keywords:
        for text in title_texts:
            if not text:
                continue
            for match in keyword.pattern.finditer(text):
                distance = len(text) - int(match.end())
                if best_distance is None or distance < best_distance:
                    best_distance = distance
    return best_distance


def resolve_filter_assignment(
    product: ProductFilterInput,
    index: FilterSpecIndex,
) -> FilterAssignmentResult | None:
    manual_specs = index.manual_specs_by_product_id.get(product.product_id)
    if manual_specs:
        candidates = manual_specs
        manual_rank = 1
    else:
        candidates = index.keyword_specs
        manual_rank = 0
    if not candidates:
        return None

    best: FilterAssignmentResult | None = None
    best_filter_id = 0
    for spec in candidates:
        # Ручное закрепление товара в разделе сильнее ограничения по полу:
        # администратор явно выбрал этот раздел для товара.
        if (
            manual_rank == 0
            and spec.restrict_by_gender
            and spec.allowed_genders is not None
            and product.gender not in spec.allowed_genders
        ):
            continue

        matched_local = [
            keyword
            for keyword in spec.local_keywords
            if _keyword_matches_text(keyword, product.local_search_text)
        ]
        matched_title = [
            keyword
            for keyword in spec.title_keywords
            if _keyword_matches_text(keyword, product.title_search_text)
        ]
        match_score = (
            len(matched_local) * LOCAL_KEYWORD_SCORE
            + len(matched_title) * TITLE_KEYWORD_SCORE
        )
        if manual_rank == 0 and match_score == 0:
            continue

        title_tail_distance = (
            _best_title_tail_distance(matched_title, product.title_texts)
            if matched_title
            else None
        )
        candidate = FilterAssignmentResult(
            product_id=int(product.product_id),
            filter_slug=spec.slug,
            filter_label=spec.label,
            manual_rank=manual_rank,
            match_score=match_score,
            title_tail_distance=title_tail_distance,
            matched_local_keywords=[keyword.text for keyword in matched_local],
            matched_title_keywords=[keyword.text for keyword in matched_title],
        )

        if best is None:
            best = candidate
            best_filter_id = int(spec.id)
            continue
        if candidate.manual_rank > best.manual_rank:
            best = candidate
            best_filter_id = int(spec.id)
            continue
        if candidate.manual_rank == best.manual_rank and candidate.match_score > best.match_score:
            best = candidate
            best_filter_id = int(spec.id)
            continue
        if (
            candidate.manual_rank == best.manual_rank
            and candidate.match_score == best.match_score
            and candidate.title_tail_distance is not None
            and best.title_tail_distance is not None
            and candidate.title_tail_distance < best.title_tail_distance
        ):
            best = candidate
            best_filter_id = int(spec.id)
            continue
        if (
            candidate.manual_rank == best.manual_rank
            and candidate.match_score == best.match_score
            and int(spec.id) < best_filter_id
        ):
            best = candidate
            best_filter_id = int(spec.id)
    return best


def filter_spec_matches_product(product: ProductFilterInput, spec: FilterSpec) -> bool:
    """Cheap pre-check used to find products affected by a changed filter."""
    if product.product_id in spec.manual_product_ids:
        return True
    if (
        spec.restrict_by_gender
        and spec.allowed_genders is not None
        and product.gender not in spec.allowed_genders
    ):
        return False
    for keyword in spec.local_keywords:
        if _keyword_matches_text(keyword, product.local_search_text):
            return True
    for keyword in spec.title_keywords:
        if _keyword_matches_text(keyword, product.title_search_text):
            return True
    return False
