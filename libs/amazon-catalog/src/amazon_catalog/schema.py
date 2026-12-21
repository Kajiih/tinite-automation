"""Amazon inventory template schema parser (modern feedType=256 and legacy fptcustom)."""

from __future__ import annotations

import base64
import json
import re
import urllib.parse
import zipfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from amazon_catalog.ooxml import (
    list_sheets,
    read_shared_strings,
    read_sheet_rows,
    read_strict_list_columns,
    read_xml,
)
from amazon_catalog.rules import TemplateConditionalRules, load_conditional_rules

if TYPE_CHECKING:
    from pathlib import Path

    from amazon_catalog.ooxml import SheetEntry

TemplateFormat = Literal["feedType256", "fptcustom"]

_DATA_SHEET_NAMES = frozenset({
    "modèle",
    "modele",
    "template",
    "vorlage",
    "modello",
    "plantilla",
    "sjabloon",
    "mall",
    "szablon",
})

_DEFINITIONS_HINTS = (
    "définitions",
    "definition",
    "datendefinitionen",
    "definizioni",
    "gegevensdefinities",
)

_MKT_LANG_TAG_RE = re.compile(r"\[(?:marketplace_id|language_tag|content_language)=[^\]]+\]")
_ATTR_GROUP_SEP_RE = re.compile(r"[\[#.]")

MARKETPLACE_ID_TO_COUNTRY: dict[str, str] = {
    "A13V1IB3VIYZZH": "FR",
    "A1PA6795UKMFR9": "DE",
    "APJ6JRA9NG5V4": "IT",
    "A1RKKUPIHCS9HS": "ES",
    "AMEN7PMS3EDWL": "BE",
    "A1805IZSGTT6HS": "NL",
    "A1C3SOZRARQ6R3": "PL",
    "A2NODRKZP88ZB9": "SE",
    "A1F83G8C2ARO7P": "UK",
    "A28R8C7NBKEWEA": "IE",
}

COUNTRY_TO_AMAZON_DOMAIN: dict[str, str] = {
    "FR": "www.amazon.fr",
    "DE": "www.amazon.de",
    "IT": "www.amazon.it",
    "ES": "www.amazon.es",
    "BE": "www.amazon.com.be",
    "NL": "www.amazon.nl",
    "PL": "www.amazon.pl",
    "SE": "www.amazon.se",
    "UK": "www.amazon.co.uk",
    "IE": "www.amazon.ie",
}


def normalize_attr_key(raw_attr: str) -> str:
    """Strip marketplace_id / language_tag / content_language qualifiers from a Row-5 path."""
    return _MKT_LANG_TAG_RE.sub("", raw_attr.strip())


def attribute_group(canonical_key: str) -> str:
    """Return the root attribute family for a canonical Amazon Row-5 key.

    Preserves opaque `amzn1.*` and `::*` metadata identifiers intact; otherwise strips
    instance numbers, qualifiers, and subfield paths (e.g. `apparel_size#1.size_to` ->
    `apparel_size`, `compliance_media[content_type=user_manual]#1.source_location` ->
    `compliance_media`).
    """
    clean = canonical_key.strip()
    if not clean or clean.startswith(("amzn1.", "::")):
        return clean
    m = _ATTR_GROUP_SEP_RE.search(clean)
    return clean[: m.start()] if m is not None else clean


@dataclass(frozen=True)
class AliasTable:
    """Bidirectional localized <-> canonical lookup table extracted from Row 1."""

    localized_to_canonical: dict[str, str] = field(default_factory=dict)
    canonical_to_localized: dict[str, str] = field(default_factory=dict)

    def to_canonical(self, localized_value: str) -> str:
        """Map a localized display value to its canonical code (or pass through unchanged)."""
        return self.localized_to_canonical.get(localized_value, localized_value)

    def to_localized(self, canonical_value: str) -> str | None:
        """Map a canonical code to the target template's localized display string."""
        if canonical_value in self.canonical_to_localized:
            return self.canonical_to_localized[canonical_value]
        if canonical_value in self.localized_to_canonical:
            return canonical_value
        return None


_STRICT_REQUIRED_TOKENS = (
    "obligatoire",
    "required",
    "vereist",
    "erforderlich",
    "pflicht",
    "obbligatorio",
    "obligatorio",
    "wymagane",
    "krävs",
)
_CONDITIONAL_TOKENS = (
    "voorwaardelijk",
    "conditionnel",
    "conditional",
    "bedingt",
    "condicional",
    "condizionat",
    "condizioni",
    "warunkowo",
    "villkor",
)


