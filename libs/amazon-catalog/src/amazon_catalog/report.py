"""Parser for Amazon Seller Central feedType=256 Processing Summary (.xlsm/.xlsx) workbooks."""

from __future__ import annotations

import zipfile
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from amazon_catalog.ooxml import list_sheets, read_shared_strings, read_sheet_rows
from amazon_catalog.schema import load_template_schema

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from amazon_catalog.ooxml import SheetEntry
    from amazon_catalog.schema import ColumnDef

FindingSeverity = Literal["error", "warning"]

_SUMMARY_SHEET_HINTS = (
    "verwerkte feed",
    "processing summary",
    "traitement du flux",
    "feed-verarbeitung",
    "elaborazione",
    "procesamiento",
    "podsumowanie",
    "przetwarzania",
    "sammanfattning",
    "flödesbearbet",
    "bearbetning",
    "overzicht",
    "summary",
    "résumé",
    "resume",
)

_WARNING_TOKENS = (
    "warning",
    "waarschuwing",
    "avertissement",
    "warnung",
    "avviso",
    "avvertenza",
    "attenzione",
    "advertencia",
    "ostrzeżenie",
    "varning",
)

_SUMMARY_ROW_PROCESSED = 4
_SUMMARY_ROW_SUCCEEDED = 5
_SUMMARY_ROW_OTHER_ERRORS = 6
_SUMMARY_ROW_FAILED = 7
_SUMMARY_ROW_WARNINGS = 8


@dataclass(frozen=True)
class ProcessingFinding:
    """Single error or warning reported by Amazon Seller Central for a SKU."""

    code: str
    severity: FindingSeverity
    raw_category: str
    store: str
    sku: str
    affected_field: str
    message: str

    def to_dict(self) -> dict[str, str]:
        """Serialize finding to a JSON-ready dictionary."""
        return {
            "code": self.code,
            "severity": self.severity,
            "raw_category": self.raw_category,
            "store": self.store,
            "sku": self.sku,
            "affected_field": self.affected_field,
            "message": self.message,
        }


@dataclass(frozen=True)
class SkuSubmissionStatus:
    """Per-SKU submission outcome extracted from the data sheet status columns."""

    sku: str
    status: str
    error_count: int
    suggestion_count: int
    product_id_type: str = ""
    product_id_value: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize SKU status to a JSON-ready dictionary."""
        return {
            "sku": self.sku,
            "product_id_type": self.product_id_type,
            "product_id_value": self.product_id_value,
            "status": self.status,
            "error_count": self.error_count,
            "suggestion_count": self.suggestion_count,
        }


@dataclass(frozen=True)
class ProcessingReport:
    """Structured summary of an Amazon Seller Central Processing Summary workbook."""

    path: Path
    country: str
    timestamp: str
    processed_count: int
    succeeded_count: int
    succeeded_with_other_errors_count: int
    failed_count: int
    warnings_count: int
    sku_statuses: tuple[SkuSubmissionStatus, ...]
    findings: tuple[ProcessingFinding, ...]

    @property
    def has_errors(self) -> bool:
        """True if any SKU failed, succeeded with other errors, or has an error finding."""
        return (
            self.failed_count > 0
            or self.succeeded_with_other_errors_count > 0
            or any(s.error_count > 0 for s in self.sku_statuses)
            or any(f.severity == "error" for f in self.findings)
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize report to a JSON-ready dictionary."""
        return {
            "file": self.path.name,
            "country": self.country,
            "timestamp": self.timestamp,
            "processed": self.processed_count,
            "succeeded": self.succeeded_count,
            "succeeded_with_other_errors": self.succeeded_with_other_errors_count,
            "failed": self.failed_count,
            "with_warnings": self.warnings_count,
            "sku_statuses": [s.to_dict() for s in self.sku_statuses],
            "findings": [f.to_dict() for f in self.findings],
        }


def _as_int(raw: str, default: int = 0) -> int:
    try:
        return int(float(raw.strip()))
    except ValueError:
        return default


def _classify_severity(raw_category: str) -> FindingSeverity:
    low = raw_category.strip().lower()
    if any(tok in low for tok in _WARNING_TOKENS):
        return "warning"
    return "error"


def _find_summary_sheet(sheets: Sequence[SheetEntry]) -> SheetEntry | None:
    for hint in _SUMMARY_SHEET_HINTS:
        for s in sheets:
            if hint in s.name.lower():
                return s
    return None


