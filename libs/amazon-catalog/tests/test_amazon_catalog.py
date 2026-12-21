"""Tests for amazon-catalog schema parsing, import, validation, and surgical OOXML compile."""

from __future__ import annotations

import base64
import json
import os
import urllib.parse
import zipfile
from typing import TYPE_CHECKING

import pytest
from amazon_catalog.board import build_board_from_manifest, load_board_manifest
from amazon_catalog.catalog import Catalog, ProductItem
from amazon_catalog.cli import main as cli_main
from amazon_catalog.compiler import compile_to_template, diff_catalog_vs_template
from amazon_catalog.importer import import_workbook
from amazon_catalog.ooxml import read_sheet_rows
from amazon_catalog.profile import load_profile
from amazon_catalog.report import (
    FieldTarget,
    FindingGroup,
    ProcessingFinding,
    ProcessingReport,
    SkuSubmissionStatus,
    parse_processing_summary,
    parse_sku_outcome,
)
from amazon_catalog.review import (
    BoardReview,
    ReviewSku,
    VariationFamily,
    amazon_product_url,
    build_catalog_review,
    format_size_label,
)
from amazon_catalog.review_html import render_board_html, render_review_html
from amazon_catalog.schema import (
    COUNTRY_TO_AMAZON_DOMAIN,
    MARKETPLACE_ID_TO_COUNTRY,
    attribute_group,
    is_strictly_required,
    load_template_schema,
)
from amazon_catalog.validator import ValidationIssue, validate_rows

if TYPE_CHECKING:
    from pathlib import Path

    from amazon_catalog.catalog import ScalarValue

_WB_CT = "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
_WS_CT = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
_REL_CT = "application/vnd.openxmlformats-package.relationships+xml"
_WS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    f'<Default Extension="rels" ContentType="{_REL_CT}"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    f'<Override PartName="/xl/workbook.xml" ContentType="{_WB_CT}"/>'
    f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{_WS_CT}"/>'
    "</Types>"
)

_WORKBOOK_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
    '<sheets><sheet name="Sjabloon" sheetId="1" r:id="rId1"/></sheets>'
    "</workbook>"
)

_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    f'<Relationship Id="rId1" Type="{_WS_REL}" Target="worksheets/sheet1.xml"/>'
    "</Relationships>"
)


def _make_feed256_template(path: Path) -> Path:
    mkt = "marketplace_id=A1805IZSGTT6HS"
    aliases = [
        {
            "attribute": "::record_action",
            "aliases": {
                "Bewerken (gedeeltelijke update)": "partial_update",
                "Aanmaken of vervangen (volledige update)": "full_update",
            },
        },
        {
            "attribute": f"parentage_level[{mkt}]#1.value",
            "aliases": {"Ouder": "parent", "Kind": "child"},
        },
        {
            "attribute": "variation_theme#1.name",
            "aliases": {"MAAT": "SIZE", "KLEUR/MAAT": "COLOR/SIZE"},
        },
        {
            "attribute": "fulfillment_availability#1.fulfillment_channel_code",
            "aliases": {
                "Fulfillment by Amazon (EU)": "AMAZON_EU",
                "Fulfillment by Merchant (standaard)": "DEFAULT",
            },
        },
        {
            "attribute": f"batteries_required[{mkt}]#1.value",
            "aliases": {"Ja": "true", "Nee": "false"},
        },
        {"attribute": f"item_weight[{mkt}]#1.unit", "aliases": {"Gram": "grams"}},
        {"attribute": f"item_package_weight[{mkt}]#1.unit", "aliases": {"Gram": "grams"}},
        {
            "attribute": (
                f"purchasable_offer[{mkt}][audience=ALL]#1.our_price#1.schedule#1.value_with_tax"
            ),
            "aliases": {"Aanbieding verwijderen": "amzn1.volt.cv.delete_ump_variant"},
        },
        {
            "attribute": f"recommended_browse_nodes[{mkt}]#1.value",
            "aliases": {"Health > Towels (16451584031)": "16451584031"},
        },
    ]
    qs = urllib.parse.urlencode({
        "feedType": "256",
        "timestamp": "2026-05-14T15:24:44Z",
        "primaryMarketplaceId": "amzn1.mp.o.A1805IZSGTT6HS",
        "contentLanguageTag": "nl_NL",
        "labelRow": "4",
        "attributeRow": "5",
        "dataRow": "7",
        "ptds": base64.b64encode(b"SANITARY_NAPKIN").decode(),
        "attributeSettings": base64.b64encode(json.dumps(aliases).encode()).decode(),
    })
    cols = [
        ("A", "SKU", "contribution_sku#1.value"),
        ("B", "Producttype", "product_type#1.value"),
        ("C", "Actie", "::record_action"),
        ("D", "Niveau", f"parentage_level[{mkt}]#1.value"),
        ("E", "Parent SKU", f"child_parent_sku_relationship[{mkt}]#1.parent_sku"),
        ("F", "Variatie", "variation_theme#1.name"),
        ("G", "Titel", f"item_name[{mkt}][language_tag=nl_NL]#1.value"),
        ("H", "Fabrikant", f"manufacturer[{mkt}][language_tag=nl_NL]#1.value"),
        ("I", "ID Type", "amzn1.volt.ca.product_id_type"),
        ("J", "ID Value", "amzn1.volt.ca.product_id_value"),
        ("K", "FBA", "fulfillment_availability#1.fulfillment_channel_code"),
        ("L", "Batterijen", f"batteries_required[{mkt}]#1.value"),
        ("M", "Gewicht", f"item_weight[{mkt}]#1.value"),
        ("N", "Gewicht Eenheid", f"item_weight[{mkt}]#1.unit"),
        ("O", "Pakket Gewicht", f"item_package_weight[{mkt}]#1.value"),
        ("P", "Pakket Eenheid", f"item_package_weight[{mkt}]#1.unit"),
        (
            "Q",
            "Prijs",
            f"purchasable_offer[{mkt}][audience=ALL]#1.our_price#1.schedule#1.value_with_tax",
        ),
        ("R", "Browse Node", f"recommended_browse_nodes[{mkt}]#1.value"),
        ("S", "Highlight", f"title_differentiation[{mkt}][language_tag=nl_NL]#1.value"),
    ]
    r4 = "".join(f'<c r="{c}4" t="inlineStr"><is><t>{lbl}</t></is></c>' for c, lbl, _ in cols)
    r5 = "".join(f'<c r="{c}5" t="inlineStr"><is><t>{attr}</t></is></c>' for c, _, attr in cols)
    strict_dvs = "".join(
        f'<dataValidation type="list" showInputMessage="1" showErrorMessage="1" '
        f'sqref="{col}7:{col}100"><formula1>"A,B"</formula1></dataValidation>'
        for col in ("C", "D", "F", "K", "L", "N", "P")
    )
    open_dv = (
        '<dataValidation type="list" showInputMessage="1" sqref="Q7:Q100">'
        '<formula1>"Aanbieding verwijderen"</formula1></dataValidation>'
        '<dataValidation type="list" showInputMessage="1" sqref="R7:R100">'
        '<formula1>"Health &gt; Towels (16451584031)"</formula1></dataValidation>'
    )
    dv = f'<dataValidations count="9">{strict_dvs}{open_dv}</dataValidations>'
    qs_esc = qs.replace("&", "&amp;")
    r1 = f'<row r="1"><c r="A1" t="inlineStr"><is><t>settings={qs_esc}</t></is></c></row>'
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<dimension ref="A1:S6"/>'
        "<sheetData>"
        f"{r1}"
        f'<row r="4">{r4}</row>'
        f'<row r="5">{r5}</row>'
        "</sheetData>"
        f"{dv}"
        "</worksheet>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("xl/workbook.xml", _WORKBOOK_XML)
        zf.writestr("xl/_rels/workbook.xml.rels", _RELS_XML)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return path


def test_compile_preserves_ooxml_and_localizes_via_row1_aliases(tmp_path: Path) -> None:
    tpl = _make_feed256_template(tmp_path / "nl_template.xlsm")
    out = tmp_path / "nl_out.xlsm"

    cat = Catalog(
        name="demo",
        items=[
            ProductItem(
                sku="ITEM-XL",
                product_type="SANITARY_NAPKIN",
                shared={
                    "manufacturer#1.value": "AcmeBrand",
                    "fulfillment_availability#1.fulfillment_channel_code": "AMAZON_EU",
                    "batteries_required#1.value": False,
                    "item_weight#1.value": 230,
                    "item_weight#1.unit": "grams",
                    "item_package_weight#1.value": 250,
                    "item_package_weight#1.unit": "grams",
                },
                marketplaces={
                    "NL": {
                        "item_name#1.value": "AcmeBrand Night",
                        "amzn1.volt.ca.product_id_type": "EAN",
                        "amzn1.volt.ca.product_id_value": "1234567890123",
                    },
                },
            ),
            ProductItem(
                sku="ITEM-PARENT",
                product_type="SANITARY_NAPKIN",
                shared={
                    "parentage_level#1.value": "parent",
                    "variation_theme#1.name": "SIZE",
                    "manufacturer#1.value": "AcmeBrand",
                    "batteries_required#1.value": False,
                },
                marketplaces={"NL": {"item_name#1.value": "AcmeBrand Parent"}},
            ),
            ProductItem(
                sku="ITEM-M",
                product_type="SANITARY_NAPKIN",
                shared={
                    "parentage_level#1.value": "child",
                    "child_parent_sku_relationship#1.parent_sku": "ITEM-PARENT",
                    "variation_theme#1.name": "SIZE",
                    "manufacturer#1.value": "AcmeBrand",
                    "fulfillment_availability#1.fulfillment_channel_code": "AMAZON_EU",
                    "batteries_required#1.value": False,
                },
                marketplaces={"NL": {"item_name#1.value": "AcmeBrand Day"}},
            ),
        ],
    )

    res = compile_to_template(cat, tpl, out, record_action="partial_update")
    assert res.row_count == 3
    assert res.country == "NL"
    assert not any(i.severity == "error" for i in res.issues)

    with zipfile.ZipFile(out, "r") as zf:
        assert "macroEnabled" in zf.read("[Content_Types].xml").decode()
        sheet_raw = zf.read("xl/worksheets/sheet1.xml").decode()
        assert '<dataValidations count="9">' in sheet_raw
        rows = read_sheet_rows(zf, "xl/worksheets/sheet1.xml")

    assert rows[7][3] == "Bewerken (gedeeltelijke update)"
    assert rows[7][10] == "1234567890123"
    assert rows[7][11] == "Fulfillment by Amazon (EU)"
    assert rows[7][12] == "Nee"
    assert rows[8][4] == "Ouder"
    assert rows[8][6] == "MAAT"
    assert rows[9][4] == "Kind"

    reimported = import_workbook(out)
    assert [i.sku for i in reimported.catalog.items] == [
        "ITEM-XL",
        "ITEM-PARENT",
        "ITEM-M",
    ]
    shared0 = reimported.catalog.items[0].shared
    assert shared0["fulfillment_availability#1.fulfillment_channel_code"] == "AMAZON_EU"
    assert shared0["batteries_required#1.value"] is False
    assert reimported.catalog.items[1].shared["parentage_level#1.value"] == "parent"


def test_validator_blocks_catalog_breaking_errors_and_warns_on_hygiene(tmp_path: Path) -> None:
    tpl = _make_feed256_template(tmp_path / "nl_template.xlsm")
    schema = load_template_schema(tpl)

    bad_rows: list[dict[str, ScalarValue]] = [
        {
            "contribution_sku#1.value": "ITEM-XL",
            "product_type#1.value": "SANITARY_NAPKIN",
            "::record_action": "partial_update",
            "manufacturer#1.value": "64808031",
            "amzn1.volt.ca.product_id_type": "EAN",
            "amzn1.volt.ca.product_id_value": "1.23456E+12",
            "fulfillment_availability#1.fulfillment_channel_code": "DEFAULT",
            "item_weight#1.value": 230,
            "item_weight#1.unit": "grams",
            "item_package_weight#1.value": 15,
            "item_package_weight#1.unit": "grams",
            "purchasable_offer[audience=ALL]#1.our_price#1.schedule#1.value_with_tax": 39.99,
            "recommended_browse_nodes#1.value": "64808031",
        },
        {
            "contribution_sku#1.value": "ITEM-PARENT",
            "product_type#1.value": "SANITARY_NAPKIN",
            "::record_action": "partial_update",
            "parentage_level#1.value": "parent",
            "variation_theme#1.name": "model-sizename",
        },
    ]

    issues = validate_rows(bad_rows, schema)
    codes = {(i.severity, i.code) for i in issues}
    assert ("error", "FBM_CHANNEL_DETECTED") in codes
    assert ("error", "SCIENTIFIC_NOTATION_ID") in codes
    assert ("error", "INVALID_ENUM_VALUE") in codes
    enum_attrs = {i.attribute for i in issues if i.code == "INVALID_ENUM_VALUE"}
    assert enum_attrs == {"variation_theme#1.name"}
    assert ("warning", "NUMERIC_MANUFACTURER") in codes
    assert ("warning", "PACKAGE_LIGHTER_THAN_ITEM") in codes
    assert ("warning", "BROWSE_NODE_NOT_IN_TEMPLATE") in codes

    bad_cat = Catalog(
        items=[
            ProductItem(
                sku="BAD",
                product_type="SANITARY_NAPKIN",
                shared={"fulfillment_availability#1.fulfillment_channel_code": "DEFAULT"},
            ),
        ],
    )
    with pytest.raises(ValueError, match="Refusing to compile"):
        compile_to_template(bad_cat, tpl, tmp_path / "blocked.xlsm")


def test_diff_reports_unmapped_attributes(tmp_path: Path) -> None:
    tpl = _make_feed256_template(tmp_path / "nl_template.xlsm")
    cat = Catalog(
        items=[
            ProductItem(
                sku="ITEM-XL",
                product_type="SANITARY_NAPKIN",
                shared={"nonexistent_field#1.value": "x"},
            ),
        ],
    )
    rep = diff_catalog_vs_template(cat, tpl)
    assert rep.country == "NL"
    assert rep.unmapped_catalog_attributes == ("nonexistent_field#1.value",)


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Vereist", True),
        ("Obligatoire", True),
        ("Required", True),
        ("Erforderlich", True),
        ("Voorwaardelijk vereist", False),
        ("Requis à titre conditionnel", False),
        ("Conditionally Required", False),
        ("Obbligatorio a determinate condizioni", False),
        ("Optioneel", False),
        ("", False),
    ],
)
def test_is_strictly_required(label: str, *, expected: bool) -> None:
    assert is_strictly_required(label) is expected


def _make_processing_summary(
    path: Path,
    *,
    summary_sheet_name: str = "Overzicht van de verwerkte feed",
    err_cat: str = "FOUT",
    warn_cat: str = "WAARSCHUWING",
) -> Path:
    qs = urllib.parse.urlencode({
        "feedType": "256",
        "timestamp": "2026-12-19T13:49:47Z",
        "primaryMarketplaceId": "amzn1.mp.o.A1805IZSGTT6HS",
        "contentLanguageTag": "nl_NL",
        "isProcessingSummary": "true",
        "labelRow": "4",
        "attributeRow": "5",
        "dataRow": "7",
        "ptds": base64.b64encode(b"SANITARY_NAPKIN").decode(),
    }).replace("&", "&amp;")

    ct = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        f'<Default Extension="rels" ContentType="{_REL_CT}"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/xl/workbook.xml" ContentType="{_WB_CT}"/>'
        f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{_WS_CT}"/>'
        f'<Override PartName="/xl/worksheets/sheet2.xml" ContentType="{_WS_CT}"/>'
        "</Types>"
    )
    wb = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<sheets>"
        f'<sheet name="{summary_sheet_name}" sheetId="1" r:id="rId1"/>'
        '<sheet name="Sjabloon" sheetId="2" r:id="rId2"/>'
        "</sheets></workbook>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="rId1" Type="{_WS_REL}" Target="worksheets/sheet1.xml"/>'
        f'<Relationship Id="rId2" Type="{_WS_REL}" Target="worksheets/sheet2.xml"/>'
        "</Relationships>"
    )
    summary_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="4"><c r="E4"><v>2</v></c></row>'
        '<row r="5"><c r="E5"><v>1</v></c></row>'
        '<row r="6"><c r="E6"><v>0</v></c></row>'
        '<row r="7"><c r="E7"><v>1</v></c></row>'
        '<row r="8"><c r="E8"><v>1</v></c></row>'
        '<row r="17">'
        '<c r="B17" t="inlineStr"><is><t>#</t></is></c>'
        '<c r="H17" t="inlineStr"><is><t>SKU</t></is></c>'
        "</row>"
        '<row r="18">'
        '<c r="B18"><v>1</v></c>'
        '<c r="C18" t="inlineStr"><is><t>100540</t></is></c>'
        f'<c r="D18" t="inlineStr"><is><t>{warn_cat}</t></is></c>'
        '<c r="E18" t="inlineStr"><is><t>NL</t></is></c>'
        '<c r="F18" t="inlineStr"><is><t>Doc rejected</t></is></c>'
        '<c r="G18" t="inlineStr"><is><t>B7</t></is></c>'
        '<c r="H18" t="inlineStr"><is><t>ITEM-XL</t></is></c>'
        "</row>"
        '<row r="19">'
        '<c r="B19"><v>2</v></c>'
        '<c r="C19" t="inlineStr"><is><t>8541</t></is></c>'
        f'<c r="D19" t="inlineStr"><is><t>{err_cat}</t></is></c>'
        '<c r="E19" t="inlineStr"><is><t>NL</t></is></c>'
        '<c r="F19" t="inlineStr"><is><t>EAN mismatch</t></is></c>'
        '<c r="G19" t="inlineStr"><is><t>N8</t></is></c>'
        '<c r="H19" t="inlineStr"><is><t>BAD-SKU</t></is></c>'
        "</row>"
        "</sheetData></worksheet>"
    )
    data_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        f'<row r="1"><c r="A1" t="inlineStr"><is><t>settings={qs}</t></is></c></row>'
        '<row r="4">'
        '<c r="A4" t="inlineStr"><is><t>Submission Status</t></is></c>'
        '<c r="B4" t="inlineStr"><is><t>Errors</t></is></c>'
        '<c r="C4" t="inlineStr"><is><t>Suggestions</t></is></c>'
        '<c r="D4" t="inlineStr"><is><t>SKU</t></is></c>'
        '<c r="E4" t="inlineStr"><is><t>ID Type</t></is></c>'
        '<c r="F4" t="inlineStr"><is><t>ID Value</t></is></c>'
        "</row>"
        '<row r="5">'
        '<c r="A5" t="inlineStr"><is><t>::submission_status</t></is></c>'
        '<c r="B5" t="inlineStr"><is><t>::number_of_attributes_with_errors</t></is></c>'
        '<c r="C5" t="inlineStr"><is><t>::number_of_attributes_with_other_suggestions</t></is></c>'
        '<c r="D5" t="inlineStr"><is><t>contribution_sku#1.value</t></is></c>'
        '<c r="E5" t="inlineStr"><is><t>amzn1.volt.ca.product_id_type</t></is></c>'
        '<c r="F5" t="inlineStr"><is><t>amzn1.volt.ca.product_id_value</t></is></c>'
        "</row>"
        '<row r="7">'
        '<c r="A7" t="inlineStr"><is><t>Succes</t></is></c>'
        '<c r="B7"><v>0</v></c><c r="C7"><v>1</v></c>'
        '<c r="D7" t="inlineStr"><is><t>ITEM-XL</t></is></c>'
        '<c r="E7" t="inlineStr"><is><t>EAN</t></is></c>'
        '<c r="F7" t="inlineStr"><is><t>1234567890123</t></is></c>'
        "</row>"
        '<row r="8">'
        '<c r="A8" t="inlineStr"><is><t>Incomplete</t></is></c>'
        '<c r="B8"><v>1</v></c><c r="C8"><v>0</v></c>'
        '<c r="D8" t="inlineStr"><is><t>BAD-SKU</t></is></c>'
        '<c r="E8" t="inlineStr"><is><t>ASIN</t></is></c>'
        '<c r="F8" t="inlineStr"><is><t>B000TEST01</t></is></c>'
        "</row>"
        "</sheetData></worksheet>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", ct)
        zf.writestr("xl/workbook.xml", wb)
        zf.writestr("xl/_rels/workbook.xml.rels", rels)
        zf.writestr("xl/worksheets/sheet1.xml", summary_xml)
        zf.writestr("xl/worksheets/sheet2.xml", data_xml)
    return path