def is_strictly_required(required_label: str) -> bool:
    """Return True when a Definitions requirement string denotes unconditional Required."""
    low = required_label.strip().lower()
    if not low or any(tok in low for tok in _CONDITIONAL_TOKENS):
        return False
    return any(tok in low for tok in _STRICT_REQUIRED_TOKENS)


@dataclass(frozen=True)
class ColumnDef:
    """Schema definition for a single column in the Amazon template."""

    index: int
    raw_attr: str
    canonical_key: str
    label: str
    required: str = ""
    aliases: AliasTable = field(default_factory=AliasTable)
    strict_enum: bool = False

    @property
    def attribute_group(self) -> str:
        """Root attribute family for this column's canonical key."""
        return attribute_group(self.canonical_key)

    @property
    def is_required(self) -> bool:
        """True if this column is unconditionally required in the target marketplace."""
        return is_strictly_required(self.required)

    @property
    def is_language_scoped(self) -> bool:
        """True if Row-5 raw_attr carries a language_tag or content_language qualifier."""
        return "[language_tag=" in self.raw_attr or "[content_language=" in self.raw_attr

    @property
    def is_boolean_alias(self) -> bool:
        """True if Row-1 canonical aliases are strictly boolean ('true' / 'false')."""
        keys = self.aliases.canonical_to_localized.keys()
        return bool(keys) and keys <= {"true", "false"}


@dataclass(frozen=True)
class TemplateSchema:
    """Parsed metadata and column schema of an Amazon inventory spreadsheet."""

    path: Path
    fmt: TemplateFormat
    sheet_name: str
    sheet_zip_path: str
    marketplace_id: str
    country: str
    language_tag: str
    product_types: tuple[str, ...]
    timestamp: str
    label_row: int
    attribute_row: int
    data_row: int
    columns_by_index: dict[int, ColumnDef]
    columns_by_canonical: dict[str, ColumnDef]
    is_macro_content_type: bool
    has_vba: bool
    conditional_rules: TemplateConditionalRules = field(default_factory=TemplateConditionalRules)

    def localize(self, canonical_key: str, *, value: str | float | bool) -> str | float:
        """Translate a canonical value into the target template's exact cell representation."""
        col = self.columns_by_canonical.get(canonical_key)
        if col is None:
            return str(value) if isinstance(value, bool) else value

        if isinstance(value, bool):
            key = "true" if value else "false"
            localized = col.aliases.to_localized(key)
            return localized if localized is not None else key

        if isinstance(value, (int, float)):
            return value

        if col.aliases.canonical_to_localized:
            localized = col.aliases.to_localized(value)
            if localized is not None:
                return localized
        return value


def _find_sheet(
    sheets: list[SheetEntry],
    candidates: tuple[str, ...] | frozenset[str],
    *,
    exact: bool,
) -> SheetEntry | None:
    for sh in sheets:
        low = sh.name.strip().lower()
        if exact and low in candidates:
            return sh
        if not exact and any(hint in low for hint in candidates):
            return sh
    return None


def _parse_row1_settings(r1: dict[int, str]) -> dict[str, str]:
    chunks: list[str] = []
    for col_idx in sorted(r1):
        val = r1[col_idx]
        if col_idx == 1 and val.startswith("settings="):
            chunks.append(val.removeprefix("settings="))
        elif "=" in val and val.split("=", 1)[0].startswith("settings"):
            chunks.append(val.split("=", 1)[1])
    parsed = urllib.parse.parse_qs("".join(chunks), keep_blank_values=True)
    return {k: v[0] for k, v in parsed.items() if v}


def _decode_aliases(settings: dict[str, str]) -> dict[str, AliasTable]:
    b64 = settings.get("attributeSettings")
    if b64 is None or not b64:
        return {}
    raw_items = json.loads(base64.b64decode(b64).decode("utf-8"))
    tables: dict[str, AliasTable] = {}
    for item in raw_items:
        raw_attr = item.get("attribute", "")
        raw_aliases = item.get("aliases")
        if not raw_attr or not isinstance(raw_aliases, dict):
            continue
        loc_to_can: dict[str, str] = {}
        can_to_loc: dict[str, str] = {}
        for loc, can in raw_aliases.items():
            loc_s = str(loc)
            can_s = str(can)
            loc_to_can[loc_s] = can_s
            # Prefer non-deprecated localized labels when multiple aliases share a canonical value.
            if can_s not in can_to_loc or (
                "veraltet" in can_to_loc[can_s].lower() and "veraltet" not in loc_s.lower()
            ):
                can_to_loc[can_s] = loc_s
        norm = normalize_attr_key(raw_attr)
        tables[norm] = AliasTable(
            localized_to_canonical=loc_to_can,
            canonical_to_localized=can_to_loc,
        )
    return tables


