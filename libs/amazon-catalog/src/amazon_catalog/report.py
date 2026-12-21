"""Parser and triage model for Amazon feedType=256 Processing Summary workbooks."""

from __future__ import annotations

import re
import unicodedata
import zipfile
from dataclasses import dataclass
from itertools import starmap
from typing import TYPE_CHECKING, Any, Literal

from amazon_catalog.ooxml import (
    col_ref_to_index,
    list_sheets,
    read_shared_strings,
    read_sheet_rows,
)
from amazon_catalog.schema import attribute_group, load_template_schema

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from amazon_catalog.ooxml import SheetEntry
    from amazon_catalog.schema import ColumnDef, TemplateSchema

FindingSeverity = Literal["error", "warning"]
SkuOutcome = Literal["succeeded", "succeeded_with_other_errors", "failed", "unknown"]
FieldProvenance = Literal["cell_submitted", "group_submitted", "untouched"]
GroupProvenance = Literal["submitted", "unmapped", "untouched"]
FindingDisposition = Literal["blocking", "actionable", "pending", "untouched", "advisory"]

_SUMMARY_SHEET_HINTS = (
    "verwerkte feed",
    "processing summary",
    "traitement du flux",
    "feed-verarbeitung",
    "feedverarbe",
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

_WARNING_TOKEN_RE = re.compile(
    r"\b(?:warnings?|waarschuwing(?:en)?|avertissements?|warnung(?:en)?|achtung|"
    r"avvis[oi]|avvertenz[ae]|attenzione|advertencias?|ostrzeżeni[ae]|ostrzezeni[ae]|"
    r"varning(?:ar)?)\b",
    re.IGNORECASE,
)

_OTHER_ERROR_PAREN_RE = re.compile(
    r"\b(?:error|errors|errores|erreur|erreurs|fehler|fout|fouten|błąd|blad|błędy|bledy|fel|"
    r"errore|errori|other|autre|autres|ander|andere|inny|inne|annat|andra|otro|otros|"
    r"altro|altri)\b",
    re.IGNORECASE,
)

_SUCCESS_BASES: frozenset[str] = frozenset({
    "success",
    "succeeded",
    "succès",
    "succes",
    "erfolg",
    "erfolgreich",
    "completado correctamente",
    "correcto",
    "éxito",
    "exito",
    "operazione riuscita",
    "riuscito",
    "successo",
    "powodzenie",
    "framgång",
    "framgang",
    "lyckades",
    "slutförd",
    "slutford",
    "geslaagd",
})

_FAILED_BASES: frozenset[str] = frozenset({
    "error",
    "failed",
    "incomplete",
    "erreur",
    "échec",
    "echec",
    "incomplet",
    "fehler",
    "fehlgeschlagen",
    "unvollständig",
    "fout",
    "mislukt",
    "onvolledig",
    "błąd",
    "blad",
    "niepowodzenie",
    "niekompletny",
    "fel",
    "misslyckades",
    "ofullständig",
    "errore",
    "non riuscito",
    "incompleto",
    "fallido",
})

_SUMMARY_STATUS_COLUMNS: frozenset[str] = frozenset({
    "::submission_status",
    "::number_of_attributes_with_errors",
    "::number_of_attributes_with_other_suggestions",
})

# Amazon codes representing genuine async/wait platform reviews (not catalog bugs).
_PENDING_ASYNC_CODES: frozenset[str] = frozenset({"100521"})

_TRAILING_CELL_RE = re.compile(r"\(([A-Z]{1,3})(\d+)\)\s*$")
_BARE_CELL_RE = re.compile(r"^([A-Z]{1,3})(\d+)$")
_PAREN_QUALIFIER_RE = re.compile(r"^(.*?)\s*\(([^()]+)\)\s*$")

_SUMMARY_ROW_PROCESSED = 4
_SUMMARY_ROW_SUCCEEDED = 5
_SUMMARY_ROW_OTHER_ERRORS = 6
_SUMMARY_ROW_FAILED = 7
_SUMMARY_ROW_WARNINGS = 8

_OUTCOME_WORST_RANK: dict[SkuOutcome, int] = {
    "failed": 3,
    "unknown": 2,
    "succeeded_with_other_errors": 1,
    "succeeded": 0,
}

_DISPOSITION_ORDER: dict[FindingDisposition, int] = {
    "blocking": 0,
    "actionable": 1,
    "pending": 2,
    "untouched": 3,
    "advisory": 4,
}

_PROVENANCE_ORDER: dict[GroupProvenance, int] = {
    "submitted": 0,
    "unmapped": 1,
    "untouched": 2,
}


def parse_sku_outcome(raw_status: str) -> SkuOutcome:
    """Parse a localized Seller Central `::submission_status` cell into a canonical outcome."""
    norm = " ".join(unicodedata.normalize("NFKC", raw_status).split())
    if not norm:
        return "unknown"

    paren = ""
    m = _PAREN_QUALIFIER_RE.match(norm)
    if m is not None:
        base_raw, paren = m.group(1), m.group(2).strip()
    else:
        base_raw = norm
    base = base_raw.rstrip("!. ").strip().casefold()

    if base in _FAILED_BASES:
        return "failed"
    if base in _SUCCESS_BASES:
        if paren and not _WARNING_TOKEN_RE.search(paren) and _OTHER_ERROR_PAREN_RE.search(paren):
            return "succeeded_with_other_errors"
        return "succeeded"
    return "unknown"


@dataclass(frozen=True)
class FieldTarget:
    """Resolved template column and feed-submission provenance for a finding."""

    canonical_key: str
    provenance: FieldProvenance

    def __post_init__(self) -> None:
        """Validate that `canonical_key` is non-empty."""
        if not self.canonical_key.strip():
            msg = "FieldTarget.canonical_key must be non-empty."
            raise ValueError(msg)

    @property
    def attribute_group(self) -> str:
        """Root attribute family derived from `canonical_key`."""
        return attribute_group(self.canonical_key)

    @property
    def submitted(self) -> bool:
        """True when our feed populated this cell or a sibling in its attribute group."""
        return self.provenance != "untouched"

    def to_dict(self) -> dict[str, Any]:
        """Serialize target provenance to a JSON-ready dictionary."""
        return {
            "canonical_key": self.canonical_key,
            "attribute_group": self.attribute_group,
            "provenance": self.provenance,
            "submitted": self.submitted,
        }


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
    target: FieldTarget | None = None
    row_num: int | None = None

    @property
    def group_provenance(self) -> GroupProvenance:
        """Coarse provenance bucket (`submitted`, `unmapped`, or `untouched`)."""
        if self.target is None:
            return "unmapped"
        return "submitted" if self.target.submitted else "untouched"

    def to_dict(self, *, disposition: FindingDisposition | None = None) -> dict[str, Any]:
        """Serialize finding to a JSON-ready dictionary."""
        out: dict[str, Any] = {
            "code": self.code,
            "severity": self.severity,
            "raw_category": self.raw_category,
            "store": self.store,
            "sku": self.sku,
            "affected_field": self.affected_field,
            "message": self.message,
            "provenance": self.group_provenance,
            "target": self.target.to_dict() if self.target is not None else None,
        }
        if disposition is not None:
            out["disposition"] = disposition
        return out


@dataclass(frozen=True)
class SkuSubmissionStatus:
    """Per-SKU submission outcome extracted from the data sheet status columns."""

    sku: str
    status: str
    error_count: int
    suggestion_count: int
    product_id_type: str = ""
    product_id_value: str = ""
    row_num: int | None = None

    @property
    def outcome(self) -> SkuOutcome:
        """Canonical outcome derived from the localized `status` string."""
        return parse_sku_outcome(self.status)

    def to_dict(self) -> dict[str, Any]:
        """Serialize SKU status to a JSON-ready dictionary."""
        return {
            "sku": self.sku,
            "product_id_type": self.product_id_type,
            "product_id_value": self.product_id_value,
            "status": self.status,
            "outcome": self.outcome,
            "error_count": self.error_count,
            "suggestion_count": self.suggestion_count,
        }


@dataclass(frozen=True)
class TriagedFinding:
    """Single `ProcessingFinding` paired with its report-level `FindingDisposition`."""

    finding: ProcessingFinding
    disposition: FindingDisposition

    def to_dict(self) -> dict[str, Any]:
        """Serialize finding with its derived disposition."""
        return self.finding.to_dict(disposition=self.disposition)


@dataclass(frozen=True)
class FindingGroup:
    """Deduplicated triage group collapsing attribute-family fan-out in a report."""

    disposition: FindingDisposition
    provenance: GroupProvenance
    code: str
    attribute_group: str | None
    skus: tuple[str, ...]
    attributes: tuple[str, ...]
    raw_count: int
    sample_message: str

    def __post_init__(self) -> None:
        """Enforce that `attribute_group` is `None` iff `provenance == 'unmapped'`."""
        if (self.provenance == "unmapped") != (self.attribute_group is None):
            msg = (
                "FindingGroup.attribute_group must be None if and only if provenance == 'unmapped'."
            )
            raise ValueError(msg)

    def to_dict(self) -> dict[str, Any]:
        """Serialize grouped finding to a JSON-ready dictionary."""
        return {
            "disposition": self.disposition,
            "provenance": self.provenance,
            "code": self.code,
            "attribute_group": self.attribute_group,
            "sku_count": len(self.skus),
            "raw_count": self.raw_count,
            "skus": list(self.skus),
            "attributes": list(self.attributes),
            "sample_message": self.sample_message,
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
    has_summary_sheet: bool = True

    @property
    def has_errors(self) -> bool:
        """True if any SKU failed, succeeded with other errors, or has an error finding."""
        return (
            self.failed_count > 0
            or self.succeeded_with_other_errors_count > 0
            or any(s.error_count > 0 for s in self.sku_statuses)
            or any(f.severity == "error" for f in self.findings)
        )

    def _can_cross_check_unknown_status(self) -> bool:
        return (
            self.has_summary_sheet
            and self.processed_count > 0
            and self.failed_count == 0
            and (self.succeeded_count + self.succeeded_with_other_errors_count)
            == self.processed_count
        )

    def _effective_status_outcome(self, status: SkuSubmissionStatus) -> SkuOutcome:
        raw_out = status.outcome
        if raw_out != "unknown":
            return raw_out
        if status.status.strip() and self._can_cross_check_unknown_status():
            return "succeeded_with_other_errors" if status.error_count > 0 else "succeeded"
        return "unknown"

    def _build_outcome_lookups(
        self,
    ) -> tuple[dict[tuple[str, int], SkuOutcome], dict[str, SkuOutcome]]:
        by_row: dict[tuple[str, int], SkuOutcome] = {}
        worst_by_sku: dict[str, SkuOutcome] = {}
        for st in self.sku_statuses:
            eff = self._effective_status_outcome(st)
            if st.row_num is not None:
                by_row[st.sku, st.row_num] = eff
            prev = worst_by_sku.get(st.sku)
            if prev is None or _OUTCOME_WORST_RANK[eff] > _OUTCOME_WORST_RANK[prev]:
                worst_by_sku[st.sku] = eff
        return by_row, worst_by_sku

    @staticmethod
    def _finding_disposition(
        finding: ProcessingFinding,
        by_row: Mapping[tuple[str, int], SkuOutcome],
        worst_by_sku: Mapping[str, SkuOutcome],
    ) -> FindingDisposition:
        if finding.severity == "warning":
            return "advisory"
        if finding.row_num is not None and (finding.sku, finding.row_num) in by_row:
            sku_out = by_row[finding.sku, finding.row_num]
        else:
            sku_out = worst_by_sku.get(finding.sku, "unknown")
        if sku_out in {"failed", "unknown"}:
            return "blocking"
        if finding.code in _PENDING_ASYNC_CODES:
            return "pending"
        if finding.target is not None and not finding.target.submitted:
            return "untouched"
        return "actionable"

    def _grouped_with_lookups(
        self,
        by_row: Mapping[tuple[str, int], SkuOutcome],
        worst_by_sku: Mapping[str, SkuOutcome],
    ) -> tuple[FindingGroup, ...]:
        if not self.findings:
            return ()
        buckets: dict[
            tuple[FindingDisposition, GroupProvenance, str, str | None],
            list[ProcessingFinding],
        ] = {}
        for f in self.findings:
            disp = self._finding_disposition(f, by_row, worst_by_sku)
            prov = f.group_provenance
            grp = f.target.attribute_group if f.target is not None else None
            buckets.setdefault((disp, prov, f.code, grp), []).append(f)

        groups = list(starmap(_assemble_finding_group, buckets.items()))
        groups.sort(
            key=lambda g: (
                _DISPOSITION_ORDER[g.disposition],
                _PROVENANCE_ORDER[g.provenance],
                -len(g.skus),
                -g.raw_count,
                g.code,
                g.attribute_group or "",
            ),
        )
        return tuple(groups)

    def effective_sku_outcomes(self) -> dict[str, SkuOutcome]:
        """Return worst-case effective `SkuOutcome` per SKU (including guarded cross-checks)."""
        _, worst_by_sku = self._build_outcome_lookups()
        return worst_by_sku

    @property
    def triaged_findings(self) -> tuple[TriagedFinding, ...]:
        """Pair every `ProcessingFinding` with its derived `FindingDisposition`."""
        if not self.findings:
            return ()
        by_row, worst_by_sku = self._build_outcome_lookups()
        return tuple(
            TriagedFinding(
                finding=f,
                disposition=self._finding_disposition(f, by_row, worst_by_sku),
            )
            for f in self.findings
        )

    @property
    def grouped_findings(self) -> tuple[FindingGroup, ...]:
        """Derive deduplicated triage groups from `findings` and `sku_statuses`."""
        if not self.findings:
            return ()
        by_row, worst_by_sku = self._build_outcome_lookups()
        return self._grouped_with_lookups(by_row, worst_by_sku)

    @property
    def unexplained_error_skus(self) -> tuple[SkuSubmissionStatus, ...]:
        """SKUs reporting errors or non-clean outcomes with zero matching error findings."""
        row_error_keys = {
            (f.sku, f.row_num)
            for f in self.findings
            if f.severity == "error" and f.row_num is not None
        }
        unscoped_error_skus = {
            f.sku for f in self.findings if f.severity == "error" and f.row_num is None
        }
        any_error_skus = {f.sku for f in self.findings if f.severity == "error"}

        out: list[SkuSubmissionStatus] = []
        for st in self.sku_statuses:
            eff = self._effective_status_outcome(st)
            needs_explanation = (
                st.error_count > 0
                or eff in {"failed", "succeeded_with_other_errors"}
                or (eff == "unknown" and bool(st.status.strip()))
            )
            if not needs_explanation:
                continue
            if st.row_num is not None:
                explained = (st.sku, st.row_num) in row_error_keys or st.sku in unscoped_error_skus
            else:
                explained = st.sku in any_error_skus
            if not explained:
                out.append(st)
        return tuple(out)

    @property
    def unknown_status_values(self) -> tuple[str, ...]:
        """Distinct non-empty raw `::submission_status` values not matched by any locale."""
        return tuple(
            sorted({
                st.status.strip()
                for st in self.sku_statuses
                if st.status.strip() and st.outcome == "unknown"
            })
        )

    def _has_unexplained_summary_errors_for(self, groups: Sequence[FindingGroup]) -> bool:
        if self.failed_count > 0 and not any(g.disposition == "blocking" for g in groups):
            return True
        return self.succeeded_with_other_errors_count > 0 and not any(
            f.severity == "error" for f in self.findings
        )

    @property
    def has_unexplained_summary_errors(self) -> bool:
        """True when summary counts report failures/other_errors lacking matching findings."""
        return self._has_unexplained_summary_errors_for(self.grouped_findings)

    @property
    def has_actionable_errors(self) -> bool:
        """True if the batch has blocking/actionable findings or unexplained errors."""
        groups = self.grouped_findings
        return (
            any(g.disposition in {"blocking", "actionable"} for g in groups)
            or bool(self.unexplained_error_skus)
            or self._has_unexplained_summary_errors_for(groups)
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize report to a JSON-ready dictionary."""
        by_row, worst_by_sku = self._build_outcome_lookups()
        groups = self._grouped_with_lookups(by_row, worst_by_sku)
        unexplained = self.unexplained_error_skus
        has_unexplained_summary = self._has_unexplained_summary_errors_for(groups)
        has_actionable = (
            any(g.disposition in {"blocking", "actionable"} for g in groups)
            or bool(unexplained)
            or has_unexplained_summary
        )
        return {
            "file": self.path.name,
            "country": self.country,
            "timestamp": self.timestamp,
            "processed": self.processed_count,
            "succeeded": self.succeeded_count,
            "succeeded_with_other_errors": self.succeeded_with_other_errors_count,
            "failed": self.failed_count,
            "with_warnings": self.warnings_count,
            "has_actionable_errors": has_actionable,
            "has_unexplained_summary_errors": has_unexplained_summary,
            "unknown_statuses": list(self.unknown_status_values),
            "unexplained_error_skus": [s.to_dict() for s in unexplained],
            "sku_statuses": [s.to_dict() for s in self.sku_statuses],
            "findings": [
                f.to_dict(disposition=self._finding_disposition(f, by_row, worst_by_sku))
                for f in self.findings
            ],
            "grouped_findings": [g.to_dict() for g in groups],
        }


def _assemble_finding_group(
    key: tuple[FindingDisposition, GroupProvenance, str, str | None],
    items: list[ProcessingFinding],
) -> FindingGroup:
    disp, prov, code, attr_grp = key
    skus = tuple(dict.fromkeys(f.sku for f in items))
    cell_first = sorted(
        items,
        key=lambda f: (
            0 if (f.target is not None and f.target.provenance == "cell_submitted") else 1
        ),
    )
    attrs = tuple(
        dict.fromkeys(
            (f.target.canonical_key if f.target is not None else f.affected_field)
            for f in cell_first
            if (f.target is not None or f.affected_field)
        )
    )
    sample_msg = next((f.message for f in cell_first if f.message), "")
    return FindingGroup(
        disposition=disp,
        provenance=prov,
        code=code,
        attribute_group=attr_grp,
        skus=skus,
        attributes=attrs,
        raw_count=len(items),
        sample_message=sample_msg,
    )


def _as_int(raw: str, default: int = 0) -> int:
    try:
        return int(float(raw.strip()))
    except ValueError:
        return default


def _classify_severity(raw_category: str) -> FindingSeverity:
    if _WARNING_TOKEN_RE.search(raw_category):
        return "warning"
    return "error"


def _find_summary_sheet(sheets: Sequence[SheetEntry]) -> SheetEntry | None:
    for hint in _SUMMARY_SHEET_HINTS:
        for s in sheets:
            if hint in s.name.lower():
                return s
    return None


def _parse_cell_ref(affected_field: str) -> tuple[int, int] | None:
    text = affected_field.strip()
    m = _TRAILING_CELL_RE.search(text) or _BARE_CELL_RE.fullmatch(text)
    if m is None:
        return None
    col_idx = col_ref_to_index(m.group(1))
    row_num = int(m.group(2))
    return (col_idx, row_num) if col_idx > 0 else None


class _ProvenanceIndex:
    """Precomputed row/column/group occupancy for one Processing Summary data sheet."""

    def __init__(
        self,
        schema: TemplateSchema,
        data_rows: Mapping[int, Mapping[int, str]],
    ) -> None:
        self._schema = schema
        sku_col = schema.columns_by_canonical.get("contribution_sku#1.value")
        self._sku_col_idx = sku_col.index if sku_col is not None else -1
        self._row_sku: dict[int, str] = {}
        sku_rows: dict[str, list[int]] = {}
        self._populated_cols: dict[int, frozenset[int]] = {}
        self._populated_groups: dict[int, frozenset[str]] = {}

        for rnum, rd in data_rows.items():
            if rnum < schema.data_row:
                continue
            sku = rd.get(self._sku_col_idx, "").strip() if self._sku_col_idx > 0 else ""
            if sku:
                self._row_sku[rnum] = sku
                sku_rows.setdefault(sku, []).append(rnum)
            pop_cols: set[int] = set()
            pop_groups: set[str] = set()
            for col_idx, raw_val in rd.items():
                if not raw_val.strip():
                    continue
                cdef = schema.columns_by_index.get(col_idx)
                if cdef is None or cdef.canonical_key in _SUMMARY_STATUS_COLUMNS:
                    continue
                pop_cols.add(col_idx)
                pop_groups.add(cdef.attribute_group)
            self._populated_cols[rnum] = frozenset(pop_cols)
            self._populated_groups[rnum] = frozenset(pop_groups)

        self._unique_sku_row: dict[str, int] = {
            sku: rnums[0] for sku, rnums in sku_rows.items() if len(rnums) == 1
        }

    def resolve(self, sku: str, affected_field: str) -> tuple[FieldTarget | None, int | None]:
        parsed = _parse_cell_ref(affected_field)
        if parsed is None:
            return None, self._unique_sku_row.get(sku)
        col_idx, ref_row = parsed
        # Accept (col_idx, ref_row) ONLY when ref_row actually belongs to `sku`; otherwise fail
        # closed so incidental parentheticals like "(B12)" or "(E14)" never misbind a column.
        if self._row_sku.get(ref_row) != sku:
            return None, self._unique_sku_row.get(sku)

        cdef = self._schema.columns_by_index.get(col_idx)
        if (
            cdef is None
            or not cdef.canonical_key.strip()
            or cdef.canonical_key in _SUMMARY_STATUS_COLUMNS
        ):
            return None, ref_row

        if col_idx in self._populated_cols.get(ref_row, frozenset()):
            prov: FieldProvenance = "cell_submitted"
        elif cdef.attribute_group in self._populated_groups.get(ref_row, frozenset()):
            prov = "group_submitted"
        else:
            prov = "untouched"
        return FieldTarget(canonical_key=cdef.canonical_key, provenance=prov), ref_row


def _parse_summary_sheet(
    rows: Mapping[int, Mapping[int, str]],
    provenance: _ProvenanceIndex,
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
        target, matched_row = provenance.resolve(sku, affected)
        findings.append(
            ProcessingFinding(
                code=code,
                severity=_classify_severity(raw_cat),
                raw_category=raw_cat,
                store=store,
                sku=sku,
                affected_field=affected,
                message=message,
                target=target,
                row_num=matched_row,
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
                row_num=rnum,
            ),
        )
    return statuses


def _counts_from_sku_statuses(
    sku_statuses: Sequence[SkuSubmissionStatus],
) -> tuple[int, int, int, int, int]:
    failed = 0
    other_err = 0
    succeeded = 0
    for st in sku_statuses:
        out = st.outcome
        if out == "failed" or (
            out == "unknown" and (st.error_count > 0 or bool(st.status.strip()))
        ):
            failed += 1
        elif out == "succeeded_with_other_errors" or (out == "succeeded" and st.error_count > 0):
            other_err += 1
        else:
            succeeded += 1
    warnings = sum(1 for st in sku_statuses if st.suggestion_count > 0)
    return len(sku_statuses), succeeded, other_err, failed, warnings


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
            provenance = _ProvenanceIndex(schema, data_rows)
            summary_rows = read_sheet_rows(zf, summary_sheet.zip_path, shared_strings=sst)
            counts, findings = _parse_summary_sheet(summary_rows, provenance)
            has_summary_sheet = True
        else:
            counts = _counts_from_sku_statuses(sku_statuses)
            findings = []
            has_summary_sheet = False

    return ProcessingReport(
        path=path,
        country=schema.country,
        timestamp=schema.timestamp,
        processed_count=counts[0],
        succeeded_count=counts[1],
        succeeded_with_other_errors_count=counts[2],
        failed_count=counts[3],
        warnings_count=counts[4],
        sku_statuses=tuple(sku_statuses),
        findings=tuple(findings),
        has_summary_sheet=has_summary_sheet,
    )
