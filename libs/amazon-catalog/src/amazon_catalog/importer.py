"""Import filled Amazon spreadsheets (feedType=256 .xlsm or legacy fptcustom .xlsx) into Catalog."""

from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from amazon_catalog.catalog import (
    SHARED_DESPITE_LANGUAGE_TAG,
    Catalog,
    ProductItem,
    is_marketplace_scoped_key,
)
from amazon_catalog.ooxml import read_shared_strings, read_sheet_rows
from amazon_catalog.schema import load_template_schema

if TYPE_CHECKING:
    from pathlib import Path

    from amazon_catalog.catalog import AttributeValue, ScalarValue
    from amazon_catalog.schema import TemplateSchema

_GPSR_MFR_EMAIL = "gpsr_manufacturer_reference#1.gpsr_manufacturer_email_address"
_COMPLIANCE_MANUAL = "compliance_media[content_type=user_manual]#1.source_location"

# Legacy fptcustom (Row-3) attribute names -> canonical feedType=256 attribute keys.
FPTCUSTOM_TO_CANONICAL: dict[str, str] = {
    "item_sku": "contribution_sku#1.value",
    "feed_product_type": "product_type#1.value",
    "brand_name": "brand#1.value",
    "external_product_id_type": "amzn1.volt.ca.product_id_type",
    "external_product_id": "amzn1.volt.ca.product_id_value",
    "item_name": "item_name#1.value",
    "manufacturer": "manufacturer#1.value",
    "product_description": "product_description#1.value",
    "part_number": "part_number#1.value",
    "model": "model_number#1.value",
    "model_name": "model_name#1.value",
    "recommended_browse_nodes": "recommended_browse_nodes#1.value",
    "standard_price": "purchasable_offer[audience=ALL]#1.our_price#1.schedule#1.value_with_tax",
    "list_price_with_tax": "list_price#1.value_with_tax",
    "parent_child": "parentage_level#1.value",
    "parent_sku": "child_parent_sku_relationship#1.parent_sku",
    "variation_theme": "variation_theme#1.name",
    "bullet_point1": "bullet_point#1.value",
    "bullet_point2": "bullet_point#2.value",
    "bullet_point3": "bullet_point#3.value",
    "bullet_point4": "bullet_point#4.value",
    "bullet_point5": "bullet_point#5.value",
    "generic_keywords": "generic_keyword#1.value",
    "size_name": "size#1.value",
    "color_name": "color#1.value",
    "material_type": "material#1.value",
    "item_length": "item_dimensions#1.length.value",
    "item_length_unit_of_measure": "item_dimensions#1.length.unit",
    "item_width": "item_dimensions#1.width.value",
    "item_width_unit_of_measure": "item_dimensions#1.width.unit",
    "item_height": "item_dimensions#1.height.value",
    "item_height_unit_of_measure": "item_dimensions#1.height.unit",
    "package_length": "item_package_dimensions#1.length.value",
    "package_length_unit_of_measure": "item_package_dimensions#1.length.unit",
    "package_width": "item_package_dimensions#1.width.value",
    "package_width_unit_of_measure": "item_package_dimensions#1.width.unit",
    "package_height": "item_package_dimensions#1.height.value",
    "package_height_unit_of_measure": "item_package_dimensions#1.height.unit",
    "item_weight": "item_weight#1.value",
    "item_weight_unit_of_measure": "item_weight#1.unit",
    "package_weight": "item_package_weight#1.value",
    "package_weight_unit_of_measure": "item_package_weight#1.unit",
    "unit_count": "unit_count#1.value",
    "unit_count_type": "unit_count#1.type.value",
    "number_of_items": "number_of_items#1.value",
    "fulfillment_center_id": "fulfillment_availability#1.fulfillment_channel_code",
    "batteries_required": "batteries_required#1.value",
    "supplier_declared_dg_hz_regulation1": "supplier_declared_dg_hz_regulation#1.value",
    "country_of_origin": "country_of_origin#1.value",
    "dsa_responsible_party_address": "dsa_responsible_party_address#1.value",
    "gpsr_safety_attestation": "gpsr_safety_attestation#1.value",
    "gpsr_manufacturer_reference_email_address": _GPSR_MFR_EMAIL,
    "compliance_media_source_location1": _COMPLIANCE_MANUAL,
    "contains_liquid_contents": "contains_liquid_contents#1.value",
    "is_heat_sensitive": "is_heat_sensitive#1.value",
    "condition_type": "condition_type#1.value",
    "product_tax_code": "product_tax_code#1.value",
    "is_expiration_dated_product": "is_expiration_dated_product#1.value",
    "product_expiration_type": "product_expiration_type#1.value",
}

_IGNORED_LEGACY_COLS = frozenset({
    "update_delete",
    "number_of_attributes_with_errors",
    "number_of_attributes_with_other_suggestions",
    "relationship_type",
    "size_map",
    "color_map",
    "compliance_media_content_type1",
    "compliance_media_content_language1",
    "ghs_classification_class1",
    "ghs_classification_class2",
    "ghs_classification_class3",
    "supplier_declared_dg_hz_regulation2",
    "supplier_declared_dg_hz_regulation3",
    "supplier_declared_dg_hz_regulation4",
    "supplier_declared_dg_hz_regulation5",
})

