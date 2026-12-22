"""Pure-Python review data model aggregating catalog, validation, and Processing Summary data."""

from __future__ import annotations

import operator
import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from amazon_catalog.compiler import partition_excluded_attributes, resolve_marketplace_rows
from amazon_catalog.schema import COUNTRY_TO_AMAZON_DOMAIN
from amazon_catalog.validator import MAX_TITLE_MODULAR, validate_rows

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from amazon_catalog.catalog import Catalog, ScalarValue
    from amazon_catalog.live import LiveMarketSnapshot, LiveSkuRecord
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
SkuSeverity = Literal["ok", "warning", "error"]
LiveDiffField = Literal[
    "product_type",
    "parentage_level",
    "parent_sku",
    "title",
    "color",
    "asin",
]
_CLR_ONLY_DIFF_FIELDS = frozenset({
    "product_type",
    "parentage_level",
    "parent_sku",
    "title",
    "color",
})
_STRUCTURAL_DIFF_FIELDS = frozenset({"product_type", "parentage_level", "parent_sku", "asin"})
_COPY_DIFF_FIELDS = frozenset({"title", "color"})
_MISSING_PARENT_SENTINEL = "(missing parent_sku)"

_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
_NATURAL_TOKEN_RE = re.compile(r"(\d+)")

_CANONICAL_APPAREL_DISPLAY: dict[str, str] = {
    "6xs": "6XS",
    "6x_s": "6XS",
    "5xs": "5XS",
    "5x_s": "5XS",
    "4xs": "4XS",
    "4x_s": "4XS",
    "3xs": "3XS",
    "xxxs": "3XS",
    "3x_s": "3XS",
    "xxx_s": "3XS",
    "2xs": "2XS",
    "xxs": "XXS",
    "xx_s": "XXS",
    "2x_s": "2XS",
    "xs": "XS",
    "x_s": "XS",
    "s": "S",
    "m": "M",
    "l": "L",
    "xl": "XL",
    "x_l": "XL",
    "2xl": "2XL",
    "xxl": "XXL",
    "xx_l": "2XL",
    "2x_l": "2XL",
    "3xl": "3XL",
    "xxxl": "3XL",
    "3x_l": "3XL",
    "4xl": "4XL",
    "4x_l": "4XL",
    "5xl": "5XL",
    "5x_l": "5XL",
    "6xl": "6XL",
    "6x_l": "6XL",
}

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
    "xxx_s": 3,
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
_MIN_RANGE_SIZES = 3
_PAIR_SIZES = 2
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


def format_size_label(raw_size: str) -> str:
    """Format canonical lowercase/underscore Amazon apparel tokens into readable labels."""
    clean = raw_size.strip()
    if not clean or " != " in clean:
        return clean
    collapsed = " ".join(clean.split())
    return _CANONICAL_APPAREL_DISPLAY.get(collapsed, collapsed)


def amazon_product_url(country: str, id_type: str, id_val: str) -> str | None:
    """Return `https://www.amazon.<tld>/dp/<ASIN>` for a valid ASIN in a known EU marketplace."""
    if id_type.strip().upper() != "ASIN":
        return None
    asin = id_val.strip()
    if not _ASIN_RE.match(asin):
        return None
    domain = COUNTRY_TO_AMAZON_DOMAIN.get(country.strip().upper())
    return f"https://{domain}/dp/{asin}" if domain is not None else None


def _natural_key(text: str) -> tuple[tuple[int, int | str], ...]:
    parts = _NATURAL_TOKEN_RE.split(text)
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in parts
        if isinstance(part, str) and part
    )


def _size_column_sort_key(
    label: str,
) -> tuple[int, int, tuple[tuple[int, int | str], ...], str]:
    if label in {"(no size)", "Status"}:
        return (3, 0, (), label)
    if " != " in label:
        return (2, 0, _natural_key(label), label.casefold())
    rank = _SIZE_RANK.get(label.lower())
    if rank is not None:
        return (0, rank, (), label.casefold())
    return (1, 0, _natural_key(label), label.casefold())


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
class LiveFieldDiff:
    """Single live-vs-catalog field discrepancy for a SKU."""

    field: LiveDiffField
    live_value: str
    catalog_value: str


