"""Tests for Live Seller Central CLR & All Listings snapshot parsing, diffing, board, and HTML."""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.parse
import zipfile
from typing import TYPE_CHECKING, Any

import pytest
from amazon_catalog.board import build_board_from_manifest, load_board_manifest
from amazon_catalog.catalog import Catalog, ProductItem
from amazon_catalog.cli import main as cli_main
from amazon_catalog.live import (
    merge_live_snapshots,
    parse_all_listings_report,
    parse_clr,
)
from amazon_catalog.review import (
    LiveFieldDiff,
    SkuLiveOverlay,
    build_catalog_review,
)
from amazon_catalog.review_html import render_board_html, render_review_html

if TYPE_CHECKING:
    from pathlib import Path

_WB_CT = "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
_WS_CT = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
_REL_CT = "application/vnd.openxmlformats-package.relationships+xml"
_WS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/content-types">'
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
    '<sheets><sheet name="Template" sheetId="1" r:id="rId1"/></sheets>'
    "</workbook>"
)
_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    f'<Relationship Id="rId1" Type="{_WS_REL}" Target="worksheets/sheet1.xml"/>'
    "</Relationships>"
)


def _xml_esc(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _col_letter(idx: int) -> str:
    out = ""
    n = idx
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _make_clr_workbook(
    path: Path,
    *,
    marketplace_id: str = "A13V1IB3VIYZZH",
    language_tag: str = "fr_FR",
    rows: list[dict[str, str]] | None = None,
    include_listing_status: bool = True,
    include_submission_status: bool = False,
    aliases: list[dict[str, object]] | None = None,
    extra_cols: list[tuple[str, str]] | None = None,
) -> Path:
    """Build a minimal synthetic feedType=256 Category Listings Report .xlsm."""
    mkt = f"marketplace_id={marketplace_id}"
    lang = f"language_tag={language_tag}"
    params: dict[str, str] = {
        "feedType": "256",
        "timestamp": "2026-12-21T10:00:00Z",
        "primaryMarketplaceId": f"amzn1.mp.o.{marketplace_id}",
        "contentLanguageTag": language_tag,
        "labelRow": "4",
        "attributeRow": "5",
        "dataRow": "7",
    }
    if aliases is not None:
        raw_aliases = json.dumps(aliases, ensure_ascii=False).encode("utf-8")
        params["attributeSettings"] = base64.b64encode(raw_aliases).decode("ascii")
    row1_a = "settings=" + urllib.parse.urlencode(params)

    cols: list[tuple[str, str]] = []
    if include_listing_status:
        cols.append(("Listing Status", "::listing_status"))
    if include_submission_status:
        cols.append(("Status", "::submission_status"))
    cols.extend([
        ("SKU", "contribution_sku#1.value"),
        ("Product Type", "product_type#1.value"),
        ("Parentage", f"parentage_level[{mkt}]#1.value"),
        ("Parent SKU", f"child_parent_sku_relationship[{mkt}]#1.parent_sku"),
        ("ID Type", "amzn1.volt.ca.product_id_type"),
        ("ID Value", "amzn1.volt.ca.product_id_value"),
    ])
    if extra_cols is not None:
        cols.extend(extra_cols)
    cols.extend([
        ("Title", f"item_name[{lang}][{mkt}]#1.value"),
        ("Color", f"color[{lang}][{mkt}]#1.value"),
    ])

    def _xml_row(rnum: int, vals: list[str]) -> str:
        cells = []
        for idx, val in enumerate(vals, start=1):
            if val:
                ref = f"{_col_letter(idx)}{rnum}"
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{_xml_esc(val)}</t></is></c>')
        return f'<row r="{rnum}">' + "".join(cells) + "</row>"

    sheet_rows = [
        _xml_row(1, [row1_a]),
        _xml_row(4, [lbl for lbl, _ in cols]),
        _xml_row(5, [attr for _, attr in cols]),
    ]
    for offset, rec in enumerate(rows or [], start=7):
        sheet_rows.append(_xml_row(offset, [rec.get(attr, rec.get(lbl, "")) for lbl, attr in cols]))

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>" + "".join(sheet_rows) + "</sheetData></worksheet>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("xl/workbook.xml", _WORKBOOK_XML)
        zf.writestr("xl/_rels/workbook.xml.rels", _RELS_XML)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return path


def _extract_embedded_json(html_text: str) -> dict[str, Any]:
    m = re.search(
        r'<script id="review-data" type="application/json">(.*?)</script>',
        html_text,
        re.DOTALL,
    )
    assert m is not None
    parsed = json.loads(m.group(1))
    assert isinstance(parsed, dict)
    return parsed


def test_parse_clr_multilingual_aliases_be_language_and_guardrails(tmp_path: Path) -> None:
    # BE workbook where nl_BE title appears BEFORE fr_BE title, while languageTag=fr_BE.
    clr_path = _make_clr_workbook(
        tmp_path / "BE_CLR.xlsm",
        marketplace_id="AMEN7PMS3EDWL",
        language_tag="fr_BE",
        extra_cols=[
            ("Title NL", "item_name[language_tag=nl_BE][marketplace_id=AMEN7PMS3EDWL]#1.value"),
        ],
        aliases=[
            {
                "attribute": "parentage_level[marketplace_id=AMEN7PMS3EDWL]#1.value",
                "aliases": {"Ouder": "parent", "Kind": "child"},
            },
            {"attribute": "amzn1.volt.ca.product_id_type", "aliases": {"ASIN-code": "ASIN"}},
        ],
        rows=[
            {
                "Listing Status": "Actif",
                "SKU": "You must delete this line before uploading",
                "Product Type": "SWIMWEAR",
            },
            {
                "Listing Status": "Actif",
                "SKU": "FAM-P",
                "Product Type": "SWIMWEAR",
                "Parentage": "  ouder ",  # case/whitespace variant
                "ID Type": "asin-code",
                "ID Value": "b00test001",
                "Title NL": "Dutch Title Wrong Lang",
                "Title": "French BE Parent Title",
            },
            {
                "Listing Status": "Actif",
                "SKU": "FAM-C1",
                "Product Type": "SWIMWEAR",
                "Parentage": "Enfant",  # localized fallback not in aliases
                "Parent SKU": "FAM-P",
                "ID Type": "EAN",
                "ID Value": "1234567890123",
                "Title NL": "Dutch Child",
                "Title": "French BE Child",
                "Color": "Bleu",
            },
            {
                "Listing Status": "Actif",
                "SKU": "FAM-ORPHAN",
                "Product Type": "SWIMWEAR",
                "Parentage": "",  # blank parentage but still attached via parent_sku
                "Parent SKU": "FAM-P",
            },
        ],
    )
    snap = parse_clr(clr_path)
    assert snap.country == "BE"
    assert set(snap.skus) == {"FAM-P", "FAM-C1", "FAM-ORPHAN"}
    assert snap.skus["FAM-P"].parentage_level == "parent"
    assert snap.skus["FAM-P"].asin == "B00TEST001"
    assert snap.skus["FAM-P"].title == "French BE Parent Title"
    assert snap.skus["FAM-C1"].parentage_level == "child"
    assert not snap.skus["FAM-C1"].asin  # EAN must not populate clr_asin
    assert snap.build_children_by_parent() == {"FAM-P": ("FAM-C1", "FAM-ORPHAN")}

    # Reject blank template (no ::listing_status)
    blank = _make_clr_workbook(tmp_path / "blank.xlsm", include_listing_status=False)
    with pytest.raises(ValueError, match="::listing_status"):
        parse_clr(blank)

    # Reject Processing Summary (contains ::submission_status)
    summary = _make_clr_workbook(tmp_path / "sum.xlsm", include_submission_status=True)
    with pytest.raises(ValueError, match="::submission_status"):
        parse_clr(summary)

    # Reject duplicate SKU
    dup = _make_clr_workbook(
        tmp_path / "dup.xlsm",
        rows=[{"SKU": "DUP-1", "Product Type": "SHIRT"}, {"SKU": "DUP-1", "Product Type": "SHIRT"}],
    )
    with pytest.raises(ValueError, match="Duplicate SKU"):
        parse_clr(dup)


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "cp1252"])
def test_parse_all_listings_encodings_quotes_localized_headers(
    tmp_path: Path, encoding: str
) -> None:
    tsv = (
        "sku-vendeur\tasin1\titem-name\tid-produit\ttype-id-produit\tstatut\n"
        'SKU-P\tB00PAR0001\t24" Unbalanced Quote Title café\tB00PAR0001\t1\tIncomplete\n'
        "SKU-C1\t\tFallback via prod-id\tB00CHD0002\t1\tActive\n"
        "SKU-C2\t\tDraft without ASIN\t1234567890123\t4\tInactive\n"
        "SKU-SHORT\tB00SHRT003\n"
    )
    p = tmp_path / f"al_{encoding}.txt"
    p.write_bytes(tsv.encode(encoding))

    snap = parse_all_listings_report(p, country="fr")
    assert snap.country == "FR"
    assert set(snap.skus) == {"SKU-P", "SKU-C1", "SKU-C2", "SKU-SHORT"}
    assert snap.skus["SKU-P"].asin == "B00PAR0001"
    assert snap.skus["SKU-P"].all_listings_status == "Incomplete"
    assert snap.skus["SKU-C1"].asin == "B00CHD0002"
    assert snap.skus["SKU-C2"].in_all_listings is True
    assert not snap.skus["SKU-C2"].asin
    assert snap.skus["SKU-SHORT"].asin == "B00SHRT003"


