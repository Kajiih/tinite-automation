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
from amazon_catalog.report import (
    ProcessingFinding,
    ProcessingReport,
    SkuSubmissionStatus,
    parse_processing_summary,
)
from amazon_catalog.schema import TemplateSchema, load_template_schema
from amazon_catalog.validator import ValidationIssue, validate_rows

__all__ = [
    "Catalog",
    "CompileResult",
    "DiffReport",
    "ImportResult",
    "ProcessingFinding",
    "ProcessingReport",
    "ProductItem",
    "SkuSubmissionStatus",
    "TemplateSchema",
    "ValidationIssue",
    "compile_to_template",
    "diff_catalog_vs_template",
    "import_workbook",
    "load_template_schema",
    "parse_processing_summary",
    "validate_rows",
]