@dataclass(frozen=True)
class SkuLiveOverlay:
    """Live Seller Central snapshot status and diffs attached to a `ReviewSku`."""

    in_clr: bool
    in_all_listings: bool
    live_asin: str = ""
    listing_status: str = ""
    offer_status: str = ""
    live_product_type: str = ""
    diffs: tuple[LiveFieldDiff, ...] = ()

    def __post_init__(self) -> None:
        """Enforce source-presence invariants on live overlay fields and diffs."""
        if not self.in_clr:
            if self.listing_status or self.live_product_type:
                msg = "CLR metadata requires in_clr=True on SkuLiveOverlay."
                raise ValueError(msg)
            if any(d.field in _CLR_ONLY_DIFF_FIELDS for d in self.diffs):
                msg = "CLR-sourced diffs require in_clr=True on SkuLiveOverlay."
                raise ValueError(msg)
        if not self.in_all_listings and self.offer_status:
            msg = "offer_status requires in_all_listings=True on SkuLiveOverlay."
            raise ValueError(msg)
        if self.is_missing_live and (self.live_asin or self.diffs):
            msg = "Missing-live SkuLiveOverlay cannot carry live_asin or diffs."
            raise ValueError(msg)

    @property
    def is_missing_live(self) -> bool:
        """True when a live snapshot exists for this market, yet this SKU is absent."""
        return not self.in_clr and not self.in_all_listings

    @property
    def has_structural_drift(self) -> bool:
        """True on `product_type`, `parentage_level`, `parent_sku`, or `asin` mismatch."""
        return any(d.field in _STRUCTURAL_DIFF_FIELDS for d in self.diffs)

    @property
    def has_copy_diff(self) -> bool:
        """True on `title` or `color` diffs against live CLR."""
        return any(d.field in _COPY_DIFF_FIELDS for d in self.diffs)

    def is_hazard(self, record_action: str) -> bool:
        """True on structural drift or (under `partial_update`) when missing live."""
        return self.has_structural_drift or (
            self.is_missing_live and record_action == "partial_update"
        )

    def is_new_listing(self, record_action: str) -> bool:
        """True when missing live under `full_update` (expected new listing creation)."""
        return self.is_missing_live and record_action == "full_update"


@dataclass(frozen=True)
class LiveSnapshotSources:
    """Source filenames for a market's live Seller Central snapshot."""

    clr_source: str | None = None
    all_listings_source: str | None = None

    def __post_init__(self) -> None:
        """Require at least one live snapshot source filename."""
        has_clr = self.clr_source is not None and bool(self.clr_source.strip())
        has_al = self.all_listings_source is not None and bool(self.all_listings_source.strip())
        if not has_clr and not has_al:
            msg = "LiveSnapshotSources requires at least one of clr_source or all_listings_source."
            raise ValueError(msg)


@dataclass(frozen=True)
class MarketLiveSummary:
    """Derived live-diff aggregate counts computed on demand from a `MarketReview`."""

    clr_source: str | None
    all_listings_source: str | None
    matched_count: int
    missing_count: int
    new_count: int
    in_all_listings_only_count: int
    missing_parents: tuple[str, ...]
    product_type_diff_count: int
    parent_diff_count: int
    asin_diff_count: int
    copy_diff_count: int
    extra_children_count: int
    hazard_count: int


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
    live: SkuLiveOverlay | None = None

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
    def status_severity(self) -> SkuSeverity:
        """Three-level status severity (`ok`, `warning`, `error`) unifying all signals."""
        if (
            self.has_unexplained_report_error
            or self.upload_outcome in {"failed", "unknown"}
            or any(i.severity == "error" for i in self.validation_issues)
            or any(tf.disposition == "blocking" for tf in self.report_findings)
        ):
            return "error"
        if any(i.severity == "warning" for i in self.validation_issues) or any(
            tf.disposition in _ACTIONABLE_DISPOSITIONS for tf in self.report_findings
        ):
            return "warning"
        return "ok"

    @property
    def has_actionable_issue(self) -> bool:
        """True if this SKU has pre-upload validation issues or actionable post-upload findings."""
        return self.status_severity != "ok"