def test_parse_all_listings_rejects_bad_inputs_and_merge_invariants(tmp_path: Path) -> None:
    dup_tsv = tmp_path / "dup.txt"
    dup_tsv.write_text("seller-sku\tasin1\nS1\tB000000001\nS1\tB000000002\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate SKU"):
        parse_all_listings_report(dup_tsv, country="FR")

    bad_hdr = tmp_path / "bad.txt"
    bad_hdr.write_text("foo\tbar\n1\t2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing required"):
        parse_all_listings_report(bad_hdr, country="FR")

    with pytest.raises(ValueError, match="at least one non-None"):
        merge_live_snapshots(None, None)

    clr_fr = parse_clr(_make_clr_workbook(tmp_path / "fr.xlsm", rows=[{"SKU": "A"}]))
    clr_nl = parse_clr(
        _make_clr_workbook(
            tmp_path / "nl.xlsm",
            marketplace_id="A1805IZSGTT6HS",
            language_tag="nl_NL",
            rows=[{"SKU": "A"}],
        )
    )
    with pytest.raises(ValueError, match="different marketplaces"):
        merge_live_snapshots(clr_fr, clr_nl)
    with pytest.raises(ValueError, match="two Category Listings"):
        merge_live_snapshots(clr_fr, clr_fr)

    # SkuLiveOverlay invariant guards
    with pytest.raises(ValueError, match="in_clr=True"):
        SkuLiveOverlay(in_clr=False, in_all_listings=True, listing_status="Active")
    with pytest.raises(ValueError, match="Missing-live"):
        SkuLiveOverlay(in_clr=False, in_all_listings=False, live_asin="B000000001")
    with pytest.raises(ValueError, match="CLR-sourced diffs"):
        SkuLiveOverlay(
            in_clr=False,
            in_all_listings=True,
            diffs=(LiveFieldDiff("color", "Red", "Blue"),),
        )


