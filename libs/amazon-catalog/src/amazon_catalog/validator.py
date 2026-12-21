"""Pre-upload catalog safety validator catching common Amazon flat-file failure modes."""

from __future__ import annotations

import math
import re
import urllib.parse
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from amazon_catalog.catalog import PARENT_FORBIDDEN_OFFER_PREFIXES

if TYPE_CHECKING:
    from amazon_catalog.catalog import ScalarValue
    from amazon_catalog.profile import CatalogProfile
    from amazon_catalog.schema import TemplateSchema

Severity = Literal["error", "warning"]

_EAN_RE = re.compile(r"^\d{13}$")
_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
_SCI_NOTATION_RE = re.compile(r"^\d+(?:\.\d+)?[eE][+-]?\d+$")
_DIGITS_ONLY_RE = re.compile(r"^\d+$")
_HTML_TAG_RE = re.compile(
    r"<!--|</?(?:br|p|b|i|u|strong|em|ul|ol|li|div|span|h[1-6]|a|img|"
    r"table|tr|td|th|hr|font|center|sup|sub|small|blockquote|pre|code|"
    r"script|style|iframe)(?:\s[^<>]*)?/?>",
    re.IGNORECASE,
)
_EMOJI_PICTOGRAPH_RE = re.compile(
    r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u20E3"
    r"\u231A-\u231B\u23E9-\u23F3\u23F8-\u23FA\u25FD-\u25FE\u2B1B-\u2B1C\u2B50\u2B55]"
)
_MIN_FULL_UPDATE_COLS = 20
_MAX_TITLE_HARD = 200
_MAX_TITLE_MODULAR = 75
_MAX_HIGHLIGHT = 125
_MAX_BACKEND_KEYWORD_BYTES = 249
_MIN_TLD_LEN = 2
# Bare measurement without a size token: multi-letter units (case-insensitive) or lowercase
# single-letter units (`g`, `l`, `m`) so apparel/baby sizes like `2L`, `3M`, `12M` never match.
_BARE_MEASURE_SIZE_RE = re.compile(
    r"^\d+(?:[.,]\d+)?(?:\s*(?:[mM][lL]|[cC][lL]|[gG][rR]|[kK][gG]|[mM][gG]|"
    r"[oO][zZ]|[fF][lL]\.?\s*[oO][zZ]|[mM][mM]|[cC][mM]|[iI][nN]|g)|\s+[lm])$",
)
_GTIN_ID_TYPES = frozenset({"EAN", "GTIN", "UPC"})

_SKIP_TEXT_HYGIENE_PREFIXES = (
    "::",
    "amzn1.",
    "contribution_sku#",
    "product_type#",
    "child_parent_sku_relationship#",
    "compliance_media[",
    "compliance_media#",
)


@dataclass(frozen=True)
class ValidationIssue:
    """Single pre-upload validation finding for a SKU/attribute."""

    severity: Severity
    code: str
    sku: str
    attribute: str
    message: str


def _has_value(row: dict[str, ScalarValue], key: str) -> bool:
    val = row.get(key)
    return val is not None and not isinstance(val, bool) and bool(str(val).strip())


def _as_float(val: ScalarValue | None) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    try:
        return float(val.replace(",", "."))
    except ValueError:
        return None


