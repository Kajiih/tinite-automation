"""Pure-Python canonical Amazon catalog engine (schema, import, validate, compile)."""

from __future__ import annotations

from amazon_catalog.board import (
    BoardBuildResult,
    BoardCatalogSpec,
    BoardLiveSpec,
    BoardSpec,
    build_board_from_manifest,
    load_board_manifest,
)
from amazon_catalog.catalog import Catalog, ProductItem
from amazon_catalog.compiler import (
    CompileResult,
    DiffReport,
    compile_to_template,
    diff_catalog_vs_template,
)
from amazon_catalog.importer import ImportResult, import_workbook
from amazon_catalog.live import (
    LiveMarketSnapshot,
    LiveSkuRecord,
    merge_live_snapshots,
    parse_all_listings_report,
    parse_clr,
)
from amazon_catalog.profile import CatalogProfile, ProfileLayer, load_profile
from amazon_catalog.report import (
    FieldTarget,
    FindingGroup,
    ProcessingFinding,
    ProcessingReport,
    SkuSubmissionStatus,
    TriagedFinding,
    parse_processing_summary,
    parse_sku_outcome,
)
from amazon_catalog.review import (
    AttributeCoverageGap,
    BoardReview,
    CatalogReview,
    CollapsedSkuFinding,
    LiveFieldDiff,
    LiveSnapshotSources,
    MarketLiveSummary,
    MarketReview,
    ReviewSku,
    SkuLiveOverlay,
    VariationFamily,
    VariationMatrix,
    amazon_product_url,
    build_catalog_review,
    format_size_label,
)
from amazon_catalog.review_html import render_board_html, render_review_html
from amazon_catalog.schema import (
    COUNTRY_TO_AMAZON_DOMAIN,
    TemplateSchema,
    attribute_group,
    load_template_schema,
)
from amazon_catalog.validator import ValidationIssue, validate_rows

__all__ = [
    "COUNTRY_TO_AMAZON_DOMAIN",
    "AttributeCoverageGap",
    "BoardBuildResult",
    "BoardCatalogSpec",
    "BoardLiveSpec",
    "BoardReview",
    "BoardSpec",
    "Catalog",
    "CatalogProfile",
    "CatalogReview",
    "CollapsedSkuFinding",
    "CompileResult",
    "DiffReport",
    "FieldTarget",
    "FindingGroup",
    "ImportResult",
    "LiveFieldDiff",
    "LiveMarketSnapshot",
    "LiveSkuRecord",
    "LiveSnapshotSources",
    "MarketLiveSummary",
    "MarketReview",
    "ProcessingFinding",
    "ProcessingReport",
    "ProductItem",
    "ProfileLayer",
    "ReviewSku",
    "SkuLiveOverlay",
    "SkuSubmissionStatus",
    "TemplateSchema",
    "TriagedFinding",
    "ValidationIssue",
    "VariationFamily",
    "VariationMatrix",
    "amazon_product_url",
    "attribute_group",
    "build_board_from_manifest",
    "build_catalog_review",
    "compile_to_template",
    "diff_catalog_vs_template",
    "format_size_label",
    "import_workbook",
    "load_board_manifest",
    "load_profile",
    "load_template_schema",
    "merge_live_snapshots",
    "parse_all_listings_report",
    "parse_clr",
    "parse_processing_summary",
    "parse_sku_outcome",
    "render_board_html",
    "render_review_html",
    "validate_rows",
]