def test_review_live_overlay_partial_vs_full_excludes_and_extra_children(tmp_path: Path) -> None:
    cat = Catalog(
        name="Test Line",
        items=[
            ProductItem(
                sku="P1",
                product_type="UNDERPANTS",
                shared={"parentage_level#1.value": "parent", "variation_theme#1.name": "SIZE"},
                marketplaces={"FR": {"item_name#1.value": "Parent Title"}},
            ),
            ProductItem(
                sku="C1",
                product_type="UNDERPANTS",
                shared={
                    "parentage_level#1.value": "child",
                    "child_parent_sku_relationship#1.parent_sku": "P1",
                    "size#1.value": "M",
                },
                marketplaces={
                    "FR": {
                        "item_name#1.value": "New Child Title",
                        "color#1.value": "Red",
                        "amzn1.volt.ca.product_id_type": "ASIN",
                        "amzn1.volt.ca.product_id_value": "B00CAT0001",
                    },
                },
            ),
            ProductItem(
                sku="C2-MISSING",
                product_type="UNDERPANTS",
                shared={
                    "parentage_level#1.value": "child",
                    "child_parent_sku_relationship#1.parent_sku": "P1",
                    "size#1.value": "L",
                },
                marketplaces={"FR": {"item_name#1.value": "Missing Live Child"}},
            ),
            ProductItem(
                sku="STAND-1",
                product_type="UNDERPANTS",
                shared={},
                marketplaces={"FR": {"item_name#1.value": ""}},  # blank under partial_update
            ),
        ],
    )
    clr = parse_clr(
        _make_clr_workbook(
            tmp_path / "FR_CLR.xlsm",
            rows=[
                {
                    "Listing Status": "Actif",
                    "SKU": "P1",
                    "Product Type": "SWIMWEAR",  # product_type mismatch!
                    "Parentage": "parent",
                    "Title": "Parent  Title",  # whitespace-only diff -> should NOT diff
                    "Color": "NoiseOnParent",  # parent empty catalog color -> should NOT diff
                },
                {
                    "Listing Status": "Actif",
                    "SKU": "C1",
                    "Product Type": "UNDERPANTS",
                    "Parentage": "child",
                    "Parent SKU": "",  # detached live -> parent_sku mismatch!
                    "Title": "Old Child Title",
                    "Color": "Green",  # will be excluded via exclude_prefixes=('color#',)
                },
                {
                    "Listing Status": "Actif",
                    "SKU": "EXTRA-LIVE-KID",
                    "Product Type": "UNDERPANTS",
                    "Parentage": "child",
                    "Parent SKU": "P1",
                },
                {
                    "Listing Status": "Actif",
                    "SKU": "STAND-1",
                    "Product Type": "UNDERPANTS",
                    "Parentage": "",
                    "Title": "Existing Live Standalone Title",
                },
            ],
        )
    )
    al_path = tmp_path / "FR_AL.txt"
    al_path.write_text(
        "seller-sku\tasin1\tstatus\n"
        "P1\tB00LIVEP01\tIncomplete\n"
        "C1\tB00LIVE001\tActive\n"  # differs from catalog B00CAT0001 -> ASIN mismatch!
        "STAND-1\tB00LIVEST1\tActive\n",
        encoding="utf-8",
    )
    al = parse_all_listings_report(al_path, country="FR")
    merged = merge_live_snapshots(clr, al)

    rev_partial = build_catalog_review(
        cat,
        record_action="partial_update",
        exclude_prefixes=("color#",),
        live_snapshots=(merged,),
    )
    m = rev_partial.markets[0]
    lv = m.live_summary
    assert lv is not None
    assert lv.clr_source == "FR_CLR.xlsm"
    assert lv.all_listings_source == "FR_AL.txt"
    assert lv.matched_count == 3
    assert lv.missing_count == 1
    assert lv.new_count == 0
    assert lv.product_type_diff_count == 1
    assert lv.parent_diff_count == 1
    assert lv.asin_diff_count == 1
    assert lv.copy_diff_count == 1  # C1 title only (color excluded, STAND-1 blank omitted)
    assert lv.extra_children_count == 1
    # Hazard SKUs: P1 (pt), C1 (parent_sku + asin -> counted once), C2-MISSING (partial_update) = 3
    # Plus 1 extra live child = 4 total hazards!
    assert lv.hazard_count == 4
    assert m.families[0].extra_live_children == ("EXTRA-LIVE-KID",)

    by_sku = {s.sku: s for s in m.all_skus}
    assert by_sku["P1"].live is not None
    assert by_sku["P1"].live.live_asin == "B00LIVEP01"
    assert [d.field for d in by_sku["P1"].live.diffs] == ["product_type"]
    assert by_sku["C1"].live is not None
    assert [d.field for d in by_sku["C1"].live.diffs] == ["parent_sku", "title", "asin"]
    assert by_sku["STAND-1"].live is not None
    assert by_sku["STAND-1"].live.diffs == ()

    # Under full_update, C2-MISSING is an expected new listing (not a hazard)
    rev_full = build_catalog_review(
        cat,
        record_action="full_update",
        exclude_prefixes=("color#",),
        live_snapshots=(merged,),
    )
    lv_full = rev_full.markets[0].live_summary
    assert lv_full is not None
    assert lv_full.new_count == 1
    assert lv_full.hazard_count == 3  # P1 + C1 + EXTRA-LIVE-KID (C2-MISSING is NOT a hazard)

    # Render HTML and verify live ASIN link, diff interning, and XSS safety
    html_out = render_review_html(rev_partial)
    data = _extract_embedded_json(html_out)
    mkt_payload = data["catalogs"][0]["markets"][0]
    assert mkt_payload["live"]["hazards"] == 4
    fam_payload = mkt_payload["families"][0]
    assert fam_payload["parent"]["live"]["url"] == "https://www.amazon.fr/dp/B00LIVEP01"
    assert fam_payload["extra_live_children"] == ["EXTRA-LIVE-KID"]