@pytest.mark.parametrize(
    ("sheet_name", "warn_cat", "err_cat"),
    [
        ("Overzicht van de verwerkte feed", "WAARSCHUWING", "FOUT"),
        ("Sammanfattning av flödesbearbet", "VARNING", "FEL"),
        ("Podsumowanie przetwarzania kana", "OSTRZEŻENIE", "BŁĄD"),
        ("Riepilogo elaborazione feed", "ATTENZIONE", "ERRORE"),
        ("Feedverarbeitung", "ACHTUNG", "FEHLER"),
        ("Zusammenfassung der Feedverarbe", "ACHTUNG", "NICHTBEACHTUNG"),
    ],
)
def test_parse_processing_summary_extracts_counts_statuses_and_findings(
    tmp_path: Path,
    sheet_name: str,
    warn_cat: str,
    err_cat: str,
) -> None:
    summary = _make_processing_summary(
        tmp_path / "summary.xlsm",
        summary_sheet_name=sheet_name,
        warn_cat=warn_cat,
        err_cat=err_cat,
    )
    rep = parse_processing_summary(summary)
    assert rep.country == "NL"
    assert rep.processed_count == 2
    assert rep.succeeded_count == 1
    assert rep.failed_count == 1
    assert rep.warnings_count == 1
    assert rep.has_errors is True
    assert [
        (s.sku, s.product_id_type, s.product_id_value, s.status, s.error_count, s.suggestion_count)
        for s in rep.sku_statuses
    ] == [
        ("ITEM-XL", "EAN", "1234567890123", "Succes", 0, 1),
        ("BAD-SKU", "ASIN", "B000TEST01", "Incomplete", 1, 0),
    ]
    assert [(f.code, f.severity, f.sku) for f in rep.findings] == [
        ("100540", "warning", "ITEM-XL"),
        ("8541", "error", "BAD-SKU"),
    ]

    plain_tpl = _make_feed256_template(tmp_path / "plain.xlsm")
    with pytest.raises(ValueError, match="::submission_status"):
        parse_processing_summary(plain_tpl)


def test_catalog_merge_preserves_diverging_shared_keys_as_marketplace_overrides() -> None:
    fr = Catalog(
        name="demo",
        items=[
            ProductItem(
                sku="ITEM-PARENT",
                product_type="SANITARY_NAPKIN",
                shared={"brand#1.value": "AcmeBrand", "variation_theme#1.name": "COLOR/SIZE"},
                marketplaces={"FR": {"item_name#1.value": "FR Title"}},
            ),
        ],
    )
    nl = Catalog(
        items=[
            ProductItem(
                sku="ITEM-PARENT",
                product_type="SANITARY_NAPKIN",
                shared={"brand#1.value": "AcmeBrand", "variation_theme#1.name": "SIZE"},
                marketplaces={"NL": {"item_name#1.value": "NL Title"}},
            ),
        ],
    )
    divergences = fr.merge_from(nl)
    assert len(divergences) == 1
    assert (
        fr.items[0].resolved_attributes("FR", record_action="partial_update")[
            "variation_theme#1.name"
        ]
        == "COLOR/SIZE"
    )
    assert (
        fr.items[0].resolved_attributes("NL", record_action="partial_update")[
            "variation_theme#1.name"
        ]
        == "SIZE"
    )


@pytest.mark.parametrize(
    ("title", "highlight", "expected_codes"),
    [
        ("A" * 75, "B" * 125, set()),
        ("A" * 76, "", {("warning", "TITLE_EXCEEDS_MODULAR_LIMIT")}),
        ("A" * 76, "Short highlight", {("error", "TITLE_EXCEEDS_MODULAR_LIMIT")}),
        ("A" * 200, "", {("warning", "TITLE_EXCEEDS_MODULAR_LIMIT")}),
        ("A" * 201, "", {("error", "TITLE_TOO_LONG")}),
        ("A" * 50, "B" * 126, {("error", "HIGHLIGHT_TOO_LONG")}),
    ],
)
def test_validator_enforces_modular_title_and_highlight_limits(
    tmp_path: Path,
    title: str,
    highlight: str,
    expected_codes: set[tuple[str, str]],
) -> None:
    tpl = _make_feed256_template(tmp_path / "nl_template.xlsm")
    schema = load_template_schema(tpl)
    row: dict[str, ScalarValue] = {
        "contribution_sku#1.value": "ITEM-1",
        "product_type#1.value": "SANITARY_NAPKIN",
        "::record_action": "partial_update",
        "item_name#1.value": title,
    }
    if highlight:
        row["title_differentiation#1.value"] = highlight
    issues = [i for i in validate_rows([row], schema) if i.code != "UNMAPPED_ATTRIBUTE"]
    assert {(i.severity, i.code) for i in issues} == expected_codes


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://cdn.example.com/manual.pdf",
        "https://cdn.example.com/manual with space.pdf",
        " https://cdn.example.com/manual.pdf ",
        "   ",
        "https://localhost/manual.pdf",
        "https://a.b@localhost/manual.pdf",
        "https://example.com",
        "https://example.com/",
        "https://[bad/manual.pdf",
        "https://cdn.example.com/manuel_été.pdf",
        12345,
    ],
)
def test_validator_rejects_single_fault_compliance_urls(
    tmp_path: Path,
    bad_url: ScalarValue,
) -> None:
    tpl = _make_feed256_template(tmp_path / "nl_template.xlsm")
    schema = load_template_schema(tpl)
    for key in (
        "compliance_media[content_type=user_manual]#1.source_location",
        "compliance_media#1.source_location",
    ):
        row: dict[str, ScalarValue] = {
            "contribution_sku#1.value": "ITEM-URL",
            "product_type#1.value": "SANITARY_NAPKIN",
            "::record_action": "partial_update",
            key: bad_url,
        }
        issues = [i for i in validate_rows([row], schema) if i.code != "UNMAPPED_ATTRIBUTE"]
        assert {(i.severity, i.code) for i in issues} == {("error", "INVALID_COMPLIANCE_URL")}


def test_validator_enforces_text_hygiene_parent_offers_and_keywords(tmp_path: Path) -> None:
    tpl = _make_feed256_template(tmp_path / "nl_template.xlsm")
    schema = load_template_schema(tpl)

    # Clean EU copy with accents, currency, <XL> / < 5 cm prose, offer fields, and 249 UTF-8 bytes
    clean_row: dict[str, ScalarValue] = {
        "contribution_sku#1.value": "CLEAN-EU",
        "product_type#1.value": "SANITARY_NAPKIN",
        "::record_action": "partial_update",
        "item_name#1.value": "AcmeBrand \u2013 5 Pads (<XL>, < 5 cm, 39,99 €) éüłå",
        "bullet_point#1.value": "Taille <L ou >XL • 100 % coton, « zéro déchet »",
        "generic_keyword#1.value": ("é" * 124) + "a",  # 249 UTF-8 bytes exactly
        "condition_type#1.value": "new_new",
        "purchasable_offer[audience=ALL]#1.our_price#1.schedule#1.value_with_tax": 39.99,
        "list_price#1.value_with_tax": 39.99,
        "compliance_media[content_type=user_manual]#1.source_location": (
            "https://cdn.example.com/files/manual_FR.pdf?v=123"
        ),
    }
    clean_issues = [i for i in validate_rows([clean_row], schema) if i.code != "UNMAPPED_ATTRIBUTE"]
    assert clean_issues == []

    bad_rows: list[dict[str, ScalarValue]] = [
        {
            "contribution_sku#1.value": "BAD-TEXT",
            "product_type#1.value": "SANITARY_NAPKIN",
            "::record_action": "partial_update",
            "item_name#1.value": "Soft Pads ⭐",
            "product_description#1.value": "Line 1<br>Line 2 <!-- hidden -->",
            "generic_keyword#1.value": "a" * 130,
            "generic_keyword#2.value": "b" * 130,  # 261 combined UTF-8 bytes
        },
        {
            "contribution_sku#1.value": "BAD-PARENT",
            "product_type#1.value": "SANITARY_NAPKIN",
            "::record_action": "partial_update",
            "parentage_level#1.value": "parent",
            "variation_theme#1.name": "SIZE",
            "condition_type#1.value": "new_new",
            "list_price#1.value_with_tax": 29.99,
            "purchasable_offer[audience=B2B]#1.our_price#1.schedule#1.value_with_tax": 24.99,
            "fulfillment_availability#1.quantity": 10,
        },
    ]
    issues = [i for i in validate_rows(bad_rows, schema) if i.code != "UNMAPPED_ATTRIBUTE"]
    got = {(i.sku, i.severity, i.code, i.attribute) for i in issues}
    assert got == {
        ("BAD-TEXT", "error", "EMOJI_IN_TEXT", "item_name#1.value"),
        ("BAD-TEXT", "error", "HTML_IN_TEXT", "product_description#1.value"),
        ("BAD-TEXT", "warning", "BACKEND_KEYWORDS_TOO_LONG", "generic_keyword#1.value"),
        ("BAD-PARENT", "error", "PARENT_HAS_OFFER_FIELD", "condition_type#1.value"),
        ("BAD-PARENT", "error", "PARENT_HAS_OFFER_FIELD", "list_price#1.value_with_tax"),
        (
            "BAD-PARENT",
            "error",
            "PARENT_HAS_OFFER_FIELD",
            "purchasable_offer[audience=B2B]#1.our_price#1.schedule#1.value_with_tax",
        ),
        ("BAD-PARENT", "error", "PARENT_HAS_OFFER_FIELD", "fulfillment_availability#1.quantity"),
    }


def test_report_canonicalizes_product_ids_handles_other_errors_and_cli_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    aliases = [
        {
            "attribute": "amzn1.volt.ca.product_id_type",
            "aliases": {"EAN": "ean", "ASIN": "asin", "GTIN-vrijgesteld": "exempt"},
        },
    ]
    qs = urllib.parse.urlencode({
        "feedType": "256",
        "timestamp": "2026-12-19T20:00:00Z",
        "primaryMarketplaceId": "amzn1.mp.o.A1805IZSGTT6HS",
        "contentLanguageTag": "nl_NL",
        "isProcessingSummary": "true",
        "labelRow": "4",
        "attributeRow": "5",
        "dataRow": "7",
        "ptds": base64.b64encode(b"SANITARY_NAPKIN").decode(),
        "attributeSettings": base64.b64encode(json.dumps(aliases).encode()).decode(),
    }).replace("&", "&amp;")

    data_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        f'<row r="1"><c r="A1" t="inlineStr"><is><t>settings={qs}</t></is></c></row>'
        '<row r="4">'
        '<c r="A4" t="inlineStr"><is><t>Status</t></is></c>'
        '<c r="B4" t="inlineStr"><is><t>Errors</t></is></c>'
        '<c r="C4" t="inlineStr"><is><t>SKU</t></is></c>'
        '<c r="D4" t="inlineStr"><is><t>ID Type</t></is></c>'
        '<c r="E4" t="inlineStr"><is><t>ID Value</t></is></c>'
        "</row>"
        '<row r="5">'
        '<c r="A5" t="inlineStr"><is><t>::submission_status</t></is></c>'
        '<c r="B5" t="inlineStr"><is><t>::number_of_attributes_with_errors</t></is></c>'
        '<c r="C5" t="inlineStr"><is><t>contribution_sku#1.value</t></is></c>'
        '<c r="D5" t="inlineStr"><is><t>amzn1.volt.ca.product_id_type</t></is></c>'
        '<c r="E5" t="inlineStr"><is><t>amzn1.volt.ca.product_id_value</t></is></c>'
        "</row>"
        '<row r="7">'
        '<c r="A7" t="inlineStr"><is><t>Succes</t></is></c>'
        '<c r="B7"><v>0</v></c>'
        '<c r="C7" t="inlineStr"><is><t>EXEMPT-SKU</t></is></c>'
        '<c r="D7" t="inlineStr"><is><t>GTIN-vrijgesteld</t></is></c>'
        "</row>"
        '<row r="8">'
        '<c r="A8" t="inlineStr"><is><t>Succes (ander fout)</t></is></c>'
        '<c r="B8"><v>1</v></c>'
        '<c r="C8" t="inlineStr"><is><t>ERR-SKU</t></is></c>'
        '<c r="D8" t="inlineStr"><is><t>ASIN</t></is></c>'
        '<c r="E8" t="inlineStr"><is><t>B000TEST99</t></is></c>'
        "</row>"
        "</sheetData></worksheet>"
    )
    summary_path = tmp_path / "canonical-summary.xlsm"
    with zipfile.ZipFile(summary_path, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("xl/workbook.xml", _WORKBOOK_XML)
        zf.writestr("xl/_rels/workbook.xml.rels", _RELS_XML)
        zf.writestr("xl/worksheets/sheet1.xml", data_xml)

    rep = parse_processing_summary(summary_path)
    assert rep.has_errors is True
    assert [(s.sku, s.product_id_type, s.product_id_value) for s in rep.sku_statuses] == [
        ("EXEMPT-SKU", "exempt", ""),
        ("ERR-SKU", "asin", "B000TEST99"),
    ]

    # Verify CLI --json exit code and structured schema
    rc_json = cli_main(["report", "--json", str(summary_path)])
    assert rc_json == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["sku_statuses"][0]["product_id_type"] == "exempt"
    assert payload["sku_statuses"][1]["product_id_value"] == "B000TEST99"

    # Verify CLI default output surfaces unexplained ERR-SKU, and --verbose lists all SKUs
    rc_txt = cli_main(["report", str(summary_path)])
    assert rc_txt == 1
    txt_out = capsys.readouterr().out
    assert "ERR-SKU [asin=B000TEST99]" in txt_out
    assert "EXEMPT-SKU [exempt]" not in txt_out

    rc_verbose = cli_main(["report", "--verbose", str(summary_path)])
    assert rc_verbose == 1
    verbose_out = capsys.readouterr().out
    assert "EXEMPT-SKU [exempt]" in verbose_out
    assert "ERR-SKU [asin=B000TEST99]" in verbose_out

    # Verify has_errors triggers on succeeded_with_other_errors_count even without findings
    other_err_rep = ProcessingReport(
        path=summary_path,
        country="BE",
        timestamp="",
        processed_count=1,
        succeeded_count=0,
        succeeded_with_other_errors_count=1,
        failed_count=0,
        warnings_count=0,
        sku_statuses=(SkuSubmissionStatus("S1", "SUCCÈS", 0, 0),),
        findings=(),
    )
    assert other_err_rep.has_errors is True


def test_feed256_import_schema_driven_localization_and_booleans(tmp_path: Path) -> None:
    """Language-scoped attrs localize automatically (except brand/manufacturer), booleans coerce."""
    mkt = "marketplace_id=A13V1IB3VIYZZH"
    aliases = [
        {
            "attribute": f"batteries_included[{mkt}]#1.value",
            "aliases": {"Oui": "true", "Non": "false"},
        },
        {
            "attribute": f"ec_medical_device_sales_channel[{mkt}]#1.value",
            "aliases": {"Exempté": "exempt"},
        },
    ]
    qs = urllib.parse.urlencode({
        "feedType": "256",
        "timestamp": "2026-11-02T16:15:02Z",
        "primaryMarketplaceId": "amzn1.mp.o.A13V1IB3VIYZZH",
        "contentLanguageTag": "fr_FR",
        "labelRow": "4",
        "attributeRow": "5",
        "dataRow": "7",
        "ptds": base64.b64encode(b"MENSTRUAL_CUP").decode(),
        "attributeSettings": base64.b64encode(json.dumps(aliases).encode()).decode(),
    }).replace("&", "&amp;")
    cols = [
        ("A", "SKU", "contribution_sku#1.value"),
        ("B", "Type", "product_type#1.value"),
        ("C", "Marque", f"brand[{mkt}][language_tag=fr_FR]#1.value"),
        ("D", "Fabricant", f"manufacturer[{mkt}][language_tag=fr_FR]#1.value"),
        ("E", "Mot-clé 2", f"generic_keyword[{mkt}][language_tag=fr_FR]#2.value"),
        ("F", "Taille pack", f"package_size_name[{mkt}][language_tag=fr_FR]#1.value"),
        (
            "G",
            "Notice",
            f"compliance_media[{mkt}][content_language=fr_FR][content_type=instructions_for_use]#1.source_location",
        ),
        ("H", "Piles incluses", f"batteries_included[{mkt}]#1.value"),
        ("I", "MDR", f"ec_medical_device_sales_channel[{mkt}]#1.value"),
    ]
    r4 = "".join(f'<c r="{c}4" t="inlineStr"><is><t>{lbl}</t></is></c>' for c, lbl, _ in cols)
    r5 = "".join(f'<c r="{c}5" t="inlineStr"><is><t>{attr}</t></is></c>' for c, _, attr in cols)
    r7_vals = [
        ("A", "CUP-S"),
        ("B", "MENSTRUAL_CUP"),
        ("C", "AcmeBrand"),
        ("D", "AcmeBrand"),
        ("E", "coupelle"),
        ("F", "Petit"),
        ("G", "https://cdn.example.com/guide-fr.pdf"),
        ("H", "Non"),
        ("I", "Exempté"),
    ]
    r7 = "".join(f'<c r="{c}7" t="inlineStr"><is><t>{v}</t></is></c>' for c, v in r7_vals)
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        f'<row r="1"><c r="A1" t="inlineStr"><is><t>settings={qs}</t></is></c></row>'
        f'<row r="4">{r4}</row>'
        f'<row r="5">{r5}</row>'
        f'<row r="7">{r7}</row>'
        "</sheetData></worksheet>"
    )
    wb_path = tmp_path / "cup_fr.xlsm"
    with zipfile.ZipFile(wb_path, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("xl/workbook.xml", _WORKBOOK_XML)
        zf.writestr("xl/_rels/workbook.xml.rels", _RELS_XML)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)

    res = import_workbook(wb_path)
    item = res.catalog.items[0]
    assert item.shared["brand#1.value"] == "AcmeBrand"
    assert item.shared["manufacturer#1.value"] == "AcmeBrand"
    assert item.shared["batteries_included#1.value"] is False
    assert item.shared["ec_medical_device_sales_channel#1.value"] == "exempt"
    assert "generic_keyword#2.value" not in item.shared
    assert "package_size_name#1.value" not in item.shared

    fr = item.marketplaces["FR"]
    assert fr["generic_keyword#2.value"] == "coupelle"
    assert fr["package_size_name#1.value"] == "Petit"
    assert (
        fr["compliance_media[content_type=instructions_for_use]#1.source_location"]
        == "https://cdn.example.com/guide-fr.pdf"
    )
    assert "brand#1.value" not in fr
    assert "manufacturer#1.value" not in fr