def _parse_required_map(
    zf: zipfile.ZipFile,
    sheets: list[SheetEntry],
    sst: list[str],
) -> dict[str, str]:
    def_sheet = _find_sheet(sheets, _DEFINITIONS_HINTS, exact=False)
    if def_sheet is None:
        return {}
    rows = read_sheet_rows(zf, def_sheet.zip_path, shared_strings=sst)
    req_map: dict[str, str] = {}
    for rd in rows.values():
        field_name = rd.get(2, "").strip()
        req_status = rd.get(6, "").strip()
        if (
            field_name
            and req_status
            and ("." in field_name or "#" in field_name or "_" in field_name)
        ):
            req_map[normalize_attr_key(field_name)] = req_status
    return req_map


def _detect_marketplace_from_attrs(r5: dict[int, str]) -> tuple[str, str]:
    mkt = ""
    lang = ""
    for val in r5.values():
        if not mkt:
            m = re.search(r"\[marketplace_id=([^\]]+)\]", val)
            if m:
                mkt = m.group(1)
        if not lang:
            m = re.search(r"\[language_tag=([^\]]+)\]", val)
            if m:
                lang = m.group(1)
        if mkt and lang:
            break
    return str(mkt), str(lang)


def _build_columns(
    labels: dict[int, str],
    attrs: dict[int, str],
    *,
    normalize: bool,
    req_map: dict[str, str],
    aliases_by_key: dict[str, AliasTable],
    strict_list_cols: frozenset[int] | None,
) -> tuple[dict[int, ColumnDef], dict[str, ColumnDef]]:
    by_idx: dict[int, ColumnDef] = {}
    by_can: dict[str, ColumnDef] = {}
    for idx, raw_attr in sorted(attrs.items()):
        ckey = normalize_attr_key(raw_attr) if normalize else raw_attr.strip()
        aliases = aliases_by_key.get(ckey, AliasTable())
        has_aliases = bool(aliases.canonical_to_localized)
        strict_enum = (
            (idx in strict_list_cols) if strict_list_cols is not None else has_aliases
        ) and has_aliases
        cdef = ColumnDef(
            index=idx,
            raw_attr=raw_attr,
            canonical_key=ckey,
            label=labels.get(idx, ""),
            required=req_map.get(ckey, ""),
            aliases=aliases,
            strict_enum=strict_enum,
        )
        by_idx[idx] = cdef
        by_can.setdefault(ckey, cdef)
    return by_idx, by_can


def _load_feed256_schema(
    path: Path,
    data_sheet: SheetEntry,
    header_rows: dict[int, dict[int, str]],
    *,
    settings: dict[str, str],
    req_map: dict[str, str],
    strict_list_cols: frozenset[int] | None,
    conditional_rules: TemplateConditionalRules,
    is_macro_ct: bool,
    has_vba: bool,
) -> TemplateSchema:
    label_row = int(settings.get("labelRow", "4"))
    attribute_row = int(settings.get("attributeRow", "5"))
    data_row = int(settings.get("dataRow", "7"))
    aliases_by_key = _decode_aliases(settings)

    raw_mkt = settings.get("primaryMarketplaceId", "")
    mkt_id = raw_mkt.split(".")[-1] if "." in raw_mkt else raw_mkt
    lang_tag = settings.get("contentLanguageTag", "")
    if not mkt_id or not lang_tag:
        det_mkt, det_lang = _detect_marketplace_from_attrs(header_rows.get(attribute_row, {}))
        mkt_id = mkt_id or det_mkt
        lang_tag = lang_tag or det_lang

    ptds_b64 = settings.get("ptds", "")
    ptds_str = base64.b64decode(ptds_b64).decode("utf-8") if ptds_b64 else ""
    product_types = tuple(p.strip() for p in ptds_str.split(",") if p.strip())

    by_idx, by_can = _build_columns(
        header_rows.get(label_row, {}),
        header_rows.get(attribute_row, {}),
        normalize=True,
        req_map=req_map,
        aliases_by_key=aliases_by_key,
        strict_list_cols=strict_list_cols,
    )
    return TemplateSchema(
        path=path,
        fmt="feedType256",
        sheet_name=data_sheet.name,
        sheet_zip_path=data_sheet.zip_path,
        marketplace_id=mkt_id,
        country=MARKETPLACE_ID_TO_COUNTRY.get(mkt_id, "UNKNOWN"),
        language_tag=lang_tag,
        product_types=product_types,
        timestamp=settings.get("timestamp", ""),
        label_row=label_row,
        attribute_row=attribute_row,
        data_row=data_row,
        columns_by_index=by_idx,
        columns_by_canonical=by_can,
        is_macro_content_type=is_macro_ct,
        has_vba=has_vba,
        conditional_rules=conditional_rules,
    )