@dataclass(frozen=True)
class VariationMatrix:
    """Color-by-size matrix over a `VariationFamily`'s children (indices into `children`)."""

    size_columns: tuple[str, ...]
    color_labels: tuple[str, ...]
    cells: tuple[tuple[tuple[int, ...], ...], ...]


@dataclass(frozen=True)
class VariationFamily:
    """Variation family grouping one parent (or missing parent) with its children."""

    parent_sku: str
    parent: ReviewSku | None
    children: tuple[ReviewSku, ...]
    extra_live_children: tuple[str, ...] = ()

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

    @property
    def variation_matrix(self) -> VariationMatrix | None:
        """Color-by-size variation matrix for children, or `None` if no children/dimensions."""
        if not self.children:
            return None
        parsed = [
            (" ".join(c.color.split()), format_size_label(c.size_display[0]))
            for c in self.children
        ]
        if not any(col or sz for col, sz in parsed):
            return None
        theme_upper = self.variation_theme.upper()
        missing_color_lbl = (
            "(no color)" if (any(col for col, _ in parsed) or "COLOR" in theme_upper) else "All"
        )
        missing_size_lbl = (
            "(no size)" if (any(sz for _, sz in parsed) or "SIZE" in theme_upper) else "Status"
        )

        color_display_by_key: dict[str, str] = {}
        size_display_by_key: dict[str, str] = {}
        bucket: dict[tuple[str, str], list[int]] = {}
        for idx, (col, sz) in enumerate(parsed):
            ckey = col.casefold()
            color_display_by_key.setdefault(ckey, col or missing_color_lbl)
            slabel = sz or missing_size_lbl
            skey = slabel if " != " in slabel else slabel.casefold()
            size_display_by_key.setdefault(skey, slabel)
            bucket.setdefault((ckey, skey), []).append(idx)

        sorted_ckeys = sorted(color_display_by_key, key=lambda k: (not k, k))
        sorted_skeys = sorted(
            size_display_by_key,
            key=lambda k: _size_column_sort_key(size_display_by_key[k]),
        )
        return VariationMatrix(
            size_columns=tuple(size_display_by_key[k] for k in sorted_skeys),
            color_labels=tuple(color_display_by_key[k] for k in sorted_ckeys),
            cells=tuple(
                tuple(tuple(bucket.get((ckey, skey), ())) for skey in sorted_skeys)
                for ckey in sorted_ckeys
            ),
        )

    @property
    def variation_summary(self) -> str:
        """Concise human-readable summary of color count and size range."""
        if not self.children:
            return ""
        colors = {" ".join(c.color.split()).casefold() for c in self.children if c.color.strip()}
        size_by_key: dict[str, str] = {}
        for c in self.children:
            lbl = format_size_label(c.size_display[0])
            if lbl:
                skey = lbl if " != " in lbl else lbl.casefold()
                size_by_key.setdefault(skey, lbl)
        sizes = sorted(size_by_key.values(), key=_size_column_sort_key)
        parts: list[str] = []
        if colors:
            n_col = len(colors)
            parts.append(f"{n_col} color" if n_col == 1 else f"{n_col} colors")
        if sizes:
            n_sz = len(sizes)
            all_ranked = all(
                " != " not in s and s.lower() in _SIZE_RANK for s in sizes
            )
            if n_sz >= _MIN_RANGE_SIZES and all_ranked:
                parts.append(f"{n_sz} sizes ({sizes[0]}\u2013{sizes[-1]})")
            elif n_sz == _PAIR_SIZES:
                parts.append(f"2 sizes ({sizes[0]}, {sizes[1]})")
            elif n_sz == 1:
                parts.append(f"1 size ({sizes[0]})")
            else:
                parts.append(f"{n_sz} sizes")
        return " · ".join(parts)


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
    record_action: str = "partial_update"
    live_sources: LiveSnapshotSources | None = None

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

    @property
    def live_summary(self) -> MarketLiveSummary | None:
        """Derived live-diff summary for this market, or `None` if no live snapshot is loaded."""
        if self.live_sources is None:
            return None
        seen: set[str] = set()
        overlays: list[SkuLiveOverlay] = []
        for s in self.all_skus:
            if s.sku in seen or s.live is None:
                continue
            seen.add(s.sku)
            overlays.append(s.live)

        missing_parents: list[str] = []
        seen_p: set[str] = set()
        for fam in self.families:
            p = fam.parent
            if (
                p is not None
                and p.live is not None
                and p.live.is_missing_live
                and not p.live.is_new_listing(self.record_action)
                and p.sku not in seen_p
            ):
                seen_p.add(p.sku)
                missing_parents.append(p.sku)

        extra_pairs = {
            (fam.parent_sku, child_sku)
            for fam in self.families
            for child_sku in fam.extra_live_children
        }
        has_clr = self.live_sources.clr_source is not None
        sku_hazards = sum(1 for lv in overlays if lv.is_hazard(self.record_action))
        return MarketLiveSummary(
            clr_source=self.live_sources.clr_source,
            all_listings_source=self.live_sources.all_listings_source,
            matched_count=sum(1 for lv in overlays if not lv.is_missing_live),
            missing_count=sum(1 for lv in overlays if lv.is_missing_live),
            new_count=sum(1 for lv in overlays if lv.is_new_listing(self.record_action)),
            in_all_listings_only_count=(
                sum(1 for lv in overlays if lv.in_all_listings and not lv.in_clr)
                if has_clr
                else 0
            ),
            missing_parents=tuple(missing_parents),
            product_type_diff_count=sum(
                1 for lv in overlays if any(d.field == "product_type" for d in lv.diffs)
            ),
            parent_diff_count=sum(
                1
                for lv in overlays
                if any(d.field in {"parent_sku", "parentage_level"} for d in lv.diffs)
            ),
            asin_diff_count=sum(1 for lv in overlays if any(d.field == "asin" for d in lv.diffs)),
            copy_diff_count=sum(1 for lv in overlays if lv.has_copy_diff),
            extra_children_count=len(extra_pairs),
            hazard_count=sku_hazards + len(extra_pairs),
        )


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


