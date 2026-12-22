"""Live Seller Central ground-truth snapshot parsers (Category Listings & All Listings Reports)."""

from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING

from amazon_catalog.ooxml import read_shared_strings, read_sheet_rows
from amazon_catalog.schema import load_template_schema

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from amazon_catalog.schema import ColumnDef, TemplateSchema

_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")

_PARENTAGE_FALLBACK: dict[str, str] = {
    "parent": "parent",
    "child": "child",
    "enfant": "child",
    "ouder": "parent",
    "kind": "child",
    "bovenliggend": "parent",
    "onderliggend": "child",
    "übergeordnet": "parent",
    "uebergeordnet": "parent",
    "untergeordnet": "child",
    "eltern": "parent",
    "padre": "parent",
    "figlio": "child",
    "variante": "child",
    "principal": "parent",
    "hijo": "child",
    "nadrzędny": "parent",
    "nadrzedny": "parent",
    "podrzędny": "child",
    "podrzedny": "child",
    "dziecko": "child",
    "förälder": "parent",
    "foralder": "parent",
    "barn": "child",
}

_TSV_HEADER_ALIASES: dict[str, str] = {
    # SKU
    "seller-sku": "sku",
    "sku-vendeur": "sku",
    "sku du vendeur": "sku",
    "händler-sku": "sku",
    "haendler-sku": "sku",
    "verkoper-sku": "sku",
    "sku-venditore": "sku",
    "sku-del-vendedor": "sku",
    "sku-sprzedawcy": "sku",
    "säljar-sku": "sku",
    "saljar-sku": "sku",
    # ASIN
    "asin1": "asin1",
    "asin 1": "asin1",
    "asin": "asin",
    # Product ID / Type
    "product-id": "product_id",
    "id-produit": "product_id",
    "produkt-id": "product_id",
    "product-id-type": "product_id_type",
    "type-id-produit": "product_id_type",
    "produkt-id-typ": "product_id_type",
    # Status
    "status": "status",
    "statut": "status",
    "stato": "status",
    "estado": "status",
}


def _normalize_country(raw: str, *, context: str) -> str:
    cc = raw.strip().upper()
    if not _COUNTRY_RE.fullmatch(cc):
        msg = f"{context}: invalid marketplace country code {raw!r} (expected 2-letter code)."
        raise ValueError(msg)
    return cc


def _valid_asin(raw: str) -> str:
    cand = raw.strip().upper()
    return cand if _ASIN_RE.fullmatch(cand) else ""


def _canonicalize_cell(
    col: ColumnDef,
    raw_val: str,
    folded_cache: dict[int, dict[str, str]],
) -> str:
    txt = raw_val.strip()
    if not txt:
        return ""
    loc_to_can = col.aliases.localized_to_canonical
    if not loc_to_can:
        return txt
    exact = loc_to_can.get(txt)
    if exact is not None:
        return exact
    folded = folded_cache.get(col.index)
    if folded is None:
        folded = {k.strip().casefold(): v for k, v in loc_to_can.items()}
        folded_cache[col.index] = folded
    return folded.get(txt.casefold(), txt)


def _normalize_parentage(raw: str) -> str:
    txt = raw.strip()
    if not txt:
        return ""
    return _PARENTAGE_FALLBACK.get(txt.casefold(), txt.lower())


def _select_column(schema: TemplateSchema, canonical_key: str) -> ColumnDef | None:
    if schema.language_tag:
        markers = (
            f"[language_tag={schema.language_tag}]",
            f"[content_language={schema.language_tag}]",
        )
        for col in schema.columns_by_index.values():
            if col.canonical_key == canonical_key and any(m in col.raw_attr for m in markers):
                return col
    return schema.columns_by_canonical.get(canonical_key)