NUMERIC_KEYS = frozenset({
    "number_of_items#1.value",
    "unit_count#1.value",
    "item_weight#1.value",
    "item_package_weight#1.value",
    "item_dimensions#1.length.value",
    "item_dimensions#1.width.value",
    "item_dimensions#1.height.value",
    "item_package_dimensions#1.length.value",
    "item_package_dimensions#1.width.value",
    "item_package_dimensions#1.height.value",
    "purchasable_offer[audience=ALL]#1.our_price#1.schedule#1.value_with_tax",
    "list_price#1.value_with_tax",
})

_BOOLEAN_KEYS = frozenset({
    "batteries_required#1.value",
    "is_expiration_dated_product#1.value",
    "gpsr_safety_attestation#1.value",
    "contains_liquid_contents#1.value",
    "is_heat_sensitive#1.value",
})

_BOOL_MAP: dict[str, bool] = {
    "true": True,
    "yes": True,
    "oui": True,
    "ja": True,
    "sí": True,
    "sì": True,
    "si": True,
    "tak": True,
    "actief": True,
    "false": False,
    "no": False,
    "non": False,
    "nee": False,
    "nein": False,
    "nej": False,
    "nie": False,
    "niet-actief": False,
}

_CM_MAP = {
    "cm": "centimeters",
    "centimeter": "centimeters",
    "centimeters": "centimeters",
    "centimètre": "centimeters",
    "centimètres": "centimeters",
    "centymetry": "centimeters",
    "centímetros": "centimeters",
    "centimetri": "centimeters",
}
_G_MAP = {
    "g": "grams",
    "gr": "grams",
    "gram": "grams",
    "grams": "grams",
    "gramme": "grams",
    "grammes": "grams",
    "gramy": "grams",
    "gramos": "grams",
    "grammi": "grams",
}

_LEGACY_ENUM_NORMALIZERS: dict[str, dict[str, str]] = {
    "amzn1.volt.ca.product_id_type": {
        "ean": "ean",
        "asin": "asin",
        "gtin": "gtin",
        "upc": "upc",
        "exempt": "exempt",
    },
    "parentage_level#1.value": {
        "parent": "parent",
        "bovenliggend": "parent",
        "eltern": "parent",
        "padre": "parent",
        "principal": "parent",
        "nadrzędny": "parent",
        "förälder": "parent",
        "child": "child",
        "enfant": "child",
        "onderliggend": "child",
        "kind": "child",
        "hijo": "child",
        "figlio": "child",
        "dziecko": "child",
        "barn": "child",
    },
    "variation_theme#1.name": {
        "color-size": "COLOR/SIZE",
        "size-color": "SIZE/COLOR",
        "sizename": "SIZE",
        "size": "SIZE",
        "rozmiar": "SIZE",
        "taille": "SIZE",
        "maat": "SIZE",
        "farbe/größe": "COLOR/SIZE",
        "couleur/taille": "COLOR/SIZE",
    },
    "item_dimensions#1.length.unit": _CM_MAP,
    "item_dimensions#1.width.unit": _CM_MAP,
    "item_dimensions#1.height.unit": _CM_MAP,
    "item_package_dimensions#1.length.unit": _CM_MAP,
    "item_package_dimensions#1.width.unit": _CM_MAP,
    "item_package_dimensions#1.height.unit": _CM_MAP,
    "item_weight#1.unit": _G_MAP,
    "item_package_weight#1.unit": _G_MAP,
    "country_of_origin#1.value": {
        "china": "CN",
        "chine": "CN",
        "chiny": "CN",
        "cina": "CN",
        "kina": "CN",
        "france": "FR",
        "frankrijk": "FR",
        "frankreich": "FR",
        "francia": "FR",
        "francja": "FR",
        "frankrike": "FR",
    },
    "condition_type#1.value": {
        "nieuw": "new_new",
        "nouveau": "new_new",
        "new": "new_new",
        "neu": "new_new",
        "nowe": "new_new",
        "nuevo": "new_new",
        "nuovo": "new_new",
        "ny": "new_new",
    },
    "supplier_declared_dg_hz_regulation#1.value": {
        "niet van toepassing": "not_applicable",
        "non applicable": "not_applicable",
        "not applicable": "not_applicable",
        "nicht zutreffend": "not_applicable",
        "inte tillämplig": "not_applicable",
        "no aplicable": "not_applicable",
        "non applicabile": "not_applicable",
        "nie dotyczy": "not_applicable",
        "n/a": "not_applicable",
    },
}


@dataclass(frozen=True)
class ImportResult:
    """Result of importing an Amazon spreadsheet into a canonical Catalog."""

    catalog: Catalog
    source_schema: TemplateSchema
    unmapped_columns: tuple[str, ...] = field(default_factory=tuple)