@dataclass(frozen=True)
class BoardReview:
    """Multi-catalog brand review composing independent `CatalogReview` snapshots."""

    board_name: str
    catalogs: tuple[CatalogReview, ...]

    def __post_init__(self) -> None:
        """Enforce non-empty board name, non-empty catalogs, and unique catalog names."""
        if not self.board_name.strip():
            msg = "BoardReview.board_name must be non-empty."
            raise ValueError(msg)
        if not self.catalogs:
            msg = "BoardReview must contain at least one CatalogReview."
            raise ValueError(msg)
        seen: set[str] = set()
        for cat in self.catalogs:
            if cat.catalog_name in seen:
                msg = f"Duplicate catalog_name {cat.catalog_name!r} in BoardReview."
                raise ValueError(msg)
            seen.add(cat.catalog_name)

    @property
    def all_countries(self) -> tuple[str, ...]:
        """Sorted union of marketplace country codes across all catalogs."""
        return tuple(sorted({m.country for c in self.catalogs for m in c.markets}))

    @property
    def total_sku_market_rows(self) -> int:
        """Total SKU-market rows across all catalogs and markets."""
        return sum(m.total_skus for c in self.catalogs for m in c.markets)


def _index_by_country[T](
    items: Sequence[T],
    *,
    kind: str,
) -> dict[str, T]:
    out: dict[str, T] = {}
    for item in items:
        cc = str(getattr(item, "country", "")).strip().upper()
        name = getattr(item, "source_label", None) or getattr(
            getattr(item, "path", None), "name", repr(item)
        )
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
    live_map: Mapping[str, LiveMarketSnapshot] = MappingProxyType({}),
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
    extra = sorted(set(schema_map) | set(report_map) | set(live_map))
    return extra or ["SHARED"]


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def _kept_str(kept: Mapping[str, ScalarValue], key: str) -> str:
    val = kept.get(key)
    return "" if val is None else str(val).strip()


