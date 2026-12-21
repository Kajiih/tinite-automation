"""Pure-Python review data model aggregating catalog, validation, and Processing Summary data."""

from __future__ import annotations

import operator
import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from amazon_catalog.compiler import partition_excluded_attributes, resolve_marketplace_rows
from amazon_catalog.validator import MAX_TITLE_MODULAR, validate_rows

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from amazon_catalog.catalog import Catalog, ScalarValue
    from amazon_catalog.profile import CatalogProfile
    from amazon_catalog.report import (
        FindingDisposition,
        GroupProvenance,
        ProcessingReport,
        SkuOutcome,
        TriagedFinding,
    )
    from amazon_catalog.schema import TemplateSchema
    from amazon_catalog.validator import ValidationIssue

SkuRole = Literal["parent", "child", "standalone"]

_SIZE_RANK: dict[str, int] = {
    "6xs": 0,
    "6x_s": 0,
    "5xs": 1,
    "5x_s": 1,
    "4xs": 2,
    "4x_s": 2,
    "3xs": 3,
    "xxxs": 3,
    "3x_s": 3,
    "2xs": 4,
    "xxs": 4,
    "xx_s": 4,
    "2x_s": 4,
    "xs": 5,
    "x_s": 5,
    "s": 6,
    "m": 7,
    "l": 8,
    "xl": 9,
    "x_l": 9,
    "2xl": 10,
    "xxl": 10,
    "xx_l": 10,
    "2x_l": 10,
    "3xl": 11,
    "xxxl": 11,
    "3x_l": 11,
    "4xl": 12,
    "4x_l": 12,
    "5xl": 13,
    "5x_l": 13,
    "6xl": 14,
    "6x_l": 14,
}
_BULLET_NUM_RE = re.compile(r"^bullet_point#(\d+)\.value$")
_SKU_SIZE_RE = re.compile(
    r"(?<![A-Za-z0-9])(6XL|5XL|4XL|3XL|2XL|XXL|XL|3XS|XXXS|2XS|XXS|XS|S|M|L)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_INTERNAL_COVERAGE_PREFIXES = ("::", "contribution_sku#", "product_type#")
_DISPOSITION_ORDER: dict[str, int] = {
    "blocking": 0,
    "actionable": 1,
    "pending": 2,
    "untouched": 3,
    "advisory": 4,
}
_ACTIONABLE_DISPOSITIONS = frozenset({"blocking", "actionable", "pending"})
_MIN_MARKETS_FOR_GAPS = 2


def _size_sort_key(sku_obj: ReviewSku) -> tuple[str, int, str]:
    size_text, _ = sku_obj.size_display
    norm = size_text.strip().lower()
    rank = _SIZE_RANK.get(norm)
    if rank is None:
        m = _SKU_SIZE_RE.search(sku_obj.sku)
        if m is not None:
            rank = _SIZE_RANK.get(m.group(1).lower())
    return (sku_obj.color.casefold(), rank if rank is not None else 999, sku_obj.sku.casefold())


@dataclass(frozen=True)
class CollapsedSkuFinding:
    """Per-SKU report findings collapsed by `(disposition, code, attribute_group)`."""

    disposition: FindingDisposition
    provenance: GroupProvenance
    code: str
    attribute_group: str | None
    raw_count: int
    sample_attribute: str
    sample_message: str


@dataclass(frozen=True)
class ReviewSku:
    """Single SKU row in a market review (primary facts only; display fields are derived)."""

    sku: str
    attributes: Mapping[str, ScalarValue]
    excluded_attributes: Mapping[str, ScalarValue] = field(default_factory=dict)
    validation_issues: tuple[ValidationIssue, ...] = ()
    upload_outcome: SkuOutcome | None = None
    report_findings: tuple[TriagedFinding, ...] = ()
    has_unexplained_report_error: bool = False

    def __post_init__(self) -> None:
        """Freeze attribute mappings so instances remain strictly immutable."""
        object.__setattr__(self, "attributes", MappingProxyType(dict(self.attributes)))
        object.__setattr__(
            self, "excluded_attributes", MappingProxyType(dict(self.excluded_attributes))
        )

    def _str_attr(self, key: str) -> str:
        val = self.attributes.get(key)
        return "" if val is None else str(val).strip()

    @property
    def role(self) -> SkuRole:
        """Variation role derived from `parentage_level#1.value`."""
        raw = self._str_attr("parentage_level#1.value").lower()
        if raw == "parent":
            return "parent"
        if raw == "child":
            return "child"
        return "standalone"

    @property
    def parent_sku(self) -> str:
        """Parent SKU referenced by a child row (empty if absent)."""
        return self._str_attr("child_parent_sku_relationship#1.parent_sku")

    @property
    def variation_theme(self) -> str:
        """Declared variation theme (empty if absent)."""
        return self._str_attr("variation_theme#1.name")

    @property
    def title(self) -> str:
        """Canonical product title (`item_name#1.value`)."""
        return self._str_attr("item_name#1.value")

    @property
    def highlight(self) -> str:
        """Item highlight (`title_differentiation#1.value`)."""
        return self._str_attr("title_differentiation#1.value")

    @property
    def color(self) -> str:
        """Color display string (`color#1.value`)."""
        return self._str_attr("color#1.value")

    @property
    def size_display(self) -> tuple[str, bool]:
        """Display size and exclusion flag across `size#`, `apparel_size#`, and `shapewear_size#`.

        When both `size#1.value` and a structured size (`apparel_size#1.size` /
        `shapewear_size#1.size`) exist and disagree, both values are surfaced so mismatches
        are never hidden.
        """
        plain_eff = self._str_attr("size#1.value")
        plain_exc = str(self.excluded_attributes.get("size#1.value", "")).strip()
        plain = plain_eff or plain_exc
        plain_is_exc = bool(plain and not plain_eff)

        struct = ""
        struct_label = ""
        struct_is_exc = False
        for key, lbl in (
            ("apparel_size#1.size", "apparel"),
            ("shapewear_size#1.size", "shapewear"),
        ):
            eff = self._str_attr(key)
            exc = str(self.excluded_attributes.get(key, "")).strip()
            if eff or exc:
                struct = eff or exc
                struct_label = lbl
                struct_is_exc = bool(not eff)
                break

        if plain and struct:
            p_rank = _SIZE_RANK.get(plain.casefold())
            s_rank = _SIZE_RANK.get(struct.casefold())
            same_size = plain.casefold() == struct.casefold() or (
                p_rank is not None and p_rank == s_rank
            )
            if not same_size:
                return f"{plain} != {struct_label}:{struct}", (plain_is_exc or struct_is_exc)
        if plain:
            return plain, plain_is_exc
        if struct:
            return struct, struct_is_exc
        return "", False

    @property
    def product_id(self) -> tuple[str, str]:
        """Pair of `(product_id_type, product_id_value)`."""
        return (
            self._str_attr("amzn1.volt.ca.product_id_type"),
            self._str_attr("amzn1.volt.ca.product_id_value"),
        )

    @property
    def bullets(self) -> tuple[str, ...]:
        """Ordered non-empty bullet points (`bullet_point#N.value`)."""
        numbered: list[tuple[int, str]] = []
        for k, v in self.attributes.items():
            m = _BULLET_NUM_RE.match(k)
            if m is not None:
                text = str(v).strip()
                if text:
                    numbered.append((int(m.group(1)), text))
        numbered.sort(key=operator.itemgetter(0))
        return tuple(text for _, text in numbered)

    @property
    def description(self) -> str:
        """Product description (`product_description#1.value`)."""
        return self._str_attr("product_description#1.value")

    @property
    def manual_url(self) -> str:
        """Primary compliance-media document URL (preferring `user_manual`)."""
        fallback = ""
        for k, v in sorted(self.attributes.items()):
            is_doc = k.startswith(("compliance_media[", "compliance_media#")) and k.endswith(
                ".source_location"
            )
            if not is_doc:
                continue
            text = str(v).strip()
            if not text:
                continue
            if "user_manual" in k:
                return text
            if not fallback:
                fallback = text
        return fallback

    @property
    def backend_keywords_bytes(self) -> int:
        """Combined UTF-8 byte length of populated `generic_keyword#*.value` slots."""
        slots = [
            str(v).strip()
            for k, v in sorted(self.attributes.items())
            if k.startswith("generic_keyword#") and k.endswith(".value") and str(v).strip()
        ]
        return len(" ".join(slots).encode("utf-8")) if slots else 0

    @property
    def collapsed_report_findings(self) -> tuple[CollapsedSkuFinding, ...]:
        """Per-SKU report findings collapsed by `(disposition, provenance, code, group)`."""
        if not self.report_findings:
            return ()
        buckets: dict[
            tuple[FindingDisposition, GroupProvenance, str, str | None],
            list[TriagedFinding],
        ] = {}
        for tf in self.report_findings:
            f = tf.finding
            grp = f.target.attribute_group if f.target is not None else None
            buckets.setdefault((tf.disposition, f.group_provenance, f.code, grp), []).append(tf)

        out: list[CollapsedSkuFinding] = []
        for (disp, prov, code, grp), items in buckets.items():
            cell_first = sorted(
                items,
                key=lambda tf: (
                    0
                    if (
                        tf.finding.target is not None
                        and tf.finding.target.provenance == "cell_submitted"
                    )
                    else 1
                ),
            )
            lead = cell_first[0].finding
            sample_attr = (
                lead.target.canonical_key if lead.target is not None else lead.affected_field
            )
            sample_msg = next((tf.finding.message for tf in cell_first if tf.finding.message), "")
            out.append(
                CollapsedSkuFinding(
                    disposition=disp,
                    provenance=prov,
                    code=code,
                    attribute_group=grp,
                    raw_count=len(items),
                    sample_attribute=sample_attr,
                    sample_message=sample_msg,
                ),
            )
        out.sort(
            key=lambda cf: (
                _DISPOSITION_ORDER.get(cf.disposition, 9),
                cf.code,
                cf.provenance,
                cf.attribute_group or "",
            ),
        )
        return tuple(out)

    @property
    def has_actionable_issue(self) -> bool:
        """True if this SKU has pre-upload validation issues or actionable post-upload findings."""
        if self.validation_issues or self.has_unexplained_report_error:
            return True
        if self.upload_outcome in {"failed", "unknown"}:
            return True
        return any(tf.disposition in _ACTIONABLE_DISPOSITIONS for tf in self.report_findings)


@dataclass(frozen=True)
class VariationFamily:
    """Variation family grouping one parent (or missing parent) with its children."""

    parent_sku: str
    parent: ReviewSku | None
    children: tuple[ReviewSku, ...]

    def __post_init__(self) -> None:
        """Enforce family consistency invariants."""
        if self.parent is not None and self.parent.sku != self.parent_sku:
            msg = (
                f"VariationFamily.parent.sku ({self.parent.sku!r}) != "
                f"parent_sku ({self.parent_sku!r})."
            )
            raise ValueError(msg)
        if self.parent is None and not self.children:
            msg = f"VariationFamily {self.parent_sku!r} cannot be empty."
            raise ValueError(msg)

    @property
    def is_missing_parent(self) -> bool:
        """True when children reference a parent SKU absent from this market."""
        return self.parent is None

    @property
    def variation_theme(self) -> str:
        """Variation theme derived from the parent or first child."""
        if self.parent is not None and self.parent.variation_theme:
            return self.parent.variation_theme
        for ch in self.children:
            if ch.variation_theme:
                return ch.variation_theme
        return ""

    @property
    def all_skus(self) -> tuple[ReviewSku, ...]:
        """Parent (if present) followed by all children."""
        return (self.parent, *self.children) if self.parent is not None else self.children


@dataclass(frozen=True)
class AttributeCoverageGap:
    """Non-internal attribute whose sellable fill percentage varies across markets."""

    attribute: str
    fill_by_market: Mapping[str, float]
    spread: float


@dataclass(frozen=True)
class MarketReview:
    """Review snapshot for a single EU marketplace (primary facts only; counts derived)."""

    country: str
    families: tuple[VariationFamily, ...]
    standalones: tuple[ReviewSku, ...]
    template_name: str | None = None
    unscoped_validation_issues: tuple[ValidationIssue, ...] = ()
    report: ProcessingReport | None = None

    @property
    def all_skus(self) -> tuple[ReviewSku, ...]:
        """All SKU rows in this market (families first, then standalones)."""
        rows: list[ReviewSku] = []
        for fam in self.families:
            rows.extend(fam.all_skus)
        rows.extend(self.standalones)
        return tuple(rows)

    @property
    def sellable_skus(self) -> tuple[ReviewSku, ...]:
        """All sellable SKU rows (children + standalones, excluding variation parents)."""
        return tuple(s for s in self.all_skus if s.role != "parent")

    @property
    def total_skus(self) -> int:
        """Total SKU rows in this market."""
        return len(self.all_skus)

    @property
    def parent_count(self) -> int:
        """Number of variation parent rows present in this market."""
        return sum(1 for fam in self.families if fam.parent is not None)

    @property
    def child_count(self) -> int:
        """Number of variation child rows in this market."""
        return sum(len(fam.children) for fam in self.families)

    @property
    def titles_ok_count(self) -> int:
        """SKUs with a non-empty title <= MAX_TITLE_MODULAR that is not brand-only."""
        ok = 0
        for s in self.all_skus:
            has_brand_only = any(i.code == "TITLE_IS_BRAND_ONLY" for i in s.validation_issues)
            if s.title and len(s.title) <= MAX_TITLE_MODULAR and not has_brand_only:
                ok += 1
        return ok

    @property
    def sellable_bullets_count(self) -> int:
        """Sellable SKUs with at least one bullet point."""
        return sum(1 for s in self.sellable_skus if s.bullets)

    @property
    def sellable_manual_count(self) -> int:
        """Sellable SKUs with a compliance-media document URL."""
        return sum(1 for s in self.sellable_skus if s.manual_url)

    def _count_validation_by_severity(self, severity: Literal["error", "warning"]) -> int:
        seen_skus: set[str] = set()
        total = 0
        for s in self.all_skus:
            if s.sku in seen_skus:
                continue
            seen_skus.add(s.sku)
            total += sum(1 for i in s.validation_issues if i.severity == severity)
        return total + sum(1 for i in self.unscoped_validation_issues if i.severity == severity)

    @property
    def validation_error_count(self) -> int:
        """Total pre-upload validation errors (SKU-scoped deduplicated + unscoped)."""
        return self._count_validation_by_severity("error")

    @property
    def validation_warning_count(self) -> int:
        """Total pre-upload validation warnings (SKU-scoped deduplicated + unscoped)."""
        return self._count_validation_by_severity("warning")

    @property
    def report_only_skus(self) -> tuple[str, ...]:
        """SKUs present in `report` (statuses or findings) that are absent from this market."""
        if self.report is None:
            return ()
        catalog_skus = {s.sku for s in self.all_skus}
        ordered: list[str] = []
        seen: set[str] = set()
        for st in self.report.sku_statuses:
            if st.sku not in catalog_skus and st.sku not in seen:
                seen.add(st.sku)
                ordered.append(st.sku)
        for f in self.report.findings:
            if f.sku and f.sku not in catalog_skus and f.sku not in seen:
                seen.add(f.sku)
                ordered.append(f.sku)
        return tuple(ordered)

    @property
    def has_any_issue(self) -> bool:
        """True if this market has validation errors/warnings or actionable report errors."""
        if self.validation_error_count > 0 or self.validation_warning_count > 0:
            return True
        if self.report is not None and self.report.has_actionable_errors:
            return True
        return any(s.has_actionable_issue for s in self.all_skus)


@dataclass(frozen=True)
class CatalogReview:
    """Multi-market review snapshot ready for inspection or HTML rendering."""

    catalog_name: str
    record_action: str
    profile_name: str | None
    exclude_prefixes: tuple[str, ...]
    markets: tuple[MarketReview, ...]
    unmatched_inputs: tuple[str, ...] = ()

    @property
    def attribute_coverage_gaps(self) -> tuple[AttributeCoverageGap, ...]:
        """Non-internal attributes whose sellable fill % varies across >= 2 markets."""
        eligible = [m for m in self.markets if m.sellable_skus]
        if len(eligible) < _MIN_MARKETS_FOR_GAPS:
            return ()

        all_keys: set[str] = set()
        for m in eligible:
            for s in m.sellable_skus:
                for k, v in s.attributes.items():
                    if not k.startswith(_INTERNAL_COVERAGE_PREFIXES) and str(v).strip():
                        all_keys.add(k)

        gaps: list[AttributeCoverageGap] = []
        for k in sorted(all_keys):
            fills: dict[str, float] = {}
            for m in eligible:
                sellable = m.sellable_skus
                filled = sum(
                    1
                    for s in sellable
                    if (v := s.attributes.get(k)) is not None and bool(str(v).strip())
                )
                fills[m.country] = round(100.0 * filled / len(sellable), 1)
            spread = round(max(fills.values()) - min(fills.values()), 1)
            if spread > 0:
                gaps.append(
                    AttributeCoverageGap(
                        attribute=k,
                        fill_by_market=MappingProxyType(fills),
                        spread=spread,
                    ),
                )
        gaps.sort(key=lambda g: (-g.spread, g.attribute))
        return tuple(gaps)


def _index_by_country[T](
    items: Sequence[T],
    *,
    kind: str,
) -> dict[str, T]:
    out: dict[str, T] = {}
    for item in items:
        cc = str(getattr(item, "country", "")).strip().upper()
        name = getattr(getattr(item, "path", None), "name", repr(item))
        if not cc or cc == "UNKNOWN":
            msg = f"{kind} {name!r} has unknown marketplace country ({cc or 'UNKNOWN'})."
            raise ValueError(msg)
        if cc in out:
            msg = f"Duplicate {kind} provided for marketplace {cc!r}."
            raise ValueError(msg)
        out[cc] = item
    return out


def _enumerate_markets(
    catalog: Catalog,
    schema_map: Mapping[str, TemplateSchema],
    report_map: Mapping[str, ProcessingReport],
) -> list[str]:
    cat_markets = sorted({
        cc.strip().upper()
        for it in catalog.items
        for cc in it.marketplaces
        if cc.strip()
    })
    if cat_markets:
        return cat_markets
    if not catalog.items:
        return []
    # Shared-only catalog (all items have empty marketplaces)
    extra = sorted(set(schema_map) | set(report_map))
    return extra or ["SHARED"]


def _group_market_skus(
    skus: Sequence[ReviewSku],
) -> tuple[tuple[VariationFamily, ...], tuple[ReviewSku, ...]]:
    parents_by_sku: dict[str, ReviewSku] = {}
    extra_parents: list[ReviewSku] = []
    children_by_parent: dict[str, list[ReviewSku]] = {}
    standalones: list[ReviewSku] = []

    for s in skus:
        if s.role == "parent":
            if s.sku not in parents_by_sku:
                parents_by_sku[s.sku] = s
            else:
                # Preserve duplicate parent rows instead of silently dropping them
                extra_parents.append(s)
        elif s.role == "child":
            psku = s.parent_sku or "(missing parent_sku)"
            children_by_parent.setdefault(psku, []).append(s)
        else:
            standalones.append(s)

    families: list[VariationFamily] = []
    seen_parents: set[str] = set()
    for psku, parent_obj in parents_by_sku.items():
        kids = tuple(sorted(children_by_parent.get(psku, ()), key=_size_sort_key))
        families.append(VariationFamily(parent_sku=psku, parent=parent_obj, children=kids))
        seen_parents.add(psku)
    families.extend(
        VariationFamily(parent_sku=dup_parent.sku, parent=dup_parent, children=())
        for dup_parent in extra_parents
    )
    for psku, kids_list in sorted(children_by_parent.items()):
        if psku not in seen_parents:
            families.append(
                VariationFamily(
                    parent_sku=psku,
                    parent=None,
                    children=tuple(sorted(kids_list, key=_size_sort_key)),
                ),
            )
    return tuple(families), tuple(standalones)


def _build_market_review(
    catalog: Catalog,
    country: str,
    *,
    record_action: str,
    profile: CatalogProfile | None,
    exclude_prefixes: tuple[str, ...],
    schema: TemplateSchema | None,
    report: ProcessingReport | None,
) -> MarketReview:
    raw_rows, _ = resolve_marketplace_rows(
        catalog,
        country,
        record_action=record_action,
        profile=profile,
        exclude_prefixes=(),
    )
    partitioned = [partition_excluded_attributes(r, exclude_prefixes) for r in raw_rows]
    effective_rows = [kept for kept, _ in partitioned]

    val_issues = validate_rows(effective_rows, schema, profile=profile)
    val_by_sku: dict[str, list[ValidationIssue]] = {}
    unscoped_val: list[ValidationIssue] = []
    known_skus = {str(r.get("contribution_sku#1.value", "")).strip() for r in effective_rows}
    for iss in val_issues:
        if iss.sku and iss.sku in known_skus:
            val_by_sku.setdefault(iss.sku, []).append(iss)
        else:
            unscoped_val.append(iss)

    outcomes_by_sku: dict[str, SkuOutcome] = (
        report.effective_sku_outcomes() if report is not None else {}
    )
    unexplained_skus: set[str] = (
        {st.sku for st in report.unexplained_error_skus} if report is not None else set()
    )
    findings_by_sku: dict[str, list[TriagedFinding]] = {}
    if report is not None:
        for tf in report.triaged_findings:
            findings_by_sku.setdefault(tf.finding.sku, []).append(tf)

    sku_objs: list[ReviewSku] = []
    for kept, excluded in partitioned:
        sku = str(kept.get("contribution_sku#1.value", "")).strip()
        sku_objs.append(
            ReviewSku(
                sku=sku,
                attributes=kept,
                excluded_attributes=excluded,
                validation_issues=tuple(val_by_sku.get(sku, ())),
                upload_outcome=outcomes_by_sku.get(sku),
                report_findings=tuple(findings_by_sku.get(sku, ())),
                has_unexplained_report_error=sku in unexplained_skus,
            ),
        )

    families, standalones = _group_market_skus(sku_objs)
    return MarketReview(
        country=country,
        families=families,
        standalones=standalones,
        template_name=schema.path.name if schema is not None else None,
        unscoped_validation_issues=tuple(unscoped_val),
        report=report,
    )


def build_catalog_review(
    catalog: Catalog,
    *,
    profile: CatalogProfile | None = None,
    record_action: str = "partial_update",
    exclude_prefixes: tuple[str, ...] = (),
    schemas: Sequence[TemplateSchema] = (),
    reports: Sequence[ProcessingReport] = (),
) -> CatalogReview:
    """Build a pure-Python `CatalogReview` snapshot from loaded domain objects (no disk I/O)."""
    schema_map = _index_by_country(schemas, kind="template")
    report_map = _index_by_country(reports, kind="report")
    markets = _enumerate_markets(catalog, schema_map, report_map)
    market_set = set(markets)

    unmatched: list[str] = []
    for cc, sc in sorted(schema_map.items()):
        if cc not in market_set:
            unmatched.append(f"Template {sc.path.name} ({cc}) has no matching items in catalog.")
    for cc, rep in sorted(report_map.items()):
        if cc not in market_set:
            unmatched.append(
                f"Report {rep.path.name} ({cc}: processed={rep.processed_count}, "
                f"failed={rep.failed_count}) has no matching items in catalog."
            )

    market_reviews = tuple(
        _build_market_review(
            catalog,
            cc,
            record_action=record_action,
            profile=profile,
            exclude_prefixes=exclude_prefixes,
            schema=schema_map.get(cc),
            report=report_map.get(cc),
        )
        for cc in markets
    )
    return CatalogReview(
        catalog_name=catalog.name or "catalog",
        record_action=record_action,
        profile_name=profile.name if profile is not None else None,
        exclude_prefixes=tuple(p.strip() for p in exclude_prefixes if p.strip()),
        markets=market_reviews,
        unmatched_inputs=tuple(unmatched),
    )