def _parse_summary_sheet(
    rows: Mapping[int, Mapping[int, str]],
) -> tuple[tuple[int, int, int, int, int], list[ProcessingFinding]]:
    counts = (
        _as_int(rows.get(_SUMMARY_ROW_PROCESSED, {}).get(5, "")),
        _as_int(rows.get(_SUMMARY_ROW_SUCCEEDED, {}).get(5, "")),
        _as_int(rows.get(_SUMMARY_ROW_OTHER_ERRORS, {}).get(5, "")),
        _as_int(rows.get(_SUMMARY_ROW_FAILED, {}).get(5, "")),
        _as_int(rows.get(_SUMMARY_ROW_WARNINGS, {}).get(5, "")),
    )

    findings: list[ProcessingFinding] = []
    in_sku_table = False
    for rnum in sorted(rows):
        rd = rows[rnum]
        c2 = rd.get(2, "").strip()
        c8 = rd.get(8, "").strip()
        if c2 == "#" and c8.upper() == "SKU":
            in_sku_table = True
            continue
        if not in_sku_table:
            continue
        if not c2.isdigit():
            if findings:
                break
            continue
        code = rd.get(3, "").strip()
        raw_cat = rd.get(4, "").strip()
        store = rd.get(5, "").strip()
        message = rd.get(6, "").strip()
        affected = rd.get(7, "").strip()
        sku = c8
        findings.append(
            ProcessingFinding(
                code=code,
                severity=_classify_severity(raw_cat),
                raw_category=raw_cat,
                store=store,
                sku=sku,
                affected_field=affected,
                message=message,
            ),
        )
    return counts, findings


def _parse_sku_statuses(
    path_name: str,
    data_rows: Mapping[int, Mapping[int, str]],
    data_row_start: int,
    cols: Mapping[str, ColumnDef],
) -> list[SkuSubmissionStatus]:
    sku_col = cols.get("contribution_sku#1.value")
    status_col = cols.get("::submission_status")
    err_col = cols.get("::number_of_attributes_with_errors")
    sug_col = cols.get("::number_of_attributes_with_other_suggestions")
    id_type_col = cols.get("amzn1.volt.ca.product_id_type")
    id_val_col = cols.get("amzn1.volt.ca.product_id_value")

    if sku_col is None or status_col is None:
        msg = (
            f"{path_name} does not contain Amazon Processing Summary status columns "
            "(expected ::submission_status and contribution_sku#1.value)."
        )
        raise ValueError(msg)

    statuses: list[SkuSubmissionStatus] = []
    for rnum in sorted(r for r in data_rows if r >= data_row_start):
        rd = data_rows[rnum]
        sku = rd.get(sku_col.index, "").strip()
        if not sku:
            continue
        raw_id_type = rd.get(id_type_col.index, "").strip() if id_type_col is not None else ""
        id_type = (
            id_type_col.aliases.to_canonical(raw_id_type)
            if id_type_col is not None and raw_id_type
            else raw_id_type
        )
        id_val = rd.get(id_val_col.index, "").strip() if id_val_col is not None else ""
        statuses.append(
            SkuSubmissionStatus(
                sku=sku,
                status=rd.get(status_col.index, "").strip(),
                error_count=_as_int(rd.get(err_col.index, "")) if err_col is not None else 0,
                suggestion_count=_as_int(rd.get(sug_col.index, "")) if sug_col is not None else 0,
                product_id_type=id_type,
                product_id_value=id_val,
            ),
        )
    return statuses


def parse_processing_summary(path: Path) -> ProcessingReport:
    """Parse an Amazon Seller Central Processing Summary `.xlsm` or `.xlsx` workbook."""
    schema = load_template_schema(path)
    with zipfile.ZipFile(path, "r") as zf:
        sheets = list_sheets(zf)
        sst = read_shared_strings(zf)
        data_rows = read_sheet_rows(zf, schema.sheet_zip_path, shared_strings=sst)
        sku_statuses = _parse_sku_statuses(
            path.name, data_rows, schema.data_row, schema.columns_by_canonical
        )

        summary_sheet = _find_summary_sheet(sheets)
        if summary_sheet is not None:
            summary_rows = read_sheet_rows(zf, summary_sheet.zip_path, shared_strings=sst)
            counts, findings = _parse_summary_sheet(summary_rows)
        else:
            failed = sum(1 for s in sku_statuses if s.error_count > 0)
            counts = (
                len(sku_statuses),
                len(sku_statuses) - failed,
                0,
                failed,
                sum(1 for s in sku_statuses if s.suggestion_count > 0),
            )
            findings = []

    processed, succeeded, other_err, failed, warnings = counts
    return ProcessingReport(
        path=path,
        country=schema.country,
        timestamp=schema.timestamp,
        processed_count=processed,
        succeeded_count=succeeded,
        succeeded_with_other_errors_count=other_err,
        failed_count=failed,
        warnings_count=warnings,
        sku_statuses=tuple(sku_statuses),
        findings=tuple(findings),
    )