def _is_key_excluded(
    key: str,
    excluded: Mapping[str, ScalarValue],
    exclude_prefixes: tuple[str, ...],
) -> bool:
    return key in excluded or (bool(exclude_prefixes) and key.startswith(exclude_prefixes))


def _clr_field_diffs(
    kept: Mapping[str, ScalarValue],
    excluded: Mapping[str, ScalarValue],
    live_rec: LiveSkuRecord,
    *,
    record_action: str,
    exclude_prefixes: tuple[str, ...],
) -> list[LiveFieldDiff]:
    diffs: list[LiveFieldDiff] = []
    cat_pt = _kept_str(kept, "product_type#1.value")
    if live_rec.product_type and cat_pt and live_rec.product_type.upper() != cat_pt.upper():
        diffs.append(LiveFieldDiff("product_type", live_rec.product_type, cat_pt))

    cat_pl = _kept_str(kept, "parentage_level#1.value").lower()
    if live_rec.parentage_level.lower() != cat_pl:
        diffs.append(LiveFieldDiff("parentage_level", live_rec.parentage_level, cat_pl))

    cat_parent = _kept_str(kept, "child_parent_sku_relationship#1.parent_sku")
    if live_rec.parent_sku != cat_parent:
        diffs.append(LiveFieldDiff("parent_sku", live_rec.parent_sku, cat_parent))

    if not _is_key_excluded("item_name#1.value", excluded, exclude_prefixes):
        cat_title = _kept_str(kept, "item_name#1.value")
        skip_title = record_action == "partial_update" and not cat_title
        if not skip_title and _norm_ws(live_rec.title) != _norm_ws(cat_title):
            diffs.append(LiveFieldDiff("title", live_rec.title, cat_title))

    if not _is_key_excluded("color#1.value", excluded, exclude_prefixes):
        cat_color = _kept_str(kept, "color#1.value")
        skip_color = (cat_pl == "parent" and not cat_color) or (
            record_action == "partial_update" and not cat_color
        )
        if not skip_color and _norm_ws(live_rec.color) != _norm_ws(cat_color):
            diffs.append(LiveFieldDiff("color", live_rec.color, cat_color))
    return diffs


def _asin_field_diff(
    kept: Mapping[str, ScalarValue],
    excluded: Mapping[str, ScalarValue],
    live_asin: str,
    *,
    exclude_prefixes: tuple[str, ...],
) -> LiveFieldDiff | None:
    if (
        not live_asin
        or _is_key_excluded("amzn1.volt.ca.product_id_type", excluded, exclude_prefixes)
        or _is_key_excluded("amzn1.volt.ca.product_id_value", excluded, exclude_prefixes)
    ):
        return None
    cat_id_type = _kept_str(kept, "amzn1.volt.ca.product_id_type").upper()
    cat_id_val = _kept_str(kept, "amzn1.volt.ca.product_id_value").upper()
    if cat_id_type == "ASIN" and _ASIN_RE.fullmatch(cat_id_val) and cat_id_val != live_asin:
        return LiveFieldDiff("asin", live_asin, cat_id_val)
    return None


def _build_sku_live_overlay(
    kept: Mapping[str, ScalarValue],
    excluded: Mapping[str, ScalarValue],
    live_rec: LiveSkuRecord | None,
    *,
    record_action: str,
    exclude_prefixes: tuple[str, ...] = (),
) -> SkuLiveOverlay:
    if live_rec is None:
        return SkuLiveOverlay(in_clr=False, in_all_listings=False)

    cleaned_excl = tuple(p.strip() for p in exclude_prefixes if p.strip())
    diffs = (
        _clr_field_diffs(
            kept,
            excluded,
            live_rec,
            record_action=record_action,
            exclude_prefixes=cleaned_excl,
        )
        if live_rec.in_clr
        else []
    )
    asin_diff = _asin_field_diff(kept, excluded, live_rec.asin, exclude_prefixes=cleaned_excl)
    if asin_diff is not None:
        diffs.append(asin_diff)

    return SkuLiveOverlay(
        in_clr=live_rec.in_clr,
        in_all_listings=live_rec.in_all_listings,
        live_asin=live_rec.asin,
        listing_status=live_rec.listing_status if live_rec.in_clr else "",
        offer_status=live_rec.all_listings_status if live_rec.in_all_listings else "",
        live_product_type=live_rec.product_type if live_rec.in_clr else "",
        diffs=tuple(diffs),
    )


