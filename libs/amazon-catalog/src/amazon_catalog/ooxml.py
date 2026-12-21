"""Low-level OOXML reader and byte-preserving surgical writer for Amazon .xlsm/.xlsx workbooks.

Only `<row r=">=data_row">` inside `<sheetData>` of the target data worksheet is
rewritten. Every other ZIP entry (`[Content_Types].xml`, hidden sheets, styles,
VBA/drawings) and every surrounding worksheet block (`conditionalFormatting`,
`dataValidations`, `mergeCells`, `extLst`, header rows 1..data_row-1) is copied
byte-for-byte from the untouched source template.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET  # ruff: ignore[suspicious-xml-etree-import]
import zipfile
from dataclasses import dataclass
from typing import TYPE_CHECKING
from xml.sax.saxutils import escape

if TYPE_CHECKING:
    from pathlib import Path

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS = {"m": MAIN_NS, "r": REL_NS}

_SHEETDATA_RE = re.compile(r"(<sheetData\b[^>]*>)(.*?)(</sheetData>)", re.DOTALL)
_EMPTY_SHEETDATA_RE = re.compile(r"<sheetData\s*/>")
_ROW_RE = re.compile(
    r"<row\b[^>]*\br=\"(\d+)\"[^>]*>(?:.*?</row>)?|<row\b[^>]*\br=\"(\d+)\"[^>]*/>",
    re.DOTALL,
)
_DIMENSION_RE = re.compile(r"<dimension\s+ref=\"([A-Z]+\d+):([A-Z]+)(\d+)\"\s*/>")


def col_ref_to_index(ref: str) -> int:
    """Convert an Excel cell/column reference (e.g. 'AA7' or 'AA') to 1-based column index."""
    idx = 0
    for ch in ref:
        if ch.isalpha():
            idx = idx * 26 + (ord(ch.upper()) - ord("A") + 1)
        else:
            break
    return idx


def index_to_col_letters(idx: int) -> str:
    """Convert a 1-based column index to Excel column letters (1 -> 'A', 27 -> 'AA')."""
    if idx < 1:
        msg = f"Column index must be >= 1, got {idx}"
        raise ValueError(msg)
    letters: list[str] = []
    n = idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


@dataclass(frozen=True)
class SheetEntry:
    """Metadata for a worksheet entry inside an OOXML workbook."""

    name: str
    state: str
    zip_path: str


def read_xml(zf: zipfile.ZipFile, zip_path: str) -> ET.Element:
    """Parse an XML member from an open OOXML ZIP archive."""
    return ET.fromstring(zf.read(zip_path))  # ruff: ignore[suspicious-xml-element-tree-usage]


def list_sheets(
    zf: zipfile.ZipFile,
    *,
    wb_xml: ET.Element | None = None,
) -> list[SheetEntry]:
    """Return ordered worksheet entries with their resolved ZIP paths."""
    wb_root = read_xml(zf, "xl/workbook.xml") if wb_xml is None else wb_xml
    rels_xml = read_xml(zf, "xl/_rels/workbook.xml.rels")
    rel_map = {el.attrib["Id"]: el.attrib["Target"] for el in rels_xml}

    entries: list[SheetEntry] = []
    for sh in wb_root.findall(".//m:sheet", NS):
        name = sh.attrib["name"]
        state = sh.attrib.get("state", "visible")
        rid = sh.attrib[f"{{{REL_NS}}}id"]
        target = rel_map[rid].lstrip("/")
        zpath = target if target.startswith("xl/") else f"xl/{target}"
        entries.append(SheetEntry(name=name, state=state, zip_path=zpath))
    return entries


def read_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    """Read xl/sharedStrings.xml into an indexed list (empty if absent)."""
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    sst_xml = ET.fromstring(zf.read("xl/sharedStrings.xml"))  # ruff: ignore[suspicious-xml-element-tree-usage]
    return [
        "".join(t.text or "" for t in si.findall(".//m:t", NS))
        for si in sst_xml.findall(".//m:si", NS)
    ]


def read_sheet_rows(
    zf: zipfile.ZipFile,
    zip_path: str,
    *,
    shared_strings: list[str] | None = None,
    max_row: int | None = None,
    sh_xml: ET.Element | None = None,
) -> dict[int, dict[int, str]]:
    """Read non-empty cell strings from a worksheet as `{row_num: {col_idx: value}}`."""
    sst = read_shared_strings(zf) if shared_strings is None else shared_strings
    sh_root = read_xml(zf, zip_path) if sh_xml is None else sh_xml
    rows: dict[int, dict[int, str]] = {}

    for row in sh_root.findall(".//m:sheetData/m:row", NS):
        rnum = int(row.attrib["r"])
        if max_row is not None and rnum > max_row:
            continue
        row_cells: dict[int, str] = {}
        for cell in row.findall("m:c", NS):
            idx = col_ref_to_index(cell.attrib["r"])
            cell_type = cell.attrib.get("t", "")
            v_el = cell.find("m:v", NS)
            is_el = cell.find("m:is", NS)
            val = ""
            if cell_type == "s" and v_el is not None and v_el.text is not None:
                s_idx = int(v_el.text)
                val = sst[s_idx] if 0 <= s_idx < len(sst) else ""
            elif cell_type == "inlineStr" and is_el is not None:
                val = "".join(t.text or "" for t in is_el.findall(".//m:t", NS))
            elif v_el is not None and v_el.text is not None:
                val = v_el.text
            if val:
                row_cells[idx] = val
        if row_cells:
            rows[rnum] = row_cells
    return rows


def read_strict_list_columns(
    zf: zipfile.ZipFile,
    sheet_zip_path: str,
    *,
    sh_xml: ET.Element | None = None,
) -> frozenset[int] | None:
    """Return 1-based column indices whose `<dataValidation type="list">` enforces errors.

    Amazon `feedType=256` templates set `showErrorMessage="1"` on closed enums (such as
    `variation_theme`, `fulfillment_channel_code`, units, booleans) and omit it on open
    suggestion/sentinel dropdowns (such as `brand`, `material`, and `our_price`, which has
    a delete sentinel alias alongside arbitrary numeric prices).

    Returns `None` if the worksheet contains no `<dataValidations>` section at all.
    """
    root = read_xml(zf, sheet_zip_path) if sh_xml is None else sh_xml
    dv_parent = root.find("m:dataValidations", NS)
    if dv_parent is None:
        return None
    strict_cols: set[int] = set()
    for dv in dv_parent.findall("m:dataValidation", NS):
        if dv.attrib.get("type") != "list" or dv.attrib.get("showErrorMessage") != "1":
            continue
        for token in dv.attrib.get("sqref", "").split():
            start_ref = token.split(":", 1)[0]
            col_idx = col_ref_to_index(start_ref)
            if col_idx > 0:
                strict_cols.add(col_idx)
    return frozenset(strict_cols)


def _encode_cell_xml(row_num: int, col_idx: int, value: str | float) -> str:
    ref = f"{index_to_col_letters(col_idx)}{row_num}"
    if isinstance(value, bool):
        text = "true" if value else "false"
        return f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>'
    if isinstance(value, (int, float)):
        return f'<c r="{ref}"><v>{value}</v></c>'
    escaped = escape(value)
    return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{escaped}</t></is></c>'


def _render_row_xml(row_num: int, cells: dict[int, str | float]) -> str:
    parts = [
        _encode_cell_xml(row_num, col_idx, cells[col_idx])
        for col_idx in sorted(cells)
        if cells[col_idx] or cells[col_idx] == 0
    ]
    return f'<row r="{row_num}">{"".join(parts)}</row>'


def write_rows_surgically(
    template_path: Path,
    output_path: Path,
    *,
    sheet_zip_path: str,
    data_row_start: int,
    rows: list[dict[int, str | float]],
) -> None:
    """Copy `template_path` to `output_path`, replacing only `<row r=">=data_row_start">`.

    Preserves all other ZIP entries, header rows, data validations, conditional
    formatting, hidden sheets, and `[Content_Types].xml` byte-for-byte.

    Raises:
        ValueError: If `output_path` equals `template_path` or `<sheetData>` is missing.
    """
    if template_path.resolve() == output_path.resolve():
        msg = "Refusing to overwrite the source template in place; provide a distinct output path."
        raise ValueError(msg)

    output_path.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(template_path, "r") as zin:
        raw_sheet = zin.read(sheet_zip_path).decode("utf-8")

        new_rows_xml = "".join(
            _render_row_xml(data_row_start + offset, row_cells)
            for offset, row_cells in enumerate(rows)
            if row_cells
        )

        match = _SHEETDATA_RE.search(raw_sheet)
        if match is not None:
            open_tag, inner_xml, close_tag = match.groups()
            kept_header_rows = "".join(
                m.group(0)
                for m in _ROW_RE.finditer(inner_xml)
                if int(m.group(1) or m.group(2)) < data_row_start
            )
            patched_sheet = (
                raw_sheet[: match.start()]
                + open_tag
                + kept_header_rows
                + new_rows_xml
                + close_tag
                + raw_sheet[match.end() :]
            )
        elif _EMPTY_SHEETDATA_RE.search(raw_sheet) is not None:
            patched_sheet = _EMPTY_SHEETDATA_RE.sub(
                f"<sheetData>{new_rows_xml}</sheetData>",
                raw_sheet,
                count=1,
            )
        else:
            msg = f"Could not locate <sheetData> in {sheet_zip_path}"
            raise ValueError(msg)

        last_row = max(data_row_start - 1, data_row_start + len(rows) - 1)
        dim_match = _DIMENSION_RE.search(patched_sheet)
        if dim_match is not None and int(dim_match.group(3)) < last_row:
            patched_sheet = (
                patched_sheet[: dim_match.start()]
                + f'<dimension ref="{dim_match.group(1)}:{dim_match.group(2)}{last_row}"/>'
                + patched_sheet[dim_match.end() :]
            )

        with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                if item.filename == sheet_zip_path:
                    zout.writestr(item, patched_sheet.encode("utf-8"))
                else:
                    zout.writestr(item, zin.read(item.filename))
