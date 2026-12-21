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
    parse_processing_summary,
    parse_sku_outcome,
)
from amazon_catalog.schema import TemplateSchema, attribute_group, load_template_schema
from amazon_catalog.validator import ValidationIssue, validate_rows

__all__ = [
    "Catalog",
    "CatalogProfile",
    "CompileResult",
    "DiffReport",
    "FieldTarget",
    "FindingGroup",
    "ImportResult",
    "ProcessingFinding",
    "ProcessingReport",
    "ProductItem",
    "ProfileLayer",
    "SkuSubmissionStatus",
    "TemplateSchema",
    "ValidationIssue",
    "attribute_group",
    "compile_to_template",
    "diff_catalog_vs_template",
    "import_workbook",
    "load_profile",
    "load_template_schema",
    "parse_processing_summary",
    "parse_sku_outcome",
    "validate_rows",
]