def test_board_manifest_live_fanout_selection_and_cli(tmp_path: Path) -> None:
    cat_fr_nl = tmp_path / "cat_fr_nl.json"
    Catalog(
        name="Multi",
        items=[
            ProductItem(
                sku="S-MULTI",
                product_type="SHIRT",
                marketplaces={
                    "FR": {"item_name#1.value": "FR Shirt"},
                    "NL": {"item_name#1.value": "NL Shirt"},
                },
            ),
        ],
    ).save_json(cat_fr_nl)

    cat_fr_only = tmp_path / "cat_fr_only.json"
    Catalog(
        name="FR Only",
        items=[
            ProductItem(
                sku="S-FR",
                product_type="SHIRT",
                marketplaces={"FR": {"item_name#1.value": "FR Only Shirt"}},
            ),
        ],
    ).save_json(cat_fr_only)

    clr_fr_old = _make_clr_workbook(
        tmp_path / "FR_CLR_2026-01-01.xlsm",
        rows=[{"SKU": "S-MULTI", "Product Type": "SHIRT", "Title": "Old Title"}],
    )
    clr_fr_new = _make_clr_workbook(
        tmp_path / "FR_CLR_2026-02-01.xlsm",
        rows=[
            {"SKU": "S-MULTI", "Product Type": "SHIRT", "Title": "FR Shirt"},
            {"SKU": "S-FR", "Product Type": "SHIRT", "Title": "FR Only Shirt"},
        ],
    )
    os.utime(clr_fr_old, (1_700_000_000, 1_700_000_000))
    os.utime(clr_fr_new, (1_800_000_000, 1_800_000_000))

    al_de = tmp_path / "DE_AL.txt"
    al_de.write_text("seller-sku\tasin1\nS-NONE\tB00UNUSED1\n", encoding="utf-8")

    # Strict mode rejects 2 matching FR CLR files
    strict_manifest = tmp_path / "strict_board.json"
    strict_manifest.write_text(
        json.dumps({
            "schema_version": 1,
            "name": "Strict Board",
            "live_snapshots": {"FR": {"clr": "FR_CLR_*.xlsm"}},
            "catalogs": [{"label": "Multi", "catalog": "cat_fr_nl.json"}],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="strict live_selection"):
        build_board_from_manifest(strict_manifest)

    # Country mismatch between manifest key and CLR fails loudly
    mismatch_manifest = tmp_path / "mismatch_board.json"
    mismatch_manifest.write_text(
        json.dumps({
            "schema_version": 1,
            "name": "Mismatch",
            "live_snapshots": {"NL": {"clr": "FR_CLR_2026-02-01.xlsm"}},
            "catalogs": [{"label": "Multi", "catalog": "cat_fr_nl.json"}],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="not 'NL'"):
        build_board_from_manifest(mismatch_manifest)

    # Case-colliding duplicate country key rejected
    dup_cc_manifest = tmp_path / "dup_cc.json"
    dup_cc_manifest.write_text(
        json.dumps({
            "schema_version": 1,
            "name": "Dup CC",
            "live_snapshots": {
                "fr": {"clr": "FR_CLR_2026-02-01.xlsm"},
                "FR": {"clr": "FR_CLR_2026-02-01.xlsm"},
            },
            "catalogs": [{"label": "Multi", "catalog": "cat_fr_nl.json"}],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate live_snapshots country"):
        load_board_manifest(dup_cc_manifest)

    # latest_per_country picks newer FR CLR; DE snapshot warns once at board level,
    # and FR-only catalog gets ZERO spurious per-catalog unmatched_inputs.
    board_manifest = tmp_path / "board.json"
    board_manifest.write_text(
        json.dumps({
            "schema_version": 1,
            "name": "Test Brand Board",
            "live_selection": "latest_per_country",
            "live_snapshots": {
                "FR": {"clr": "FR_CLR_*.xlsm"},
                "DE": {"all_listings": "DE_AL.txt"},
            },
            "catalogs": [
                {"label": "Multi", "catalog": "cat_fr_nl.json"},
                {"label": "FR Only", "catalog": "cat_fr_only.json"},
            ],
        }),
        encoding="utf-8",
    )
    res = build_board_from_manifest(board_manifest)
    assert res.live_countries == ("DE", "FR")
    assert all(not c.unmatched_inputs for c in res.board.catalogs)
    assert any("'DE'" in w and "0 catalogs" in w for w in res.warnings)
    lv_multi = res.board.catalogs[0].markets[0].live_summary
    assert lv_multi is not None
    assert lv_multi.clr_source == "FR_CLR_2026-02-01.xlsm"
    assert lv_multi.hazard_count == 0
    assert "Live Ground-Truth" in render_board_html(res.board)

    # CLI review with --clr + --all-listings merged cleanly, and CLI board
    rev_html = tmp_path / "out_rev.html"
    rc = cli_main([
        "review",
        str(cat_fr_only),
        "-o",
        str(rev_html),
        "--clr",
        str(clr_fr_new),
        "--all-listings",
        f"FR={al_de}",
    ])
    assert rc == 0
    assert rev_html.is_file()

    # CLI rejects invalid --all-listings syntax
    assert cli_main(["review", str(cat_fr_only), "-o", str(rev_html), "--all-listings", "bad"]) == 1

    board_html = tmp_path / "out_board.html"
    assert cli_main(["board", str(board_manifest), "-o", str(board_html)]) == 0
    assert board_html.is_file()


def test_full_update_exclude_reparent_dup_parent_and_xss_interning(tmp_path: Path) -> None:
    repeated_live_title = "</script><img src=x onerror=alert(1)> Repeated Live Title"
    cat = Catalog(
        name="Edge Cases",
        items=[
            ProductItem(
                sku="P-NEW",
                product_type="SHIRT",
                shared={"parentage_level#1.value": "parent", "variation_theme#1.name": "SIZE"},
                marketplaces={"FR": {"item_name#1.value": "Brand New Parent"}},
            ),
            ProductItem(
                sku="P-A",
                product_type="SHIRT",
                shared={"parentage_level#1.value": "parent", "variation_theme#1.name": "SIZE"},
                marketplaces={"FR": {"item_name#1.value": "Parent A"}},
            ),
            ProductItem(
                sku="P-A",  # duplicate parent overflow row
                product_type="SHIRT",
                shared={"parentage_level#1.value": "parent", "variation_theme#1.name": "SIZE"},
                marketplaces={"FR": {"item_name#1.value": "Parent A Dup"}},
            ),
            ProductItem(
                sku="P-B",
                product_type="SHIRT",
                shared={"parentage_level#1.value": "parent", "variation_theme#1.name": "SIZE"},
                marketplaces={"FR": {"item_name#1.value": "Parent B"}},
            ),
            ProductItem(
                sku="KID-MOVED",
                product_type="SHIRT",
                shared={
                    "parentage_level#1.value": "child",
                    "child_parent_sku_relationship#1.parent_sku": "P-B",  # moved from P-A -> P-B
                },
                marketplaces={"FR": {"item_name#1.value": "Moved Child"}},  # color omitted
            ),
            ProductItem(
                sku="KID-ORPHAN",
                product_type="SHIRT",
                shared={"parentage_level#1.value": "child"},  # missing parent_sku sentinel
                marketplaces={"FR": {"item_name#1.value": "Orphan Child"}},
            ),
        ],
    )
    clr = parse_clr(
        _make_clr_workbook(
            tmp_path / "FR_EDGE_CLR.xlsm",
            rows=[
                {
                    "Listing Status": "Actif",
                    "SKU": "P-A",
                    "Product Type": "SHIRT",
                    "Parentage": "parent",
                    "Title": repeated_live_title,
                },
                {
                    "Listing Status": "Actif",
                    "SKU": "P-B",
                    "Product Type": "SHIRT",
                    "Parentage": "parent",
                    "Title": repeated_live_title,
                },
                {
                    "Listing Status": "Actif",
                    "SKU": "KID-MOVED",
                    "Product Type": "SHIRT",
                    "Parentage": "child",
                    "Parent SKU": "P-A",
                    "Title": "Moved Child",
                    "Color": "LiveColorExcluded",
                },
                {
                    "Listing Status": "Actif",
                    "SKU": "TRUE-EXTRA-KID",
                    "Product Type": "SHIRT",
                    "Parentage": "child",
                    "Parent SKU": "P-A",
                },
            ],
        )
    )
    rev = build_catalog_review(
        cat,
        record_action="full_update",
        exclude_prefixes=("color#",),
        live_snapshots=(clr,),
    )
    m = rev.markets[0]
    lv = m.live_summary
    assert lv is not None
    assert lv.missing_parents == ()
    assert lv.new_count == 2
    moved = next(s for s in m.all_skus if s.sku == "KID-MOVED")
    assert moved.live is not None
    assert [d.field for d in moved.live.diffs] == ["parent_sku"]
    pa_fams = [f for f in m.families if f.parent_sku == "P-A"]
    assert pa_fams[0].extra_live_children == ("TRUE-EXTRA-KID",)
    assert pa_fams[1].extra_live_children == ()
    assert lv.extra_children_count == 1
    assert lv.hazard_count == 2

    html_out = render_review_html(rev)
    assert "</script><img" not in html_out
    assert repeated_live_title in _extract_embedded_json(html_out)["strings"]


def test_all_listings_only_snapshot_and_legacy_clr_rejection(tmp_path: Path) -> None:
    al_only_path = tmp_path / "FR_AL_ONLY.txt"
    al_only_path.write_text("seller-sku\tasin1\tstatus\nS1\tB00LIVE999\tActive\n", encoding="utf-8")
    al_snap = parse_all_listings_report(al_only_path, country="FR")
    cat_al = Catalog(
        name="AL Only",
        items=[
            ProductItem(
                sku="S1",
                product_type="SHIRT",
                marketplaces={
                    "FR": {
                        "item_name#1.value": "Shirt",
                        "amzn1.volt.ca.product_id_type": "ASIN",
                        "amzn1.volt.ca.product_id_value": "B00DIFF111",
                    },
                },
            ),
        ],
    )
    rev_al = build_catalog_review(cat_al, live_snapshots=(al_snap,))
    lv_al = rev_al.markets[0].live_summary
    assert lv_al is not None
    assert lv_al.clr_source is None
    assert lv_al.in_all_listings_only_count == 0
    assert lv_al.asin_diff_count == 1
    assert lv_al.copy_diff_count == 0
    assert "All Listings only" in render_review_html(rev_al)

    legacy_xlsx = tmp_path / "legacy.xlsx"
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1"><c r="A1" t="inlineStr"><is><t>TemplateType=fptcustom</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>SKU</t></is></c></row>'
        '<row r="3"><c r="A3" t="inlineStr"><is><t>item_sku</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    with zipfile.ZipFile(legacy_xlsx, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("xl/workbook.xml", _WORKBOOK_XML)
        zf.writestr("xl/_rels/workbook.xml.rels", _RELS_XML)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    with pytest.raises(ValueError, match="feedType=256"):
        parse_clr(legacy_xlsx)