def test_validator_full_update_and_variation_sibling_checks(tmp_path: Path) -> None:
    """Verify weight validation, full_update FBA/part_number warnings, and 8801 sibling checks."""
    mkt = "marketplace_id=A1805IZSGTT6HS"
    aliases = [
        {
            "attribute": f"parentage_level[{mkt}]#1.value",
            "aliases": {"Ouder": "parent", "Kind": "child"},
        },
        {
            "attribute": "variation_theme#1.name",
            "aliases": {"MAAT": "SIZE", "KLEUR/MAAT": "COLOR/SIZE", "MAAT/KLEUR": "SIZE/COLOR"},
        },
        {
            "attribute": "fulfillment_availability#1.fulfillment_channel_code",
            "aliases": {"FBA": "AMAZON_EU"},
        },
        {"attribute": f"item_weight[{mkt}]#1.unit", "aliases": {"Gram": "grams"}},
        {"attribute": f"item_package_weight[{mkt}]#1.unit", "aliases": {"Gram": "grams"}},
    ]
    qs = urllib.parse.urlencode({
        "feedType": "256",
        "timestamp": "2026-12-20T10:00:00Z",
        "primaryMarketplaceId": "amzn1.mp.o.A1805IZSGTT6HS",
        "contentLanguageTag": "nl_NL",
        "labelRow": "4",
        "attributeRow": "5",
        "dataRow": "7",
        "ptds": base64.b64encode(b"TEST_PRODUCT").decode(),
        "attributeSettings": base64.b64encode(json.dumps(aliases).encode()).decode(),
    }).replace("&", "&amp;")
    cols = [
        ("A", "SKU", "contribution_sku#1.value"),
        ("B", "Type", "product_type#1.value"),
        ("C", "Action", "::record_action"),
        ("D", "Parentage", f"parentage_level[{mkt}]#1.value"),
        ("E", "Parent", f"child_parent_sku_relationship[{mkt}]#1.parent_sku"),
        ("F", "Theme", "variation_theme#1.name"),
        ("G", "ID Type", "amzn1.volt.ca.product_id_type"),
        ("H", "ID Val", "amzn1.volt.ca.product_id_value"),
        ("I", "Part No", f"part_number[{mkt}]#1.value"),
        ("J", "FBA", "fulfillment_availability#1.fulfillment_channel_code"),
        ("K", "Item Weight", f"item_weight[{mkt}]#1.value"),
        ("L", "Item Unit", f"item_weight[{mkt}]#1.unit"),
        ("M", "Pkg Weight", f"item_package_weight[{mkt}]#1.value"),
        ("N", "Pkg Unit", f"item_package_weight[{mkt}]#1.unit"),
        ("O", "Size", f"size[{mkt}][language_tag=nl_NL]#1.value"),
        ("P", "Color", f"color[{mkt}][language_tag=nl_NL]#1.value"),
    ]
    r4 = "".join(f'<c r="{c}4" t="inlineStr"><is><t>{lbl}</t></is></c>' for c, lbl, _ in cols)
    r5 = "".join(f'<c r="{c}5" t="inlineStr"><is><t>{attr}</t></is></c>' for c, _, attr in cols)
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        f'<row r="1"><c r="A1" t="inlineStr"><is><t>settings={qs}</t></is></c></row>'
        f'<row r="4">{r4}</row>'
        f'<row r="5">{r5}</row>'
        "</sheetData></worksheet>"
    )
    tpl = tmp_path / "test_nl.xlsm"
    with zipfile.ZipFile(tpl, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("xl/workbook.xml", _WORKBOOK_XML)
        zf.writestr("xl/_rels/workbook.xml.rels", _RELS_XML)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    schema = load_template_schema(tpl)

    rows: list[dict[str, ScalarValue]] = [
        {
            "contribution_sku#1.value": "PARENT-A",
            "product_type#1.value": "TEST_PRODUCT",
            "::record_action": "full_update",
            "parentage_level#1.value": "parent",
            "variation_theme#1.name": "SIZE",
        },
        {
            # Missing package weight & part_number + bare measurement size
            "contribution_sku#1.value": "CHILD-S",
            "product_type#1.value": "TEST_PRODUCT",
            "::record_action": "full_update",
            "parentage_level#1.value": "child",
            "child_parent_sku_relationship#1.parent_sku": "PARENT-A",
            "variation_theme#1.name": "SIZE",
            "amzn1.volt.ca.product_id_type": "ean",
            "amzn1.volt.ca.product_id_value": "1234567890123",
            "fulfillment_availability#1.fulfillment_channel_code": "AMAZON_EU",
            "size#1.value": "16ml",
        },
        {
            # Incomplete package weight (value without unit) + collides with CHILD-S normalized size
            "contribution_sku#1.value": "CHILD-S-DUP",
            "product_type#1.value": "TEST_PRODUCT",
            "::record_action": "full_update",
            "parentage_level#1.value": "child",
            "child_parent_sku_relationship#1.parent_sku": "PARENT-A",
            "variation_theme#1.name": "SIZE",
            "amzn1.volt.ca.product_id_type": "ean",
            "amzn1.volt.ca.product_id_value": "1234567890124",
            "part_number#1.value": "PN-1",
            "fulfillment_availability#1.fulfillment_channel_code": "AMAZON_EU",
            "item_package_weight#1.value": 50,
            "size#1.value": " 16ML ",
        },
        {
            # Clean child with baby/apparel-safe sizes ("6M", "2L") and non-GTIN/non-FBA checks
            "contribution_sku#1.value": "CHILD-CLEAN",
            "product_type#1.value": "TEST_PRODUCT",
            "::record_action": "full_update",
            "parentage_level#1.value": "child",
            "child_parent_sku_relationship#1.parent_sku": "PARENT-A",
            "variation_theme#1.name": "SIZE",
            "amzn1.volt.ca.product_id_type": "asin",
            "amzn1.volt.ca.product_id_value": "B000TEST01",
            "size#1.value": "6M",
        },
        {
            # Invalid zero package weight + incomplete item weight (unit without value) + 2L safe
            "contribution_sku#1.value": "CHILD-BAD-W",
            "product_type#1.value": "TEST_PRODUCT",
            "::record_action": "full_update",
            "parentage_level#1.value": "child",
            "child_parent_sku_relationship#1.parent_sku": "PARENT-A",
            "variation_theme#1.name": "SIZE",
            "item_weight#1.unit": "grams",
            "item_package_weight#1.value": 0,
            "item_package_weight#1.unit": "grams",
            "size#1.value": "2L",
        },
        {
            # Different parent with same size "16ml" must NOT collide across parents
            "contribution_sku#1.value": "PARENT-B",
            "product_type#1.value": "TEST_PRODUCT",
            "::record_action": "full_update",
            "parentage_level#1.value": "parent",
            "variation_theme#1.name": "COLOR/SIZE",
        },
        {
            "contribution_sku#1.value": "CHILD-B1",
            "product_type#1.value": "TEST_PRODUCT",
            "::record_action": "full_update",
            "parentage_level#1.value": "child",
            "child_parent_sku_relationship#1.parent_sku": "PARENT-B",
            "variation_theme#1.name": "COLOR/SIZE",
            "color#1.value": "Red",
            "size#1.value": "M (24 ml)",
        },
        {
            # Reversed theme SIZE/COLOR with same (color, size) under PARENT-B must collide
            "contribution_sku#1.value": "CHILD-B2",
            "product_type#1.value": "TEST_PRODUCT",
            "::record_action": "full_update",
            "parentage_level#1.value": "child",
            "child_parent_sku_relationship#1.parent_sku": "PARENT-B",
            "variation_theme#1.name": "SIZE/COLOR",
            "color#1.value": " red ",
            "size#1.value": "m (24 ml)",
        },
    ]

    issues = validate_rows(rows, schema)
    by_sku_code = {(i.sku, i.severity, i.code) for i in issues}
    assert ("CHILD-S", "warning", "FBA_MISSING_PACKAGE_WEIGHT") in by_sku_code
    assert ("CHILD-S", "warning", "FULL_UPDATE_MISSING_PART_NUMBER") in by_sku_code
    assert ("CHILD-S", "warning", "BARE_MEASURE_IN_SIZE") in by_sku_code
    assert ("CHILD-S-DUP", "error", "INCOMPLETE_PACKAGE_WEIGHT") in by_sku_code
    assert ("CHILD-S-DUP", "error", "DUPLICATE_VARIATION_ATTRIBUTES") in by_sku_code
    assert ("CHILD-BAD-W", "error", "INVALID_WEIGHT") in by_sku_code
    assert ("CHILD-BAD-W", "error", "INCOMPLETE_ITEM_WEIGHT") in by_sku_code
    assert ("CHILD-B2", "error", "DUPLICATE_VARIATION_ATTRIBUTES") in by_sku_code

    # Baby/apparel sizes ("6M", "2L") and non-GTIN/non-FBA clean rows must not false-positive
    new_codes = {
        "FBA_MISSING_PACKAGE_WEIGHT",
        "FULL_UPDATE_MISSING_PART_NUMBER",
        "INCOMPLETE_PACKAGE_WEIGHT",
        "INCOMPLETE_ITEM_WEIGHT",
        "INVALID_WEIGHT",
        "BARE_MEASURE_IN_SIZE",
        "DUPLICATE_VARIATION_ATTRIBUTES",
    }
    assert not any(
        i.sku in {"PARENT-A", "PARENT-B", "CHILD-CLEAN", "CHILD-B1"} and i.code in new_codes
        for i in issues
    )
    assert ("CHILD-BAD-W", "warning", "BARE_MEASURE_IN_SIZE") not in by_sku_code

    # partial_update: omitted weight/part_number is fine, but unit-without-value still errors
    partial_rows: list[dict[str, ScalarValue]] = [
        {
            "contribution_sku#1.value": "CHILD-P-OK",
            "product_type#1.value": "TEST_PRODUCT",
            "::record_action": "partial_update",
            "parentage_level#1.value": "child",
            "child_parent_sku_relationship#1.parent_sku": "PARENT-A",
            "variation_theme#1.name": "SIZE",
            "amzn1.volt.ca.product_id_type": "ean",
            "amzn1.volt.ca.product_id_value": "1234567890125",
            "fulfillment_availability#1.fulfillment_channel_code": "AMAZON_EU",
        },
        {
            "contribution_sku#1.value": "CHILD-P-HALF",
            "product_type#1.value": "TEST_PRODUCT",
            "::record_action": "partial_update",
            "item_package_weight#1.unit": "grams",
        },
    ]
    partial_issues = validate_rows(partial_rows, schema)
    assert not any(i.sku == "CHILD-P-OK" and i.code in new_codes for i in partial_issues)
    assert any(
        i.sku == "CHILD-P-HALF" and i.severity == "error" and i.code == "INCOMPLETE_PACKAGE_WEIGHT"
        for i in partial_issues
    )


def _make_sample_profile_chain(tmp_path: Path) -> Path:
    profiles_dir = tmp_path / "profiles"
    (profiles_dir / "brands").mkdir(parents=True)
    (profiles_dir / "lines").mkdir(parents=True)
    (profiles_dir / "seller.json").write_text(
        json.dumps({
            "schema_version": 1,
            "name": "acme-seller",
            "shared": {
                "batteries_required#1.value": False,
                "manufacturer#1.value": "SellerDefaultMfr",
                "title_differentiation#1.value": "SellerSharedHighlight",
            },
            "offer_shared": {
                "fulfillment_availability#1.fulfillment_channel_code": "AMAZON_EU",
                "item_weight#1.unit": "grams",
            },
            "marketplaces": {
                "NL": {
                    "recommended_browse_nodes#1.value": "99999999",
                    "manufacturer#1.value": "SellerMktMfr",
                    "title_differentiation#1.value": "SellerNLHighlight",
                },
            },
        }),
        encoding="utf-8",
    )
    (profiles_dir / "brands" / "alpha.json").write_text(
        json.dumps({
            "schema_version": 1,
            "name": "brand-alpha",
            "extends": "../seller.json",
            "product_types": ["SANITARY_NAPKIN"],
            "shared": {"manufacturer#1.value": "BrandAlpha"},
        }),
        encoding="utf-8",
    )
    line_path = profiles_dir / "lines" / "alpha-pads.json"
    line_path.write_text(
        json.dumps({
            "schema_version": 1,
            "name": "alpha-pads",
            "extends": "../brands/alpha.json",
            "shared": {
                "item_name#1.value": "Profile Default Title",
                "title_differentiation#1.value": None,
            },
            "offer_shared": {"item_package_weight#1.unit": "grams"},
            "metadata": {"notes": ["ignored during compilation"]},
        }),
        encoding="utf-8",
    )
    return line_path


def test_profile_inheritance_precedence_parent_isolation_and_null_tombstones(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify total-order layer precedence, offer_shared parent isolation, null tombstones, CLI."""
    tpl = _make_feed256_template(tmp_path / "nl_template.xlsm")
    line_path = _make_sample_profile_chain(tmp_path)
    profile = load_profile(line_path)
    assert [layer.name for layer in profile.layers] == [
        "acme-seller",
        "brand-alpha",
        "alpha-pads",
    ]
    assert profile.product_types == ("SANITARY_NAPKIN",)

    cat = Catalog(
        name="alpha-test",
        items=[
            ProductItem(
                sku="ALPHA-PARENT",
                product_type="SANITARY_NAPKIN",
                shared={"parentage_level#1.value": "parent", "variation_theme#1.name": "SIZE"},
            ),
            ProductItem(
                sku="ALPHA-CHILD",
                product_type="SANITARY_NAPKIN",
                shared={
                    "parentage_level#1.value": "child",
                    "child_parent_sku_relationship#1.parent_sku": "ALPHA-PARENT",
                    "variation_theme#1.name": "SIZE",
                    "item_weight#1.value": 100,
                    "item_package_weight#1.value": 120,
                    "recommended_browse_nodes#1.value": "16451584031",
                    "contribution_sku#1.value": "WRONG-SKU",
                },
                marketplaces={"NL": {"item_name#1.value": "Child Custom Title"}},
            ),
            ProductItem(
                sku="ALPHA-SOLO",
                product_type="SANITARY_NAPKIN",
                shared={
                    "fulfillment_availability#1.fulfillment_channel_code": None,
                    "item_weight#1.unit": None,
                    "item_package_weight#1.unit": None,
                },
            ),
            ProductItem(
                sku="ALPHA-DEMOTED",
                product_type="SANITARY_NAPKIN",
                shared={
                    "parentage_level#1.value": "parent",
                    "item_weight#1.value": 80,
                    "item_package_weight#1.value": 90,
                },
                marketplaces={"NL": {"parentage_level#1.value": None}},
            ),
        ],
    )

    resolved = [
        it.resolved_attributes("NL", record_action="partial_update", profile=profile)
        for it in cat.items
    ]
    assert resolved[0]["manufacturer#1.value"] == "BrandAlpha"
    assert resolved[0]["recommended_browse_nodes#1.value"] == "99999999"
    assert "title_differentiation#1.value" not in resolved[0]
    assert "fulfillment_availability#1.fulfillment_channel_code" not in resolved[0]
    assert resolved[1]["contribution_sku#1.value"] == "ALPHA-CHILD"
    assert resolved[1]["recommended_browse_nodes#1.value"] == "16451584031"
    assert resolved[1]["fulfillment_availability#1.fulfillment_channel_code"] == "AMAZON_EU"
    assert resolved[1]["item_name#1.value"] == "Child Custom Title"
    assert "fulfillment_availability#1.fulfillment_channel_code" not in resolved[2]
    assert "parentage_level#1.value" not in resolved[3]
    assert resolved[3]["fulfillment_availability#1.fulfillment_channel_code"] == "AMAZON_EU"

    # Without --profile, `null` tombstones strip cleanly without errors
    no_prof_rep = diff_catalog_vs_template(Catalog(name="solo", items=[cat.items[2]]), tpl)
    assert not any(i.severity == "error" for i in no_prof_rep.issues)

    # CLI diff + compile with --profile
    cat_path = tmp_path / "cat.json"
    cat.save_json(cat_path)
    out_xlsm = tmp_path / "out.xlsm"
    assert cli_main(["diff", str(cat_path), str(tpl), "--profile", str(line_path)]) == 0
    assert (
        cli_main([
            "compile",
            str(cat_path),
            str(tpl),
            "--profile",
            str(line_path),
            "-o",
            str(out_xlsm),
        ])
        == 0
    )
    with zipfile.ZipFile(out_xlsm) as zf:
        rows = read_sheet_rows(zf, "xl/worksheets/sheet1.xml")
    assert rows[7][8] == "BrandAlpha"
    assert 11 not in rows[7]
    assert rows[8][11] == "Fulfillment by Amazon (EU)"
    assert 11 not in rows[9]
    assert rows[10][11] == "Fulfillment by Amazon (EU)"

    # Missing or empty --profile on existing catalog/template fails loudly in load_profile
    _ = capsys.readouterr()
    nope = str(tmp_path / "nope.json")
    assert cli_main(["diff", str(cat_path), str(tpl), "--profile", nope]) == 1
    assert "nope.json" in capsys.readouterr().err
    assert cli_main(["diff", str(cat_path), str(tpl), "--profile", ""]) == 1
    assert "empty" in capsys.readouterr().err

    # Wrong product_type for profile fails loudly with PROFILE_PRODUCT_TYPE_MISMATCH
    wrong_line = line_path.parent / "other-pt.json"
    wrong_line.write_text(
        json.dumps({"schema_version": 1, "name": "other-pt", "product_types": ["MENSTRUAL_CUP"]}),
        encoding="utf-8",
    )
    bad_rep = diff_catalog_vs_template(cat, tpl, profile=load_profile(wrong_line))
    assert any(
        i.severity == "error" and i.code == "PROFILE_PRODUCT_TYPE_MISMATCH"
        for i in bad_rep.issues
    )


@pytest.mark.parametrize(
    ("raw_json", "match"),
    [
        (json.dumps({"schema_version": True, "name": "p"}), "schema_version"),
        (json.dumps({"schema_version": 2, "name": "p"}), "schema_version"),
        (json.dumps({"schema_version": 1, "name": "p", "bogus": 1}), "unknown top-level"),
        (json.dumps({"schema_version": 1, "name": "p", "shared": None}), "JSON object"),
        (json.dumps({"schema_version": 1, "name": "p", "product_types": []}), "non-empty list"),
        (
            json.dumps({"schema_version": 1, "name": "p", "shared": {" bad_key ": "x"}}),
            "trimmed",
        ),
        (
            json.dumps({
                "schema_version": 1,
                "name": "p",
                "shared": {"fulfillment_availability#1.quantity": 5},
            }),
            "offer attribute",
        ),
        (
            json.dumps({
                "schema_version": 1,
                "name": "p",
                "marketplaces": {"FR": {"list_price#1.value_with_tax": 10}},
            }),
            "offer attribute",
        ),
        (
            json.dumps({"schema_version": 1, "name": "p", "marketplaces": {"FR": None}}),
            "JSON object",
        ),
        (
            json.dumps({
                "schema_version": 1,
                "name": "p",
                "shared": {"parentage_level#1.value": "child"},
            }),
            "reserved per-SKU",
        ),
        (
            json.dumps({"schema_version": 1, "name": "p", "marketplaces": {"GB": {}}}),
            "use 'UK'",
        ),
        (
            json.dumps({"schema_version": 1, "name": "p", "marketplaces": {"XX": {}}}),
            "unknown marketplace",
        ),
        (
            json.dumps({"schema_version": 1, "name": "p", "marketplaces": {"nl": {}, "NL": {}}}),
            "duplicate marketplace",
        ),
        (
            json.dumps({"schema_version": 1, "name": "p", "extends": "..\\base.json"}),
            "forward slashes",
        ),
        (
            json.dumps({"schema_version": 1, "name": "p", "extends": "/abs/base.json"}),
            "relative",
        ),
        (
            json.dumps({"schema_version": 1, "name": "p", "extends": "C:/abs/base.json"}),
            "relative",
        ),
        (
            json.dumps({"schema_version": 1, "name": "p", "extends": "C:base.json"}),
            "relative",
        ),
        (
            json.dumps({"schema_version": 1, "name": "p", "shared": {"x": ["not", "scalar"]}}),
            "scalar or null",
        ),
        ('{"schema_version": 1, "name": "p", "shared": {"x": NaN}}', "Non-standard JSON"),
        ('{"schema_version": 1, "name": "p", "shared": {"a": 1, "a": 2}}', "Duplicate JSON key"),
    ],
)
def test_load_profile_rejects_invalid_schemas(
    tmp_path: Path,
    raw_json: str,
    match: str,
) -> None:
    p = tmp_path / "bad.json"
    p.write_text(raw_json, encoding="utf-8")
    with pytest.raises(ValueError, match=match):
        load_profile(p)


def test_load_profile_rejects_cycles_and_excessive_depth(tmp_path: Path) -> None:
    # Direct cycle: a -> b -> a
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    a.write_text(
        json.dumps({"schema_version": 1, "name": "a", "extends": "b.json"}),
        encoding="utf-8",
    )
    b.write_text(
        json.dumps({"schema_version": 1, "name": "b", "extends": "a.json"}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cycle"):
        load_profile(a)

    # Exact depth boundary: 5 hops (6 files) succeeds; 6 hops (7 files) fails
    for i in range(7):
        obj: dict[str, object] = {"schema_version": 1, "name": f"l{i}"}
        if i > 0:
            obj["extends"] = f"l{i - 1}.json"
        (tmp_path / f"l{i}.json").write_text(json.dumps(obj), encoding="utf-8")
    assert len(load_profile(tmp_path / "l5.json").layers) == 6
    with pytest.raises(ValueError, match="maximum depth"):
        load_profile(tmp_path / "l6.json")

    # Malformed catalog JSON (null container / NaN) raises ValueError cleanly
    bad_cat = tmp_path / "bad_cat.json"
    bad_cat.write_text(
        '{"items": [{"sku": "S", "product_type": "P", "shared": null}]}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="JSON object"):
        Catalog.load_json(bad_cat)
    bad_nan = tmp_path / "bad_nan.json"
    bad_nan.write_text(
        '{"items": [{"sku": "S", "product_type": "P", "shared": {"w": NaN}}]}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Non-standard JSON"):
        Catalog.load_json(bad_nan)


def test_import_scopes_all_pricing_keys_to_marketplace(tmp_path: Path) -> None:
    mkt = "marketplace_id=A13V1IB3VIYZZH"
    qs = urllib.parse.urlencode({
        "feedType": "256",
        "timestamp": "2026-12-20T10:00:00Z",
        "primaryMarketplaceId": "amzn1.mp.o.A13V1IB3VIYZZH",
        "contentLanguageTag": "fr_FR",
        "labelRow": "4",
        "attributeRow": "5",
        "dataRow": "7",
        "ptds": base64.b64encode(b"SWIMWEAR").decode(),
        "attributeSettings": base64.b64encode(b"[]").decode(),
    })
    cols = [
        ("A", "SKU", "contribution_sku#1.value"),
        ("B", "Type", "product_type#1.value"),
        (
            "C",
            "Min Price",
            f"purchasable_offer[{mkt}][audience=ALL]#1.minimum_seller_allowed_price#1.schedule#1.value_with_tax",
        ),
        ("D", "Currency", f"list_price[{mkt}]#1.currency"),
        ("E", "Weight", f"item_weight[{mkt}]#1.value"),
    ]
    row4 = "".join(f'<c r="{c}4" t="inlineStr"><is><t>{lbl}</t></is></c>' for c, lbl, _ in cols)
    row5 = "".join(f'<c r="{c}5" t="inlineStr"><is><t>{attr}</t></is></c>' for c, _, attr in cols)
    row7 = (
        '<c r="A7" t="inlineStr"><is><t>SKU-SWIM-1</t></is></c>'
        '<c r="B7" t="inlineStr"><is><t>SWIMWEAR</t></is></c>'
        '<c r="C7" t="inlineStr"><is><t>19,50</t></is></c>'
        '<c r="D7" t="inlineStr"><is><t>EUR</t></is></c>'
        '<c r="E7" t="inlineStr"><is><t>60</t></is></c>'
    )
    qs_xml = qs.replace("&", "&amp;")
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        f'<row r="1"><c r="A1" t="inlineStr"><is><t>settings={qs_xml}</t></is></c></row>'
        f'<row r="4">{row4}</row><row r="5">{row5}</row><row r="7">{row7}</row>'
        "</sheetData></worksheet>"
    )
    wb_path = tmp_path / "fr_pricing.xlsm"
    with zipfile.ZipFile(wb_path, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("xl/workbook.xml", _WORKBOOK_XML)
        zf.writestr("xl/_rels/workbook.xml.rels", _RELS_XML)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)

    item = import_workbook(wb_path).catalog.items[0]
    min_key = (
        "purchasable_offer[audience=ALL]#1.minimum_seller_allowed_price#1.schedule#1.value_with_tax"
    )
    assert min_key not in item.shared
    assert "list_price#1.currency" not in item.shared
    assert item.marketplaces["FR"][min_key] == pytest.approx(19.5)
    assert item.marketplaces["FR"]["list_price#1.currency"] == "EUR"
    assert item.shared["item_weight#1.value"] == 60


def test_import_pscustom_and_skips_instruction_row(tmp_path: Path) -> None:
    sig = base64.b64encode(b"UNDERPANTS").decode()
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        '<row r="1">'
        '<c r="A1" t="inlineStr"><is><t>TemplateType=pscustom</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>Version=2025.0121</t></is></c>'
        f'<c r="C1" t="inlineStr"><is><t>TemplateSignature={sig}</t></is></c>'
        "</row>"
        '<row r="2">'
        '<c r="A2" t="inlineStr"><is><t>Errors</t></is></c>'
        '<c r="B2" t="inlineStr"><is><t>Suggestions</t></is></c>'
        '<c r="C2" t="inlineStr"><is><t>Type</t></is></c>'
        '<c r="D2" t="inlineStr"><is><t>SKU</t></is></c>'
        '<c r="E2" t="inlineStr"><is><t>Title</t></is></c>'
        "</row>"
        '<row r="3">'
        '<c r="A3" t="inlineStr"><is><t>number_of_attributes_with_errors</t></is></c>'
        '<c r="B3" t="inlineStr"><is><t>number_of_attributes_with_other_suggestions</t></is></c>'
        '<c r="C3" t="inlineStr"><is><t>feed_product_type</t></is></c>'
        '<c r="D3" t="inlineStr"><is><t>item_sku</t></is></c>'
        '<c r="E3" t="inlineStr"><is><t>item_name</t></is></c>'
        "</row>"
        '<row r="4">'
        '<c r="C4" t="inlineStr"><is><t>You must delete this line. Only use POLISH.</t></is></c>'
        '<c r="D4" t="inlineStr"><is><t>You must delete this line. Only use POLISH.</t></is></c>'
        "</row>"
        '<row r="5">'
        '<c r="A5" t="inlineStr"><is><t>SUKCES (OSTRZEŻENIA: 1)</t></is></c>'
        '<c r="B5" t="inlineStr"><is><t>0</t></is></c>'
        '<c r="C5" t="inlineStr"><is><t>underpants</t></is></c>'
        '<c r="D5" t="inlineStr"><is><t>SKU-PL-1</t></is></c>'
        '<c r="E5" t="inlineStr"><is><t>Sample Product PL</t></is></c>'
        "</row>"
        "</sheetData></worksheet>"
    )
    wb_path = tmp_path / "pl_pscustom.xlsx"
    with zipfile.ZipFile(wb_path, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("xl/workbook.xml", _WORKBOOK_XML)
        zf.writestr("xl/_rels/workbook.xml.rels", _RELS_XML)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)

    res = import_workbook(wb_path, country="PL")
    assert res.unmapped_columns == ()
    assert [it.sku for it in res.catalog.items] == ["SKU-PL-1"]
    assert res.catalog.items[0].product_type == "UNDERPANTS"
    assert res.catalog.items[0].marketplaces["PL"]["item_name#1.value"] == "Sample Product PL"


def test_compile_and_diff_filter_items_by_marketplace_presence(tmp_path: Path) -> None:
    tpl = _make_feed256_template(tmp_path / "nl_tpl.xlsm")
    cat = Catalog(
        name="multi",
        items=[
            ProductItem(
                sku="SKU-BOTH",
                product_type="SANITARY_NAPKIN",
                shared={},
                marketplaces={
                    "NL": {"item_name#1.value": "NL Title"},
                    "FR": {"item_name#1.value": "FR Title"},
                },
            ),
            ProductItem(
                sku="SKU-FR-ONLY",
                product_type="SANITARY_NAPKIN",
                shared={},
                marketplaces={"FR": {"item_name#1.value": "FR Only"}},
            ),
            ProductItem(
                sku="SKU-SHARED-ONLY",
                product_type="SANITARY_NAPKIN",
                shared={},
                marketplaces={},
            ),
        ],
    )
    diff = diff_catalog_vs_template(cat, tpl)
    assert diff.skipped_items == 1

    out = tmp_path / "nl_out.xlsm"
    res = compile_to_template(cat, tpl, out)
    assert res.row_count == 2
    assert res.skipped_items == 1
    imported = import_workbook(out).catalog
    assert [it.sku for it in imported.items] == ["SKU-BOTH", "SKU-SHARED-ONLY"]

    fr_only = Catalog(name="fr_only", items=[cat.items[1]])
    with pytest.raises(ValueError, match=r"No catalog items target marketplace 'NL'.*FR"):
        diff_catalog_vs_template(fr_only, tpl)
    with pytest.raises(ValueError, match=r"No catalog items target marketplace 'NL'.*FR"):
        compile_to_template(fr_only, tpl, tmp_path / "fail.xlsm")


@pytest.mark.parametrize(
    ("pid_type", "pid_val", "expected_severity", "expected_code"),
    [
        ("ean", "1234567890123", "error", "PARENT_HAS_GTIN"),
        ("gtin", "1234567890123", "error", "PARENT_HAS_GTIN"),
        ("asin", "B0TEST1234", "warning", "PARENT_HAS_PRODUCT_ID"),
    ],
)
def test_validator_flags_product_id_on_variation_parent(
    tmp_path: Path,
    pid_type: str,
    pid_val: str,
    expected_severity: str,
    expected_code: str,
) -> None:
    tpl = _make_feed256_template(tmp_path / "tpl.xlsm")
    schema = load_template_schema(tpl)
    rows: list[dict[str, ScalarValue]] = [
        {
            "contribution_sku#1.value": "PARENT-1",
            "product_type#1.value": "SANITARY_NAPKIN",
            "parentage_level#1.value": "parent",
            "variation_theme#1.name": "SIZE",
            "amzn1.volt.ca.product_id_type": pid_type,
            "amzn1.volt.ca.product_id_value": pid_val,
        },
    ]
    issues = validate_rows(rows, schema)
    matches = [i for i in issues if i.code == expected_code]
    assert len(matches) == 1
    assert matches[0].severity == expected_severity


def _make_conditional_rules_template(path: Path) -> Path:
    """Create a feedType=256 template with embedded for_maxf*, req_tog*, and dependent DVs."""
    mkt = "marketplace_id=A1805IZSGTT6HS"
    aliases = [
        {
            "attribute": "::record_action",
            "aliases": {
                "Bewerken (gedeeltelijke update)": "partial_update",
                "Aanmaken of vervangen (volledige update)": "full_update",
            },
        },
        {
            "attribute": f"parentage_level[{mkt}]#1.value",
            "aliases": {"Ouder": "parent", "Kind": "child"},
        },
        {"attribute": "variation_theme#1.name", "aliases": {"MAAT": "SIZE"}},
        {
            "attribute": f"apparel_size[{mkt}]#1.size_system",
            "aliases": {"DE/NL/SE/PL": "as3", "FR/ES": "as4"},
        },
        {
            "attribute": f"apparel_size[{mkt}]#1.size_class",
            "aliases": {"Alfabetisch": "alpha"},
        },
        {
            "attribute": f"apparel_size[{mkt}]#1.size",
            "aliases": {"XXS (2x_s)": "2x_s", "XXS (xx_s)": "xx_s", "M (m)": "m"},
        },
        {
            "attribute": f"apparel_size[{mkt}]#1.height_type",
            "aliases": {"Regular": "regular"},
        },
    ]
    qs = urllib.parse.urlencode({
        "feedType": "256",
        "timestamp": "2026-12-20T19:00:00Z",
        "primaryMarketplaceId": "amzn1.mp.o.A1805IZSGTT6HS",
        "contentLanguageTag": "nl_NL",
        "labelRow": "4",
        "attributeRow": "5",
        "dataRow": "7",
        "ptds": base64.b64encode(b"UNDERPANTS").decode(),
        "attributeSettings": base64.b64encode(json.dumps(aliases).encode()).decode(),
    }).replace("&", "&amp;")

    cols = [
        ("A", "SKU", "contribution_sku#1.value"),
        ("B", "Type", "product_type#1.value"),
        ("C", "Action", "::record_action"),
        ("D", "Parentage", f"parentage_level[{mkt}]#1.value"),
        ("E", "Parent", f"child_parent_sku_relationship[{mkt}]#1.parent_sku"),
        ("F", "Theme", "variation_theme#1.name"),
        ("G", "Age", f"age_range_description[{mkt}][language_tag=nl_NL]#1.value"),
        ("H", "SizeSys", f"apparel_size[{mkt}]#1.size_system"),
        ("I", "SizeCls", f"apparel_size[{mkt}]#1.size_class"),
        ("J", "Size", f"apparel_size[{mkt}]#1.size"),
        ("K", "Height", f"apparel_size[{mkt}]#1.height_type"),
        ("L", "EprMain", f"epr_product_packaging[{mkt}]#1.main_material"),
        ("M", "EprGran", f"epr_product_packaging[{mkt}]#1.granular_materials#1.granular_material"),
    ]
    r4 = "".join(f'<c r="{c}4" t="inlineStr"><is><t>{lbl}</t></is></c>' for c, lbl, _ in cols)
    r5 = "".join(f'<c r="{c}5" t="inlineStr"><is><t>{attr}</t></is></c>' for c, _, attr in cols)

    dv_formula = (
        'IF(NOT(ISERROR(INDIRECT('
        'IF(ISNUMBER(VALUE(LEFT(B7,1))),"_","")&amp;'
        'SUBSTITUTE(SUBSTITUTE(B7,"-","_")," ","")&amp;'
        '"apparel_sizemarketplace_idA1805IZSGTT6HS1.size_system."&amp;'
        "VLOOKUP(H7,'Dropdown Lists'!$A$1:$B$100,2,FALSE)&amp;"
        '".age_range_description.value."&amp;'
        "VLOOKUP(G7,'Dropdown Lists'!$A$1:$B$100,2,FALSE)&amp;"
        '".apparel_sizemarketplace_idA1805IZSGTT6HS1.size_class."&amp;'
        "VLOOKUP(I7,'Dropdown Lists'!$A$1:$B$100,2,FALSE)&amp;"
        '".apparel_sizemarketplace_idA1805IZSGTT6HS1.size"))),'
        'INDIRECT('
        'IF(ISNUMBER(VALUE(LEFT(B7,1))),"_","")&amp;'
        'SUBSTITUTE(SUBSTITUTE(B7,"-","_")," ","")&amp;'
        '"apparel_sizemarketplace_idA1805IZSGTT6HS1.size_system."&amp;'
        "VLOOKUP(H7,'Dropdown Lists'!$A$1:$B$100,2,FALSE)&amp;"
        '".age_range_description.value."&amp;'
        "VLOOKUP(G7,'Dropdown Lists'!$A$1:$B$100,2,FALSE)&amp;"
        '".apparel_sizemarketplace_idA1805IZSGTT6HS1.size_class."&amp;'
        "VLOOKUP(I7,'Dropdown Lists'!$A$1:$B$100,2,FALSE)&amp;"
        '".apparel_sizemarketplace_idA1805IZSGTT6HS1.size"),"")'
    )
    sheet1_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        f'<row r="1"><c r="A1" t="inlineStr"><is><t>settings={qs}</t></is></c></row>'
        f'<row r="4">{r4}</row><row r="5">{r5}</row>'
        "</sheetData>"
        '<conditionalFormatting sqref="K7:K1048576">'
        '<cfRule type="expression" priority="1">'
        "<formula>IF(PTList0,for_maxfPTList0apparel_size1.height_type,0)</formula>"
        "</cfRule>"
        '<cfRule type="expression" priority="2">'
        "<formula>IF(PTList1,for_maxfPTList1apparel_size1.height_type,0)</formula>"
        "</cfRule></conditionalFormatting>"
        '<conditionalFormatting sqref="M7:M1048576">'
        '<cfRule type="expression" priority="3">'
        "<formula>IF(PTList0,req_togPTList0epr1.granular_material,0)</formula>"
        "</cfRule></conditionalFormatting>"
        '<dataValidations count="1">'
        f'<dataValidation type="list" showErrorMessage="1" sqref="J7:J1048576">'
        f"<formula1>{dv_formula}</formula1>"
        "</dataValidation></dataValidations>"
        "</worksheet>"
    )
    cond_sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        '<row r="1">'
        '<c r="A1" t="inlineStr"><is><t>CONDITION_LIST_1</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>CONDITION_LIST_2</t></is></c>'
        '<c r="C1" t="inlineStr"><is><t>CONDITION_LIST_3</t></is></c>'
        "</row>"
        '<row r="2">'
        '<c r="A2" t="inlineStr"><is><t>DE/NL/SE/PL</t></is></c>'
        '<c r="B2" t="inlineStr"><is><t>Volwassene</t></is></c>'
        '<c r="C2" t="inlineStr"><is><t>Alfabetisch</t></is></c>'
        "</row>"
        "</sheetData></worksheet>"
    )
    dd_sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        '<row r="1">'
        '<c r="A1" t="inlineStr"><is><t>DE/NL/SE/PL</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>DENLSEPL</t></is></c>'
        "</row>"
        '<row r="2">'
        '<c r="A2" t="inlineStr"><is><t>Volwassene</t></is></c>'
        '<c r="B2" t="inlineStr"><is><t>Volwassene</t></is></c>'
        "</row>"
        '<row r="3">'
        '<c r="A3" t="inlineStr"><is><t>Alfabetisch</t></is></c>'
        '<c r="B3" t="inlineStr"><is><t>Alfabetisch</t></is></c>'
        "</row>"
        '<row r="4"><c r="D4" t="inlineStr"><is><t>XXS (xx_s)</t></is></c></row>'
        '<row r="5"><c r="D5" t="inlineStr"><is><t>M (m)</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    for_maxf_formula = (
        "AND(OR("
        "IF(COUNTIF(CONDITION_LIST_1,Sjabloon!$H1)&gt;0,FALSE,TRUE),"
        "IF(COUNTIF(CONDITION_LIST_2,Sjabloon!$G1)&gt;0,FALSE,TRUE),"
        "IF(COUNTIF(CONDITION_LIST_3,Sjabloon!$I1)&gt;0,FALSE,TRUE)"
        '),Sjabloon!$B1&lt;&gt;"")'
    )
    dd_range_name = (
        "UNDERPANTSapparel_sizemarketplace_idA1805IZSGTT6HS1.size_system.DENLSEPL."
        "age_range_description.value.Volwassene."
        "apparel_sizemarketplace_idA1805IZSGTT6HS1.size_class.Alfabetisch."
        "apparel_sizemarketplace_idA1805IZSGTT6HS1.size"
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<sheets>"
        '<sheet name="Sjabloon" sheetId="1" r:id="rId1"/>'
        '<sheet name="Conditions List" sheetId="2" state="hidden" r:id="rId2"/>'
        '<sheet name="Dropdown Lists" sheetId="3" state="hidden" r:id="rId3"/>'
        "</sheets>"
        "<definedNames>"
        '<definedName name="PTList0">Sjabloon!$B1="UNDERPANTS"</definedName>'
        '<definedName name="PTList1">Sjabloon!$B1="SWIMWEAR"</definedName>'
        f'<definedName name="for_maxfPTList0apparel_size1.height_type">{for_maxf_formula}'
        "</definedName>"
        '<definedName name="for_maxfPTList1apparel_size1.height_type">TRUE</definedName>'
        '<definedName name="req_togPTList0epr1.granular_material">'
        'AND(Sjabloon!$B1&lt;&gt;"",OR((Sjabloon!$L1&lt;&gt;"")))</definedName>'
        f'<definedName name="{dd_range_name}">\'Dropdown Lists\'!$D$4:$D$5</definedName>'
        "</definedNames>"
        "</workbook>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            f'<Default Extension="rels" ContentType="{_REL_CT}"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{_WB_CT}"/>'
            f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{_WS_CT}"/>'
            f'<Override PartName="/xl/worksheets/sheet2.xml" ContentType="{_WS_CT}"/>'
            f'<Override PartName="/xl/worksheets/sheet3.xml" ContentType="{_WS_CT}"/>'
            "</Types>",
        )
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{_WS_REL}" Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="rId2" Type="{_WS_REL}" Target="worksheets/sheet2.xml"/>'
            f'<Relationship Id="rId3" Type="{_WS_REL}" Target="worksheets/sheet3.xml"/>'
            "</Relationships>",
        )
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)
        zf.writestr("xl/worksheets/sheet2.xml", cond_sheet_xml)
        zf.writestr("xl/worksheets/sheet3.xml", dd_sheet_xml)
    return path


def test_embedded_ooxml_conditional_rules_and_exclude_prefix(tmp_path: Path) -> None:
    tpl = _make_conditional_rules_template(tmp_path / "nl_cond.xlsm")
    schema = load_template_schema(tpl)
    assert len(schema.conditional_rules.forbidden_rules) == 2
    assert len(schema.conditional_rules.required_together_rules) == 1
    assert len(schema.conditional_rules.dependent_dropdowns) == 1

    rows: list[dict[str, ScalarValue]] = [
        # Variation parent carrying size field -> PARENT_HAS_SIZE_FIELD error
        {
            "contribution_sku#1.value": "PARENT-1",
            "product_type#1.value": "UNDERPANTS",
            "::record_action": "partial_update",
            "parentage_level#1.value": "parent",
            "variation_theme#1.name": "SIZE",
            "apparel_size#1.height_type": "regular",
        },
        # Dependent dropdown violation (2x_s rejected when Volwassene+as3+alpha allows only xx_s/m)
        # + req_tog violation (epr main_material without granular_material)
        {
            "contribution_sku#1.value": "CHILD-BAD-ENUM-EPR",
            "product_type#1.value": "UNDERPANTS",
            "::record_action": "partial_update",
            "parentage_level#1.value": "child",
            "child_parent_sku_relationship#1.parent_sku": "PARENT-1",
            "variation_theme#1.name": "SIZE",
            "age_range_description#1.value": "Volwassene",
            "apparel_size#1.size_system": "as3",
            "apparel_size#1.size_class": "alpha",
            "apparel_size#1.size": "2x_s",
            "apparel_size#1.height_type": "regular",
            "epr_product_packaging#1.main_material": "plastic",
        },
        # for_maxf violation: Kind is NOT in Volwassene -> height_type disallowed (ERROR)
        {
            "contribution_sku#1.value": "CHILD-FORBIDDEN-ERR",
            "product_type#1.value": "UNDERPANTS",
            "::record_action": "partial_update",
            "parentage_level#1.value": "child",
            "child_parent_sku_relationship#1.parent_sku": "PARENT-1",
            "variation_theme#1.name": "SIZE",
            "age_range_description#1.value": "Kind",
            "apparel_size#1.size_system": "as3",
            "apparel_size#1.size_class": "alpha",
            "apparel_size#1.size": "m",
            "apparel_size#1.height_type": "regular",
        },
        # for_maxf with omitted age_range_description in partial_update -> WARNING (not error)
        {
            "contribution_sku#1.value": "CHILD-FORBIDDEN-WARN",
            "product_type#1.value": "UNDERPANTS",
            "::record_action": "partial_update",
            "parentage_level#1.value": "child",
            "child_parent_sku_relationship#1.parent_sku": "PARENT-1",
            "variation_theme#1.name": "SIZE",
            "apparel_size#1.size_system": "as3",
            "apparel_size#1.size_class": "alpha",
            "apparel_size#1.size": "xx_s",
            "apparel_size#1.height_type": "regular",
        },
        # Completely valid row: Volwassene + as3 + alpha + xx_s + regular + complete EPR
        {
            "contribution_sku#1.value": "CHILD-OK",
            "product_type#1.value": "UNDERPANTS",
            "::record_action": "partial_update",
            "parentage_level#1.value": "child",
            "child_parent_sku_relationship#1.parent_sku": "PARENT-1",
            "variation_theme#1.name": "SIZE",
            "age_range_description#1.value": "Volwassene",
            "apparel_size#1.size_system": "as3",
            "apparel_size#1.size_class": "alpha",
            "apparel_size#1.size": "xx_s",
            "apparel_size#1.height_type": "regular",
            "epr_product_packaging#1.main_material": "plastic",
            "epr_product_packaging#1.granular_materials#1.granular_material": "ldpe",
        },
    ]
    issues = validate_rows(rows, schema)
    by_sku_code = {(i.sku, i.code): i.severity for i in issues}
    assert by_sku_code["PARENT-1", "PARENT_HAS_SIZE_FIELD"] == "error"
    assert by_sku_code["CHILD-BAD-ENUM-EPR", "DEPENDENT_ENUM_VALUE"] == "error"
    assert by_sku_code["CHILD-BAD-ENUM-EPR", "CONDITIONAL_REQUIRED_FIELD"] == "error"
    assert ("CHILD-BAD-ENUM-EPR", "CONDITIONAL_FORBIDDEN_FIELD") not in by_sku_code
    assert by_sku_code["CHILD-FORBIDDEN-ERR", "CONDITIONAL_FORBIDDEN_FIELD"] == "error"
    assert by_sku_code["CHILD-FORBIDDEN-WARN", "CONDITIONAL_FORBIDDEN_FIELD"] == "warning"
    assert not any(sku == "CHILD-OK" for sku, _ in by_sku_code)

    # --exclude-prefix strips apparel_size# and epr_product_packaging# cleanly without touching SKU
    cat = Catalog(
        name="excl",
        items=[
            ProductItem(
                sku="SKU-1",
                product_type="UNDERPANTS",
                shared={
                    "apparel_size#1.size_system": "as3",
                    "apparel_size#1.size_class": "alpha",
                    "apparel_size#1.size": "2x_s",
                    "epr_product_packaging#1.main_material": "plastic",
                },
                marketplaces={"NL": {"age_range_description#1.value": "Volwassene"}},
            ),
        ],
    )
    assert any(
        i.code == "DEPENDENT_ENUM_VALUE"
        for i in diff_catalog_vs_template(cat, tpl).issues
    )
    clean_diff = diff_catalog_vs_template(
        cat,
        tpl,
        exclude_prefixes=("apparel_size#", "epr_product_packaging#", "contribution_sku#"),
    )
    assert not [i for i in clean_diff.issues if i.severity == "error"]
    out = tmp_path / "nl_excl.xlsm"
    res = compile_to_template(
        cat,
        tpl,
        out,
        exclude_prefixes=("apparel_size#", "epr_product_packaging#"),
    )
    assert res.row_count == 1
    reimp = import_workbook(out).catalog.items[0]
    assert reimp.sku == "SKU-1"
    assert "apparel_size#1.size" not in reimp.shared
    assert "epr_product_packaging#1.main_material" not in reimp.shared

    # Protected variation/parentage keys cannot be stripped via --exclude-prefix
    var_cat = Catalog(
        name="var",
        items=[
            ProductItem(
                sku="PAR-1",
                product_type="UNDERPANTS",
                shared={
                    "parentage_level#1.value": "parent",
                    "variation_theme#1.name": "SIZE",
                    "apparel_size#1.height_type": "regular",
                },
                marketplaces={"NL": {}},
            ),
            ProductItem(
                sku="CHD-1",
                product_type="UNDERPANTS",
                shared={
                    "parentage_level#1.value": "child",
                    "child_parent_sku_relationship#1.parent_sku": "PAR-1",
                    "variation_theme#1.name": "SIZE",
                },
                marketplaces={"NL": {}},
            ),
        ],
    )
    var_diff = diff_catalog_vs_template(
        var_cat,
        tpl,
        exclude_prefixes=("parentage_level#", "child_parent_sku_relationship#", "variation_theme#"),
    )
    assert any(i.sku == "PAR-1" and i.code == "PARENT_HAS_SIZE_FIELD" for i in var_diff.issues)

    # CLI --exclude-prefix works end-to-end and rejects empty prefixes
    cat_json = tmp_path / "excl.json"
    cat.save_json(cat_json)
    cli_out = tmp_path / "cli_out.xlsm"
    assert cli_main(["diff", str(cat_json), str(tpl)]) == 1
    assert (
        cli_main([
            "diff",
            str(cat_json),
            str(tpl),
            "--exclude-prefix",
            "apparel_size#",
            "--exclude-prefix",
            "epr_product_packaging#",
        ])
        == 0
    )
    assert (
        cli_main([
            "compile",
            str(cat_json),
            str(tpl),
            "-o",
            str(cli_out),
            "--exclude-prefix",
            "apparel_size#",
            "--exclude-prefix",
            "epr_product_packaging#",
        ])
        == 0
    )
    assert cli_out.exists()
    assert cli_main(["diff", str(cat_json), str(tpl), "--exclude-prefix", ""]) == 1
    assert (
        cli_main(["compile", str(cat_json), str(tpl), "-o", str(cli_out), "--exclude-prefix", " "])
        == 1
    )


def _make_custom_rule_template(
    path: Path,
    *,
    defined_names_xml: str,
    cf_xml: str = "",
    dv_xml: str = "",
    cond_rows_xml: str = "",
    dd_rows_xml: str = "",
    sheet_name: str = "Template",
) -> Path:
    """Build a minimal feedType=256 template with custom definedNames, CF, and DV blocks."""
    qs = urllib.parse.urlencode({
        "feedType": "256",
        "timestamp": "2026-12-20T19:00:00Z",
        "primaryMarketplaceId": "amzn1.mp.o.A1805IZSGTT6HS",
        "contentLanguageTag": "nl_NL",
        "labelRow": "4",
        "attributeRow": "5",
        "dataRow": "7",
        "ptds": base64.b64encode(b"UNDERPANTS,SWIMWEAR").decode(),
        "attributeSettings": base64.b64encode(b"[]").decode(),
    }).replace("&", "&amp;")
    cols = [
        ("A", "SKU", "contribution_sku#1.value"),
        ("B", "Type", "product_type#1.value"),
        ("C", "Action", "::record_action"),
        ("D", "FieldD", "field_d#1.value"),
        ("E", "FieldE", "field_e#1.value"),
        ("F", "FieldF", "field_f#1.value"),
    ]
    r4 = "".join(f'<c r="{c}4" t="inlineStr"><is><t>{lbl}</t></is></c>' for c, lbl, _ in cols)
    r5 = "".join(f'<c r="{c}5" t="inlineStr"><is><t>{attr}</t></is></c>' for c, _, attr in cols)
    sheet1_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        f'<row r="1"><c r="A1" t="inlineStr"><is><t>settings={qs}</t></is></c></row>'
        f'<row r="4">{r4}</row><row r="5">{r5}</row>'
        f"</sheetData>{cf_xml}{dv_xml}</worksheet>"
    )
    cond_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{cond_rows_xml}</sheetData></worksheet>"
    )
    dd_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{dd_rows_xml}</sheetData></worksheet>"
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<sheets>"
        f'<sheet name="{sheet_name}" sheetId="1" r:id="rId1"/>'
        '<sheet name="Conditions List" sheetId="2" state="hidden" r:id="rId2"/>'
        '<sheet name="Dropdown Lists" sheetId="3" state="hidden" r:id="rId3"/>'
        "</sheets>"
        f"<definedNames>{defined_names_xml}</definedNames>"
        "</workbook>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            f'<Default Extension="rels" ContentType="{_REL_CT}"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{_WB_CT}"/>'
            f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{_WS_CT}"/>'
            f'<Override PartName="/xl/worksheets/sheet2.xml" ContentType="{_WS_CT}"/>'
            f'<Override PartName="/xl/worksheets/sheet3.xml" ContentType="{_WS_CT}"/>'
            "</Types>",
        )
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{_WS_REL}" Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="rId2" Type="{_WS_REL}" Target="worksheets/sheet2.xml"/>'
            f'<Relationship Id="rId3" Type="{_WS_REL}" Target="worksheets/sheet3.xml"/>'
            "</Relationships>",
        )
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)
        zf.writestr("xl/worksheets/sheet2.xml", cond_xml)
        zf.writestr("xl/worksheets/sheet3.xml", dd_xml)
    return path


def test_conditional_rules_formula_edge_cases(tmp_path: Path) -> None:
    deep_parens = "(" * 70 + "TRUE" + ")" * 70
    tpl = _make_custom_rule_template(
        tmp_path / "edge.xlsm",
        defined_names_xml=(
            '<definedName name="PTList0">=Template!$B1="UNDERPANTS"</definedName>'
            '<definedName name="PTList1">=Template!$B1="SWIMWEAR"</definedName>'
            '<definedName name="CL_SPECIAL">\'Conditions List\'!$A$2:$A$3</definedName>'
            # Unresolved ident must NOT be truthy; AND(unknown, FALSE) -> FALSE; 3-valued logic
            '<definedName name="for_maxf_ident">UNKNOWN_IDENT</definedName>'
            '<definedName name="for_maxf_str_cond">AND("nonempty",TRUE)</definedName>'
            '<definedName name="for_maxf_and_3val">AND(UNKNOWN_IDENT,FALSE)</definedName>'
            '<definedName name="for_maxf_not_and_3val">NOT(AND(UNKNOWN_IDENT,FALSE))</definedName>'
            '<definedName name="for_maxf_empty_and">AND()</definedName>'
            '<definedName name="for_maxf_other_sheet">OtherSheet!$D1="x"</definedName>'
            f'<definedName name="for_maxf_too_deep">{deep_parens}</definedName>'
            # Valid formula: leading '=', ISBLANK, 2-arg IF, numeric string, bool=bool, CL_SPECIAL
            '<definedName name="for_maxf_valid">'
            '=AND(ISBLANK(Template!$E1),IF(Template!$D1&gt;10,TRUE),TRUE=TRUE,'
            "COUNTIF(CL_SPECIAL,Template!$F1)&gt;0)"
            "</definedName>"
            '<definedName name="for_maxf_swim_only">Template!$D1="99"</definedName>'
            # req_tog with only product_type reference (no companion in partial_update)
            '<definedName name="req_tog_pt_only">Template!$B1="UNDERPANTS"</definedName>'
            # Unresolvable PTList9 guard must fail closed (never fire)
            '<definedName name="for_maxf_bad_pt">TRUE</definedName>'
        ),
        cf_xml=(
            '<conditionalFormatting sqref="D7:D10 D20">'
            '<cfRule type="expression" priority="1"><formula>for_maxf_ident</formula></cfRule>'
            '<cfRule type="expression" priority="2"><formula>for_maxf_str_cond</formula></cfRule>'
            '<cfRule type="expression" priority="3"><formula>for_maxf_and_3val</formula></cfRule>'
            '<cfRule type="expression" priority="4"><formula>for_maxf_empty_and</formula></cfRule>'
            '<cfRule type="expression" priority="5">'
            "<formula>for_maxf_other_sheet</formula></cfRule>"
            '<cfRule type="expression" priority="6"><formula>for_maxf_too_deep</formula></cfRule>'
            # Nested multi-PT IF chain inside a single <formula>: each branch gets its own PTListN
            '<cfRule type="expression" priority="7">'
            "<formula>IF(PTList0,for_maxf_valid,IF(PTList1,for_maxf_swim_only,0))</formula>"
            "</cfRule>"
            '<cfRule type="expression" priority="8">'
            "<formula>IF(PTList9,for_maxf_bad_pt,0)</formula></cfRule>"
            "</conditionalFormatting>"
            '<conditionalFormatting sqref="E7">'
            '<cfRule type="expression" priority="9">'
            "<formula>IF(PTList0,req_tog_pt_only,0)</formula></cfRule>"
            "</conditionalFormatting>"
            '<conditionalFormatting sqref="F7">'
            '<cfRule type="expression" priority="10">'
            "<formula>IF(PTList1,for_maxf_not_and_3val,0)</formula></cfRule>"
            "</conditionalFormatting>"
        ),
        cond_rows_xml=(
            '<row r="2"><c r="A2" t="inlineStr"><is><t>Allowed</t></is></c></row>'
            '<row r="3"><c r="A3" t="inlineStr"><is><t>AlsoAllowed</t></is></c></row>'
        ),
    )
    schema = load_template_schema(tpl)
    rules_by_name = {r.rule_name: r for r in schema.conditional_rules.forbidden_rules}
    assert "for_maxf_other_sheet" not in rules_by_name
    assert "for_maxf_too_deep" not in rules_by_name
    assert "for_maxf_bad_pt" not in rules_by_name
    assert "for_maxf_valid" in rules_by_name
    assert "for_maxf_swim_only" in rules_by_name
    # Explicitly verify 3-valued AND(None, False) is False (not None)
    assert rules_by_name["for_maxf_and_3val"].evaluate({}, {}) is False
    assert rules_by_name["for_maxf_not_and_3val"].evaluate({2: "SWIMWEAR"}, {}) is True

    # partial_update with E omitted: for_maxf_valid warns (missing dep E), req_tog_pt_only warns
    partial_issues = validate_rows(
        [
            {
                "contribution_sku#1.value": "SKU-P",
                "product_type#1.value": "UNDERPANTS",
                "::record_action": "",
                "field_d#1.value": "15",
                "field_f#1.value": "allowed",
            },
            # UNDERPANTS with field_d="99" must NOT trigger nested PTList1's for_maxf_swim_only
            {
                "contribution_sku#1.value": "SKU-UP-99",
                "product_type#1.value": "UNDERPANTS",
                "::record_action": "full_update",
                "field_d#1.value": "99",
                "field_e#1.value": "present",
                "field_f#1.value": "allowed",
            },
            # SWIMWEAR with field_d="99" MUST trigger nested PTList1's for_maxf_swim_only
            {
                "contribution_sku#1.value": "SKU-SWIM-99",
                "product_type#1.value": "SWIMWEAR",
                "::record_action": "full_update",
                "field_d#1.value": "99",
                "field_e#1.value": "present",
            },
        ],
        schema,
    )
    by_sku_code = {(i.sku, i.code): i.severity for i in partial_issues}
    assert by_sku_code["SKU-P", "CONDITIONAL_FORBIDDEN_FIELD"] == "warning"
    assert by_sku_code["SKU-P", "CONDITIONAL_REQUIRED_FIELD"] == "warning"
    assert ("SKU-UP-99", "CONDITIONAL_FORBIDDEN_FIELD") not in by_sku_code
    assert by_sku_code["SKU-SWIM-99", "CONDITIONAL_FORBIDDEN_FIELD"] == "error"

    # full_update: both escalate to error; SWIMWEAR row does not trigger PTList0 rules
    full_issues = validate_rows(
        [
            {
                "contribution_sku#1.value": "SKU-F",
                "product_type#1.value": "UNDERPANTS",
                "::record_action": "full_update",
                "field_d#1.value": "15",
                "field_f#1.value": "allowed",
            },
            {
                "contribution_sku#1.value": "SKU-SWIM",
                "product_type#1.value": "SWIMWEAR",
                "::record_action": "full_update",
                "field_d#1.value": "15",
                "field_f#1.value": "allowed",
            },
        ],
        schema,
    )
    f_codes = {(i.sku, i.code, i.attribute): i.severity for i in full_issues}
    assert f_codes["SKU-F", "CONDITIONAL_FORBIDDEN_FIELD", "field_d#1.value"] == "error"
    assert f_codes["SKU-F", "CONDITIONAL_REQUIRED_FIELD", "field_e#1.value"] == "error"
    assert ("SKU-SWIM", "CONDITIONAL_FORBIDDEN_FIELD", "field_d#1.value") not in f_codes
    assert ("SKU-SWIM", "CONDITIONAL_REQUIRED_FIELD", "field_e#1.value") not in f_codes
    # NOT(AND(UNKNOWN_IDENT, FALSE)) fires on field_f under PTList1, proving False != None
    assert f_codes["SKU-SWIM", "CONDITIONAL_FORBIDDEN_FIELD", "field_f#1.value"] == "error"


def test_dependent_dropdown_edge_cases(tmp_path: Path) -> None:
    # Col D: product-type-only INDIRECT (no VLOOKUP) with full-column $D$1:$D$1048576 range
    # Col E: VLOOKUP case-insensitive + first-write-wins + horizontal/single-cell range
    # Col F: higher-priority unparsed INDIRECT aborts attaching rule (must not fall back)
    dv_d = (
        'INDIRECT(IF(ISNUMBER(VALUE(LEFT(B7,1))),"_","")&amp;'
        'SUBSTITUTE(SUBSTITUTE(B7,"-","_")," ","")&amp;".col_d")'
    )
    dv_e = (
        'INDIRECT("tok."&amp;VLOOKUP(D7,\'Dropdown Lists\'!$A$1:$B$10,2,FALSE))'
    )
    dv_f = (
        'IF(NOT(ISERROR(INDIRECT(UNKNOWN_FN(D7)))),INDIRECT(UNKNOWN_FN(D7)),'
        'INDIRECT("tok."&amp;VLOOKUP(D7,\'Dropdown Lists\'!$A$1:$B$10,2,FALSE)))'
    )
    tpl = _make_custom_rule_template(
        tmp_path / "dd_edge.xlsm",
        defined_names_xml=(
            '<definedName name="UNDERPANTS.col_d">\'Dropdown Lists\'!$D$1:$D$1048576</definedName>'
            '<definedName name="tok.FIRST">\'Dropdown Lists\'!$E$1:$F$1</definedName>'
        ),
        dv_xml=(
            '<dataValidations count="4">'
            f'<dataValidation type="list" showErrorMessage="1" sqref="D7:D100">'
            f"<formula1>{dv_d}</formula1></dataValidation>"
            f'<dataValidation type="list" showErrorMessage="1" sqref="E7">'
            f"<formula1>{dv_e}</formula1></dataValidation>"
            f'<dataValidation type="list" showErrorMessage="1" sqref="F7:F10">'
            f"<formula1>{dv_f}</formula1></dataValidation>"
            # Open suggestion dropdown (no showErrorMessage="1") must NOT be enforced as strict
            f'<dataValidation type="list" sqref="C7:C10">'
            f"<formula1>{dv_d}</formula1></dataValidation>"
            "</dataValidations>"
        ),
        dd_rows_xml=(
            '<row r="1">'
            '<c r="A1" t="inlineStr"><is><t>Alpha</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>FIRST</t></is></c>'
            '<c r="D1" t="inlineStr"><is><t>Alpha</t></is></c>'
            '<c r="E1" t="inlineStr"><is><t>One</t></is></c>'
            '<c r="F1" t="inlineStr"><is><t>Two</t></is></c>'
            "</row>"
            '<row r="2">'
            '<c r="A2" t="inlineStr"><is><t>alpha</t></is></c>'
            '<c r="B2" t="inlineStr"><is><t>SECOND_IGNORED</t></is></c>'
            "</row>"
        ),
    )
    schema = load_template_schema(tpl)
    dep = schema.conditional_rules.dependent_dropdowns
    assert 3 not in dep  # Col C: open suggestion dropdown (no showErrorMessage="1") skipped
    assert 4 in dep  # Col D: PT-only INDIRECT without VLOOKUP
    assert 5 in dep  # Col E: single-cell sqref + horizontal range + case-insensitive lookup
    assert 6 not in dep  # Col F: unparsed higher-priority INDIRECT aborted attaching rule

    issues = validate_rows(
        [
            {
                "contribution_sku#1.value": "SKU-OK",
                "product_type#1.value": "UNDERPANTS",
                "field_d#1.value": "Alpha",
                "field_e#1.value": "Two",
                "field_f#1.value": "Anything",
            },
            {
                "contribution_sku#1.value": "SKU-BAD",
                "product_type#1.value": "UNDERPANTS",
                "field_d#1.value": "alpha",  # case mismatch vs 'Alpha' in col D; VLOOKUP matches
                "field_e#1.value": "Three",  # not in ('One', 'Two')
                "field_f#1.value": "Anything",
            },
        ],
        schema,
    )
    assert not [i for i in issues if i.sku == "SKU-OK" and i.code == "DEPENDENT_ENUM_VALUE"]
    bad_attrs = {
        i.attribute
        for i in issues
        if i.sku == "SKU-BAD" and i.code == "DEPENDENT_ENUM_VALUE"
    }
    assert bad_attrs == {"field_d#1.value", "field_e#1.value"}


@pytest.mark.parametrize(
    ("raw_key", "expected"),
    [
        ("apparel_size#1.size_to", "apparel_size"),
        ("compliance_media[content_type=user_manual]#1.source_location", "compliance_media"),
        ("epr_product_packaging#1.granular_materials#1.material", "epr_product_packaging"),
        ("amzn1.volt.ca.product_id_type", "amzn1.volt.ca.product_id_type"),
        ("amzn1.volt.ca.product_id_value", "amzn1.volt.ca.product_id_value"),
        ("::record_action", "::record_action"),
    ],
)
def test_attribute_group_preserves_opaque_prefixes(raw_key: str, expected: str) -> None:
    assert attribute_group(raw_key) == expected


@pytest.mark.parametrize(
    ("raw_status", "expected"),
    [
        ("SUCCESS", "succeeded"),
        ("Succès\xa0!", "succeeded"),
        ("ERFOLGREICH", "succeeded"),
        ("COMPLETADO CORRECTAMENTE", "succeeded"),
        ("OPERAZIONE RIUSCITA", "succeeded"),
        ("POWODZENIE", "succeeded"),
        ("SLUTFÖRD", "succeeded"),
        ("SUCCÈS (AUTRE ERREUR)", "succeeded_with_other_errors"),
        ("ERFOLG (ANDERE FEHLER)", "succeeded_with_other_errors"),
        ("SUCCES (ANDERE FOUT)", "succeeded_with_other_errors"),
        ("Succes (ander fout)", "succeeded_with_other_errors"),
        ("POWODZENIE (INNY BŁĄD)", "succeeded_with_other_errors"),
        ("FRAMGÅNG (ANNAT FEL)", "succeeded_with_other_errors"),
        ("SUCCESS (WARNING)", "succeeded"),
        ("SUCCESS (OTHER WARNINGS)", "succeeded"),
        ("SUCCÈS (AUTRES AVERTISSEMENTS)", "succeeded"),
        ("ERFOLG (ANDERE WARNUNGEN)", "succeeded"),
        ("COMPLETADO CORRECTAMENTE (OTROS ERRORES)", "succeeded_with_other_errors"),
        ("ERREUR", "failed"),
        ("FOUT", "failed"),
        ("BŁĄD", "failed"),
        ("Incomplete", "failed"),
        ("NON RIUSCITO", "failed"),
        ("", "unknown"),
        ("UNSEEN_LOCALE_TOKEN", "unknown"),
    ],
)
def test_parse_sku_outcome_across_eu_locales(raw_status: str, expected: str) -> None:
    assert parse_sku_outcome(raw_status) == expected


def test_report_value_object_invariants() -> None:
    with pytest.raises(ValueError, match="canonical_key"):
        FieldTarget(canonical_key="  ", provenance="cell_submitted")
    with pytest.raises(ValueError, match="attribute_group"):
        FindingGroup(
            disposition="actionable",
            provenance="unmapped",
            code="8541",
            attribute_group="item_name",
            skus=("S1",),
            attributes=("item_name#1.value",),
            raw_count=1,
            sample_message="conflict",
        )
    with pytest.raises(ValueError, match="attribute_group"):
        FindingGroup(
            disposition="actionable",
            provenance="submitted",
            code="100907",
            attribute_group=None,
            skus=("S1",),
            attributes=(),
            raw_count=1,
            sample_message="perm",
        )


def _make_triage_summary_workbook(
    path: Path,
    *,
    mkt_id: str,
    lang: str,
    data_rows_xml: str,
    summary_counts: tuple[int, int, int, int, int],
    finding_rows: list[tuple[str, str, str, str, str, str]],
) -> Path:
    qs = urllib.parse.urlencode({
        "feedType": "256",
        "timestamp": "2026-12-21T10:00:00Z",
        "primaryMarketplaceId": f"amzn1.mp.o.{mkt_id}",
        "contentLanguageTag": lang,
        "labelRow": "4",
        "attributeRow": "5",
        "dataRow": "7",
        "ptds": base64.b64encode(b"UNDERPANTS").decode(),
        "attributeSettings": base64.b64encode(b"[]").decode(),
    }).replace("&", "&amp;")
    cols = [
        ("A", "Status", "::submission_status"),
        ("B", "Errors", "::number_of_attributes_with_errors"),
        ("C", "Suggestions", "::number_of_attributes_with_other_suggestions"),
        ("D", "SKU", "contribution_sku#1.value"),
        ("E", "Action", "::record_action"),
        ("F", "SizeSys", f"apparel_size[marketplace_id={mkt_id}]#1.size_system"),
        ("G", "SizeHt", f"apparel_size[marketplace_id={mkt_id}]#1.height_type"),
        ("H", "EprMain", f"epr_product_packaging[marketplace_id={mkt_id}]#1.main_material"),
        (
            "I",
            "EprGran",
            f"epr_product_packaging[marketplace_id={mkt_id}]#1.granular_materials#1.material",
        ),
        (
            "J",
            "Manual",
            f"compliance_media[marketplace_id={mkt_id}][content_type=user_manual]#1.source_location",
        ),
        (
            "K",
            "Warranty",
            f"compliance_media[marketplace_id={mkt_id}][content_type=warranty]#1.source_location",
        ),
    ]
    r4 = "".join(f'<c r="{c}4" t="inlineStr"><is><t>{lbl}</t></is></c>' for c, lbl, _ in cols)
    r5 = "".join(f'<c r="{c}5" t="inlineStr"><is><t>{attr}</t></is></c>' for c, _, attr in cols)
    data_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        f'<row r="1"><c r="A1" t="inlineStr"><is><t>settings={qs}</t></is></c></row>'
        f'<row r="4">{r4}</row><row r="5">{r5}</row>{data_rows_xml}'
        "</sheetData></worksheet>"
    )
    f_xml_rows = [
        f'<row r="{4 + i}"><c r="E{4 + i}"><v>{cnt}</v></c></row>'
        for i, cnt in enumerate(summary_counts)
    ]
    f_xml_rows.append(
        '<row r="10"><c r="B10" t="inlineStr"><is><t>#</t></is></c>'
        '<c r="H10" t="inlineStr"><is><t>SKU</t></is></c></row>'
    )
    for idx, (code, cat, store, msg, affected, sku) in enumerate(finding_rows, start=1):
        rn = 10 + idx
        f_xml_rows.append(
            f'<row r="{rn}">'
            f'<c r="B{rn}"><v>{idx}</v></c>'
            f'<c r="C{rn}" t="inlineStr"><is><t>{code}</t></is></c>'
            f'<c r="D{rn}" t="inlineStr"><is><t>{cat}</t></is></c>'
            f'<c r="E{rn}" t="inlineStr"><is><t>{store}</t></is></c>'
            f'<c r="F{rn}" t="inlineStr"><is><t>{msg}</t></is></c>'
            f'<c r="G{rn}" t="inlineStr"><is><t>{affected}</t></is></c>'
            f'<c r="H{rn}" t="inlineStr"><is><t>{sku}</t></is></c>'
            "</row>"
        )
    sum_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        + "".join(f_xml_rows)
        + "</sheetData></worksheet>"
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<sheets>"
        '<sheet name="Processing Summary" sheetId="1" r:id="rId1"/>'
        '<sheet name="Template" sheetId="2" r:id="rId2"/>'
        "</sheets></workbook>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="rId1" Type="{_WS_REL}" Target="worksheets/sheet1.xml"/>'
        f'<Relationship Id="rId2" Type="{_WS_REL}" Target="worksheets/sheet2.xml"/>'
        "</Relationships>"
    )
    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        f'<Default Extension="rels" ContentType="{_REL_CT}"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/xl/workbook.xml" ContentType="{_WB_CT}"/>'
        f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{_WS_CT}"/>'
        f'<Override PartName="/xl/worksheets/sheet2.xml" ContentType="{_WS_CT}"/>'
        "</Types>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", ct_xml)
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sum_xml)
        zf.writestr("xl/worksheets/sheet2.xml", data_xml)
    return path


def test_report_triage_provenance_grouping_and_multifile_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Summary 1 (NL): mixed blocking (submitted vs untouched), actionable (100907 fan-out + 8541
    # Col-B + header-like A4 label), pending (100521), untouched (90248 on whitespace cell),
    # and advisory (100540, 100530).
    nl_path = _make_triage_summary_workbook(
        tmp_path / "nl_summary.xlsm",
        mkt_id="A1805IZSGTT6HS",
        lang="nl_NL",
        data_rows_xml=(
            # Row 7: FAILED SKU with epr_main populated (epr_gran blank) and apparel_size blank
            '<row r="7">'
            '<c r="A7" t="inlineStr"><is><t>FOUT</t></is></c>'
            '<c r="B7"><v>2</v></c>'
            '<c r="D7" t="inlineStr"><is><t>SKU-FAIL</t></is></c>'
            '<c r="H7" t="inlineStr"><is><t>plastic</t></is></c>'
            "</row>"
            # Row 8: SUCCES (ANDERE FOUT) with user_manual populated, warranty blank,
            # apparel_size whitespace-only (must count as untouched!)
            '<row r="8">'
            '<c r="A8" t="inlineStr"><is><t>SUCCES (ANDERE FOUT)</t></is></c>'
            '<c r="B8"><v>4</v></c>'
            '<c r="D8" t="inlineStr"><is><t>SKU-OTHER</t></is></c>'
            '<c r="G8" t="inlineStr"><is><t>   </t></is></c>'
            '<c r="J8" t="inlineStr"><is><t>https://cdn.example.com/manual.pdf</t></is></c>'
            "</row>"
        ),
        summary_counts=(2, 0, 1, 1, 1),
        finding_rows=[
            # Blocking: group_submitted (epr_main populated -> granular missing)
            ("99022", "Error", "NL", "Missing granular material", "EprGran (I7)", "SKU-FAIL"),
            # Blocking: collateral untouched apparel_size on failed SKU
            ("90248", "Error", "NL", "Height disallowed", "SizeHt (G7)", "SKU-FAIL"),
            # Actionable 100907 fan-out: empty sibling K8 listed BEFORE populated J8
            ("100907", "Error", "NL", "Warranty msg (empty)", "Warranty (K8)", "SKU-OTHER"),
            ("100907", "Error", "NL", "User manual perm error", "Manual (J8)", "SKU-OTHER"),
            # Actionable Col-B unmapped (8541) — must NOT be treated as submitted or untouched!
            ("8541", "Error", "NL", "Catalog title conflict", "Errors (B8)", "SKU-OTHER"),
            # Incidental parenthetical (F12) with row >= data_row must NOT misbind column F!
            ("99999", "Error", "NL", "Bulb socket\nline two", "Socket (F12)", "SKU-OTHER"),
            # Untouched 90248 on whitespace-only G8
            ("90248", "Error", "NL", "Height disallowed", "SizeHt (G8)", "SKU-OTHER"),
            # Pending 100521 async review on succeeded SKU
            ("100521", "Error", "NL", "48h compliance review", "Errors (B8)", "SKU-OTHER"),
            # Plural warning category ("Warnings") must still classify as advisory
            ("100540", "Warnings", "NL", "Doc rejected warning", "Errors (B8)", "SKU-OTHER"),
        ],
    )
    rep_nl = parse_processing_summary(nl_path)
    assert rep_nl.has_actionable_errors is True

    by_key = {
        (g.disposition, g.provenance, g.code, g.attribute_group): g
        for g in rep_nl.grouped_findings
    }
    assert ("blocking", "submitted", "99022", "epr_product_packaging") in by_key
    assert ("blocking", "untouched", "90248", "apparel_size") in by_key
    # Blocking submitted sorts before blocking untouched
    blocking_provs = [g.provenance for g in rep_nl.grouped_findings if g.disposition == "blocking"]
    assert blocking_provs == ["submitted", "untouched"]

    # 100907 collapsed 2 rows -> 1 actionable|submitted group preferring cell_submitted J8
    g_100907 = by_key["actionable", "submitted", "100907", "compliance_media"]
    assert g_100907.raw_count == 2
    assert g_100907.skus == ("SKU-OTHER",)
    assert g_100907.attributes[0].endswith("user_manual]#1.source_location")
    assert g_100907.sample_message == "User manual perm error"

    assert ("actionable", "unmapped", "8541", None) in by_key
    assert ("actionable", "unmapped", "99999", None) in by_key
    assert ("pending", "unmapped", "100521", None) in by_key
    assert ("untouched", "untouched", "90248", "apparel_size") in by_key
    assert ("advisory", "unmapped", "100540", None) in by_key

    # Verify full --json triage contract on populated NL report
    assert cli_main(["report", "--json", str(nl_path)]) == 1
    nl_json = json.loads(capsys.readouterr().out)
    assert nl_json["has_actionable_errors"] is True
    assert nl_json["has_unexplained_summary_errors"] is False
    assert nl_json["unexplained_error_skus"] == []
    assert any(
        f["code"] == "100907"
        and f["disposition"] == "actionable"
        and f["provenance"] == "submitted"
        and f["target"]["provenance"] == "cell_submitted"
        for f in nl_json["findings"]
    )
    assert any(
        g["code"] == "100907"
        and g["disposition"] == "actionable"
        and g["attribute_group"] == "compliance_media"
        and g["raw_count"] == 2
        for g in nl_json["grouped_findings"]
    )
    # Multi-line sample_message collapses cleanly onto a single line in CLI text output
    assert cli_main(["report", str(nl_path)]) == 1
    nl_txt = capsys.readouterr().out
    assert "Bulb socket line two" in nl_txt

    # Summary 2 (PL): ONLY untouched + pending + advisory -> has_actionable_errors=False
    pl_path = _make_triage_summary_workbook(
        tmp_path / "pl_clean.xlsm",
        mkt_id="A1C3SOZRARQ6R3",
        lang="pl_PL",
        data_rows_xml=(
            '<row r="7">'
            '<c r="A7" t="inlineStr"><is><t>POWODZENIE (INNY BŁĄD)</t></is></c>'
            '<c r="B7"><v>1</v></c>'
            '<c r="D7" t="inlineStr"><is><t>SKU-PL</t></is></c>'
            "</row>"
        ),
        summary_counts=(1, 0, 1, 0, 1),
        finding_rows=[
            ("99022", "Error", "PL", "Untouched size", "SizeHt (G7)", "SKU-PL"),
            ("100521", "Error", "PL", "48h review", "Errors (B7)", "SKU-PL"),
            ("100530", "Warning", "PL", "PL EPR reminder", "Errors (B7)", "SKU-PL"),
        ],
    )
    rep_pl = parse_processing_summary(pl_path)
    assert rep_pl.has_errors is True
    assert rep_pl.has_actionable_errors is False
    assert cli_main(["report", str(pl_path)]) == 0
    pl_out = capsys.readouterr().out
    assert "[UNTOUCHED | untouched] 99022" in pl_out
    assert "[PENDING | unmapped] 100521" in pl_out
    assert "[ADVISORY | unmapped] 100530" in pl_out

    # Multi-file CLI prints consolidated table + [NL] actionable rollup; --json fails loudly
    assert cli_main(["report", str(pl_path), str(nl_path)]) == 1
    multi_out = capsys.readouterr().out
    assert all(
        tok in multi_out
        for tok in ("Batch Summary (2 report(s)):", "Other Errors", "Actionable", "Untouched")
    )
    assert "pl_clean.xlsm" in multi_out
    assert "nl_summary.xlsm" in multi_out
    assert "[NL] [BLOCKING | submitted] 99022" in multi_out
    assert "[NL] [ACTIONABLE | submitted] 100907" in multi_out

    assert cli_main(["report", "--json", str(pl_path), str(nl_path)]) == 1
    assert "--json supports a single summary file" in capsys.readouterr().err
    assert cli_main(["report", "--verbose", str(pl_path), str(nl_path)]) == 1
    assert "--verbose supports a single summary file" in capsys.readouterr().err


def test_report_duplicate_skus_and_guarded_unknown_status(tmp_path: Path) -> None:
    # Duplicate SKU: row 7 failed, row 8 succeeded -> exact row matching + worst-case fallback
    rep_dup = ProcessingReport(
        path=tmp_path / "dup.xlsm",
        country="FR",
        timestamp="",
        processed_count=2,
        succeeded_count=0,
        succeeded_with_other_errors_count=1,
        failed_count=1,
        warnings_count=0,
        sku_statuses=(
            SkuSubmissionStatus("DUP-1", "ERREUR", 1, 0, row_num=7),
            SkuSubmissionStatus("DUP-1", "SUCCÈS (AUTRE ERREUR)", 1, 0, row_num=8),
        ),
        findings=(
            ProcessingFinding(
                code="90220",
                severity="error",
                raw_category="Error",
                store="FR",
                sku="DUP-1",
                affected_field="Weight (F7)",
                message="row 7 failed",
                target=FieldTarget("item_weight#1.value", "untouched"),
                row_num=7,
            ),
            ProcessingFinding(
                code="90248",
                severity="error",
                raw_category="Error",
                store="FR",
                sku="DUP-1",
                affected_field="Size (G8)",
                message="row 8 untouched",
                target=FieldTarget("apparel_size#1.height_type", "untouched"),
                row_num=8,
            ),
            # Unmatched row_num=None on duplicate SKU picks worst-case outcome (failed -> blocking)
            ProcessingFinding(
                code="8541",
                severity="error",
                raw_category="Error",
                store="FR",
                sku="DUP-1",
                affected_field="Errors (B1)",
                message="unmatched row",
            ),
        ),
    )
    disps = {(g.code, g.disposition) for g in rep_dup.grouped_findings}
    assert ("90220", "blocking") in disps
    assert ("90248", "untouched") in disps
    assert ("8541", "blocking") in disps

    # Guarded unknown status cross-check: upgrades ONLY when has_summary_sheet=True & failed_count=0
    finding = ProcessingFinding(
        code="90248",
        severity="error",
        raw_category="Error",
        store="IE",
        sku="S1",
        affected_field="Size (G7)",
        message="untouched",
        target=FieldTarget("apparel_size#1.height_type", "untouched"),
        row_num=7,
    )
    rep_with_sheet = ProcessingReport(
        path=tmp_path / "ie.xlsm",
        country="IE",
        timestamp="",
        processed_count=1,
        succeeded_count=0,
        succeeded_with_other_errors_count=1,
        failed_count=0,
        warnings_count=0,
        sku_statuses=(SkuSubmissionStatus("S1", "BRAND_NEW_OK_LOCALE", 1, 0, row_num=7),),
        findings=(finding,),
        has_summary_sheet=True,
    )
    assert rep_with_sheet.unknown_status_values == ("BRAND_NEW_OK_LOCALE",)
    assert rep_with_sheet.grouped_findings[0].disposition == "untouched"

    rep_no_sheet = ProcessingReport(
        path=tmp_path / "ie_nosheet.xlsm",
        country="IE",
        timestamp="",
        processed_count=1,
        succeeded_count=0,
        succeeded_with_other_errors_count=1,
        failed_count=0,
        warnings_count=0,
        sku_statuses=(SkuSubmissionStatus("S1", "BRAND_NEW_OK_LOCALE", 1, 0, row_num=7),),
        findings=(finding,),
        has_summary_sheet=False,
    )
    assert rep_no_sheet.grouped_findings[0].disposition == "blocking"

    # Summary failed_count > 0 must stay actionable even when unrelated untouched finding exists
    rep_masked_fail = ProcessingReport(
        path=tmp_path / "masked.xlsm",
        country="PL",
        timestamp="",
        processed_count=2,
        succeeded_count=0,
        succeeded_with_other_errors_count=1,
        failed_count=1,
        warnings_count=0,
        sku_statuses=(SkuSubmissionStatus("S1", "POWODZENIE (INNY BŁĄD)", 1, 0, row_num=7),),
        findings=(finding,),
        has_summary_sheet=True,
    )
    assert rep_masked_fail.has_unexplained_summary_errors is True
    assert rep_masked_fail.has_actionable_errors is True

    # Duplicate SKU: row 7 failed with 0 findings must NOT be masked by row 8's untouched finding
    rep_dup_unexp = ProcessingReport(
        path=tmp_path / "dup_unexp.xlsm",
        country="FR",
        timestamp="",
        processed_count=2,
        succeeded_count=0,
        succeeded_with_other_errors_count=1,
        failed_count=1,
        warnings_count=0,
        sku_statuses=(
            SkuSubmissionStatus("DUP-1", "ERREUR", 1, 0, row_num=7),
            SkuSubmissionStatus("DUP-1", "SUCCÈS (AUTRE ERREUR)", 1, 0, row_num=8),
        ),
        findings=(
            ProcessingFinding(
                code="90248",
                severity="error",
                raw_category="Error",
                store="FR",
                sku="DUP-1",
                affected_field="Size (G8)",
                message="row 8 untouched",
                target=FieldTarget("apparel_size#1.height_type", "untouched"),
                row_num=8,
            ),
        ),
    )
    assert [s.row_num for s in rep_dup_unexp.unexplained_error_skus] == [7]
    assert rep_dup_unexp.has_actionable_errors is True

    # Unresolved unknown status with error_count=0 and no findings must fail closed (not exit 0)
    rep_unknown_zero = ProcessingReport(
        path=tmp_path / "unk0.xlsm",
        country="IE",
        timestamp="",
        processed_count=1,
        succeeded_count=0,
        succeeded_with_other_errors_count=0,
        failed_count=1,
        warnings_count=0,
        sku_statuses=(SkuSubmissionStatus("S-UNK", "UNSEEN_FAIL_STATUS", 0, 0, row_num=7),),
        findings=(),
        has_summary_sheet=False,
    )
    assert [s.sku for s in rep_unknown_zero.unexplained_error_skus] == ["S-UNK"]
    assert rep_unknown_zero.has_actionable_errors is True


@pytest.mark.parametrize(
    ("title", "brand", "expect_error"),
    [
        ("AcmeBrand", "AcmeBrand", True),
        ("AcmeBrand (Black, M)", "AcmeBrand", True),
        ("AcmeBrand - (Black, M)", "AcmeBrand", True),
        ("(Black, M)", "AcmeBrand", True),
        ("Soft Pads", "AcmeBrand", False),
        ("AcmeBrand Cotton Briefs (Black, M)", "AcmeBrand", False),
    ],
)
def test_validator_catches_brand_only_titles(
    tmp_path: Path,
    title: str,
    brand: str,
    expect_error: bool,  # ruff: ignore[boolean-annotated-positional-parameter]
) -> None:
    tpl = _make_feed256_template(tmp_path / "tpl.xlsm")
    schema = load_template_schema(tpl)
    issues = validate_rows(
        [
            {
                "contribution_sku#1.value": "SKU-T",
                "product_type#1.value": "SANITARY_NAPKIN",
                "brand#1.value": brand,
                "item_name#1.value": title,
            },
        ],
        schema,
    )
    matches = [i for i in issues if i.code == "TITLE_IS_BRAND_ONLY"]
    assert bool(matches) is expect_error
    if matches:
        assert matches[0].severity == "error"


def test_validate_rows_without_schema_runs_schema_independent_checks() -> None:
    issues = validate_rows(
        [
            {
                "contribution_sku#1.value": "SKU-P",
                "parentage_level#1.value": "parent",
                "amzn1.volt.ca.product_id_type": "EAN",
                "amzn1.volt.ca.product_id_value": "1234567890123",
                "brand#1.value": "Acme",
                "item_name#1.value": "Acme (Black, M)",
                "manufacturer#1.value": "12345",
            },
            {
                "contribution_sku#1.value": "SKU-C",
                "parentage_level#1.value": "child",
                "brand#1.value": "Acme",
                "item_name#1.value": "A" * 80,
                "title_differentiation#1.value": "Soft Cotton",
                "fulfillment_availability#1.fulfillment_channel_code": "AMAZON_EU",
                "fulfillment_availability#1.quantity": 5,
                "item_weight#1.value": 50,
            },
        ],
        schema=None,
    )
    by_sku_code = {(i.sku, i.code): i.severity for i in issues}
    assert by_sku_code["SKU-P", "TITLE_IS_BRAND_ONLY"] == "error"
    assert by_sku_code["SKU-P", "PARENT_HAS_GTIN"] == "error"
    assert by_sku_code["SKU-P", "NUMERIC_MANUFACTURER"] == "warning"
    assert by_sku_code["SKU-C", "TITLE_EXCEEDS_MODULAR_LIMIT"] == "error"
    assert by_sku_code["SKU-C", "FBA_WITH_QUANTITY"] == "error"
    assert by_sku_code["SKU-C", "INCOMPLETE_ITEM_WEIGHT"] == "error"


def test_build_catalog_review_hierarchy_gaps_exclusions_and_edge_cases(tmp_path: Path) -> None:
    # Asymmetric multi-market catalog covering:
    # - excluded apparel_size# still displayed with is_excluded=True + size conflict surfaced
    # - canonical size ordering (XXS < M < XL)
    # - brand-only title caught even without a template (excluded from titles_ok_count)
    # - orphan child (missing parent SKU) + child with empty parent_sku
    # - duplicate parent SKU preserved instead of clobbered
    # - cross-market coverage gap (weave_type filled 100% in FR, 0% in NL)
    # - parent-only market (DE) safe against sellable == 0 ZeroDivisionError
    cat = Catalog(
        name="Review Demo",
        items=[
            ProductItem(
                sku="PARENT-1",
                product_type="UNDERPANTS",
                shared={
                    "parentage_level#1.value": "parent",
                    "variation_theme#1.name": "SIZE/COLOR",
                    "brand#1.value": "Acme",
                },
                marketplaces={
                    "FR": {"item_name#1.value": "Acme Cotton Briefs"},
                    "NL": {"item_name#1.value": "Acme"},  # brand-only error without template!
                    "DE": {"item_name#1.value": "Acme Baumwolle Slip"},
                },
            ),
            # Duplicate parent row in FR to prove preservation
            ProductItem(
                sku="PARENT-1",
                product_type="UNDERPANTS",
                shared={
                    "parentage_level#1.value": "parent",
                    "brand#1.value": "Acme",
                },
                marketplaces={"FR": {"item_name#1.value": "Acme Cotton Briefs Copy"}},
            ),
            ProductItem(
                sku="CHILD-XL",
                product_type="UNDERPANTS",
                shared={
                    "parentage_level#1.value": "child",
                    "child_parent_sku_relationship#1.parent_sku": "PARENT-1",
                    "brand#1.value": "Acme",
                    "color#1.value": "Black",
                    "size#1.value": "XL",
                    "apparel_size#1.size": "x_l",  # canonical equivalent of XL -> no conflict!
                },
                marketplaces={
                    "FR": {
                        "item_name#1.value": "Acme Cotton Briefs Black XL",
                        "weave_type#1.value": "Jersey",
                        "bullet_point#1.value": "Soft cotton",
                        "compliance_media[content_type=user_manual]#1.source_location": (
                            "https://cdn.example.com/fr.pdf"
                        ),
                    },
                    "NL": {
                        "item_name#1.value": "Acme Katoen Slip Zwart XL",
                        "size#1.value": "L",  # disagrees with excluded apparel_size#1.size="x_l"
                    },
                },
            ),
            ProductItem(
                sku="CHILD-XXS",
                product_type="UNDERPANTS",
                shared={
                    "parentage_level#1.value": "child",
                    "child_parent_sku_relationship#1.parent_sku": "PARENT-1",
                    "brand#1.value": "Acme",
                    "color#1.value": "Black",
                    "apparel_size#1.size": "XXS",
                },
                marketplaces={
                    "FR": {
                        "item_name#1.value": "Acme Cotton Briefs Black XXS",
                        "weave_type#1.value": "Jersey",
                    },
                    "NL": {"item_name#1.value": "Acme Katoen Slip Zwart XXS"},
                },
            ),
            # Orphan child referencing absent parent + child with empty parent_sku
            ProductItem(
                sku="ORPHAN-1",
                product_type="UNDERPANTS",
                shared={
                    "parentage_level#1.value": "child",
                    "child_parent_sku_relationship#1.parent_sku": "GHOST-PARENT",
                    "brand#1.value": "Acme",
                },
                marketplaces={"FR": {"item_name#1.value": "Acme Orphan Item"}},
            ),
            ProductItem(
                sku="ORPHAN-EMPTY",
                product_type="UNDERPANTS",
                shared={
                    "parentage_level#1.value": "child",
                    "brand#1.value": "Acme",
                },
                marketplaces={"FR": {"item_name#1.value": "Acme Unlinked Child"}},
            ),
        ],
    )

    # Unmatched ES report warns in unmatched_inputs instead of crashing
    es_rep = ProcessingReport(
        path=tmp_path / "es_rep.xlsm",
        country="ES",
        timestamp="",
        processed_count=1,
        succeeded_count=1,
        succeeded_with_other_errors_count=0,
        failed_count=0,
        warnings_count=0,
        sku_statuses=(),
        findings=(),
    )
    review = build_catalog_review(
        cat,
        exclude_prefixes=("apparel_size#",),
        reports=(es_rep,),
    )
    assert [m.country for m in review.markets] == ["DE", "FR", "NL"]
    assert len(review.unmatched_inputs) == 1
    assert "es_rep.xlsm" in review.unmatched_inputs[0]

    by_cc = {m.country: m for m in review.markets}
    # DE is parent-only (sellable == 0) — safe counts
    assert len(by_cc["DE"].sellable_skus) == 0
    assert by_cc["DE"].sellable_bullets_count == 0

    # NL brand-only title caught with schema=None and excluded from titles_ok_count
    nl = by_cc["NL"]
    assert nl.template_name is None
    assert nl.validation_error_count >= 1
    assert nl.titles_ok_count == 2  # only the 2 children, NOT brand-only PARENT-1
    nl_xl = next(s for s in nl.all_skus if s.sku == "CHILD-XL")
    assert nl_xl.size_display == ("L != apparel:x_l", True)

    # FR: XL == apparel:x_l (no false conflict), canonical size order (XXS before XL),
    # duplicate parent preserved WITHOUT double-counting DUPLICATE_SKU error,
    # both orphan families marked missing_parent=True
    fr = by_cc["FR"]
    assert fr.parent_count == 2  # both PARENT-1 rows preserved
    assert fr.families[0].parent is not None
    p1_errs = sum(1 for i in fr.families[0].parent.validation_issues if i.severity == "error")
    assert any(i.code == "DUPLICATE_SKU" for i in fr.families[0].parent.validation_issues)
    # Verify market error count matches validate_rows 1-to-1 (not doubled by duplicate PARENT-1)
    assert fr.validation_error_count == p1_errs + sum(
        1
        for s in fr.all_skus
        if s.sku != "PARENT-1"
        for i in s.validation_issues
        if i.severity == "error"
    )
    primary_fam = fr.families[0]
    assert [c.sku for c in primary_fam.children] == ["CHILD-XXS", "CHILD-XL"]
    assert primary_fam.children[0].size_display == ("XXS", True)
    assert primary_fam.children[1].size_display == ("XL", False)
    missing_fams = {f.parent_sku: f for f in fr.families if f.is_missing_parent}
    assert set(missing_fams) == {"GHOST-PARENT", "(missing parent_sku)"}

    # Cross-market coverage gaps detect weave_type#1.value (FR > 0%, NL 0%; DE has 0 sellable)
    gaps = {g.attribute: g for g in review.attribute_coverage_gaps}
    assert "weave_type#1.value" in gaps
    assert gaps["weave_type#1.value"].fill_by_market["FR"] == pytest.approx(50.0)
    assert gaps["weave_type#1.value"].fill_by_market["NL"] == pytest.approx(0.0)
    assert "DE" not in gaps["weave_type#1.value"].fill_by_market

    # Value-object invariants and fail-fast duplicate / UNKNOWN country checks
    with pytest.raises(ValueError, match="cannot be empty"):
        VariationFamily(parent_sku="X", parent=None, children=())
    dup_es = ProcessingReport(
        path=tmp_path / "es_dup.xlsm",
        country="ES",
        timestamp="",
        processed_count=0,
        succeeded_count=0,
        succeeded_with_other_errors_count=0,
        failed_count=0,
        warnings_count=0,
        sku_statuses=(),
        findings=(),
    )
    with pytest.raises(ValueError, match="Duplicate report"):
        build_catalog_review(cat, reports=(es_rep, dup_es))
    unk_rep = ProcessingReport(
        path=tmp_path / "unk.xlsm",
        country="UNKNOWN",
        timestamp="",
        processed_count=0,
        succeeded_count=0,
        succeeded_with_other_errors_count=0,
        failed_count=0,
        warnings_count=0,
        sku_statuses=(),
        findings=(),
    )
    with pytest.raises(ValueError, match="unknown marketplace country"):
        build_catalog_review(cat, reports=(unk_rep,))

    # Shared-only catalog falls back cleanly to "SHARED"
    shared_cat = Catalog(
        name="Shared Only",
        items=[
            ProductItem(
                sku="S1",
                product_type="UNDERPANTS",
                shared={"item_name#1.value": "Shared Item"},
            ),
        ],
    )
    shared_rev = build_catalog_review(shared_cat)
    assert [m.country for m in shared_rev.markets] == ["SHARED"]


def test_review_html_escaping_report_collapse_and_cli_end_to_end(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tpl_path = _make_feed256_template(tmp_path / "nl_tpl.xlsm")
    rep_path = _make_triage_summary_workbook(
        tmp_path / "nl_report.xlsm",
        mkt_id="A1805IZSGTT6HS",
        lang="nl_NL",
        data_rows_xml=(
            '<row r="7">'
            '<c r="A7" t="inlineStr"><is><t>SUCCES (ANDERE FOUT)</t></is></c>'
            '<c r="B7"><v>3</v></c>'
            '<c r="D7" t="inlineStr"><is><t>SKU-HTML</t></is></c>'
            '<c r="J7" t="inlineStr"><is><t>https://cdn.example.com/nl.pdf</t></is></c>'
            "</row>"
            '<row r="8">'
            '<c r="A8" t="inlineStr"><is><t>SUCCES (ANDERE FOUT)</t></is></c>'
            '<c r="B8"><v>1</v></c>'
            '<c r="D8" t="inlineStr"><is><t>SKU-UNTOUCHED</t></is></c>'
            "</row>"
            '<row r="9">'
            '<c r="A9" t="inlineStr"><is><t>SUCCES (ANDERE FOUT)</t></is></c>'
            '<c r="B9"><v>1</v></c>'
            '<c r="D9" t="inlineStr"><is><t>SKU-UNEXPLAINED</t></is></c>'
            "</row>"
            '<row r="10">'
            '<c r="A10" t="inlineStr"><is><t>FOUT</t></is></c>'
            '<c r="B10"><v>1</v></c>'
            '<c r="D10" t="inlineStr"><is><t>SKU-ONLY-IN-REPORT</t></is></c>'
            "</row>"
        ),
        summary_counts=(4, 0, 3, 1, 0),
        finding_rows=[
            ("100907", "Error", "NL", "Empty sibling", "Warranty (K7)", "SKU-HTML"),
            ("100907", "Error", "NL", "Submitted manual error", "Manual (J7)", "SKU-HTML"),
            ("90248", "Error", "NL", "Untouched size", "SizeHt (G8)", "SKU-UNTOUCHED"),
        ],
    )
    cat_path = tmp_path / "catalog.json"
    cat = Catalog(
        name="XSS </script> & Demo",
        items=[
            ProductItem(
                sku="SKU-HTML",
                product_type="SANITARY_NAPKIN",
                shared={
                    "brand#1.value": "Acme",
                    "item_name#1.value": "Acme Pads </script><img src=x onerror=alert(1)>\u2028",
                    "compliance_media[content_type=user_manual]#1.source_location": (
                        "javascript:alert(1)"
                    ),
                },
                marketplaces={"NL": {"bullet_point#1.value": "Line 1 & Line 2"}},
            ),
            ProductItem(
                sku="SKU-UNTOUCHED",
                product_type="SANITARY_NAPKIN",
                shared={},
                marketplaces={"NL": {"item_name#1.value": "Acme Clean Pads"}},
            ),
            ProductItem(
                sku="SKU-UNEXPLAINED",
                product_type="SANITARY_NAPKIN",
                shared={},
                marketplaces={"NL": {"item_name#1.value": "Acme Unexplained Pads"}},
            ),
        ],
    )
    cat.save_json(cat_path)
    out_html = tmp_path / "out" / "review.html"

    # CLI must exit 0 even when report has failed SKUs and catalog has validation issues
    rc = cli_main([
        "review",
        str(cat_path),
        "-o",
        str(out_html),
        "--template",
        str(tpl_path),
        "--report",
        str(rep_path),
    ])
    assert rc == 0
    stdout = capsys.readouterr().out
    assert "Wrote catalog review for 1 market(s)" in stdout
    assert out_html.exists()

    html_text = out_html.read_text(encoding="utf-8")
    assert '<meta name="color-scheme" content="light dark">' in html_text
    assert "<noscript>" in html_text
    assert 'type="module"' not in html_text
    # Raw </script> inside user title must be escaped in both <title> and JSON island
    assert html_text.count("</script>") == 2
    assert "\\u003c/script\\u003e" in html_text
    assert "\\u2028" in html_text

    # Verify JSON island parses cleanly and captures collapsed findings + report_only_skus
    start_tag = '<script id="review-data" type="application/json">'
    s_idx = html_text.index(start_tag) + len(start_tag)
    payload = json.loads(html_text[s_idx : html_text.index("</script>", s_idx)])
    assert len(payload["catalogs"]) == 1
    nl_m = payload["catalogs"][0]["markets"][0]
    assert nl_m["report"]["report_only_skus"] == ["SKU-ONLY-IN-REPORT"]

    by_sku = {s["sku"]: s for s in nl_m["standalones"]}
    # SKU-HTML collapsed 2x 100907 rows into 1 finding preferring cell_submitted J7
    f_100907 = [f for f in by_sku["SKU-HTML"]["rep_findings"] if f["code"] == "100907"]
    assert len(f_100907) == 1
    assert f_100907[0]["n"] == 2
    raw_msg = f_100907[0]["msg"]
    assert (payload["strings"][raw_msg] if isinstance(raw_msg, int) else raw_msg) == (
        "Submitted manual error"
    )
    assert by_sku["SKU-HTML"]["has_issue"] is True
    # SKU-UNTOUCHED has only an untouched 90248 finding -> must NOT trigger has_issue
    assert by_sku["SKU-UNTOUCHED"]["has_issue"] is False
    # SKU-UNEXPLAINED has SUCCES (ANDERE FOUT) + error_count=1 with 0 findings -> MUST trigger!
    assert by_sku["SKU-UNEXPLAINED"]["unexplained_err"] is True
    assert by_sku["SKU-UNEXPLAINED"]["has_issue"] is True

    # Direct render_review_html matches CLI output contract
    assert render_review_html(
        build_catalog_review(
            cat,
            schemas=(load_template_schema(tpl_path),),
            reports=(parse_processing_summary(rep_path),),
        )
    ).startswith("<!DOCTYPE html>")


def test_amazon_domain_parity_size_formatting_and_product_urls() -> None:
    assert set(COUNTRY_TO_AMAZON_DOMAIN) == set(MARKETPLACE_ID_TO_COUNTRY.values())

    assert format_size_label("xx_s") == "XXS"
    assert format_size_label("x_l") == "XL"
    assert format_size_label("3x_l") == "3XL"
    assert format_size_label("m") == "M"
    # Author-written XXL vs 2XL and conflict markers stay verbatim (never collapsed)
    assert format_size_label("XXL") == "XXL"
    assert format_size_label("2XL") == "2XL"
    assert format_size_label("100 ml") == "100 ml"
    assert format_size_label("L != apparel:x_l") == "L != apparel:x_l"

    assert amazon_product_url("FR", "ASIN", "B0DEMO1234") == "https://www.amazon.fr/dp/B0DEMO1234"
    assert amazon_product_url("BE", "asin", "B0DEMO1234") == "https://www.amazon.com.be/dp/B0DEMO1234"
    assert amazon_product_url("UK", "ASIN", "B0DEMO1234") == "https://www.amazon.co.uk/dp/B0DEMO1234"
    assert amazon_product_url("IE", "ASIN", "B0DEMO1234") == "https://www.amazon.ie/dp/B0DEMO1234"
    assert amazon_product_url("FR", "EAN", "1234567890123") is None
    assert amazon_product_url("FR", "ASIN", "b0demo1234") is None
    assert amazon_product_url("SHARED", "ASIN", "B0DEMO1234") is None


def test_variation_matrix_dimensions_collisions_sorting_and_severity() -> None:
    # SIZE/COLOR with case-duplicate color collision ("Noir" vs "noir" at XL) + 3-level severity
    c_xxs = ReviewSku(
        sku="C-XXS",
        attributes={
            "parentage_level#1.value": "child",
            "color#1.value": "Noir",
            "apparel_size#1.size": "xx_s",
            "amzn1.volt.ca.product_id_type": "ASIN",
            "amzn1.volt.ca.product_id_value": "B0DEMO0001",
        },
    )
    c_xl_1 = ReviewSku(
        sku="C-XL-1",
        attributes={"parentage_level#1.value": "child", "color#1.value": "Noir"},
        excluded_attributes={"apparel_size#1.size": "x_l"},
        upload_outcome="failed",
    )
    c_xl_2 = ReviewSku(
        sku="C-XL-2",
        attributes={"parentage_level#1.value": "child", "color#1.value": " noir "},
        excluded_attributes={"apparel_size#1.size": "x_l"},
    )
    c_3xl = ReviewSku(
        sku="C-3XL",
        attributes={
            "parentage_level#1.value": "child",
            "color#1.value": "Noir",
            "apparel_size#1.size": "3x_l",
        },
        validation_issues=(
            ValidationIssue("warning", "UNMAPPED_ATTRIBUTE", "C-3XL", "x#1.value", "warn"),
        ),
    )
    parent = ReviewSku(
        sku="P-1",
        attributes={
            "parentage_level#1.value": "parent",
            "variation_theme#1.name": "SIZE/COLOR",
            "item_name#1.value": "Acme Briefs",
        },
    )
    fam = VariationFamily(parent_sku="P-1", parent=parent, children=(c_xxs, c_xl_1, c_xl_2, c_3xl))
    assert c_xxs.status_severity == "ok"
    assert c_3xl.status_severity == "warning"
    assert c_xl_1.status_severity == "error"
    assert fam.variation_summary == "1 color · 3 sizes (XXS\u20133XL)"

    mx = fam.variation_matrix
    assert mx is not None
    assert mx.color_labels == ("Noir",)
    assert mx.size_columns == ("XXS", "XL", "3XL")
    # XL slot collides both Noir and " noir " children -> (1, 2)
    assert mx.cells == (((0,), (1, 2), (3,)),)

    # SIZE-only without colors uses "All" row and natural non-apparel sort (Taille 2 < Taille 10)
    s_fam = VariationFamily(
        parent_sku="P-SIZE",
        parent=ReviewSku(
            sku="P-SIZE",
            attributes={"parentage_level#1.value": "parent", "variation_theme#1.name": "SIZE"},
        ),
        children=(
            ReviewSku(sku="S-10", attributes={"size#1.value": "Taille 10"}),
            ReviewSku(sku="S-2A", attributes={"size#1.value": "Taille 2"}),
            ReviewSku(sku="S-2B", attributes={"size#1.value": "taille  2"}),
        ),
    )
    s_mx = s_fam.variation_matrix
    assert s_mx is not None
    assert s_mx.color_labels == ("All",)
    assert s_mx.size_columns == ("Taille 2", "Taille 10")
    assert s_mx.cells == (((1, 2), (0,)),)
    assert s_fam.variation_summary == "2 sizes (Taille 2, Taille 10)"

    # COLOR-only without sizes uses "Status" column (not "(no size)")
    c_fam = VariationFamily(
        parent_sku="P-COL",
        parent=ReviewSku(
            sku="P-COL",
            attributes={"parentage_level#1.value": "parent", "variation_theme#1.name": "COLOR"},
        ),
        children=(ReviewSku(sku="C-RED", attributes={"color#1.value": "Red"}),),
    )
    c_mx = c_fam.variation_matrix
    assert c_mx is not None
    assert c_mx.color_labels == ("Red",)
    assert c_mx.size_columns == ("Status",)

    # 0-child family returns None matrix
    empty_fam = VariationFamily(parent_sku="P-1", parent=parent, children=())
    assert empty_fam.variation_matrix is None
    assert not empty_fam.variation_summary


def test_variation_matrix_html_payload() -> None:
    cat = Catalog(
        name="Matrix HTML",
        items=[
            ProductItem(
                sku="P-1",
                product_type="UNDERPANTS",
                shared={
                    "parentage_level#1.value": "parent",
                    "variation_theme#1.name": "SIZE/COLOR",
                },
                marketplaces={"FR": {"item_name#1.value": "Acme Cotton Briefs"}},
            ),
            ProductItem(
                sku="C-1",
                product_type="UNDERPANTS",
                shared={
                    "parentage_level#1.value": "child",
                    "child_parent_sku_relationship#1.parent_sku": "P-1",
                    "variation_theme#1.name": "SIZE/COLOR",
                    "color#1.value": "Black",
                    "apparel_size#1.size": "x_l",
                },
                marketplaces={
                    "FR": {
                        "item_name#1.value": "Acme Cotton Briefs Black XL",
                        "amzn1.volt.ca.product_id_type": "ASIN",
                        "amzn1.volt.ca.product_id_value": "B0DEMO9999",
                    },
                },
            ),
        ],
    )
    html_out = render_review_html(build_catalog_review(cat, exclude_prefixes=("apparel_size#",)))
    start_tag = '<script id="review-data" type="application/json">'
    s_idx = html_out.index(start_tag) + len(start_tag)
    payload = json.loads(html_out[s_idx : html_out.index("</script>", s_idx)])
    fam_json = payload["catalogs"][0]["markets"][0]["families"][0]
    assert fam_json["summary"] == "1 color · 1 size (XL)"
    assert fam_json["matrix"] == {"cols": ["XL"], "rows": [{"label": "Black", "cells": [[0]]}]}
    assert fam_json["children"][0]["product_url"] == "https://www.amazon.fr/dp/B0DEMO9999"
    assert fam_json["children"][0]["size"] == "XL"
    assert fam_json["children"][0]["severity"] == "ok"


def _setup_board_fixture(tmp_path: Path) -> tuple[Path, str]:
    tpl_dir = tmp_path / "templates"
    tpl_dir.mkdir()
    tpl_nl = _make_feed256_template(tpl_dir / "NL_blank.xlsm")
    # Excel lock file matching the glob must be ignored (must not crash with BadZipFile!)
    (tpl_dir / "~$NL_blank.xlsm").write_text("not a zip", encoding="utf-8")

    rep_dir = tmp_path / "reports"
    rep_dir.mkdir()
    rep_old = _make_triage_summary_workbook(
        rep_dir / "NL_rep_r1.xlsm",
        mkt_id="A1805IZSGTT6HS",
        lang="nl_NL",
        data_rows_xml=(
            '<row r="7"><c r="A7" t="inlineStr"><is><t>FOUT</t></is></c>'
            '<c r="B7"><v>1</v></c><c r="D7" t="inlineStr"><is><t>SKU-A1</t></is></c></row>'
        ),
        summary_counts=(1, 0, 0, 1, 0),
        finding_rows=[("8541", "Error", "NL", "Old failure", "Errors (B7)", "SKU-A1")],
    )
    rep_new = _make_triage_summary_workbook(
        rep_dir / "NL_rep_r2.xlsm",
        mkt_id="A1805IZSGTT6HS",
        lang="nl_NL",
        data_rows_xml=(
            '<row r="7"><c r="A7" t="inlineStr"><is><t>SUCCES</t></is></c>'
            '<c r="B7"><v>0</v></c><c r="D7" t="inlineStr"><is><t>SKU-A1</t></is></c></row>'
        ),
        summary_counts=(1, 1, 0, 0, 0),
        finding_rows=[],
    )
    os.utime(rep_old, (1_700_000_000, 1_700_000_000))
    os.utime(rep_new, (1_700_001_000, 1_700_001_000))

    long_bullet = "Repeated long marketing bullet shared across every SKU in the catalog."
    Catalog(
        name="Line A",
        items=[
            ProductItem(
                sku="SKU-A1",
                product_type="SANITARY_NAPKIN",
                shared={"bullet_point#1.value": long_bullet},
                marketplaces={"NL": {"item_name#1.value": "Acme Pads Alpha"}},
            ),
            ProductItem(
                sku="SKU-A2",
                product_type="SANITARY_NAPKIN",
                shared={"bullet_point#1.value": long_bullet},
                marketplaces={"NL": {"item_name#1.value": "Acme Pads Beta"}},
            ),
        ],
    ).save_json(tmp_path / "line_a.json")
    Catalog(
        name="Line B",
        items=[
            ProductItem(
                sku="SKU-B1",
                product_type="SANITARY_NAPKIN",
                shared={"bullet_point#1.value": long_bullet},
                marketplaces={
                    "FR": {"item_name#1.value": "Acme Cup FR"},
                    "NL": {"item_name#1.value": "Acme Cup NL"},
                },
            ),
        ],
    ).save_json(tmp_path / "line_b.json")

    manifest_path = tmp_path / "brand_board.json"
    manifest_path.write_text(
        json.dumps({
            "schema_version": 1,
            "name": "Acme EU Brand Board",
            "catalogs": [
                {
                    "label": "Line Alpha",
                    "catalog": "line_a.json",
                    "templates": [str(tpl_dir / "*_blank.xlsm")],
                    "reports": ["reports/NL_rep_*.xlsm"],
                    "report_selection": "latest_per_country",
                },
                {
                    "label": "Line Beta",
                    "catalog": "line_b.json",
                    "templates": [str(tpl_nl)],
                    "reports": ["reports/nonexistent_*.xlsm"],
                },
            ],
        }),
        encoding="utf-8",
    )
    return manifest_path, long_bullet


def test_board_manifest_globbing_latest_reports_interning_and_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest_path, long_bullet = _setup_board_fixture(tmp_path)
    built = build_board_from_manifest(manifest_path)
    assert built.board.all_countries == ("FR", "NL")
    assert built.board.total_sku_market_rows == 4
    assert built.report_counts == {"Line Alpha": 1, "Line Beta": 0}
    alpha_nl = built.board.catalogs[0].markets[0]
    assert alpha_nl.report is not None
    assert alpha_nl.report.path.name == "NL_rep_r2.xlsm"
    assert alpha_nl.report.failed_count == 0

    out_html = tmp_path / "board.html"
    assert cli_main(["board", str(manifest_path), "-o", str(out_html)]) == 0
    stdout = capsys.readouterr().out
    assert "Wrote catalog board (2 product line(s), 2 market(s), 4 SKU-market rows)" in stdout

    html_text = out_html.read_text(encoding="utf-8")
    assert html_text.count("</script>") == 2
    start_tag = '<script id="review-data" type="application/json">'
    s_idx = html_text.index(start_tag) + len(start_tag)
    payload = json.loads(html_text[s_idx : html_text.index("</script>", s_idx)])
    assert long_bullet in payload["strings"]
    a1 = payload["catalogs"][0]["markets"][0]["standalones"][0]
    assert a1["bullets"] == [payload["strings"].index(long_bullet)]
    assert render_board_html(built.board).startswith("<!DOCTYPE html>")


def test_board_manifest_validation_errors_and_overlap_warning(tmp_path: Path) -> None:
    manifest_path, _ = _setup_board_fixture(tmp_path)
    built = build_board_from_manifest(manifest_path)

    with pytest.raises(ValueError, match="Duplicate catalog_name"):
        BoardReview(board_name="Dup", catalogs=(built.board.catalogs[0], built.board.catalogs[0]))

    bad_ver = tmp_path / "bad_ver.json"
    bad_ver.write_text('{"schema_version": 2, "catalogs": []}', encoding="utf-8")
    with pytest.raises(ValueError, match="schema_version"):
        load_board_manifest(bad_ver)

    bad_tpl = tmp_path / "bad_tpl.json"
    bad_tpl.write_text(
        json.dumps({
            "schema_version": 1,
            "name": "Bad Tpl",
            "catalogs": [
                {"label": "A", "catalog": "line_a.json", "templates": ["templates/none_*.xlsm"]}
            ],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="matched 0 files"):
        build_board_from_manifest(bad_tpl)

    dup_rep = tmp_path / "dup_rep.json"
    dup_rep.write_text(
        json.dumps({
            "schema_version": 1,
            "name": "Overlap",
            "catalogs": [
                {"label": "A", "catalog": "line_a.json", "reports": ["reports/NL_rep_r2.xlsm"]},
                {"label": "B", "catalog": "line_b.json", "reports": ["reports/NL_rep_r2.xlsm"]},
            ],
        }),
        encoding="utf-8",
    )
    dup_res = build_board_from_manifest(dup_rep)
    assert any("matched by multiple catalogs" in w for w in dup_res.warnings)

    # Explicit non-glob missing report path must fail fast (only globs allow 0 report matches)
    missing_rep = tmp_path / "missing_rep.json"
    missing_rep.write_text(
        json.dumps({
            "schema_version": 1,
            "name": "Missing Rep",
            "catalogs": [
                {"label": "A", "catalog": "line_a.json", "reports": ["reports/does_not_exist.xlsm"]}
            ],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="report file not found"):
        build_board_from_manifest(missing_rep)

    # Manifest inside a directory containing glob brackets (e.g. "client [2026]") expands cleanly
    bracket_dir = tmp_path / "client [2026]"
    bracket_dir.mkdir()
    b_manifest, _ = _setup_board_fixture(bracket_dir)
    # Replace absolute template glob with relative glob so base_dir brackets are exercised
    b_data = json.loads(b_manifest.read_text(encoding="utf-8"))
    b_data["catalogs"][0]["templates"] = ["templates/*_blank.xlsm"]
    b_manifest.write_text(json.dumps(b_data), encoding="utf-8")
    b_res = build_board_from_manifest(b_manifest)
    assert b_res.report_counts == {"Line Alpha": 1, "Line Beta": 0}