def _coerce_scalar(
    canonical_key: str,
    raw_val: str,
    *,
    is_boolean: bool = False,
) -> ScalarValue:
    val = raw_val.strip()
    if is_boolean or canonical_key in _BOOLEAN_KEYS:
        low = val.lower()
        if low in _BOOL_MAP:
            return _BOOL_MAP[low]
    if canonical_key in NUMERIC_KEYS or canonical_key.endswith(".value_with_tax"):
        try:
            num = float(val.replace(",", "."))
        except ValueError:
            return val
        return int(num) if num.is_integer() and "." not in val and "," not in val else num
    return val


def _normalize_legacy_value(canonical_key: str, raw_val: str) -> ScalarValue:
    val = raw_val.strip()
    norm_table = _LEGACY_ENUM_NORMALIZERS.get(canonical_key)
    if norm_table is not None:
        mapped = norm_table.get(val.lower())
        if mapped is not None:
            return mapped
    return _coerce_scalar(canonical_key, val)


def _parse_feed256_row(raw_row: dict[int, str], schema: TemplateSchema) -> dict[str, ScalarValue]:
    out: dict[str, ScalarValue] = {}
    for col_idx, raw_val in raw_row.items():
        col_def = schema.columns_by_index.get(col_idx)
        if col_def is None or col_def.canonical_key == "::record_action":
            continue
        deloc = col_def.aliases.to_canonical(raw_val)
        out[col_def.canonical_key] = _coerce_scalar(
            col_def.canonical_key,
            deloc,
            is_boolean=col_def.is_boolean_alias,
        )
    return out


def _parse_fptcustom_row(
    raw_row: dict[int, str],
    schema: TemplateSchema,
    unmapped: set[str],
) -> dict[str, ScalarValue]:
    out: dict[str, ScalarValue] = {}
    for col_idx, raw_val in raw_row.items():
        col_def = schema.columns_by_index.get(col_idx)
        if col_def is None:
            continue
        legacy_key = col_def.canonical_key
        if legacy_key in _IGNORED_LEGACY_COLS:
            continue
        mapped_key = FPTCUSTOM_TO_CANONICAL.get(legacy_key)
        if mapped_key is None:
            unmapped.add(legacy_key)
            continue
        if mapped_key == "product_type#1.value" and schema.product_types:
            out[mapped_key] = schema.product_types[0]
        else:
            out[mapped_key] = _normalize_legacy_value(mapped_key, raw_val)
    return out


def _row_to_item(
    canonical_row: dict[str, ScalarValue],
    schema: TemplateSchema,
    mkt_country: str,
) -> ProductItem | None:
    sku = str(canonical_row.pop("contribution_sku#1.value", "")).strip()
    if not sku or sku.lower().startswith("you must delete this line"):
        return None
    product_type = str(canonical_row.pop("product_type#1.value", "")).strip()
    if product_type.lower().startswith("you must delete this line"):
        return None
    if not product_type and schema.product_types:
        product_type = schema.product_types[0]

    shared: dict[str, AttributeValue] = {}
    localized: dict[str, AttributeValue] = {}
    for k, v in canonical_row.items():
        col_def = schema.columns_by_canonical.get(k)
        is_schema_localized = (
            col_def is not None
            and col_def.is_language_scoped
            and k not in SHARED_DESPITE_LANGUAGE_TAG
        )
        if is_marketplace_scoped_key(k) or is_schema_localized:
            localized[k] = v
        else:
            shared[k] = v
    return ProductItem(
        sku=sku,
        product_type=product_type,
        shared=shared,
        marketplaces={mkt_country: localized},
    )


def import_workbook(
    path: Path,
    *,
    country: str | None = None,
    catalog_name: str = "",
) -> ImportResult:
    """Import an existing filled Amazon `.xlsm` or `.xlsx` workbook into a canonical `Catalog`."""
    schema = load_template_schema(path)
    mkt_country = (country or schema.country).upper()
    if mkt_country == "UNKNOWN":
        msg = f"Cannot infer marketplace country for {path.name}; pass --country (e.g. 'NL')."
        raise ValueError(msg)

    with zipfile.ZipFile(path, "r") as zf:
        sst = read_shared_strings(zf)
        all_rows = read_sheet_rows(zf, schema.sheet_zip_path, shared_strings=sst)

    items: list[ProductItem] = []
    unmapped: set[str] = set()
    for rnum in sorted(all_rows):
        if rnum < schema.data_row:
            continue
        raw_row = all_rows[rnum]
        canonical_row = (
            _parse_feed256_row(raw_row, schema)
            if schema.fmt == "feedType256"
            else _parse_fptcustom_row(raw_row, schema, unmapped)
        )
        item = _row_to_item(canonical_row, schema, mkt_country)
        if item is not None:
            items.append(item)

    return ImportResult(
        catalog=Catalog(name=catalog_name or path.stem, items=items),
        source_schema=schema,
        unmapped_columns=tuple(sorted(unmapped)),
    )