def _load_fptcustom_schema(
    path: Path,
    data_sheet: SheetEntry,
    header_rows: dict[int, dict[int, str]],
    *,
    is_macro_ct: bool,
    has_vba: bool,
) -> TemplateSchema:
    r1 = header_rows.get(1, {})
    sig_val = r1.get(3, "")
    ptds: tuple[str, ...] = ()
    if sig_val.startswith("TemplateSignature="):
        raw_sig = sig_val.removeprefix("TemplateSignature=")
        try:
            ptds = (base64.b64decode(raw_sig).decode("utf-8").strip(),)
        except ValueError:
            ptds = ()

    by_idx, by_can = _build_columns(
        header_rows.get(2, {}),
        header_rows.get(3, {}),
        normalize=False,
        req_map={},
        aliases_by_key={},
        strict_list_cols=None,
    )
    return TemplateSchema(
        path=path,
        fmt="fptcustom",
        sheet_name=data_sheet.name,
        sheet_zip_path=data_sheet.zip_path,
        marketplace_id="",
        country="UNKNOWN",
        language_tag="",
        product_types=ptds,
        timestamp=r1.get(2, "").removeprefix("Version="),
        label_row=2,
        attribute_row=3,
        data_row=4,
        columns_by_index=by_idx,
        columns_by_canonical=by_can,
        is_macro_content_type=is_macro_ct,
        has_vba=has_vba,
    )


def load_template_schema(path: Path) -> TemplateSchema:
    """Parse an Amazon `.xlsm` (feedType=256) or legacy `.xlsx` (fptcustom) template."""
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        has_vba = any("vbaProject.bin" in n for n in names)
        ct_xml = zf.read("[Content_Types].xml").decode("utf-8", errors="replace")
        is_macro_ct = "macroEnabled" in ct_xml

        wb_xml = read_xml(zf, "xl/workbook.xml")
        sheets = list_sheets(zf, wb_xml=wb_xml)
        data_sheet = _find_sheet(sheets, _DATA_SHEET_NAMES, exact=True)
        if data_sheet is None:
            sheet_names = [s.name for s in sheets]
            msg = f"No Amazon template data sheet found in {path.name}; sheets={sheet_names}"
            raise ValueError(msg)

        sst = read_shared_strings(zf)
        sh_xml = read_xml(zf, data_sheet.zip_path)
        header_rows = read_sheet_rows(
            zf, data_sheet.zip_path, shared_strings=sst, max_row=6, sh_xml=sh_xml
        )
        r1_a1 = header_rows.get(1, {}).get(1, "")

        if r1_a1.startswith("settings="):
            settings = _parse_row1_settings(header_rows.get(1, {}))
            data_row = int(settings.get("dataRow", "7"))
            return _load_feed256_schema(
                path,
                data_sheet,
                header_rows,
                settings=settings,
                req_map=_parse_required_map(zf, sheets, sst),
                strict_list_cols=read_strict_list_columns(zf, data_sheet.zip_path, sh_xml=sh_xml),
                conditional_rules=load_conditional_rules(
                    zf,
                    sheets,
                    data_sheet,
                    sst,
                    data_row=data_row,
                    wb_xml=wb_xml,
                    sh_xml=sh_xml,
                ),
                is_macro_ct=is_macro_ct,
                has_vba=has_vba,
            )
        if r1_a1.startswith(("TemplateType=fptcustom", "TemplateType=pscustom")):
            return _load_fptcustom_schema(
                path,
                data_sheet,
                header_rows,
                is_macro_ct=is_macro_ct,
                has_vba=has_vba,
            )

        msg = f"Unrecognized Amazon template header in {path.name}: Row 1 A1={r1_a1[:80]!r}"
        raise ValueError(msg)
