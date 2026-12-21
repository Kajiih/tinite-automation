"""Pure-Python canonical Amazon catalog engine (schema, import, validate, compile)."""

from __future__ import annotations

from amazon_catalog.catalog import Catalog, ProductItem
from amazon_catalog.compiler import (
    CompileResult,
    DiffReport,
    compile_to_template,
    diff_catalog_vs_template,
)
from amazon_catalog.importer import ImportResult, import_workbook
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
    CatalogReview,
    CollapsedSkuFinding,
    MarketReview,
    ReviewSku,
    VariationFamily,
    VariationMatrix,
    amazon_product_url,
    build_catalog_review,
    format_size_label,
)
from amazon_catalog.review_html import render_review_html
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
    "Catalog",
    "CatalogProfile",
    "CatalogReview",
    "CollapsedSkuFinding",
    "CompileResult",
    "DiffReport",
    "FieldTarget",
    "FindingGroup",
    "ImportResult",
    "MarketReview",
    "ProcessingFinding",
    "ProcessingReport",
    "ProductItem",
    "ProfileLayer",
    "ReviewSku",
    "SkuSubmissionStatus",
    "TemplateSchema",
    "TriagedFinding",
    "ValidationIssue",
    "VariationFamily",
    "VariationMatrix",
    "amazon_product_url",
    "attribute_group",
    "build_catalog_review",
    "compile_to_template",
    "diff_catalog_vs_template",
    "format_size_label",
    "import_workbook",
    "load_profile",
    "load_template_schema",
    "parse_processing_summary",
    "parse_sku_outcome",
    "render_review_html",
    "validate_rows",
]
