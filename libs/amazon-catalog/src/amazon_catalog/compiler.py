"""Schema diffing and lossless compilation from Canonical Catalog -> Amazon feedType=256 .xlsm."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from amazon_catalog.ooxml import write_rows_surgically
from amazon_catalog.schema import load_template_schema
from amazon_catalog.validator import validate_rows

if TYPE_CHECKING:
    from pathlib import Path

    from amazon_catalog.catalog import Catalog, ProductItem, ScalarValue
    from amazon_catalog.profile import CatalogProfile
    from amazon_catalog.schema import TemplateSchema
    from amazon_catalog.validator import ValidationIssue


@dataclass(frozen=True)
class DiffReport:
    """Comparison of a canonical Catalog against a target Amazon template schema."""

    country: str
    template_timestamp: str
    mapped_attributes: tuple[str, ...]
    unmapped_catalog_attributes: tuple[str, ...]
    missing_required_attributes: tuple[tuple[str, str, str], ...] = field(default_factory=tuple)
    issues: tuple[ValidationIssue, ...] = field(default_factory=tuple)
    skipped_items: int = 0


@dataclass(frozen=True)
class CompileResult:
    """Result of compiling a canonical Catalog into a fresh Amazon template copy."""

    output_path: Path
    country: str
    row_count: int
    issues: tuple[ValidationIssue, ...]
    skipped_items: int = 0


_PROTECTED_ROW_KEYS: frozenset[str] = frozenset({
    "contribution_sku#1.value",
    "product_type#1.value",
    "::record_action",
    "parentage_level#1.value",
    "child_parent_sku_relationship#1.parent_sku",
    "child_parent_sku_relationship#1.child_relationship_type",
    "variation_theme#1.name",
})


def partition_excluded_attributes(
    row: dict[str, ScalarValue],
    exclude_prefixes: tuple[str, ...],
) -> tuple[dict[str, ScalarValue], dict[str, ScalarValue]]:
    """Split `row` into `(kept, excluded)` while always retaining `_PROTECTED_ROW_KEYS`."""
    if not exclude_prefixes:
        return dict(row), {}
    cleaned = tuple(p.strip() for p in exclude_prefixes if p.strip())
    if not cleaned:
        return dict(row), {}
    kept: dict[str, ScalarValue] = {}
    excluded: dict[str, ScalarValue] = {}
    for k, v in row.items():
        if k in _PROTECTED_ROW_KEYS or not k.startswith(cleaned):
            kept[k] = v
        else:
            excluded[k] = v
    return kept, excluded


def _apply_exclude_prefixes(
    row: dict[str, ScalarValue],
    exclude_prefixes: tuple[str, ...],
) -> dict[str, ScalarValue]:
    kept, _ = partition_excluded_attributes(row, exclude_prefixes)
    return kept


def resolve_marketplace_rows(
    catalog: Catalog,
    country: str,
    *,
    record_action: str = "partial_update",
    profile: CatalogProfile | None = None,
    exclude_prefixes: tuple[str, ...] = (),
) -> tuple[list[dict[str, ScalarValue]], int]:
    """Select items targeting `country`, resolve attributes with `profile`, and apply excludes."""
    selected_items, skipped = _select_marketplace_items(catalog, country)
    resolved_rows = [
        _apply_exclude_prefixes(
            item.resolved_attributes(country, record_action=record_action, profile=profile),
            exclude_prefixes,
        )
        for item in selected_items
    ]
    return resolved_rows, skipped


def _select_marketplace_items(catalog: Catalog, country: str) -> tuple[list[ProductItem], int]:
    """Select items targeting `country` (plus shared-only items with empty `marketplaces`)."""
    target = country.upper()
    selected = [
        item
        for item in catalog.items
        if not item.marketplaces or any(k.upper() == target for k in item.marketplaces)
    ]
    if catalog.items and not selected:
        available = sorted({k.upper() for item in catalog.items for k in item.marketplaces})
        avail_str = ", ".join(available) or "none"
        msg = f"No catalog items target marketplace {target!r} (catalog markets: {avail_str})."
        raise ValueError(msg)
    return selected, len(catalog.items) - len(selected)


def diff_catalog_vs_template(
    catalog: Catalog,
    template_path: Path,
    *,
    record_action: str = "partial_update",
    profile: CatalogProfile | None = None,
    exclude_prefixes: tuple[str, ...] = (),
) -> DiffReport:
    """Diff a canonical Catalog against a target Amazon template and run pre-upload validation."""
    schema = load_template_schema(template_path)
    resolved_rows, skipped = resolve_marketplace_rows(
        catalog,
        schema.country,
        record_action=record_action,
        profile=profile,
        exclude_prefixes=exclude_prefixes,
    )
    used_keys = {k for row in resolved_rows for k in row}
    mapped = tuple(sorted(k for k in used_keys if k in schema.columns_by_canonical))
    unmapped = tuple(sorted(k for k in used_keys if k not in schema.columns_by_canonical))

    missing_req: list[tuple[str, str, str]] = []
    for ckey, cdef in sorted(schema.columns_by_canonical.items()):
        if cdef.is_required and ckey not in used_keys:
            missing_req.append((ckey, cdef.label, cdef.required))

    issues = tuple(validate_rows(resolved_rows, schema, profile=profile))
    return DiffReport(
        country=schema.country,
        template_timestamp=schema.timestamp,
        mapped_attributes=mapped,
        unmapped_catalog_attributes=unmapped,
        missing_required_attributes=tuple(missing_req),
        issues=issues,
        skipped_items=skipped,
    )


def compile_to_template(
    catalog: Catalog,
    template_path: Path,
    output_path: Path,
    *,
    record_action: str = "partial_update",
    allow_errors: bool = False,
    profile: CatalogProfile | None = None,
    exclude_prefixes: tuple[str, ...] = (),
) -> CompileResult:
    """Compile a canonical Catalog into a fresh Amazon `feedType=256` `.xlsm` copy."""
    schema: TemplateSchema = load_template_schema(template_path)
    if schema.fmt != "feedType256":
        msg = f"Target must be feedType=256 (.xlsm), got {schema.fmt} ({template_path.name})."
        raise ValueError(msg)

    resolved_rows, skipped = resolve_marketplace_rows(
        catalog,
        schema.country,
        record_action=record_action,
        profile=profile,
        exclude_prefixes=exclude_prefixes,
    )
    issues = validate_rows(resolved_rows, schema, profile=profile)
    errors = [iss for iss in issues if iss.severity == "error"]
    if errors and not allow_errors:
        summary = "\n".join(f"  [{e.code}] {e.sku} ({e.attribute}): {e.message}" for e in errors)
        msg = f"Refusing to compile due to {len(errors)} validation error(s):\n{summary}"
        raise ValueError(msg)

    sheet_rows: list[dict[int, str | float]] = []
    for row in resolved_rows:
        cells: dict[int, str | float] = {}
        for ckey, val in row.items():
            col_def = schema.columns_by_canonical.get(ckey)
            if col_def is None:
                continue
            cells[col_def.index] = schema.localize(ckey, value=val)
        sheet_rows.append(cells)

    write_rows_surgically(
        template_path,
        output_path,
        sheet_zip_path=schema.sheet_zip_path,
        data_row_start=schema.data_row,
        rows=sheet_rows,
    )
    return CompileResult(
        output_path=output_path,
        country=schema.country,
        row_count=len(sheet_rows),
        issues=tuple(issues),
        skipped_items=skipped,
    )