def _check_parent_row(
    sku: str,
    row: dict[str, ScalarValue],
    var_theme: str,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    if not var_theme:
        issues.append(
            ValidationIssue(
                "error",
                "PARENT_MISSING_VARIATION_THEME",
                sku,
                "variation_theme#1.name",
                "Parent SKU must declare variation_theme#1.name.",
            ),
        )
    for key, val in row.items():
        if not str(val).strip():
            continue
        if key == "fulfillment_availability#1.fulfillment_channel_code":
            issues.append(
                ValidationIssue(
                    "error",
                    "PARENT_HAS_FULFILLMENT",
                    sku,
                    key,
                    "Parent SKU must not carry fulfillment_channel_code.",
                ),
            )
        elif key.startswith(("apparel_size#", "shapewear_size#")):
            issues.append(
                ValidationIssue(
                    "error",
                    "PARENT_HAS_SIZE_FIELD",
                    sku,
                    key,
                    f"Parent SKU must not carry size attribute {key!r} (Amazon 99022).",
                ),
            )
        elif key.startswith(PARENT_FORBIDDEN_OFFER_PREFIXES):
            issues.append(
                ValidationIssue(
                    "error",
                    "PARENT_HAS_OFFER_FIELD",
                    sku,
                    key,
                    f"Parent SKU must not carry offer attribute {key!r}.",
                ),
            )
    pid_type = str(row.get("amzn1.volt.ca.product_id_type", "")).strip().lower()
    pid_val = str(row.get("amzn1.volt.ca.product_id_value", "")).strip()
    if pid_type in {"ean", "gtin", "upc", "isbn"}:
        issues.append(
            ValidationIssue(
                "error",
                "PARENT_HAS_GTIN",
                sku,
                "amzn1.volt.ca.product_id_type",
                f"Parent SKU must not carry GTIN product_id_type {pid_type!r} (Amazon 100835).",
            ),
        )
    elif pid_type == "asin" or (not pid_type and pid_val):
        issues.append(
            ValidationIssue(
                "warning",
                "PARENT_HAS_PRODUCT_ID",
                sku,
                "amzn1.volt.ca.product_id_value",
                "Parent SKU carries product_id; omit product_id on variation parents to avoid "
                "cross-store ASIN conflicts (Amazon 101077).",
            ),
        )
    return issues


def _check_variation(
    sku: str,
    row: dict[str, ScalarValue],
    parent_themes: dict[str, str],
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    parentage = str(row.get("parentage_level#1.value", "")).strip().lower()
    parent_sku = str(row.get("child_parent_sku_relationship#1.parent_sku", "")).strip()
    var_theme = str(row.get("variation_theme#1.name", "")).strip()

    if parentage == "parent":
        return _check_parent_row(sku, row, var_theme)
    if parentage == "child":
        if not parent_sku:
            issues.append(
                ValidationIssue(
                    "error",
                    "CHILD_MISSING_PARENT",
                    sku,
                    "child_parent_sku_relationship#1.parent_sku",
                    "Child SKU must reference a parent_sku.",
                ),
            )
        elif parent_sku in parent_themes:
            p_theme = parent_themes[parent_sku]
            if p_theme and var_theme != p_theme:
                msg = f"Child theme {var_theme!r} != parent {parent_sku!r} theme {p_theme!r}."
                issues.append(
                    ValidationIssue(
                        "error",
                        "VARIATION_THEME_MISMATCH",
                        sku,
                        "variation_theme#1.name",
                        msg,
                    ),
                )
        else:
            msg = f"Child references parent_sku {parent_sku!r} not present as a parent in batch."
            issues.append(
                ValidationIssue(
                    "warning",
                    "PARENT_NOT_IN_BATCH",
                    sku,
                    "child_parent_sku_relationship#1.parent_sku",
                    msg,
                ),
            )
        if not var_theme:
            issues.append(
                ValidationIssue(
                    "error",
                    "CHILD_MISSING_VARIATION_THEME",
                    sku,
                    "variation_theme#1.name",
                    "Child SKU must declare variation_theme#1.name.",
                ),
            )
    return issues


def _check_fulfillment_and_id(sku: str, row: dict[str, ScalarValue]) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    parentage = str(row.get("parentage_level#1.value", "")).strip().lower()

    if parentage != "parent":
        fch = str(row.get("fulfillment_availability#1.fulfillment_channel_code", "")).strip()
        qty = row.get("fulfillment_availability#1.quantity")
        if fch == "DEFAULT":
            issues.append(
                ValidationIssue(
                    "error",
                    "FBM_CHANNEL_DETECTED",
                    sku,
                    "fulfillment_availability#1.fulfillment_channel_code",
                    "Fulfillment channel is DEFAULT (FBM); expected AMAZON_EU for FBA offers.",
                ),
            )
        if fch.startswith("AMAZON_") and qty is not None and str(qty).strip():
            issues.append(
                ValidationIssue(
                    "error",
                    "FBA_WITH_QUANTITY",
                    sku,
                    "fulfillment_availability#1.quantity",
                    "Populating fulfillment quantity on an FBA SKU can flip the offer to FBM.",
                ),
            )

    id_type = str(row.get("amzn1.volt.ca.product_id_type", "")).strip().upper()
    id_val = str(row.get("amzn1.volt.ca.product_id_value", "")).strip()
    if id_val:
        if _SCI_NOTATION_RE.match(id_val):
            issues.append(
                ValidationIssue(
                    "error",
                    "SCIENTIFIC_NOTATION_ID",
                    sku,
                    "amzn1.volt.ca.product_id_value",
                    f"Product ID {id_val!r} looks corrupted by Excel scientific notation.",
                ),
            )
        elif id_type == "EAN" and not _EAN_RE.match(id_val):
            issues.append(
                ValidationIssue(
                    "error",
                    "INVALID_EAN",
                    sku,
                    "amzn1.volt.ca.product_id_value",
                    f"EAN {id_val!r} is not a 13-digit number.",
                ),
            )
        elif id_type == "ASIN" and not _ASIN_RE.match(id_val):
            issues.append(
                ValidationIssue(
                    "error",
                    "INVALID_ASIN",
                    sku,
                    "amzn1.volt.ca.product_id_value",
                    f"ASIN {id_val!r} is not a valid 10-character alphanumeric ID.",
                ),
            )
    return issues


def _check_schema_and_hygiene(
    sku: str,
    row: dict[str, ScalarValue],
    schema: TemplateSchema,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    pt = str(row.get("product_type#1.value", "")).strip()
    if schema.product_types and pt not in schema.product_types:
        msg = f"product_type {pt!r} not in template product_types {schema.product_types}."
        issues.append(
            ValidationIssue("error", "PRODUCT_TYPE_MISMATCH", sku, "product_type#1.value", msg)
        )

    for ckey, val in row.items():
        col_def = schema.columns_by_canonical.get(ckey)
        if col_def is None:
            issues.append(
                ValidationIssue(
                    "warning",
                    "UNMAPPED_ATTRIBUTE",
                    sku,
                    ckey,
                    f"Attribute {ckey!r} does not exist in target template {schema.path.name}.",
                ),
            )
            continue
        if col_def.strict_enum:
            key_s = ("true" if val else "false") if isinstance(val, bool) else str(val)
            if col_def.aliases.to_localized(key_s) is None:
                sample = list(col_def.aliases.canonical_to_localized.keys())[:8]
                msg = f"Value {val!r} is invalid for {ckey!r} (sample valid: {sample})."
                issues.append(ValidationIssue("error", "INVALID_ENUM_VALUE", sku, ckey, msg))
        elif (
            ckey.startswith("recommended_browse_nodes#")
            and col_def.aliases.canonical_to_localized
            and col_def.aliases.to_localized(str(val)) is None
        ):
            valid_nodes = list(col_def.aliases.canonical_to_localized.keys())[:5]
            msg = (
                f"Browse node {val!r} is not listed in {schema.country} template "
                f"(template nodes: {valid_nodes}; check for cross-marketplace paste)."
            )
            issues.append(ValidationIssue("warning", "BROWSE_NODE_NOT_IN_TEMPLATE", sku, ckey, msg))

    mfr = str(row.get("manufacturer#1.value", "")).strip()
    if mfr and _DIGITS_ONLY_RE.match(mfr):
        msg = f"manufacturer {mfr!r} is purely numeric (possible browse node ID)."
        issues.append(
            ValidationIssue("warning", "NUMERIC_MANUFACTURER", sku, "manufacturer#1.value", msg)
        )

    item_w = _as_float(row.get("item_weight#1.value"))
    pkg_w = _as_float(row.get("item_package_weight#1.value"))
    item_unit = str(row.get("item_weight#1.unit", "")).strip()
    pkg_unit = str(row.get("item_package_weight#1.unit", "")).strip()
    if (
        item_w is not None
        and pkg_w is not None
        and item_unit
        and item_unit == pkg_unit
        and pkg_w < item_w
    ):
        issues.append(
            ValidationIssue(
                "warning",
                "PACKAGE_LIGHTER_THAN_ITEM",
                sku,
                "item_package_weight#1.value",
                f"Package weight ({pkg_w}) is lighter than item weight ({item_w}).",
            ),
        )

    return issues


def _check_weight_pair(
    sku: str,
    row: dict[str, ScalarValue],
    *,
    val_key: str,
    unit_key: str,
    incomplete_code: str,
) -> tuple[bool, bool, list[ValidationIssue]]:
    issues: list[ValidationIssue] = []
    raw_val = row.get(val_key)
    has_val_present = raw_val is not None and bool(str(raw_val).strip())
    has_unit = _has_value(row, unit_key)
    if has_val_present:
        num = _as_float(raw_val)
        if num is None or not math.isfinite(num) or num <= 0:
            issues.append(
                ValidationIssue(
                    "error",
                    "INVALID_WEIGHT",
                    sku,
                    val_key,
                    f"Weight {raw_val!r} must be a positive finite number.",
                ),
            )
            return True, has_unit, issues
    if has_val_present != has_unit:
        missing_key = unit_key if has_val_present else val_key
        issues.append(
            ValidationIssue(
                "error",
                incomplete_code,
                sku,
                missing_key,
                f"{val_key.split('#', maxsplit=1)[0]} requires both value and unit (Amazon 90220).",
            ),
        )
    return has_val_present, has_unit, issues


def _check_package_weight_and_full_update(
    sku: str,
    row: dict[str, ScalarValue],
    schema: TemplateSchema,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    parentage = str(row.get("parentage_level#1.value", "")).strip().lower()
    if parentage == "parent":
        return issues

    _, _, iw_issues = _check_weight_pair(
        sku,
        row,
        val_key="item_weight#1.value",
        unit_key="item_weight#1.unit",
        incomplete_code="INCOMPLETE_ITEM_WEIGHT",
    )
    issues.extend(iw_issues)
    has_pw_val, has_pw_unit, pw_issues = _check_weight_pair(
        sku,
        row,
        val_key="item_package_weight#1.value",
        unit_key="item_package_weight#1.unit",
        incomplete_code="INCOMPLETE_PACKAGE_WEIGHT",
    )
    issues.extend(pw_issues)

    if str(row.get("::record_action", "")).strip().lower() != "full_update":
        return issues

    fch = str(row.get("fulfillment_availability#1.fulfillment_channel_code", "")).strip()
    if (
        not has_pw_val
        and not has_pw_unit
        and fch.startswith("AMAZON_")
        and "item_package_weight#1.value" in schema.columns_by_canonical
        and "item_package_weight#1.unit" in schema.columns_by_canonical
    ):
        issues.append(
            ValidationIssue(
                "warning",
                "FBA_MISSING_PACKAGE_WEIGHT",
                sku,
                "item_package_weight#1.value",
                "FBA full_update without item_package_weight (value + unit) often fails "
                "with Amazon 90220.",
            ),
        )

    id_type = str(row.get("amzn1.volt.ca.product_id_type", "")).strip().upper()
    if (
        id_type in _GTIN_ID_TYPES
        and _has_value(row, "amzn1.volt.ca.product_id_value")
        and "part_number#1.value" in schema.columns_by_canonical
        and not _has_value(row, "part_number#1.value")
    ):
        issues.append(
            ValidationIssue(
                "warning",
                "FULL_UPDATE_MISSING_PART_NUMBER",
                sku,
                "part_number#1.value",
                "New GTIN/EAN listing via full_update without part_number#1.value may "
                "fail with Amazon 8560 under Brand Registry.",
            ),
        )

    if len(row) < _MIN_FULL_UPDATE_COLS:
        msg = f"full_update has only {len(row)} columns; verify no catalog fields will be wiped."
        issues.append(ValidationIssue("warning", "SPARSE_FULL_UPDATE", sku, "::record_action", msg))
    return issues


def _check_titles(
    sku: str,
    row: dict[str, ScalarValue],
    schema: TemplateSchema,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    raw_title = row.get("item_name#1.value")
    raw_highlight = row.get("title_differentiation#1.value")
    title = raw_title if isinstance(raw_title, str) else ""
    highlight = raw_highlight if isinstance(raw_highlight, str) else ""
    highlight_active = bool(highlight.strip()) and (
        "title_differentiation#1.value" in schema.columns_by_canonical
    )

    if len(title) > _MAX_TITLE_HARD:
        msg = f"Title is {len(title)} chars (hard Amazon limit is {_MAX_TITLE_HARD})."
        issues.append(ValidationIssue("error", "TITLE_TOO_LONG", sku, "item_name#1.value", msg))
    elif len(title) > _MAX_TITLE_MODULAR:
        sev: Severity = "error" if highlight_active else "warning"
        reason = (
            f"Amazon suppresses Item Highlights when title exceeds {_MAX_TITLE_MODULAR} chars."
            if highlight_active
            else f"Exceeds Amazon {_MAX_TITLE_MODULAR}-char modular title guideline."
        )
        msg = f"Title is {len(title)} chars (> {_MAX_TITLE_MODULAR}): {reason}"
        issues.append(
            ValidationIssue(sev, "TITLE_EXCEEDS_MODULAR_LIMIT", sku, "item_name#1.value", msg),
        )

    if len(highlight) > _MAX_HIGHLIGHT:
        msg = f"Item Highlight is {len(highlight)} chars (max {_MAX_HIGHLIGHT})."
        issues.append(
            ValidationIssue(
                "error", "HIGHLIGHT_TOO_LONG", sku, "title_differentiation#1.value", msg
            ),
        )
    return issues


def _is_valid_https_url(text: str) -> bool:
    if not text or any(ch.isspace() for ch in text) or not text.isascii():
        return False
    try:
        parsed = urllib.parse.urlparse(text)
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.username is not None or parsed.password is not None:
        return False
    host = parsed.hostname
    if host is None or "." not in host:
        return False
    labels = host.split(".")
    if any(not lbl for lbl in labels) or len(labels[-1]) < _MIN_TLD_LEN or not labels[-1].isalpha():
        return False
    return bool(parsed.path.strip("/"))


def _is_compliance_url_key(ckey: str) -> bool:
    return ckey.startswith(("compliance_media[", "compliance_media#")) and ckey.endswith(
        ".source_location"
    )


def _check_single_text_field(sku: str, ckey: str, raw_val: ScalarValue) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    if _is_compliance_url_key(ckey):
        if isinstance(raw_val, str) and not raw_val:
            return issues
        if not isinstance(raw_val, str) or not _is_valid_https_url(raw_val):
            msg = (
                f"Compliance media URL {raw_val!r} must be a valid ASCII https:// document URL "
                "without spaces."
            )
            issues.append(ValidationIssue("error", "INVALID_COMPLIANCE_URL", sku, ckey, msg))
        return issues

    if not isinstance(raw_val, str) or not raw_val:
        return issues

    if not ckey.startswith(_SKIP_TEXT_HYGIENE_PREFIXES):
        if _EMOJI_PICTOGRAPH_RE.search(raw_val):
            msg = f"Attribute {ckey!r} contains emoji or Unicode pictograph (Amazon 120010)."
            issues.append(ValidationIssue("error", "EMOJI_IN_TEXT", sku, ckey, msg))
        if _HTML_TAG_RE.search(raw_val):
            msg = f"Attribute {ckey!r} contains HTML markup (forbidden by Amazon)."
            issues.append(ValidationIssue("error", "HTML_IN_TEXT", sku, ckey, msg))
    return issues


def _check_text_and_compliance(
    sku: str,
    row: dict[str, ScalarValue],
    schema: TemplateSchema,
) -> list[ValidationIssue]:
    issues = _check_titles(sku, row, schema)
    keyword_slots: list[str] = []
    for ckey, raw_val in sorted(row.items()):
        issues.extend(_check_single_text_field(sku, ckey, raw_val))
        if (
            ckey.startswith("generic_keyword#")
            and ckey.endswith(".value")
            and isinstance(raw_val, str)
            and raw_val
        ):
            keyword_slots.append(raw_val)

    if keyword_slots:
        combined = " ".join(keyword_slots)
        byte_len = len(combined.encode("utf-8"))
        if byte_len > _MAX_BACKEND_KEYWORD_BYTES:
            msg = (
                f"Backend keywords are {byte_len} UTF-8 bytes "
                f"(Amazon requires < {_MAX_BACKEND_KEYWORD_BYTES + 1} bytes)."
            )
            issues.append(
                ValidationIssue(
                    "warning", "BACKEND_KEYWORDS_TOO_LONG", sku, "generic_keyword#1.value", msg
                ),
            )
    return issues


def _canonical_theme_parts(theme: str) -> tuple[str, ...]:
    parts = [p.strip().upper().removesuffix("_NAME") for p in theme.split("/") if p.strip()]
    return tuple(sorted(set(parts)))


def _variation_key_for_theme(
    canon_parts: tuple[str, ...],
    row: dict[str, ScalarValue],
) -> tuple[str, tuple[str, ...]] | None:
    def _norm(key: str) -> str:
        val = row.get(key)
        if val is None or isinstance(val, bool):
            return ""
        return " ".join(str(val).strip().lower().split())

    if canon_parts == ("SIZE",):
        sz = _norm("size#1.value")
        return ("size#1.value", (sz,)) if sz else None
    if canon_parts == ("COLOR",):
        col = _norm("color#1.value")
        return ("color#1.value", (col,)) if col else None
    if canon_parts == ("COLOR", "SIZE"):
        col, sz = _norm("color#1.value"), _norm("size#1.value")
        return ("size#1.value", (col, sz)) if (col and sz) else None
    return None


def _check_variation_siblings(resolved_rows: list[dict[str, ScalarValue]]) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    seen_keys: dict[tuple[str, tuple[str, ...]], dict[tuple[str, ...], str]] = {}

    for row in resolved_rows:
        parentage = str(row.get("parentage_level#1.value", "")).strip().lower()
        if parentage != "child":
            continue
        sku = str(row.get("contribution_sku#1.value", "")).strip()
        parent_sku = str(row.get("child_parent_sku_relationship#1.parent_sku", "")).strip()
        theme = str(row.get("variation_theme#1.name", "")).strip().upper()
        if not sku or not parent_sku or not theme:
            continue

        canon_parts = _canonical_theme_parts(theme)
        if "SIZE" in canon_parts:
            raw_size = row.get("size#1.value")
            if isinstance(raw_size, str) and _BARE_MEASURE_SIZE_RE.match(raw_size.strip()):
                issues.append(
                    ValidationIssue(
                        "warning",
                        "BARE_MEASURE_IN_SIZE",
                        sku,
                        "size#1.value",
                        f"Size {raw_size!r} is a bare measurement without a standard size label "
                        "(e.g. 'S', 'M', 'L'); Amazon's size normalizer may collapse sibling "
                        "variations (8801).",
                    ),
                )

        vkey_info = _variation_key_for_theme(canon_parts, row)
        if vkey_info is None:
            continue
        attr_name, vkey = vkey_info
        group = seen_keys.setdefault((parent_sku, canon_parts), {})
        existing = group.get(vkey)
        if existing is not None and existing != sku:
            issues.append(
                ValidationIssue(
                    "error",
                    "DUPLICATE_VARIATION_ATTRIBUTES",
                    sku,
                    attr_name,
                    f"Child {sku!r} duplicates variation attributes {vkey!r} of sibling "
                    f"{existing!r} under parent {parent_sku!r} (Amazon 8801).",
                ),
            )
        else:
            group.setdefault(vkey, sku)
    return issues


def _check_size_and_epr(sku: str, row: dict[str, ScalarValue]) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    for prefix in ("apparel_size#1", "shapewear_size#1"):
        if str(row.get(f"{prefix}.size_system", "")).strip() == "as3":
            for sub in ("body_type", "height_type"):
                key = f"{prefix}.{sub}"
                if _has_value(row, key):
                    issues.append(
                        ValidationIssue(
                            "error",
                            "AS3_DISALLOWED_SIZE_SUBFIELD",
                            sku,
                            key,
                            f"{key!r} is disallowed under size_system='as3' (Amazon 90248).",
                        ),
                    )
            if prefix == "apparel_size#1":
                sz = str(row.get(f"{prefix}.size", "")).strip()
                if sz in {"2x_s", "2x_l"}:
                    replacement = "xx_s" if sz == "2x_s" else "xx_l"
                    issues.append(
                        ValidationIssue(
                            "error",
                            "AS3_INVALID_ALPHA_SIZE",
                            sku,
                            f"{prefix}.size",
                            f"Size {sz!r} is rejected under size_system='as3' (Amazon 90004205); "
                            f"use {replacement!r}.",
                        ),
                    )
    if _has_value(row, "epr_product_packaging#1.main_material") and not _has_value(
        row, "epr_product_packaging#1.granular_materials#1.granular_material"
    ):
        issues.append(
            ValidationIssue(
                "error",
                "INCOMPLETE_EPR_PACKAGING",
                sku,
                "epr_product_packaging#1.main_material",
                "epr_product_packaging#1.main_material requires granular_materials "
                "(Amazon 99022); omit main_material or provide granular_materials.",
            ),
        )
    return issues


def validate_rows(
    resolved_rows: list[dict[str, ScalarValue]],
    schema: TemplateSchema,
    *,
    profile: CatalogProfile | None = None,
) -> list[ValidationIssue]:
    """Validate canonical resolved SKU rows against `schema` and Amazon safety invariants."""
    issues: list[ValidationIssue] = []
    seen_skus: set[str] = set()
    parent_themes: dict[str, str] = {}

    for row in resolved_rows:
        sku = str(row.get("contribution_sku#1.value", "")).strip()
        if not sku:
            issues.append(
                ValidationIssue(
                    "error", "MISSING_SKU", "<empty>", "contribution_sku#1.value", "Empty SKU."
                ),
            )
            continue
        if sku in seen_skus:
            issues.append(
                ValidationIssue(
                    "error",
                    "DUPLICATE_SKU",
                    sku,
                    "contribution_sku#1.value",
                    f"Duplicate SKU {sku!r}.",
                ),
            )
        seen_skus.add(sku)
        if str(row.get("parentage_level#1.value", "")).lower() == "parent":
            parent_themes[sku] = str(row.get("variation_theme#1.name", ""))

    for row in resolved_rows:
        sku = str(row.get("contribution_sku#1.value", "<empty>")).strip()
        if profile is not None and profile.product_types:
            pt = str(row.get("product_type#1.value", "")).strip()
            if pt not in profile.product_types:
                msg = (
                    f"product_type {pt!r} is not allowed by profile {profile.name!r} "
                    f"(allowed: {profile.product_types})."
                )
                issues.append(
                    ValidationIssue(
                        "error",
                        "PROFILE_PRODUCT_TYPE_MISMATCH",
                        sku,
                        "product_type#1.value",
                        msg,
                    ),
                )
        issues.extend(_check_variation(sku, row, parent_themes))
        issues.extend(_check_fulfillment_and_id(sku, row))
        issues.extend(_check_schema_and_hygiene(sku, row, schema))
        issues.extend(_check_package_weight_and_full_update(sku, row, schema))
        issues.extend(_check_text_and_compliance(sku, row, schema))
        issues.extend(_check_size_and_epr(sku, row))

    issues.extend(_check_variation_siblings(resolved_rows))
    return issues