def _extra_live_children_for(
    psku: str,
    market_catalog_skus: set[str],
    live_children_by_parent: Mapping[str, tuple[str, ...]],
) -> tuple[str, ...]:
    if psku == _MISSING_PARENT_SENTINEL:
        return ()
    live_kids = live_children_by_parent.get(psku)
    if live_kids is None or not live_kids:
        return ()
    return tuple(k for k in live_kids if k not in market_catalog_skus)


def _group_market_skus(
    skus: Sequence[ReviewSku],
    *,
    live_children_by_parent: Mapping[str, tuple[str, ...]] = MappingProxyType({}),
) -> tuple[tuple[VariationFamily, ...], tuple[ReviewSku, ...]]:
    parents_by_sku: dict[str, ReviewSku] = {}
    extra_parents: list[ReviewSku] = []
    children_by_parent: dict[str, list[ReviewSku]] = {}
    standalones: list[ReviewSku] = []
    market_catalog_skus = {s.sku for s in skus}

    for s in skus:
        if s.role == "parent":
            if s.sku not in parents_by_sku:
                parents_by_sku[s.sku] = s
            else:
                extra_parents.append(s)
        elif s.role == "child":
            psku = s.parent_sku or _MISSING_PARENT_SENTINEL
            children_by_parent.setdefault(psku, []).append(s)
        else:
            standalones.append(s)

    families: list[VariationFamily] = []
    seen_parents: set[str] = set()
    for psku, parent_obj in parents_by_sku.items():
        kids = tuple(sorted(children_by_parent.get(psku, ()), key=_size_sort_key))
        families.append(
            VariationFamily(
                parent_sku=psku,
                parent=parent_obj,
                children=kids,
                extra_live_children=_extra_live_children_for(
                    psku, market_catalog_skus, live_children_by_parent
                ),
            ),
        )
        seen_parents.add(psku)
    families.extend(
        VariationFamily(parent_sku=dup_parent.sku, parent=dup_parent, children=())
        for dup_parent in extra_parents
    )
    for psku, kids_list in sorted(children_by_parent.items()):
        if psku not in seen_parents:
            kids = tuple(sorted(kids_list, key=_size_sort_key))
            families.append(
                VariationFamily(
                    parent_sku=psku,
                    parent=None,
                    children=kids,
                    extra_live_children=_extra_live_children_for(
                        psku, market_catalog_skus, live_children_by_parent
                    ),
                ),
            )
    return tuple(families), tuple(standalones)


def _extract_live_sources(live_snapshot: LiveMarketSnapshot | None) -> LiveSnapshotSources | None:
    if live_snapshot is None:
        return None
    return LiveSnapshotSources(
        clr_source=live_snapshot.clr_path.name if live_snapshot.clr_path is not None else None,
        all_listings_source=(
            live_snapshot.all_listings_path.name
            if live_snapshot.all_listings_path is not None
            else None
        ),
    )


def _index_validation_issues(
    issues: Sequence[ValidationIssue],
    known_skus: set[str],
) -> tuple[dict[str, list[ValidationIssue]], tuple[ValidationIssue, ...]]:
    val_by_sku: dict[str, list[ValidationIssue]] = {}
    unscoped: list[ValidationIssue] = []
    for iss in issues:
        if iss.sku and iss.sku in known_skus:
            val_by_sku.setdefault(iss.sku, []).append(iss)
        else:
            unscoped.append(iss)
    return val_by_sku, tuple(unscoped)


