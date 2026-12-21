"""Tests for amazon-catalog schema parsing, import, validation, and surgical OOXML compile."""

from __future__ import annotations

import base64
import json
import urllib.parse
import zipfile
from typing import TYPE_CHECKING

import pytest
from amazon_catalog.catalog import Catalog, ProductItem
from amazon_catalog.cli import main as cli_main
from amazon_catalog.compiler import compile_to_template, diff_catalog_vs_template
from amazon_catalog.importer import import_workbook
from amazon_catalog.ooxml import read_sheet_rows
from amazon_catalog.profile import load_profile
from amazon_catalog.report import ProcessingReport, SkuSubmissionStatus, parse_processing_summary
from amazon_catalog.schema import is_strictly_required, load_template_schema
from amazon_catalog.validator import validate_rows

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

    # Verify CLI human output includes both [exempt] and [asin=B000TEST99]
    rc_txt = cli_main(["report", str(summary_path)])
    assert rc_txt == 1
    txt_out = capsys.readouterr().out
    assert "EXEMPT-SKU [exempt]" in txt_out
    assert "ERR-SKU [asin=B000TEST99]" in txt_out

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
        ("ean", "3760354999999", "error", "PARENT_HAS_GTIN"),
        ("gtin", "3760354999999", "error", "PARENT_HAS_GTIN"),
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


def test_validator_catches_as3_size_parent_size_and_incomplete_epr(tmp_path: Path) -> None:
    tpl = _make_feed256_template(tmp_path / "tpl.xlsm")
    schema = load_template_schema(tpl)
    rows: list[dict[str, ScalarValue]] = [
        {
            "contribution_sku#1.value": "PARENT-1",
            "product_type#1.value": "SANITARY_NAPKIN",
            "parentage_level#1.value": "parent",
            "variation_theme#1.name": "SIZE",
            "apparel_size#1.height_type": "regular",
        },
        {
            "contribution_sku#1.value": "CHILD-1",
            "product_type#1.value": "SANITARY_NAPKIN",
            "parentage_level#1.value": "child",
            "child_parent_sku_relationship#1.parent_sku": "PARENT-1",
            "variation_theme#1.name": "SIZE",
            "apparel_size#1.size_system": "as3",
            "apparel_size#1.body_type": "regular",
            "apparel_size#1.size": "2x_s",
            "epr_product_packaging#1.main_material": "plastic",
        },
        {
            "contribution_sku#1.value": "CHILD-OK",
            "product_type#1.value": "SANITARY_NAPKIN",
            "parentage_level#1.value": "child",
            "child_parent_sku_relationship#1.parent_sku": "PARENT-1",
            "variation_theme#1.name": "SIZE",
            "apparel_size#1.size_system": "as3",
            "apparel_size#1.size": "xx_s",
        },
    ]
    issues = validate_rows(rows, schema)
    codes_by_sku = {(i.sku, i.code) for i in issues if i.severity == "error"}
    assert ("PARENT-1", "PARENT_HAS_SIZE_FIELD") in codes_by_sku
    assert ("CHILD-1", "AS3_DISALLOWED_SIZE_SUBFIELD") in codes_by_sku
    assert ("CHILD-1", "AS3_INVALID_ALPHA_SIZE") in codes_by_sku
    assert ("CHILD-1", "INCOMPLETE_EPR_PACKAGING") in codes_by_sku
    assert not any(sku == "CHILD-OK" for sku, _ in codes_by_sku)