@dataclass(frozen=True)
class LiveSkuRecord:
    """Primary live Seller Central facts for a single SKU in one marketplace."""

    sku: str
    in_clr: bool = False
    product_type: str = ""
    listing_status: str = ""
    parentage_level: str = ""
    parent_sku: str = ""
    title: str = ""
    color: str = ""
    clr_asin: str = ""
    in_all_listings: bool = False
    all_listings_asin: str = ""
    all_listings_status: str = ""

    def __post_init__(self) -> None:
        """Enforce non-empty SKU and source-presence invariants."""
        if not self.sku.strip():
            msg = "LiveSkuRecord.sku must be non-empty."
            raise ValueError(msg)
        if not self.in_clr and not self.in_all_listings:
            msg = f"LiveSkuRecord {self.sku!r} must come from CLR and/or All Listings Report."
            raise ValueError(msg)

    @property
    def asin(self) -> str:
        """Best live ASIN (preferring All Listings `asin1`, falling back to CLR ASIN)."""
        return self.all_listings_asin or self.clr_asin


@dataclass(frozen=True)
class LiveMarketSnapshot:
    """Immutable account-wide live Seller Central snapshot for one EU marketplace."""

    country: str
    clr_path: Path | None = None
    all_listings_path: Path | None = None
    skus: Mapping[str, LiveSkuRecord] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Normalize country, enforce at least one source, and freeze SKU mapping."""
        cc = _normalize_country(self.country, context="LiveMarketSnapshot")
        object.__setattr__(self, "country", cc)
        if self.clr_path is None and self.all_listings_path is None:
            msg = (
                f"LiveMarketSnapshot({cc}): at least one of clr_path or "
                "all_listings_path is required."
            )
            raise ValueError(msg)
        object.__setattr__(self, "skus", MappingProxyType(dict(self.skus)))

    @property
    def source_label(self) -> str:
        """Concise human-readable source filename summary for diagnostics."""
        parts: list[str] = []
        if self.clr_path is not None:
            parts.append(self.clr_path.name)
        if self.all_listings_path is not None:
            parts.append(self.all_listings_path.name)
        return " + ".join(parts)

    def build_children_by_parent(self) -> dict[str, tuple[str, ...]]:
        """Map live CLR `parent_sku` -> sorted tuple of live child SKUs."""
        grouped: dict[str, list[str]] = {}
        for sku, rec in self.skus.items():
            if not rec.in_clr:
                continue
            psku = rec.parent_sku.strip()
            if psku and psku != sku and rec.parentage_level != "parent":
                grouped.setdefault(psku, []).append(sku)
        return {p: tuple(sorted(kids)) for p, kids in grouped.items()}


def _validate_clr_schema(schema: TemplateSchema, path: Path) -> str:
    if schema.fmt != "feedType256":
        msg = (
            f"Category Listings Report {path.name!r} must be a feedType=256 .xlsm workbook "
            f"(got {schema.fmt!r})."
        )
        raise ValueError(msg)
    if "::submission_status" in schema.columns_by_canonical:
        msg = (
            f"{path.name!r} looks like a Processing Summary (contains ::submission_status), "
            "not a Category Listings Report."
        )
        raise ValueError(msg)
    if "::listing_status" not in schema.columns_by_canonical:
        msg = (
            f"{path.name!r} is missing ::listing_status and does not appear to be a "
            "Category Listings Report."
        )
        raise ValueError(msg)
    if "contribution_sku#1.value" not in schema.columns_by_canonical:
        msg = f"Category Listings Report {path.name!r} is missing contribution_sku#1.value."
        raise ValueError(msg)
    return _normalize_country(schema.country, context=f"CLR {path.name!r}")


def _extract_clr_columns(schema: TemplateSchema) -> tuple[ColumnDef, dict[str, ColumnDef | None]]:
    by_can = schema.columns_by_canonical
    return by_can["contribution_sku#1.value"], {
        "pt": by_can.get("product_type#1.value"),
        "status": by_can.get("::listing_status"),
        "parentage": by_can.get("parentage_level#1.value"),
        "parent": by_can.get("child_parent_sku_relationship#1.parent_sku"),
        "title": _select_column(schema, "item_name#1.value"),
        "color": _select_column(schema, "color#1.value"),
        "id_type": by_can.get("amzn1.volt.ca.product_id_type"),
        "id_val": by_can.get("amzn1.volt.ca.product_id_value"),
    }


def _read_clr_cell(
    row: Mapping[int, str],
    col: ColumnDef | None,
    folded_cache: dict[int, dict[str, str]],
) -> str:
    if col is None:
        return ""
    raw = row.get(col.index, "")
    return _canonicalize_cell(col, raw, folded_cache) if raw else ""


def _build_clr_record(
    sku: str,
    row: Mapping[int, str],
    cols: Mapping[str, ColumnDef | None],
    folded_cache: dict[int, dict[str, str]],
) -> LiveSkuRecord:
    id_type = _read_clr_cell(row, cols["id_type"], folded_cache)
    id_val_col = cols["id_val"]
    id_val = row.get(id_val_col.index, "").strip() if id_val_col is not None else ""
    clr_asin = _valid_asin(id_val) if id_type.upper() == "ASIN" else ""
    parent_col = cols["parent"]
    return LiveSkuRecord(
        sku=sku,
        in_clr=True,
        product_type=_read_clr_cell(row, cols["pt"], folded_cache),
        listing_status=_read_clr_cell(row, cols["status"], folded_cache),
        parentage_level=_normalize_parentage(_read_clr_cell(row, cols["parentage"], folded_cache)),
        parent_sku=(row.get(parent_col.index, "").strip() if parent_col is not None else ""),
        title=_read_clr_cell(row, cols["title"], folded_cache),
        color=_read_clr_cell(row, cols["color"], folded_cache),
        clr_asin=clr_asin,
    )


def parse_clr(path: Path) -> LiveMarketSnapshot:
    """Parse an Amazon Seller Central Category Listings Report (`.xlsm`, `feedType=256`)."""
    schema = load_template_schema(path)
    country = _validate_clr_schema(schema, path)
    sku_col, cols = _extract_clr_columns(schema)

    with zipfile.ZipFile(path, "r") as zf:
        sst = read_shared_strings(zf)
        raw_rows = read_sheet_rows(zf, schema.sheet_zip_path, shared_strings=sst)

    folded_cache: dict[int, dict[str, str]] = {}
    records: dict[str, LiveSkuRecord] = {}
    for rnum in sorted(raw_rows):
        if rnum < schema.data_row:
            continue
        row = raw_rows[rnum]
        sku = row.get(sku_col.index, "").strip()
        if not sku or sku.lower().startswith("you must delete this line"):
            continue
        if sku in records:
            msg = f"Duplicate SKU {sku!r} in Category Listings Report {path.name!r} at row {rnum}."
            raise ValueError(msg)
        records[sku] = _build_clr_record(sku, row, cols, folded_cache)

    return LiveMarketSnapshot(country=country, clr_path=path, skus=records)


def _decode_tsv_bytes(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252")


def _map_tsv_headers(header_row: list[str], filename: str) -> dict[str, int]:
    col_idx: dict[str, int] = {}
    for idx, raw_hdr in enumerate(header_row):
        norm = raw_hdr.lstrip("\ufeff").strip().casefold()
        mapped = _TSV_HEADER_ALIASES.get(norm)
        if mapped is not None and mapped not in col_idx:
            col_idx[mapped] = idx
    if "sku" not in col_idx or ("asin1" not in col_idx and "asin" not in col_idx):
        msg = (
            f"All Listings Report {filename!r} is missing required seller-sku / asin1 headers "
            f"(found: {', '.join(h.strip() for h in header_row[:8])})."
        )
        raise ValueError(msg)
    return col_idx


def _tsv_cell(cells: list[str], idx: int | None) -> str:
    if idx is None or idx >= len(cells):
        return ""
    return cells[idx].strip()


def parse_all_listings_report(path: Path, *, country: str) -> LiveMarketSnapshot:
    """Parse an Amazon Seller Central All Listings Report (`.txt` TSV) for `country`."""
    cc = _normalize_country(country, context=f"All Listings Report {path.name!r}")
    text = _decode_tsv_bytes(path.read_bytes())
    reader = csv.reader(io.StringIO(text, newline=""), delimiter="\t", quoting=csv.QUOTE_NONE)

    header_row: list[str] | None = None
    header_line = 0
    for line_no, row in enumerate(reader, start=1):
        if any(cell.strip() for cell in row):
            header_row = row
            header_line = line_no
            break
    if header_row is None:
        msg = f"All Listings Report {path.name!r} is empty."
        raise ValueError(msg)

    col_idx = _map_tsv_headers(header_row, path.name)
    sku_i = col_idx["sku"]
    asin_i = col_idx.get("asin1", col_idx.get("asin"))

    records: dict[str, LiveSkuRecord] = {}
    for line_no, cells in enumerate(reader, start=header_line + 1):
        if not any(c.strip() for c in cells):
            continue
        sku = _tsv_cell(cells, sku_i)
        if not sku:
            continue
        if sku in records:
            msg = f"Duplicate SKU {sku!r} in All Listings Report {path.name!r} at line {line_no}."
            raise ValueError(msg)

        asin = _valid_asin(_tsv_cell(cells, asin_i))
        if not asin and _tsv_cell(cells, col_idx.get("product_id_type")) == "1":
            asin = _valid_asin(_tsv_cell(cells, col_idx.get("product_id")))

        records[sku] = LiveSkuRecord(
            sku=sku,
            in_all_listings=True,
            all_listings_asin=asin,
            all_listings_status=_tsv_cell(cells, col_idx.get("status")),
        )

    return LiveMarketSnapshot(country=cc, all_listings_path=path, skus=records)


def _merge_sku_records(
    c_rec: LiveSkuRecord | None,
    a_rec: LiveSkuRecord | None,
) -> LiveSkuRecord:
    if c_rec is not None and a_rec is not None:
        return LiveSkuRecord(
            sku=c_rec.sku,
            in_clr=True,
            product_type=c_rec.product_type,
            listing_status=c_rec.listing_status,
            parentage_level=c_rec.parentage_level,
            parent_sku=c_rec.parent_sku,
            title=c_rec.title,
            color=c_rec.color,
            clr_asin=c_rec.clr_asin,
            in_all_listings=True,
            all_listings_asin=a_rec.all_listings_asin,
            all_listings_status=a_rec.all_listings_status,
        )
    if c_rec is not None:
        return c_rec
    if a_rec is not None:
        return a_rec
    msg = "Expected at least one non-None LiveSkuRecord."
    raise ValueError(msg)


def merge_live_snapshots(
    clr: LiveMarketSnapshot | None,
    all_listings: LiveMarketSnapshot | None,
) -> LiveMarketSnapshot:
    """Merge a marketplace's CLR snapshot and All Listings snapshot into one unified snapshot."""
    if clr is None:
        if all_listings is None:
            msg = "merge_live_snapshots requires at least one non-None snapshot."
            raise ValueError(msg)
        return all_listings
    if all_listings is None:
        return clr
    if clr.country != all_listings.country:
        msg = (
            f"Cannot merge live snapshots for different marketplaces: "
            f"{clr.country!r} ({clr.source_label}) vs "
            f"{all_listings.country!r} ({all_listings.source_label})."
        )
        raise ValueError(msg)
    if clr.clr_path is not None and all_listings.clr_path is not None:
        msg = f"Cannot merge two Category Listings Reports for {clr.country!r}."
        raise ValueError(msg)
    if clr.all_listings_path is not None and all_listings.all_listings_path is not None:
        msg = f"Cannot merge two All Listings Reports for {clr.country!r}."
        raise ValueError(msg)

    clr_snap = clr if clr.clr_path is not None else all_listings
    al_snap = all_listings if all_listings.all_listings_path is not None else clr
    merged = {
        sku: _merge_sku_records(clr_snap.skus.get(sku), al_snap.skus.get(sku))
        for sku in sorted(set(clr_snap.skus) | set(al_snap.skus))
    }
    return LiveMarketSnapshot(
        country=clr_snap.country,
        clr_path=clr_snap.clr_path,
        all_listings_path=al_snap.all_listings_path,
        skus=merged,
    )