def _index_report_data(
    report: ProcessingReport | None,
) -> tuple[dict[str, SkuOutcome], set[str], dict[str, list[TriagedFinding]]]:
    if report is None:
        return {}, set(), {}
    findings_by_sku: dict[str, list[TriagedFinding]] = {}
    for tf in report.triaged_findings:
        findings_by_sku.setdefault(tf.finding.sku, []).append(tf)
    return (
        report.effective_sku_outcomes(),
        {st.sku for st in report.unexplained_error_skus},
        findings_by_sku,
    )


def _build_market_review(
    catalog: Catalog,
    country: str,
    *,
    record_action: str,
    profile: CatalogProfile | None,
    exclude_prefixes: tuple[str, ...],
    schema: TemplateSchema | None,
    report: ProcessingReport | None,
    live_snapshot: LiveMarketSnapshot | None = None,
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

    known_skus = {str(r.get("contribution_sku#1.value", "")).strip() for r in effective_rows}
    val_by_sku, unscoped_val = _index_validation_issues(
        validate_rows(effective_rows, schema, profile=profile), known_skus
    )
    outcomes_by_sku, unexplained_skus, findings_by_sku = _index_report_data(report)

    sku_objs: list[ReviewSku] = []
    for kept, excluded in partitioned:
        sku = str(kept.get("contribution_sku#1.value", "")).strip()
        live_overlay = (
            _build_sku_live_overlay(
                kept,
                excluded,
                live_snapshot.skus.get(sku),
                record_action=record_action,
                exclude_prefixes=exclude_prefixes,
            )
            if live_snapshot is not None
            else None
        )
        sku_objs.append(
            ReviewSku(
                sku=sku,
                attributes=kept,
                excluded_attributes=excluded,
                validation_issues=tuple(val_by_sku.get(sku, ())),
                upload_outcome=outcomes_by_sku.get(sku),
                report_findings=tuple(findings_by_sku.get(sku, ())),
                has_unexplained_report_error=sku in unexplained_skus,
                live=live_overlay,
            ),
        )

    families, standalones = _group_market_skus(
        sku_objs,
        live_children_by_parent=(
            live_snapshot.build_children_by_parent() if live_snapshot is not None else {}
        ),
    )
    return MarketReview(
        country=country,
        families=families,
        standalones=standalones,
        template_name=schema.path.name if schema is not None else None,
        unscoped_validation_issues=unscoped_val,
        report=report,
        record_action=record_action,
        live_sources=_extract_live_sources(live_snapshot),
    )


def build_catalog_review(
    catalog: Catalog,
    *,
    catalog_name: str | None = None,
    profile: CatalogProfile | None = None,
    record_action: str = "partial_update",
    exclude_prefixes: tuple[str, ...] = (),
    schemas: Sequence[TemplateSchema] = (),
    reports: Sequence[ProcessingReport] = (),
    live_snapshots: Sequence[LiveMarketSnapshot] = (),
) -> CatalogReview:
    """Build a pure-Python `CatalogReview` snapshot from loaded domain objects (no disk I/O)."""
    if catalog_name is not None and not catalog_name.strip():
        msg = "catalog_name override must be a non-empty string."
        raise ValueError(msg)
    resolved_name = (
        catalog_name.strip() if catalog_name is not None else (catalog.name or "catalog")
    )
    schema_map = _index_by_country(schemas, kind="template")
    report_map = _index_by_country(reports, kind="report")
    live_map = _index_by_country(live_snapshots, kind="live snapshot")
    markets = _enumerate_markets(catalog, schema_map, report_map, live_map)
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
    for cc, live_snap in sorted(live_map.items()):
        if cc not in market_set:
            unmatched.append(
                f"Live snapshot {live_snap.source_label} ({cc}) has no matching items in catalog."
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
            live_snapshot=live_map.get(cc),
        )
        for cc in markets
    )
    return CatalogReview(
        catalog_name=resolved_name,
        record_action=record_action,
        profile_name=profile.name if profile is not None else None,
        exclude_prefixes=tuple(p.strip() for p in exclude_prefixes if p.strip()),
        markets=market_reviews,
        unmatched_inputs=tuple(unmatched),
    )
