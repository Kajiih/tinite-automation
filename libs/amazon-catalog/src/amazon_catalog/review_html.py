"""Offline self-contained HTML renderer for `CatalogReview` and `BoardReview` snapshots."""

from __future__ import annotations

import html
import json
from collections import Counter
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from amazon_catalog.review import BoardReview, amazon_product_url, format_size_label
from amazon_catalog.validator import MAX_BACKEND_KEYWORD_BYTES, MAX_HIGHLIGHT, MAX_TITLE_MODULAR

if TYPE_CHECKING:
    from collections.abc import Callable

    from amazon_catalog.review import CatalogReview, MarketReview, ReviewSku, VariationFamily

_JSON_SCRIPT_ESCAPES = str.maketrans({
    "<": "\\u003c",
    ">": "\\u003e",
    "&": "\\u0026",
    "\u2028": "\\u2028",
    "\u2029": "\\u2029",
})
_INTERN_MIN_LEN = 12
_INTERN_MIN_COUNT = 2


def _safe_json_for_script(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return raw.translate(_JSON_SCRIPT_ESCAPES)


def _serialize_sku(sku: ReviewSku, country: str, record_action: str) -> dict[str, Any]:
    size_text, size_excl = sku.size_display
    id_type, id_val = sku.product_id
    live_data: dict[str, Any] | None = None
    if sku.live is not None:
        lv = sku.live
        live_data = {
            "in_clr": lv.in_clr,
            "in_al": lv.in_all_listings,
            "asin": lv.live_asin,
            "url": amazon_product_url(country, "ASIN", lv.live_asin) if lv.live_asin else None,
            "status": lv.listing_status,
            "offer_status": lv.offer_status,
            "pt": lv.live_product_type,
            "missing": lv.is_missing_live,
            "hazard": lv.is_hazard(record_action),
            "is_new": lv.is_new_listing(record_action),
            "has_copy": lv.has_copy_diff,
            "diffs": [
                {"f": d.field, "live": d.live_value, "cat": d.catalog_value} for d in lv.diffs
            ],
        }
    return {
        "sku": sku.sku,
        "role": sku.role,
        "color": sku.color,
        "size": format_size_label(size_text),
        "size_excl": size_excl,
        "title": sku.title,
        "highlight": sku.highlight,
        "id_type": id_type,
        "id_val": id_val,
        "product_url": amazon_product_url(country, id_type, id_val),
        "live": live_data,
        "bullets": list(sku.bullets),
        "description": sku.description,
        "manual_url": sku.manual_url,
        "kw_bytes": sku.backend_keywords_bytes,
        "outcome": sku.upload_outcome,
        "unexplained_err": sku.has_unexplained_report_error,
        "severity": sku.status_severity,
        "has_issue": sku.has_actionable_issue,
        "val_issues": [
            {
                "sev": i.severity,
                "code": i.code,
                "attr": i.attribute,
                "msg": i.message,
            }
            for i in sku.validation_issues
        ],
        "rep_findings": [
            {
                "disp": cf.disposition,
                "code": cf.code,
                "n": cf.raw_count,
                "attr": cf.sample_attribute,
                "msg": cf.sample_message,
            }
            for cf in sku.collapsed_report_findings
        ],
        "attrs": [[k, str(v)] for k, v in sorted(sku.attributes.items())],
        "excl_attrs": [[k, str(v)] for k, v in sorted(sku.excluded_attributes.items())],
    }


def _serialize_family(fam: VariationFamily, country: str, record_action: str) -> dict[str, Any]:
    mx = fam.variation_matrix
    matrix_data: dict[str, Any] | None = None
    if mx is not None:
        matrix_data = {
            "cols": list(mx.size_columns),
            "rows": [
                {"label": lbl, "cells": [list(c) for c in row_cells]}
                for lbl, row_cells in zip(mx.color_labels, mx.cells, strict=True)
            ],
        }
    return {
        "parent_sku": fam.parent_sku,
        "missing_parent": fam.is_missing_parent,
        "theme": fam.variation_theme,
        "summary": fam.variation_summary,
        "extra_live_children": list(fam.extra_live_children),
        "matrix": matrix_data,
        "parent": (
            _serialize_sku(fam.parent, country, record_action) if fam.parent is not None else None
        ),
        "children": [_serialize_sku(c, country, record_action) for c in fam.children],
    }


def _serialize_market(m: MarketReview) -> dict[str, Any]:
    rep = m.report
    rep_data: dict[str, Any] | None = None
    if rep is not None:
        groups = rep.grouped_findings
        rep_data = {
            "file": rep.path.name,
            "processed": rep.processed_count,
            "succeeded": rep.succeeded_count,
            "other_errors": rep.succeeded_with_other_errors_count,
            "failed": rep.failed_count,
            "blocking": sum(1 for g in groups if g.disposition == "blocking"),
            "actionable": sum(1 for g in groups if g.disposition == "actionable"),
            "pending": sum(1 for g in groups if g.disposition == "pending"),
            "untouched": sum(1 for g in groups if g.disposition == "untouched"),
            "has_unexplained_summary": rep.has_unexplained_summary_errors,
            "unknown_statuses": list(rep.unknown_status_values),
            "unexplained_skus": [
                {"sku": s.sku, "status": s.status}
                for s in rep.unexplained_error_skus
            ],
            "report_only_skus": list(m.report_only_skus),
            "groups": [
                {
                    "disp": g.disposition,
                    "prov": g.provenance,
                    "code": g.code,
                    "grp": g.attribute_group or "(unmapped)",
                    "skus": list(g.skus),
                    "raw_count": g.raw_count,
                    "msg": g.sample_message,
                }
                for g in groups
            ],
        }
    live_data: dict[str, Any] | None = None
    lv_sum = m.live_summary
    if lv_sum is not None:
        live_data = {
            "clr_source": lv_sum.clr_source,
            "all_listings_source": lv_sum.all_listings_source,
            "matched": lv_sum.matched_count,
            "missing": lv_sum.missing_count,
            "new_count": lv_sum.new_count,
            "al_only": lv_sum.in_all_listings_only_count,
            "missing_parents": list(lv_sum.missing_parents),
            "pt_diffs": lv_sum.product_type_diff_count,
            "parent_diffs": lv_sum.parent_diff_count,
            "asin_diffs": lv_sum.asin_diff_count,
            "copy_diffs": lv_sum.copy_diff_count,
            "extra_children": lv_sum.extra_children_count,
            "hazards": lv_sum.hazard_count,
        }
    return {
        "country": m.country,
        "template_name": m.template_name,
        "total_skus": m.total_skus,
        "parents": m.parent_count,
        "children": m.child_count,
        "sellable": len(m.sellable_skus),
        "titles_ok": m.titles_ok_count,
        "bullets_ok": m.sellable_bullets_count,
        "manual_ok": m.sellable_manual_count,
        "val_errors": m.validation_error_count,
        "val_warnings": m.validation_warning_count,
        "has_issue": m.has_any_issue,
        "unscoped_val": [
            {"sev": i.severity, "code": i.code, "attr": i.attribute, "msg": i.message}
            for i in m.unscoped_validation_issues
        ],
        "report": rep_data,
        "live": live_data,
        "families": [_serialize_family(f, m.country, m.record_action) for f in m.families],
        "standalones": [_serialize_sku(s, m.country, m.record_action) for s in m.standalones],
    }


def _serialize_catalog(review: CatalogReview) -> dict[str, Any]:
    return {
        "name": review.catalog_name,
        "record_action": review.record_action,
        "profile_name": review.profile_name,
        "exclude_prefixes": list(review.exclude_prefixes),
        "unmatched_inputs": list(review.unmatched_inputs),
        "markets": [_serialize_market(m) for m in review.markets],
        "coverage_gaps": [
            {
                "attr": g.attribute,
                "spread": g.spread,
                "fills": dict(g.fill_by_market),
            }
            for g in review.attribute_coverage_gaps
        ],
    }


def _iter_sku_dicts(cat_data: dict[str, Any]) -> list[dict[str, Any]]:
    skus: list[dict[str, Any]] = []
    for m in cat_data["markets"]:
        for fam in m["families"]:
            if fam["parent"] is not None:
                skus.append(fam["parent"])
            skus.extend(fam["children"])
        skus.extend(m["standalones"])
    return skus


def _map_sku_strings(s: dict[str, Any], fn: Callable[[str], str | int]) -> None:
    for field in ("title", "highlight", "description", "manual_url"):
        s[field] = fn(s[field])
    s["bullets"] = [fn(b) for b in s["bullets"]]
    for pair in (*s["attrs"], *s["excl_attrs"]):
        pair[0] = fn(pair[0])
        pair[1] = fn(pair[1])
    for item in (*s["val_issues"], *s["rep_findings"]):
        item["attr"] = fn(item["attr"])
        item["msg"] = fn(item["msg"])
    live = s.get("live")
    if live is not None:
        for d in live["diffs"]:
            d["live"] = fn(d["live"])
            d["cat"] = fn(d["cat"])


def _map_catalog_strings(
    catalogs_data: list[dict[str, Any]],
    fn: Callable[[str], str | int],
) -> None:
    for cat in catalogs_data:
        for gap in cat["coverage_gaps"]:
            gap["attr"] = fn(gap["attr"])
        for m in cat["markets"]:
            for u in m["unscoped_val"]:
                u["attr"] = fn(u["attr"])
                u["msg"] = fn(u["msg"])
            if m["report"] is not None:
                for g in m["report"]["groups"]:
                    g["msg"] = fn(g["msg"])
        for s in _iter_sku_dicts(cat):
            _map_sku_strings(s, fn)


def _intern_catalog_strings(catalogs_data: list[dict[str, Any]]) -> list[str]:
    counts: Counter[str] = Counter()

    def count_str(val: str) -> str:
        if len(val) >= _INTERN_MIN_LEN:
            counts[val] += 1
        return val

    _map_catalog_strings(catalogs_data, count_str)
    pool = [
        s
        for s, cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if cnt >= _INTERN_MIN_COUNT
    ]
    if not pool:
        return []
    idx = {s: i for i, s in enumerate(pool)}
    _map_catalog_strings(catalogs_data, lambda val: idx.get(val, val))
    return pool


def _build_board_payload(board: BoardReview) -> dict[str, Any]:
    catalogs_data = [_serialize_catalog(c) for c in board.catalogs]
    strings = _intern_catalog_strings(catalogs_data)
    return {
        "board_name": board.board_name,
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "all_countries": list(board.all_countries),
        "limits": {
            "title_modular": MAX_TITLE_MODULAR,
            "highlight": MAX_HIGHLIGHT,
            "backend_keywords_bytes": MAX_BACKEND_KEYWORD_BYTES,
        },
        "strings": strings,
        "catalogs": catalogs_data,
    }


_CSS = """
:root {
  color-scheme: light dark;
  --bg: light-dark(#f7f8fa, #111418);
  --surface: light-dark(#ffffff, #181c22);
  --surface-alt: light-dark(#f1f3f7, #1f252e);
  --border: light-dark(#d8dee6, #2d3542);
  --text: light-dark(#1a202c, #e6edf3);
  --muted: light-dark(#59636e, #8b949e);
  --accent: light-dark(#0969da, #58a6ff);
  --ok-bg: light-dark(#dafbe1, #132d1c);
  --ok-fg: light-dark(#116329, #56d364);
  --warn-bg: light-dark(#fff8c5, #34290b);
  --warn-fg: light-dark(#7d4e00, #e3b341);
  --err-bg: light-dark(#ffebe9, #3b1719);
  --err-fg: light-dark(#a40e26, #ff7b72);
  --info-bg: light-dark(#ddf4ff, #13283d);
  --info-fg: light-dark(#0969da, #79c0ff);
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 1.25rem 1.5rem 3rem;
  font: 14px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg); color: var(--text);
}
header { margin-bottom: 1.25rem; }
h1 { font-size: 1.35rem; margin: 0 0 .35rem; }
h2 { font-size: 1.05rem; margin: 1.25rem 0 .5rem; }
h3.cat-heading {
  font-size: .96rem; margin: 1.1rem 0 .5rem; padding-bottom: .3rem;
  border-bottom: 1px solid var(--border);
  display: flex; flex-wrap: wrap; align-items: center; gap: .5rem;
}
.meta { display: flex; flex-wrap: wrap; gap: .5rem 1rem; color: var(--muted); font-size: .88rem; }
.banner {
  margin: .75rem 0; padding: .6rem .85rem; border-radius: 6px;
  background: var(--warn-bg); color: var(--warn-fg); border: 1px solid var(--border);
}
.table-wrapper {
  overflow: auto; max-inline-size: 100%; border: 1px solid var(--border);
  border-radius: 8px; background: var(--surface); container-type: inline-size;
}
table { width: 100%; border-collapse: separate; border-spacing: 0; font-size: .88rem; }
thead th {
  position: sticky; inset-block-start: 0; z-index: 2;
  background: var(--surface-alt); text-align: left; font-weight: 600;
  padding: .5rem .65rem; border-bottom: 1px solid var(--border); white-space: nowrap;
}
tbody td, tbody th {
  padding: .45rem .65rem; border-bottom: 1px solid var(--border); vertical-align: top;
}
tbody tr:last-child td, tbody tr:last-child th { border-bottom: none; }
.num { text-align: right; font-variant-numeric: tabular-nums; }
.clickable-row { cursor: pointer; }
.clickable-row:hover td, .clickable-row:hover th { background: var(--surface-alt); }
.active-market td, .active-market th { outline: 2px solid var(--accent); outline-offset: -2px; }
.pill {
  display: inline-block; padding: .1rem .45rem; border-radius: 999px;
  font-size: .76rem; font-weight: 600; white-space: nowrap; margin: .1rem .25rem .1rem 0;
}
.pill-ok { background: var(--ok-bg); color: var(--ok-fg); }
.pill-warn { background: var(--warn-bg); color: var(--warn-fg); }
.pill-err { background: var(--err-bg); color: var(--err-fg); }
.pill-info { background: var(--info-bg); color: var(--info-fg); }
.pill-muted { background: var(--surface-alt); color: var(--muted); }
.toolbar {
  display: flex; flex-wrap: wrap; align-items: center; gap: .6rem;
  margin: 1rem 0 .75rem; padding: .6rem .75rem;
  background: var(--surface); border: 1px solid var(--border); border-radius: 8px;
}
.toolbar-row { display: flex; flex-wrap: wrap; align-items: center; gap: .5rem; width: 100%; }
.chips { display: flex; flex-wrap: wrap; gap: .35rem; }
.chip, .btn {
  border: 1px solid var(--border); background: var(--surface-alt); color: var(--text);
  padding: .3rem .65rem; border-radius: 6px; cursor: pointer; font-size: .85rem;
}
.chip[aria-pressed="true"] {
  background: var(--accent); color: #fff; border-color: var(--accent);
}
.chip.dimmed { opacity: .45; }
input[type="search"] {
  padding: .32rem .6rem; border-radius: 6px; border: 1px solid var(--border);
  background: var(--bg); color: var(--text); min-width: 240px; font-size: .88rem;
}
label.toggle { display: inline-flex; align-items: center; gap: .35rem; cursor: pointer; }
.count-note { color: var(--muted); font-size: .84rem; margin-left: auto; }
details.family {
  margin-bottom: .75rem; border: 1px solid var(--border);
  border-radius: 8px; background: var(--surface);
}
details.family > summary {
  cursor: pointer; padding: .55rem .8rem; background: var(--surface-alt);
  display: flex; flex-wrap: wrap; align-items: center; gap: .45rem;
  font-weight: 600; list-style: none; border-radius: 8px;
}
details.family[open] > summary {
  border-bottom: 1px solid var(--border); border-radius: 8px 8px 0 0;
}
details.family > summary::before { content: "\\25B6"; font-size: .72rem; color: var(--muted); }
details.family[open] > summary::before { content: "\\25BC"; }
.sku-col { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .83rem; }
.hl-line { color: var(--muted); font-size: .82rem; margin-top: .2rem; }
.detail-row td { background: var(--bg); padding: .75rem 1rem; }
.detail-grid {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: .85rem;
}
.detail-box {
  background: var(--surface); border: 1px solid var(--border);
  border-radius: 6px; padding: .6rem .75rem;
}
.detail-box h4 {
  margin: 0 0 .35rem; font-size: .84rem; color: var(--muted);
  text-transform: uppercase; letter-spacing: .03em;
}
.detail-box ul { margin: .25rem 0 0; padding-left: 1.15rem; }
.detail-box li { margin-bottom: .2rem; }
details.triage-panel {
  margin: .6rem 0 .85rem; border: 1px solid var(--border);
  border-radius: 8px; background: var(--surface);
}
details.triage-panel > summary {
  cursor: pointer; padding: .55rem .8rem; list-style: none;
  display: flex; flex-wrap: wrap; align-items: center; gap: .4rem;
}
details.triage-panel[open] > summary { border-bottom: 1px solid var(--border); }
details.triage-panel > summary::before {
  content: "\\25B6"; font-size: .7rem; color: var(--muted);
}
details.triage-panel[open] > summary::before { content: "\\25BC"; }
.triage-body { padding: .55rem .8rem; }
.triage-item {
  display: flex; flex-wrap: wrap; align-items: baseline; gap: .4rem;
  padding: .25rem .35rem; border-radius: 4px; cursor: pointer;
}
.triage-item:hover { background: var(--surface-alt); }
.triage-item.active-filter { outline: 1px solid var(--accent); background: var(--info-bg); }
.muted { color: var(--muted); }
.sub-line { color: var(--muted); font-size: .78rem; font-weight: 400; margin-top: .15rem; }
.zero-cell { background: var(--err-bg); color: var(--err-fg); font-weight: 600; }
.summary-main { display: flex; flex-direction: column; gap: .2rem; flex: 1; min-width: 0; }
.summary-top { display: flex; flex-wrap: wrap; align-items: center; gap: .4rem; }
.summary-title { font-weight: 400; font-size: .86rem; color: var(--text); }
.parent-card {
  margin: .65rem .8rem; padding: .65rem .85rem; border-radius: 6px;
  border: 1px solid var(--border); border-left: 4px solid var(--accent);
  background: var(--surface-alt);
}
.parent-card.context-only { opacity: .72; }
.parent-card-head { display: flex; flex-wrap: wrap; align-items: center; gap: .45rem; }
.parent-card-title { margin-top: .35rem; font-size: .92rem; }
.parent-details { margin-top: .65rem; padding-top: .6rem; border-top: 1px solid var(--border); }
.matrix-wrap { margin: 0 .8rem .75rem; }
.matrix-table {
  width: auto; min-width: 100%; border-collapse: separate; border-spacing: 0; font-size: .82rem;
}
.matrix-table th, .matrix-table td {
  padding: .28rem .4rem; text-align: center; border-bottom: 1px solid var(--border);
}
.matrix-table th.mx-color, .matrix-table td.mx-color {
  position: sticky; inset-inline-start: 0; z-index: 1; background: var(--surface);
  text-align: left; white-space: nowrap; border-right: 1px solid var(--border);
}
.matrix-table thead th.mx-color { z-index: 3; background: var(--surface-alt); }
.mx-color-btn {
  background: none; border: none; color: var(--text); cursor: pointer;
  font: inherit; font-weight: 600; padding: 0; text-align: left;
}
.mx-color-btn:hover, .mx-color-btn.active { color: var(--accent); text-decoration: underline; }
.mx-cell {
  display: inline-block; min-width: 2.2rem; padding: .12rem .35rem; border-radius: 4px;
  border: 1px solid transparent; cursor: pointer; font-size: .78rem; font-weight: 600;
}
.mx-ok { background: var(--ok-bg); color: var(--ok-fg); }
.mx-warn { background: var(--warn-bg); color: var(--warn-fg); }
.mx-err { background: var(--err-bg); color: var(--err-fg); }
.mx-cell.active { outline: 2px solid var(--accent); outline-offset: 1px; }
.mx-cell.dimmed { opacity: .32; }
.mx-empty { color: var(--muted); opacity: .45; }
.size-excl { border-bottom: 1px dotted var(--muted); cursor: help; }
.fam-filter-bar {
  display: flex; flex-wrap: wrap; align-items: center; gap: .5rem; margin: 0 .8rem .5rem;
}
.asin-link {
  color: var(--accent); text-decoration: none;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}
.asin-link:hover { text-decoration: underline; }
.live-id-line { font-size: .78rem; margin-top: .15rem; }
.diff-table { width: 100%; border-collapse: collapse; font-size: .82rem; margin-top: .35rem; }
.diff-table th, .diff-table td {
  padding: .3rem .45rem; border-bottom: 1px solid var(--border); text-align: left;
  vertical-align: top;
}
.diff-table th { font-size: .75rem; color: var(--muted); }
.diff-live { color: var(--muted); }
.diff-cat { font-weight: 500; }
@container (width < 680px) {
  .sku-table thead { display: none; }
  .sku-table, .sku-table tbody, .sku-table tr, .sku-table td { display: block; width: 100%; }
  .sku-table tr { border-bottom: 2px solid var(--border); padding: .4rem 0; }
}
"""

_JS = """
(function () {
  var dataEl = document.getElementById("review-data");
  if (!dataEl) return;
  var DATA = JSON.parse(dataEl.textContent);
  var root = document.getElementById("app");
  if (!root) return;

  var STRINGS = DATA.strings || [];
  function dec(v) { return typeof v === "number" ? STRINGS[v] : v; }

  function hydrateSku(s) {
    s.title = dec(s.title);
    s.highlight = dec(s.highlight);
    s.description = dec(s.description);
    s.manual_url = dec(s.manual_url);
    s.bullets = s.bullets.map(dec);
    s.attrs.forEach(function (p) { p[0] = dec(p[0]); p[1] = dec(p[1]); });
    s.excl_attrs.forEach(function (p) { p[0] = dec(p[0]); p[1] = dec(p[1]); });
    s.val_issues.forEach(function (i) { i.attr = dec(i.attr); i.msg = dec(i.msg); });
    s.rep_findings.forEach(function (f) { f.attr = dec(f.attr); f.msg = dec(f.msg); });
    var hayBits = [s.sku, s.title, s.highlight, s.color, s.size, s.id_val];
    if (s.live) {
      s.live.diffs.forEach(function (d) { d.live = dec(d.live); d.cat = dec(d.cat); });
      if (s.live.asin) hayBits.push(s.live.asin);
      if (s.live.pt) hayBits.push(s.live.pt);
      if (s.live.status) hayBits.push(s.live.status);
      if (s.live.offer_status) hayBits.push(s.live.offer_status);
    }
    s._hay = hayBits.join(" ").toLowerCase();
    var codes = s.val_issues.map(function (i) { return i.code; })
      .concat(s.rep_findings.map(function (f) { return f.code; }));
    s._codes = codes.join(" ").toLowerCase();
  }

  function hydrateBoard() {
    DATA.catalogs.forEach(function (cat) {
      cat._byCountry = Object.create(null);
      cat.coverage_gaps.forEach(function (g) { g.attr = dec(g.attr); });
      cat.markets.forEach(function (m) {
        cat._byCountry[m.country] = m;
        m.unscoped_val.forEach(function (u) { u.attr = dec(u.attr); u.msg = dec(u.msg); });
        if (m.report) {
          m.report.groups.forEach(function (g) { g.msg = dec(g.msg); });
        }
        var all = [];
        m.families.forEach(function (fam) {
          if (fam.parent) { hydrateSku(fam.parent); all.push(fam.parent); }
          fam.children.forEach(function (c) { hydrateSku(c); all.push(c); });
        });
        m.standalones.forEach(function (s) { hydrateSku(s); all.push(s); });
        m._allSkus = all;
      });
    });
  }
  hydrateBoard();

  var isMulti = DATA.catalogs.length > 1;
  var anyBoardLive = DATA.catalogs.some(function (cat) {
    return cat.markets.some(function (m) { return !!m.live; });
  });

  function appendChildNode(parent, item) {
    if (item === null || item === undefined || item === false) return;
    parent.appendChild(typeof item === "string" ? document.createTextNode(item) : item);
  }

  function el(tag, props) {
    var node = document.createElement(tag);
    if (props) {
      for (var k in props) {
        if (!Object.prototype.hasOwnProperty.call(props, k)) continue;
        var v = props[k];
        if (v === null || v === undefined) continue;
        if (k === "className") node.className = v;
        else if (k === "text") node.textContent = v;
        else if (k.indexOf("on") === 0 && typeof v === "function") {
          node.addEventListener(k.slice(2), v);
        } else {
          node.setAttribute(k, String(v));
        }
      }
    }
    for (var i = 2; i < arguments.length; i++) {
      var child = arguments[i];
      if (Array.isArray(child)) {
        for (var j = 0; j < child.length; j++) appendChildNode(node, child[j]);
      } else {
        appendChildNode(node, child);
      }
    }
    return node;
  }

  function pill(text, cls) { return el("span", { className: "pill " + cls, text: text }); }

  function isSafeHttps(url) {
    return typeof url === "string" && url.indexOf("https://") === 0 && !/\\s/.test(url);
  }

  function plural(n, singular, pluralWord) {
    return n + " " + (n === 1 ? singular : pluralWord);
  }

  function formatOutcome(outcome) {
    if (outcome === "succeeded") return "Succeeded";
    if (outcome === "succeeded_with_other_errors") return "Succeeded (other errors)";
    if (outcome === "failed") return "Failed";
    return "Unknown status";
  }

  function dispPillClass(disp) {
    if (disp === "blocking") return "pill-err";
    if (disp === "actionable") return "pill-warn";
    if (disp === "pending") return "pill-info";
    return "pill-muted";
  }

  function skuTableHead() {
    var cols = ["SKU", "Color · Size", "Title & Highlight", "ID", "Status & Findings"];
    return el(
      "thead",
      null,
      el("tr", null, cols.map(function (h) { return el("th", { scope: "col", text: h }); }))
    );
  }

  var state = {
    activeCatalogIdx: isMulti ? null : 0,
    activeCountry: DATA.all_countries[0] || "",
    query: "",
    issuesOnly: false,
    liveFilter: "",
    triageFilter: null
  };
  for (var ci = 0; ci < DATA.all_countries.length; ci++) {
    var ccInit = DATA.all_countries[ci];
    var anyIss = DATA.catalogs.some(function (cat) {
      var m = cat._byCountry[ccInit];
      return m && m.has_issue;
    });
    if (anyIss) { state.activeCountry = ccInit; break; }
  }

  function activeCatalogIndices() {
    if (state.activeCatalogIdx !== null) return [state.activeCatalogIdx];
    return DATA.catalogs.map(function (_, i) { return i; });
  }

  function skuMatchesFacet(s) {
    if (state.issuesOnly && !s.has_issue) return false;
    if (state.liveFilter === "hazard") {
      if (!s.live || !s.live.hazard) return false;
    } else if (state.liveFilter === "changed") {
      if (!s.live || (!s.live.diffs.length && !s.live.is_new)) return false;
    }
    if (state.query) {
      var q = state.query;
      if (s._hay.indexOf(q) === -1 && s._codes.indexOf(q) === -1) return false;
    }
    return true;
  }

  function skuMatchesFilter(s, catIdx) {
    if (state.triageFilter) {
      if (state.triageFilter.catalogIdx !== catIdx) return false;
      if (!state.triageFilter.skus[s.sku]) return false;
    }
    return skuMatchesFacet(s);
  }

  function countMatchesInMarket(cat, cc) {
    var m = cat._byCountry[cc];
    if (!m) return 0;
    var n = 0;
    for (var i = 0; i < m._allSkus.length; i++) {
      if (skuMatchesFacet(m._allSkus[i])) n += 1;
    }
    if (state.liveFilter === "hazard" && !state.query && !state.issuesOnly) {
      for (var fi = 0; fi < m.families.length; fi++) {
        if (m.families[fi].extra_live_children && m.families[fi].extra_live_children.length > 0) {
          n += m.families[fi].extra_live_children.length;
        }
      }
    }
    return n;
  }

  var brandMount = el("section", { "aria-label": "Product line overview" });
  var overviewMount = el("section", { "aria-label": "Market overview" });
  var gapsMount = el("section", { "aria-label": "Cross-market coverage gaps" });
  var controlsMount = el("div");
  var marketMount = el("section", { "aria-label": "Market catalog inspector" });

  if (isMulti) root.appendChild(brandMount);
  root.appendChild(overviewMount);
  root.appendChild(gapsMount);
  root.appendChild(controlsMount);
  root.appendChild(marketMount);

  var marketChipsMount = el("div", { className: "chips" });
  var catalogChipsMount = el("div", { className: "chips" });
  var liveFilterMount = el("div", { className: "chips" });
  var searchInput = el("input", {
    type: "search",
    placeholder: "Filter SKU, title, ASIN, color, error code...",
    oninput: function (ev) {
      state.query = ev.target.value.trim().toLowerCase();
      renderChips();
      renderMarket();
    }
  });
  var issuesCheckbox = el("input", {
    type: "checkbox",
    onchange: function (ev) {
      state.issuesOnly = ev.target.checked;
      renderChips();
      renderMarket();
    }
  });
  var shownCountEl = el("span", { className: "count-note", id: "shown-count" });

  function initControls() {
    if (!DATA.all_countries.length) return;
    var toggleAllBtn = el("button", {
      type: "button",
      className: "btn",
      text: "Expand / Collapse families",
      onclick: function () {
        var fams = marketMount.querySelectorAll("details.family");
        var anyClosed = Array.prototype.some.call(fams, function (d) { return !d.open; });
        Array.prototype.forEach.call(fams, function (d) { d.open = anyClosed; });
      }
    });
    var issLabel = el(
      "label",
      { className: "toggle" },
      issuesCheckbox,
      el("span", { text: "Issues only" })
    );
    var row1 = el(
      "div",
      { className: "toolbar-row" },
      marketChipsMount,
      searchInput,
      issLabel,
      anyBoardLive ? liveFilterMount : null,
      toggleAllBtn,
      shownCountEl
    );
    var tb = el("div", { className: "toolbar" }, row1);
    if (isMulti) {
      tb.appendChild(el("div", { className: "toolbar-row" }, catalogChipsMount));
    }
    controlsMount.appendChild(tb);
  }

  function clearToolbarFilters() {
    state.query = "";
    searchInput.value = "";
    state.issuesOnly = false;
    issuesCheckbox.checked = false;
    state.liveFilter = "";
    state.triageFilter = null;
    renderAll();
  }

  function aggLiveStats(markets) {
    var agg = { withLive: 0, withoutClr: 0, newCount: 0, alOnly: 0, hazards: 0, copyDiffs: 0 };
    markets.forEach(function (m) {
      if (!m.live) return;
      var lv = m.live;
      agg.withLive += 1;
      if (!lv.clr_source) agg.withoutClr += 1;
      agg.newCount += lv.new_count;
      agg.alOnly += lv.al_only;
      agg.hazards += lv.hazards;
      agg.copyDiffs += lv.copy_diffs;
    });
    return agg;
  }

  function appendLiveSummaryPills(cell, agg) {
    if (agg.hazards > 0) {
      cell.appendChild(pill(plural(agg.hazards, "hazard", "hazards"), "pill-err"));
    }
    if (agg.newCount > 0) {
      cell.appendChild(pill("+" + agg.newCount + " new", "pill-info"));
    }
    if (agg.copyDiffs > 0) {
      cell.appendChild(pill(plural(agg.copyDiffs, "copy diff", "copy diffs"), "pill-info"));
    }
    if (agg.alOnly > 0) {
      cell.appendChild(pill(plural(agg.alOnly, "SKU", "SKUs") + " absent from CLR", "pill-warn"));
    }
    if (agg.withoutClr > 0) {
      var noClrLbl = agg.withoutClr === agg.withLive
        ? "All Listings only"
        : (agg.withoutClr + "/" + agg.withLive + " without CLR");
      cell.appendChild(pill(noClrLbl, "pill-muted"));
    }
    if (
      agg.hazards === 0 && agg.newCount === 0 && agg.copyDiffs === 0 &&
      agg.alOnly === 0 && agg.withoutClr === 0 && agg.withLive > 0
    ) {
      cell.appendChild(pill("Match", "pill-ok"));
    }
  }

  function appendReportSummaryPills(cell, agg) {
    var hasUnexp = agg.unexplained > 0;
    if (agg.failed > 0) {
      cell.appendChild(pill(plural(agg.failed, "failed SKU", "failed SKUs"), "pill-err"));
    } else if (!hasUnexp && agg.blocking === 0 && agg.withReports > 0) {
      cell.appendChild(pill("0 failed SKUs", "pill-ok"));
    }
    if (agg.blocking > 0) {
      cell.appendChild(pill(plural(agg.blocking, "blocking group", "blocking groups"), "pill-err"));
    }
    if (hasUnexp) cell.appendChild(pill("Unexplained error", "pill-err"));
    if (agg.unknown > 0) cell.appendChild(pill("Unknown status", "pill-warn"));
    if (agg.actionable > 0) {
      cell.appendChild(
        pill(plural(agg.actionable, "actionable group", "actionable groups"), "pill-warn")
      );
    }
    if (agg.pending > 0) {
      cell.appendChild(pill(plural(agg.pending, "pending group", "pending groups"), "pill-info"));
    }
    if (agg.untouched > 0) {
      cell.appendChild(
        pill(plural(agg.untouched, "untouched group", "untouched groups"), "pill-muted")
      );
    }
  }

  function aggReportStats(markets) {
    var agg = {
      withReports: 0, failed: 0, blocking: 0, actionable: 0,
      pending: 0, untouched: 0, unexplained: 0, unknown: 0
    };
    markets.forEach(function (m) {
      if (!m.report) return;
      var r = m.report;
      agg.withReports += 1;
      agg.failed += r.failed;
      agg.blocking += r.blocking;
      agg.actionable += r.actionable;
      agg.pending += r.pending;
      agg.untouched += r.untouched;
      if (r.unexplained_skus.length || r.has_unexplained_summary) agg.unexplained += 1;
      if (r.unknown_statuses.length) agg.unknown += 1;
    });
    return agg;
  }

  function selectCatalog(idx) {
    state.activeCatalogIdx = idx;
    state.triageFilter = null;
    if (idx !== null) {
      var cat = DATA.catalogs[idx];
      if (!cat._byCountry[state.activeCountry] && cat.markets.length) {
        var firstIss = cat.markets.find(function (m) { return m.has_issue; });
        state.activeCountry = firstIss ? firstIss.country : cat.markets[0].country;
      }
    }
    renderAll();
  }

  function renderBrandOverview() {
    if (!isMulti) return;
    brandMount.textContent = "";
    var headers = [
      "Product Line",
      "Markets",
      "Families / SKU-rows",
      "Titles <=" + DATA.limits.title_modular,
      "Validation",
      "Post-Upload Reports"
    ];
    if (anyBoardLive) headers.push("Live Diff");
    var tbody = el("tbody");
    DATA.catalogs.forEach(function (cat, idx) {
      var totSkus = 0;
      var totTitles = 0;
      var totErr = 0;
      var totWarn = 0;
      var withTpl = 0;
      var maxFams = 0;
      cat.markets.forEach(function (m) {
        totSkus += m.total_skus;
        totTitles += m.titles_ok;
        totErr += m.val_errors;
        totWarn += m.val_warnings;
        if (m.template_name) withTpl += 1;
        if (m.families.length > maxFams) maxFams = m.families.length;
      });
      var subBits = [cat.record_action];
      if (cat.profile_name) subBits.push(cat.profile_name);
      if (cat.exclude_prefixes.length) subBits.push("excl: " + cat.exclude_prefixes.join(", "));
      var nameCell = el(
        "th",
        { scope: "row" },
        el("div", { text: cat.name }),
        el("div", { className: "sub-line", text: subBits.join(" · ") })
      );
      var valCell = el("td");
      if (totErr > 0) valCell.appendChild(pill(plural(totErr, "error", "errors"), "pill-err"));
      if (totWarn > 0) {
        valCell.appendChild(pill(plural(totWarn, "warning", "warnings"), "pill-warn"));
      }
      if (totErr === 0 && totWarn === 0) valCell.appendChild(pill("0 issues", "pill-ok"));
      valCell.appendChild(el("div", {
        className: "muted",
        text: withTpl + "/" + cat.markets.length + " templates"
      }));

      var rAgg = aggReportStats(cat.markets);
      var repCell = el("td");
      if (rAgg.withReports === 0) {
        repCell.appendChild(el("span", { className: "muted", text: "No reports" }));
      } else {
        appendReportSummaryPills(repCell, rAgg);
        repCell.appendChild(el("div", {
          className: "muted",
          text: rAgg.withReports + "/" + cat.markets.length + " reports"
        }));
      }

      var titCls = totTitles === totSkus ? "pill-ok" : "pill-warn";
      var tr = el("tr", {
        className: "clickable-row" + (state.activeCatalogIdx === idx ? " active-market" : ""),
        onclick: function () { selectCatalog(state.activeCatalogIdx === idx ? null : idx); }
      },
        nameCell,
        el("td", { className: "num", text: String(cat.markets.length) }),
        el("td", { className: "num", text: maxFams + " / " + totSkus }),
        el("td", { className: "num" }, pill(totTitles + "/" + totSkus, titCls)),
        valCell,
        repCell
      );
      if (anyBoardLive) {
        var lAgg = aggLiveStats(cat.markets);
        var liveCell = el("td");
        if (lAgg.withLive === 0) {
          liveCell.appendChild(el("span", { className: "muted", text: "No live snapshot" }));
        } else {
          appendLiveSummaryPills(liveCell, lAgg);
          liveCell.appendChild(el("div", {
            className: "muted",
            text: lAgg.withLive + "/" + cat.markets.length + " live"
          }));
        }
        tr.appendChild(liveCell);
      }
      tbody.appendChild(tr);
    });
    brandMount.appendChild(el("h2", { id: "brand-cap", text: "Product Line Overview" }));
    var headRow = el("tr", null, headers.map(function (h) {
      return el("th", { scope: "col", text: h });
    }));
    brandMount.appendChild(el("div", {
      className: "table-wrapper",
      tabindex: "0",
      role: "region",
      "aria-labelledby": "brand-cap"
    }, el("table", null, el("thead", null, headRow), tbody)));
  }

  function renderOverview() {
    overviewMount.textContent = "";
    if (!DATA.all_countries.length) {
      overviewMount.appendChild(
        el("div", { className: "banner", text: "Catalog contains no items." })
      );
      return;
    }
    var singleCat = state.activeCatalogIdx !== null ? DATA.catalogs[state.activeCatalogIdx] : null;
    if (singleCat) {
      renderSingleCatalogOverview(singleCat);
      return;
    }
    var anyRep = DATA.catalogs.some(function (c) {
      return c.markets.some(function (m) { return !!m.report; });
    });
    var headers = [
      "Market",
      "Lines",
      "SKUs",
      "Parents / Children",
      "Titles <=" + DATA.limits.title_modular,
      "Bullets (sellable)",
      "GPSR Manual (sellable)",
      "Validation"
    ];
    if (anyRep) headers.push("Post-Upload Reports");
    if (anyBoardLive) headers.push("Live Diff");

    var tbody = el("tbody");
    DATA.all_countries.forEach(function (cc) {
      var mkts = [];
      DATA.catalogs.forEach(function (c) { if (c._byCountry[cc]) mkts.push(c._byCountry[cc]); });
      var tot = 0; var par = 0; var chi = 0; var sell = 0;
      var tit = 0; var bul = 0; var man = 0; var err = 0; var warn = 0; var tplN = 0;
      mkts.forEach(function (m) {
        tot += m.total_skus; par += m.parents; chi += m.children; sell += m.sellable;
        tit += m.titles_ok; bul += m.bullets_ok; man += m.manual_ok;
        err += m.val_errors; warn += m.val_warnings;
        if (m.template_name) tplN += 1;
      });
      var valCell = el("td");
      if (err > 0) valCell.appendChild(pill(plural(err, "error", "errors"), "pill-err"));
      if (warn > 0) valCell.appendChild(pill(plural(warn, "warning", "warnings"), "pill-warn"));
      if (err === 0 && warn === 0) valCell.appendChild(pill("0 issues", "pill-ok"));
      valCell.appendChild(
        el("div", { className: "muted", text: tplN + "/" + mkts.length + " templates" })
      );

      var bulText = sell > 0 ? (bul + "/" + sell) : "n/a";
      var manText = sell > 0 ? (man + "/" + sell) : "n/a";
      var bulCls = sell === 0 ? "pill-muted" : (bul === sell ? "pill-ok" : "pill-warn");
      var manCls = sell === 0 ? "pill-muted" : (man === sell ? "pill-ok" : "pill-warn");
      var titCls = tit === tot ? "pill-ok" : "pill-warn";
      var tr = el("tr", {
        className: "clickable-row" + (cc === state.activeCountry ? " active-market" : ""),
        onclick: function () { state.activeCountry = cc; state.triageFilter = null; renderAll(); }
      },
        el("th", { scope: "row", text: cc }),
        el("td", { className: "num", text: mkts.length + "/" + DATA.catalogs.length }),
        el("td", { className: "num", text: String(tot) }),
        el("td", { className: "num", text: par + " / " + chi }),
        el("td", { className: "num" }, pill(tit + "/" + tot, titCls)),
        el("td", { className: "num" }, pill(bulText, bulCls)),
        el("td", { className: "num" }, pill(manText, manCls)),
        valCell
      );
      if (anyRep) {
        var rtd = el("td");
        var rAgg = aggReportStats(mkts);
        if (rAgg.withReports === 0) {
          rtd.appendChild(el("span", { className: "muted", text: "No reports" }));
        } else {
          appendReportSummaryPills(rtd, rAgg);
          rtd.appendChild(el("div", {
            className: "muted",
            text: rAgg.withReports + "/" + mkts.length + " reports"
          }));
        }
        tr.appendChild(rtd);
      }
      if (anyBoardLive) {
        var ltd = el("td");
        var lAggM = aggLiveStats(mkts);
        if (lAggM.withLive === 0) {
          ltd.appendChild(el("span", { className: "muted", text: "No live snapshot" }));
        } else {
          appendLiveSummaryPills(ltd, lAggM);
        }
        tr.appendChild(ltd);
      }
      tbody.appendChild(tr);
    });
    overviewMount.appendChild(
      el("h2", { id: "overview-cap", text: "Market Overview (All Product Lines)" })
    );
    var headRow = el("tr", null, headers.map(function (h) {
      return el("th", { scope: "col", text: h });
    }));
    overviewMount.appendChild(el("div", {
      className: "table-wrapper",
      tabindex: "0",
      role: "region",
      "aria-labelledby": "overview-cap"
    }, el("table", null, el("thead", null, headRow), tbody)));
  }

  function renderSingleCatalogOverview(cat) {
    var anyRep = cat.markets.some(function (m) { return !!m.report; });
    var anyLiveCat = cat.markets.some(function (m) { return !!m.live; });
    var headers = [
      "Market",
      "SKUs",
      "Parents / Children",
      "Titles <=" + DATA.limits.title_modular,
      "Bullets (sellable)",
      "GPSR Manual (sellable)",
      "Validation"
    ];
    if (anyRep) headers.push("Post-Upload Report");
    if (anyLiveCat) headers.push("Live Diff");

    var tbody = el("tbody");
    cat.markets.forEach(function (m) {
      var sell = m.sellable;
      var bulText = sell > 0 ? (m.bullets_ok + "/" + sell) : "n/a";
      var manText = sell > 0 ? (m.manual_ok + "/" + sell) : "n/a";
      var valCell = el("td");
      if (m.val_errors > 0) {
        valCell.appendChild(pill(plural(m.val_errors, "error", "errors"), "pill-err"));
      }
      if (m.val_warnings > 0) {
        valCell.appendChild(pill(plural(m.val_warnings, "warning", "warnings"), "pill-warn"));
      }
      if (m.val_errors === 0 && m.val_warnings === 0) {
        valCell.appendChild(pill("0 issues", "pill-ok"));
      }
      var tplNote = m.template_name || "No template (catalog checks only)";
      valCell.appendChild(el("div", { className: "muted", text: tplNote }));

      var titleCls = m.titles_ok === m.total_skus ? "pill-ok" : "pill-warn";
      var bulCls = sell === 0 ? "pill-muted" : (m.bullets_ok === sell ? "pill-ok" : "pill-warn");
      var manCls = sell === 0 ? "pill-muted" : (m.manual_ok === sell ? "pill-ok" : "pill-warn");
      var tr = el("tr", {
        className: "clickable-row" + (m.country === state.activeCountry ? " active-market" : ""),
        onclick: function () {
          state.activeCountry = m.country;
          state.triageFilter = null;
          renderAll();
        }
      },
        el("th", { scope: "row", text: m.country }),
        el("td", { className: "num", text: String(m.total_skus) }),
        el("td", { className: "num", text: m.parents + " / " + m.children }),
        el("td", { className: "num" }, pill(m.titles_ok + "/" + m.total_skus, titleCls)),
        el("td", { className: "num" }, pill(bulText, bulCls)),
        el("td", { className: "num" }, pill(manText, manCls)),
        valCell
      );
      if (anyRep) {
        var rtd = el("td");
        if (!m.report) rtd.appendChild(el("span", { className: "muted", text: "No report" }));
        else appendReportSummaryPills(rtd, aggReportStats([m]));
        tr.appendChild(rtd);
      }
      if (anyLiveCat) {
        var ltdS = el("td");
        if (!m.live) ltdS.appendChild(el("span", { className: "muted", text: "No live snapshot" }));
        else appendLiveSummaryPills(ltdS, aggLiveStats([m]));
        tr.appendChild(ltdS);
      }
      tbody.appendChild(tr);
    });

    var capText = isMulti ? ("Market Overview — " + cat.name) : "Market Overview";
    overviewMount.appendChild(el("h2", { id: "overview-cap", text: capText }));
    var headRow = el("tr", null, headers.map(function (h) {
      return el("th", { scope: "col", text: h });
    }));
    overviewMount.appendChild(el("div", {
      className: "table-wrapper",
      tabindex: "0",
      role: "region",
      "aria-labelledby": "overview-cap"
    }, el("table", null, el("thead", null, headRow), tbody)));
  }

  function buildCatalogGapsTable(cat, openDefault, nested) {
    var ccs = cat.markets
      .filter(function (m) { return m.sellable > 0; })
      .map(function (m) { return m.country; });
    var truncNote = cat.coverage_gaps.length > 40 ? ", showing top 40 by spread" : "";
    var titleText = nested
      ? (cat.name + ": " + cat.coverage_gaps.length +
        " attributes vary across markets" + truncNote)
      : ("Cross-Market Attribute Coverage Gaps (" +
        cat.coverage_gaps.length + " attributes vary across markets" + truncNote + ")");
    var det = el("details", { className: "family", open: openDefault ? "" : null },
      el("summary", null, el("span", { text: titleText }), pill("Sellable SKU fill %", "pill-info"))
    );
    var tbody = el("tbody");
    cat.coverage_gaps.slice(0, 40).forEach(function (g) {
      var cells = [
        el("th", { scope: "row", className: "sku-col", text: g.attr }),
        el("td", { className: "num", text: g.spread + "%" })
      ];
      ccs.forEach(function (cc) {
        var pct = g.fills[cc];
        var cls = "num" + (pct === 0 ? " zero-cell" : "");
        cells.push(el("td", { className: cls, text: pct + "%" }));
      });
      tbody.appendChild(el("tr", null, cells));
    });
    var gapHeads = [
      el("th", { scope: "col", text: "Canonical Attribute" }),
      el("th", { scope: "col", className: "num", text: "Spread" })
    ].concat(ccs.map(function (cc) {
      return el("th", { scope: "col", className: "num", text: cc });
    }));
    det.appendChild(el("div", {
      className: "table-wrapper",
      tabindex: "0",
      role: "region",
      "aria-label": "Coverage gaps for " + cat.name
    }, el("table", null, el("thead", null, el("tr", null, gapHeads)), tbody)));
    return det;
  }

  function renderGaps() {
    gapsMount.textContent = "";
    if (state.activeCatalogIdx !== null) {
      var cat = DATA.catalogs[state.activeCatalogIdx];
      if (cat.coverage_gaps.length) {
        gapsMount.appendChild(buildCatalogGapsTable(cat, cat.coverage_gaps.length <= 15, false));
      }
      return;
    }
    var withGaps = DATA.catalogs.filter(function (c) { return c.coverage_gaps.length > 0; });
    if (!withGaps.length) return;
    var outer = el("details", { className: "family", style: "margin-top:.85rem" },
      el("summary", null,
        el("span", {
          text: "Cross-Market Attribute Coverage Gaps (" +
            plural(withGaps.length, "product line", "product lines") + " with variance)"
        }),
        pill("Scoped per product line", "pill-info")
      )
    );
    var inner = el("div", { style: "padding:.65rem .8rem .1rem" });
    withGaps.forEach(function (c) { inner.appendChild(buildCatalogGapsTable(c, false, true)); });
    outer.appendChild(inner);
    gapsMount.appendChild(outer);
  }

  function renderChips() {
    marketChipsMount.textContent = "";
    catalogChipsMount.textContent = "";
    liveFilterMount.textContent = "";
    var faceting = !!(state.query || state.issuesOnly || state.liveFilter);
    var actIdxs = activeCatalogIndices();

    if (anyBoardLive) {
      [
        ["hazard", "Live hazard"],
        ["changed", "Live changed"]
      ].forEach(function (pair) {
        var key = pair[0];
        var lbl = pair[1];
        liveFilterMount.appendChild(el("button", {
          type: "button",
          className: "chip",
          "aria-pressed": state.liveFilter === key ? "true" : "false",
          text: lbl,
          onclick: function () {
            state.liveFilter = state.liveFilter === key ? "" : key;
            renderChips();
            renderMarket();
          }
        }));
      });
    }

    DATA.all_countries.forEach(function (cc) {
      var present = actIdxs.some(function (i) { return !!DATA.catalogs[i]._byCountry[cc]; });
      var hasIss = actIdxs.some(function (i) {
        var m = DATA.catalogs[i]._byCountry[cc];
        return m && m.has_issue;
      });
      var label = cc + (hasIss ? " !" : "");
      if (faceting) {
        var cnt = 0;
        actIdxs.forEach(function (i) { cnt += countMatchesInMarket(DATA.catalogs[i], cc); });
        label = cc + " (" + cnt + ")";
      }
      marketChipsMount.appendChild(el("button", {
        type: "button",
        className: "chip" + (present ? "" : " dimmed"),
        "aria-pressed": cc === state.activeCountry ? "true" : "false",
        text: label,
        onclick: function () { state.activeCountry = cc; state.triageFilter = null; renderAll(); }
      }));
    });

    if (!isMulti) return;
    var allSum = 0;
    var perCat = DATA.catalogs.map(function (c) {
      var n = countMatchesInMarket(c, state.activeCountry);
      allSum += n;
      return n;
    });
    var allLbl = faceting ? ("All lines (" + allSum + ")") : "All lines";
    catalogChipsMount.appendChild(el("button", {
      type: "button",
      className: "chip",
      "aria-pressed": state.activeCatalogIdx === null ? "true" : "false",
      text: allLbl,
      onclick: function () { selectCatalog(null); }
    }));
    DATA.catalogs.forEach(function (c, idx) {
      var present = !!c._byCountry[state.activeCountry];
      var lbl = faceting ? (c.name + " (" + perCat[idx] + ")") : c.name;
      catalogChipsMount.appendChild(el("button", {
        type: "button",
        className: "chip" + (present ? "" : " dimmed"),
        "aria-pressed": state.activeCatalogIdx === idx ? "true" : "false",
        text: lbl,
        onclick: function () {
          state.activeCatalogIdx = idx;
          state.triageFilter = null;
          renderAll();
        }
      }));
    });
  }

  function buildLiveAsinLink(live, prefix) {
    if (!live || !isSafeHttps(live.url)) return null;
    var link = el("a", {
      className: "asin-link",
      href: live.url,
      target: "_blank",
      rel: "noopener noreferrer",
      text: live.asin,
      onclick: function (ev) { ev.stopPropagation(); }
    });
    if (!prefix) return link;
    return el("span", null, el("span", { className: "muted", text: prefix }), link);
  }

  function buildIdNode(s) {
    var primary;
    if (isSafeHttps(s.product_url)) {
      primary = el("a", {
        className: "asin-link",
        href: s.product_url,
        target: "_blank",
        rel: "noopener noreferrer",
        text: s.id_val,
        onclick: function (ev) { ev.stopPropagation(); }
      });
    } else {
      var txt = s.id_val ? ((s.id_type ? s.id_type + ": " : "") + s.id_val) : (s.id_type || "-");
      primary = el("span", { text: txt });
    }
    var showLiveLink = s.live && isSafeHttps(s.live.url) &&
      s.live.asin.toUpperCase() !== (s.id_val || "").toUpperCase();
    if (!showLiveLink) return primary;
    return el(
      "div",
      null,
      el("div", null, primary),
      el("div", { className: "live-id-line" }, buildLiveAsinLink(s.live, "Live: "))
    );
  }

  function titleLengthPill(s) {
    var tLen = s.title.length;
    var tCls = !s.title || tLen > DATA.limits.title_modular ? "pill-warn" : "pill-ok";
    var hasTitleErr = s.val_issues.some(function (i) {
      return i.sev === "error" && (
        i.code === "TITLE_IS_BRAND_ONLY" ||
        i.code === "TITLE_TOO_LONG" ||
        i.code === "TITLE_EXCEEDS_MODULAR_LIMIT"
      );
    });
    if (hasTitleErr) tCls = "pill-err";
    return pill(tLen + "/" + DATA.limits.title_modular, tCls);
  }

  function appendStatusPills(container, s) {
    if (s.outcome) {
      var oCls = s.outcome === "failed" || s.outcome === "unknown"
        ? "pill-err"
        : (s.outcome === "succeeded" ? "pill-ok" : "pill-info");
      container.appendChild(pill(formatOutcome(s.outcome), oCls));
    }
    if (s.unexplained_err) container.appendChild(pill("Unexplained error", "pill-err"));
    s.val_issues.forEach(function (i) {
      container.appendChild(pill(i.code, i.sev === "error" ? "pill-err" : "pill-warn"));
    });
    var untouchedCount = 0;
    s.rep_findings.forEach(function (f) {
      if (f.disp === "untouched" || f.disp === "advisory") { untouchedCount += f.n; return; }
      container.appendChild(pill(f.code + (f.n > 1 ? " x" + f.n : ""), dispPillClass(f.disp)));
    });
    if (untouchedCount > 0) {
      container.appendChild(pill("+" + untouchedCount + " untouched/advisory", "pill-muted"));
    }
    if (s.live) {
      var lv = s.live;
      if (lv.missing) {
        var mLbl = lv.is_new ? "New listing" : "Missing live";
        container.appendChild(pill(mLbl, lv.is_new ? "pill-info" : "pill-err"));
      } else {
        if (lv.in_al && !lv.in_clr) {
          container.appendChild(pill("All Listings only", "pill-muted"));
        }
        lv.diffs.forEach(function (d) {
          if (d.f === "product_type") {
            container.appendChild(pill("PT: " + d.live + " -> " + d.cat, "pill-err"));
          } else if (d.f === "parent_sku" || d.f === "parentage_level") {
            container.appendChild(pill("Hierarchy diff (" + d.f + ")", "pill-err"));
          } else if (d.f === "asin") {
            container.appendChild(pill("ASIN diff", "pill-err"));
          }
        });
        if (lv.has_copy) {
          var copyFields = lv.diffs
            .filter(function (d) { return d.f === "title" || d.f === "color"; })
            .map(function (d) { return d.f; });
          container.appendChild(pill("Live diff: " + copyFields.join(" & "), "pill-info"));
        }
      }
    }
  }

  function buildDetailContent(s) {
    var grid = el("div", { className: "detail-grid" });
    var copyBox = el("div", { className: "detail-box" }, el("h4", { text: "Copy & Compliance" }));
    if (s.bullets.length) {
      copyBox.appendChild(
        el("div", { className: "muted", text: "Bullets (" + s.bullets.length + "):" })
      );
      var bLis = s.bullets.map(function (b) { return el("li", { text: b }); });
      copyBox.appendChild(el("ul", null, bLis));
    } else {
      copyBox.appendChild(el("div", { className: "muted", text: "No bullets" }));
    }
    if (s.description) {
      copyBox.appendChild(el("div", { className: "muted", text: "Description:" }));
      copyBox.appendChild(el("p", { text: s.description }));
    }
    if (s.manual_url) {
      var manLine = el("div", null, el("strong", { text: "GPSR Manual: " }));
      if (isSafeHttps(s.manual_url)) {
        manLine.appendChild(el("a", {
          href: s.manual_url, target: "_blank", rel: "noopener noreferrer", text: s.manual_url
        }));
      } else {
        manLine.appendChild(el("span", { text: s.manual_url }));
      }
      copyBox.appendChild(manLine);
    }
    var kwNote = "Backend keywords: " + s.kw_bytes +
      " / " + DATA.limits.backend_keywords_bytes + " UTF-8 bytes";
    copyBox.appendChild(el("div", { className: "muted", text: kwNote }));
    grid.appendChild(copyBox);

    if (s.val_issues.length || s.rep_findings.length) {
      var issBox = el(
        "div",
        { className: "detail-box" },
        el("h4", { text: "Validation & Report Findings" })
      );
      var ul = el("ul");
      s.val_issues.forEach(function (i) {
        var pCls = i.sev === "error" ? "pill-err" : "pill-warn";
        var vPill = pill(i.sev.toUpperCase() + ":" + i.code, pCls);
        ul.appendChild(el("li", null, vPill, " " + i.attr + ": " + i.msg));
      });
      s.rep_findings.forEach(function (f) {
        var lbl = f.disp.toUpperCase() + " " + f.code + " x" + f.n;
        var fPill = pill(lbl, dispPillClass(f.disp));
        ul.appendChild(el("li", null, fPill, " " + f.attr + ": " + f.msg));
      });
      issBox.appendChild(ul);
      grid.appendChild(issBox);
    }

    if (s.live) {
      var lv = s.live;
      var liveBox = el(
        "div",
        { className: "detail-box" },
        el("h4", { text: "Live Seller Central Comparison" })
      );
      if (lv.missing) {
        liveBox.appendChild(el("div", {
          className: "muted",
          text: lv.is_new
            ? "Absent from live Seller Central (expected for new full_update listing)."
            : "SKU is absent from the loaded live Seller Central snapshot."
        }));
      } else {
        var metaBits = [];
        if (lv.status) metaBits.push("CLR status: " + lv.status);
        if (lv.offer_status) metaBits.push("Offer status: " + lv.offer_status);
        if (lv.pt) metaBits.push("Live product_type: " + lv.pt);
        if (metaBits.length) {
          liveBox.appendChild(el("div", { className: "muted", text: metaBits.join(" · ") }));
        }
        if (lv.in_al && !lv.in_clr) {
          liveBox.appendChild(el("div", {
            className: "muted",
            text: "Present in All Listings Report only (absent from CLR; attribute diffs skipped)."
          }));
        }
        if (isSafeHttps(lv.url)) {
          liveBox.appendChild(
            el("div", { style: "margin-top:.25rem" }, buildLiveAsinLink(lv, "Live ASIN: "))
          );
        }
        if (lv.diffs.length) {
          var dtb = el("tbody");
          lv.diffs.forEach(function (d) {
            dtb.appendChild(el("tr", null,
              el("td", { className: "sku-col", text: d.f }),
              el("td", { className: "diff-live", text: d.live || "(empty)" }),
              el("td", { className: "diff-cat", text: d.cat || "(empty)" })
            ));
          });
          liveBox.appendChild(el("table", { className: "diff-table" },
            el("thead", null, el("tr", null,
              el("th", { text: "Field" }),
              el("th", { text: "Live (Before)" }),
              el("th", { text: "Catalog (After)" })
            )),
            dtb
          ));
        } else if (lv.in_clr) {
          liveBox.appendChild(
            el("div", { className: "muted", text: "No live CLR diffs on tracked fields." })
          );
        }
      }
      grid.appendChild(liveBox);
    }

    var exclText = s.excl_attrs.length ? (", " + s.excl_attrs.length + " excluded") : "";
    var allDet = el("details", { style: "margin-top:.6rem" },
      el("summary", { text: "All Attributes (" + s.attrs.length + " submitted" + exclText + ")" })
    );
    var atb = el("tbody");
    s.attrs.forEach(function (pair) {
      atb.appendChild(el(
        "tr",
        null,
        el("td", { className: "sku-col", text: pair[0] }),
        el("td", { text: pair[1] })
      ));
    });
    s.excl_attrs.forEach(function (pair) {
      atb.appendChild(el(
        "tr",
        { className: "muted" },
        el("td", { className: "sku-col", text: pair[0] + " (excluded)" }),
        el("td", { text: pair[1] })
      ));
    });
    allDet.appendChild(el("table", null, atb));
    return el("div", null, grid, allDet);
  }

  function buildDetailRow(s) {
    return el("tr", { className: "detail-row" }, el("td", { colspan: "5" }, buildDetailContent(s)));
  }

  function buildSkuRow(s, opts) {
    var showRole = !opts || opts.showRole !== false;
    var skuCell = el("td", { className: "sku-col" });
    if (showRole) {
      var roleBadge = s.role === "parent"
        ? pill("Parent", "pill-info")
        : (s.role === "child" ? pill("Child", "pill-muted") : pill("Standalone", "pill-muted"));
      skuCell.appendChild(roleBadge);
      skuCell.appendChild(document.createTextNode(" "));
    }
    skuCell.appendChild(el("span", { text: s.sku }));

    var sizeCell = el("td");
    if (s.color) sizeCell.appendChild(el("span", { text: s.color }));
    if (s.color && s.size) sizeCell.appendChild(document.createTextNode(" · "));
    if (s.size) {
      var szProps = s.size_excl
        ? {
          className: "size-excl",
          title: "Display size from excluded attribute (omitted from upload)",
          text: s.size
        }
        : { text: s.size };
      sizeCell.appendChild(el("span", szProps));
    } else if (!s.color) {
      sizeCell.appendChild(el("span", { text: "-" }));
    }

    var titleCell = el("td");
    titleCell.appendChild(
      el("div", null, el("span", { text: s.title || "(no title)" }), " ", titleLengthPill(s))
    );
    if (s.highlight) {
      var hCls = s.highlight.length > DATA.limits.highlight ? "pill-err" : "pill-muted";
      var hPill = pill(s.highlight.length + "/" + DATA.limits.highlight, hCls);
      titleCell.appendChild(
        el("div", { className: "hl-line" }, el("span", { text: s.highlight }), " ", hPill)
      );
    }

    var statusCell = el("td");
    appendStatusPills(statusCell, s);

    var detailRow = null;
    var tr = el("tr", {
      className: "clickable-row",
      onclick: function () {
        if (window.getSelection && window.getSelection().toString()) return;
        if (detailRow) { detailRow.remove(); detailRow = null; }
        else { detailRow = buildDetailRow(s); tr.insertAdjacentElement("afterend", detailRow); }
      }
    },
      skuCell,
      sizeCell,
      titleCell,
      el("td", { className: "sku-col" }, buildIdNode(s)),
      statusCell
    );
    if (opts && opts.autoExpand) {
      detailRow = buildDetailRow(s);
      return [tr, detailRow];
    }
    return tr;
  }

  function buildParentCard(fam, parentMatches) {
    if (fam.missing_parent || !fam.parent) {
      var mTxt = "Parent SKU " + fam.parent_sku + " is missing from this market's catalog.";
      return el("div", { className: "banner", style: "margin:.65rem .8rem", text: mTxt });
    }
    var p = fam.parent;
    var card = el("div", { className: "parent-card" + (parentMatches ? "" : " context-only") });
    var head = el("div", { className: "parent-card-head" },
      pill("Parent Listing", "pill-info"),
      el("strong", { className: "sku-col", text: p.sku })
    );
    if (isSafeHttps(p.product_url)) {
      head.appendChild(el("span", { className: "muted", text: "ASIN:" }));
      head.appendChild(el("a", {
        className: "asin-link",
        href: p.product_url,
        target: "_blank",
        rel: "noopener noreferrer",
        text: p.id_val,
        onclick: function (ev) { ev.stopPropagation(); }
      }));
      var diffParentLive = p.live && isSafeHttps(p.live.url) &&
        p.live.asin.toUpperCase() !== p.id_val.toUpperCase();
      if (diffParentLive) {
        head.appendChild(buildLiveAsinLink(p.live, "Live ASIN: "));
      }
    } else if (p.id_val) {
      head.appendChild(buildIdNode(p));
    } else if (p.live && isSafeHttps(p.live.url)) {
      head.appendChild(buildLiveAsinLink(p.live, "Live ASIN: "));
    } else {
      var noAsinTip = "Omitted from catalog.json to avoid Amazon 101077/100835; " +
        "open any child ASIN link to view the live family on Amazon.";
      head.appendChild(el("span", {
        className: "pill pill-muted",
        title: noAsinTip,
        text: "No Parent ASIN (omitted for upload)"
      }));
    }
    appendStatusPills(head, p);
    var detMount = null;
    var detBtn = el("button", {
      type: "button",
      className: "btn",
      style: "margin-left:auto",
      text: "Show parent details",
      onclick: function () {
        if (detMount) {
          detMount.remove(); detMount = null; detBtn.textContent = "Show parent details";
        } else {
          detMount = el("div", { className: "parent-details" }, buildDetailContent(p));
          card.appendChild(detMount);
          detBtn.textContent = "Hide parent details";
        }
      }
    });
    head.appendChild(detBtn);
    card.appendChild(head);
    card.appendChild(el(
      "div",
      { className: "parent-card-title" },
      el("span", { text: p.title || "(no parent title)" }),
      " ",
      titleLengthPill(p)
    ));
    if (p.highlight) {
      var hCls = p.highlight.length > DATA.limits.highlight ? "pill-err" : "pill-muted";
      var hPill = pill(p.highlight.length + "/" + DATA.limits.highlight, hCls);
      card.appendChild(
        el("div", { className: "hl-line" }, el("span", { text: p.highlight }), " ", hPill)
      );
    }
    return card;
  }

  function cellSeverity(children, idxs) {
    if (idxs.length > 1) return "error";
    if (idxs.some(function (i) { return children[i].severity === "error"; })) return "error";
    var hasWarn = idxs.some(function (i) { return children[i].severity === "warning"; });
    return hasWarn ? "warning" : "ok";
  }

  function buildFamilyBlock(fam, catIdx, openDefault, filtering) {
    var parentMatches = fam.parent ? skuMatchesFilter(fam.parent, catIdx) : false;
    var matchedChildIdx = Object.create(null);
    var matchedChildCount = 0;
    fam.children.forEach(function (c, i) {
      if (skuMatchesFilter(c, catIdx)) { matchedChildIdx[i] = true; matchedChildCount += 1; }
    });
    var totalMatched = (parentMatches ? 1 : 0) + matchedChildCount;
    var hasExtraLiveHazard = state.liveFilter === "hazard" &&
      !state.query && !state.issuesOnly && !state.triageFilter &&
      fam.extra_live_children && fam.extra_live_children.length > 0;
    if (filtering && totalMatched === 0 && !hasExtraLiveHazard) return { block: null, shown: 0 };

    var allRows = (fam.parent ? [fam.parent] : []).concat(fam.children);
    var issueSkus = allRows.filter(function (r) { return r.has_issue; }).length;
    var issPill = issueSkus > 0
      ? pill(plural(issueSkus, "SKU", "SKUs") + " with issues", "pill-warn")
      : pill("Clean", "pill-ok");

    var sumAsinNode = null;
    if (fam.parent && isSafeHttps(fam.parent.product_url)) {
      sumAsinNode = el("a", {
        className: "asin-link",
        href: fam.parent.product_url,
        target: "_blank",
        rel: "noopener noreferrer",
        text: fam.parent.id_val,
        onclick: function (ev) { ev.stopPropagation(); }
      });
    } else if (fam.parent && fam.parent.live && isSafeHttps(fam.parent.live.url)) {
      sumAsinNode = buildLiveAsinLink(fam.parent.live, "Live: ");
    }

    var sumTop = el("div", { className: "summary-top" },
      fam.missing_parent ? pill("MISSING PARENT", "pill-err") : pill("Parent", "pill-info"),
      el("span", { className: "sku-col", text: fam.parent_sku }),
      sumAsinNode,
      fam.theme ? pill(fam.theme, "pill-muted") : null,
      fam.summary ? pill(fam.summary, "pill-muted") : null,
      pill(plural(fam.children.length, "child", "children"), "pill-info"),
      issPill,
      fam.parent && fam.parent.live && fam.parent.live.missing && fam.parent.live.hazard
        ? pill("PARENT MISSING LIVE", "pill-err")
        : null,
      fam.extra_live_children && fam.extra_live_children.length > 0
        ? pill("+" + fam.extra_live_children.length + " extra live", "pill-err")
        : null
    );
    var sumMain = el("div", { className: "summary-main" }, sumTop);
    if (fam.parent && fam.parent.title) {
      sumMain.appendChild(el(
        "div",
        { className: "summary-title" },
        el("span", { text: fam.parent.title }),
        " ",
        titleLengthPill(fam.parent)
      ));
    }

    var det = el(
      "details",
      { className: "family", open: openDefault ? "" : null },
      el("summary", null, sumMain)
    );
    det.appendChild(buildParentCard(fam, parentMatches));
    if (fam.extra_live_children && fam.extra_live_children.length > 0) {
      var extraList = fam.extra_live_children.slice(0, 12).join(", ");
      var moreExtra = fam.extra_live_children.length > 12
        ? (" +" + (fam.extra_live_children.length - 12) + " more")
        : "";
      det.appendChild(el("div", {
        className: "banner",
        style: "margin:.5rem .8rem",
        text: "Extra live children under " + fam.parent_sku + " in CLR (absent from catalog): " +
          extraList + moreExtra
      }));
    }
    if (!fam.children.length) return { block: det, shown: totalMatched };

    var famState = { filterIndices: null, filterLabel: "", activeKey: "" };
    var matrixMount = el("div");
    var filterBarMount = el("div");
    var tableMount = el("div");
    det.appendChild(matrixMount);
    det.appendChild(filterBarMount);
    det.appendChild(tableMount);

    function renderFamilyBody() {
      matrixMount.textContent = "";
      filterBarMount.textContent = "";
      tableMount.textContent = "";

      if (fam.matrix) {
        var mx = fam.matrix;
        var headCells = [el("th", { scope: "col", className: "mx-color", text: "Color / Variant" })]
          .concat(mx.cols.map(function (col) { return el("th", { scope: "col", text: col }); }));
        var mtb = el("tbody");
        mx.rows.forEach(function (row, rIdx) {
          var rowIdxs = [];
          row.cells.forEach(function (c) { c.forEach(function (ci) { rowIdxs.push(ci); }); });
          var rowKey = "row:" + rIdx;
          var rBtn = el("button", {
            type: "button",
            className: "mx-color-btn" + (famState.activeKey === rowKey ? " active" : ""),
            "aria-pressed": famState.activeKey === rowKey ? "true" : "false",
            text: row.label + " (" + rowIdxs.length + ")",
            onclick: function () {
              if (famState.activeKey === rowKey) {
                famState.filterIndices = null; famState.filterLabel = ""; famState.activeKey = "";
              } else {
                famState.filterIndices = rowIdxs;
                famState.filterLabel = row.label === "All"
                  ? "All children"
                  : ("Color: " + row.label);
                famState.activeKey = rowKey;
              }
              renderFamilyBody();
            }
          });
          var trCells = [el("th", { scope: "row", className: "mx-color" }, rBtn)];
          row.cells.forEach(function (idxs, cIdx) {
            if (!idxs.length) {
              trCells.push(el("td", null, el("span", { className: "mx-empty", text: "—" })));
              return;
            }
            var sev = cellSeverity(fam.children, idxs);
            var sevCls = sev === "error" ? "mx-err" : (sev === "warning" ? "mx-warn" : "mx-ok");
            var cls = "mx-cell " + sevCls;
            var cellKey = "cell:" + rIdx + ":" + cIdx;
            if (famState.activeKey === cellKey) cls += " active";
            var anyMatch = idxs.some(function (ci) { return !!matchedChildIdx[ci]; });
            if (filtering && !anyMatch) cls += " dimmed";
            var sym = idxs.length > 1
              ? (idxs.length + "x")
              : (sev === "error" ? "✕" : (sev === "warning" ? "!" : "✓"));
            var tip = idxs.map(function (ci) { return fam.children[ci].sku; }).join(", ");
            trCells.push(el("td", null, el("button", {
              type: "button",
              className: cls,
              "aria-pressed": famState.activeKey === cellKey ? "true" : "false",
              title: row.label + " · " + mx.cols[cIdx] + ": " + tip,
              text: sym,
              onclick: function () {
                if (famState.activeKey === cellKey) {
                  famState.filterIndices = null; famState.filterLabel = ""; famState.activeKey = "";
                } else {
                  famState.filterIndices = idxs;
                  famState.filterLabel = row.label + " · " + mx.cols[cIdx];
                  famState.activeKey = cellKey;
                }
                renderFamilyBody();
              }
            })));
          });
          mtb.appendChild(el("tr", null, trCells));
        });
        var mxTbl = el(
          "table",
          { className: "matrix-table" },
          el("thead", null, el("tr", null, headCells)),
          mtb
        );
        matrixMount.appendChild(el(
          "div",
          { className: "matrix-wrap" },
          el("div", {
            className: "table-wrapper",
            tabindex: "0",
            role: "region",
            "aria-label": "Variation matrix for " + fam.parent_sku
          }, mxTbl)
        ));
      }

      var candidateIdxs = famState.filterIndices
        ? famState.filterIndices
        : fam.children.map(function (_, i) { return i; });
      var visibleIdxs = candidateIdxs.filter(function (ci) { return !!matchedChildIdx[ci]; });

      if (famState.filterLabel) {
        filterBarMount.appendChild(el("div", { className: "fam-filter-bar" },
          pill("Variation filter: " + famState.filterLabel, "pill-info"),
          el("button", {
            type: "button",
            className: "btn",
            text: "Show all children",
            onclick: function () {
              famState.filterIndices = null; famState.filterLabel = ""; famState.activeKey = "";
              renderFamilyBody();
            }
          })
        ));
      }

      if (!visibleIdxs.length) {
        var hiddenMsg = famState.filterIndices && filtering
          ? "Selected variation is hidden by active toolbar filters."
          : (filtering
            ? "No child SKUs match active toolbar filters."
            : "No child SKUs match.");
        var notice = el(
          "div",
          { className: "fam-filter-bar muted" },
          el("span", { text: hiddenMsg })
        );
        if (filtering) {
          notice.appendChild(el("button", {
            type: "button",
            className: "btn",
            text: "Clear toolbar filters",
            onclick: clearToolbarFilters
          }));
        }
        tableMount.appendChild(notice);
        return;
      }

      var autoExp = !!(famState.filterIndices && visibleIdxs.length === 1);
      var rowNodes = [];
      visibleIdxs.forEach(function (ci) {
        var built = buildSkuRow(fam.children[ci], { showRole: false, autoExpand: autoExp });
        if (Array.isArray(built)) built.forEach(function (n) { rowNodes.push(n); });
        else rowNodes.push(built);
      });
      var tbody = el("tbody", null, rowNodes);
      var tbl = el("table", { className: "sku-table" }, skuTableHead(), tbody);
      tableMount.appendChild(el("div", { className: "table-wrapper" }, tbl));
    }

    renderFamilyBody();
    return { block: det, shown: totalMatched };
  }

  function buildReportPanel(m, catIdx) {
    var r = m.report;
    var hasActiveTriage = state.triageFilter && state.triageFilter.catalogIdx === catIdx;
    var needsAttention = !isMulti || r.failed > 0 || r.blocking > 0 || r.actionable > 0 ||
      r.pending > 0 || r.unexplained_skus.length > 0 || r.has_unexplained_summary ||
      r.unknown_statuses.length > 0;
    var det = el("details", {
      className: "triage-panel",
      open: (needsAttention || hasActiveTriage) ? "" : null
    },
      el("summary", null,
        el("strong", { text: "Post-Upload Report (" + r.file + ")" }),
        pill("Processed: " + r.processed, "pill-muted"),
        pill("Succeeded: " + r.succeeded, "pill-ok"),
        pill("Other Errors: " + r.other_errors, r.other_errors > 0 ? "pill-info" : "pill-muted"),
        pill("Failed: " + r.failed, r.failed > 0 ? "pill-err" : "pill-ok")
      )
    );
    var body = el("div", { className: "triage-body" });
    if (r.unknown_statuses.length) {
      body.appendChild(el("div", {
        className: "banner",
        text: "Unrecognized submission status(es): " + r.unknown_statuses.join(", ")
      }));
    }
    if (r.unexplained_skus.length || r.has_unexplained_summary) {
      var uList = r.unexplained_skus
        .map(function (x) { return x.sku + " [" + x.status + "]"; })
        .slice(0, 8)
        .join(", ");
      var uText = r.unexplained_skus.length
        ? ("Unexplained errored SKUs (" + r.unexplained_skus.length + "): " + uList)
        : "Summary counts report failed/other_errors without matching error findings.";
      body.appendChild(el("div", { className: "banner", text: uText }));
    }
    if (r.report_only_skus.length) {
      var extraCount = r.report_only_skus.length - 10;
      var extra = extraCount > 0 ? (" +" + extraCount + " more") : "";
      body.appendChild(el("div", {
        className: "muted",
        text: "In report only (not in catalog for " + m.country + "): " +
          r.report_only_skus.slice(0, 10).join(", ") + extra
      }));
    }
    if (hasActiveTriage) {
      body.appendChild(el("div", { style: "margin-top:.35rem" },
        pill("Filtered to: " + state.triageFilter.label, "pill-info"),
        el("button", {
          type: "button",
          className: "btn",
          text: "Clear group filter",
          onclick: function () { state.triageFilter = null; renderMarket(); }
        })
      ));
    }
    var primary = r.groups.filter(function (g) {
      return g.disp === "blocking" || g.disp === "actionable" || g.disp === "pending";
    });
    var secondary = r.groups.filter(function (g) {
      return g.disp === "untouched" || g.disp === "advisory";
    });
    primary.forEach(function (g) {
      var lbl = g.disp.toUpperCase() + " (" + g.prov + ") " + g.code + " | " + g.grp;
      var isAct = hasActiveTriage && state.triageFilter.key === lbl;
      var counts = "(" + plural(g.skus.length, "SKU", "SKUs") + ", " +
        plural(g.raw_count, "row", "rows") + ")";
      body.appendChild(el("div", {
        className: "triage-item" + (isAct ? " active-filter" : ""),
        onclick: function () {
          if (isAct) {
            state.triageFilter = null;
          } else {
            var sset = Object.create(null);
            g.skus.forEach(function (k) { sset[k] = true; });
            state.triageFilter = { catalogIdx: catIdx, key: lbl, label: lbl, skus: sset };
          }
          renderMarket();
        }
      },
        pill(g.disp.toUpperCase() + " | " + g.prov, dispPillClass(g.disp)),
        el("strong", { text: g.code + " " + g.grp }),
        el("span", { className: "muted", text: counts + " — " + g.msg.slice(0, 140) })
      ));
    });
    if (secondary.length) {
      var secLbl = "Untouched & Advisory groups (" + secondary.length + ")";
      var secDet = el(
        "details",
        { style: "margin-top:.4rem" },
        el("summary", { className: "muted", text: secLbl })
      );
      secondary.forEach(function (g) {
        var line = "[" + g.disp.toUpperCase() + "] " + g.code + " | " + g.grp +
          " (" + plural(g.skus.length, "SKU", "SKUs") + ", " +
          plural(g.raw_count, "row", "rows") + ")";
        secDet.appendChild(
          el("div", { className: "muted", style: "padding:.15rem .4rem", text: line })
        );
      });
      body.appendChild(secDet);
    }
    det.appendChild(body);
    return det;
  }

  function buildLivePanel(m) {
    var lv = m.live;
    var srcBits = [];
    if (lv.clr_source) srcBits.push(lv.clr_source);
    if (lv.all_listings_source) srcBits.push(lv.all_listings_source);
    var det = el("details", {
      className: "triage-panel",
      open: lv.hazards > 0 ? "" : null
    },
      el("summary", null,
        el("strong", { text: "Live Ground-Truth (" + srcBits.join(" + ") + ")" }),
        pill("Matched: " + lv.matched + "/" + m.total_skus, "pill-muted"),
        lv.hazards > 0
          ? pill(plural(lv.hazards, "hazard", "hazards"), "pill-err")
          : pill("0 hazards", "pill-ok"),
        lv.new_count > 0 ? pill("+" + lv.new_count + " new", "pill-info") : null,
        lv.copy_diffs > 0
          ? pill(plural(lv.copy_diffs, "copy diff", "copy diffs"), "pill-info")
          : null,
        !lv.clr_source ? pill("All Listings only (no CLR)", "pill-muted") : null
      )
    );
    var body = el("div", { className: "triage-body" });
    var lines = [];
    if (lv.pt_diffs > 0) lines.push("product_type mismatches: " + lv.pt_diffs + " SKU(s)");
    if (lv.parent_diffs > 0) {
      lines.push("parent/parentage mismatches: " + lv.parent_diffs + " SKU(s)");
    }
    if (lv.asin_diffs > 0) lines.push("ASIN mismatches: " + lv.asin_diffs + " SKU(s)");
    if (lv.missing > 0 && lv.new_count === 0) {
      lines.push("Missing from live snapshot: " + lv.missing + " SKU(s)");
    }
    if (lv.new_count > 0) {
      lines.push("New listings absent from live (full_update): " + lv.new_count + " SKU(s)");
    }
    if (lv.al_only > 0) {
      lines.push("In All Listings only (absent from CLR): " + lv.al_only + " SKU(s)");
    }
    if (lv.extra_children > 0) {
      lines.push("Extra live CLR children under managed parents: " + lv.extra_children);
    }
    if (lv.copy_diffs > 0) {
      lines.push("Title/color diffs vs live CLR: " + lv.copy_diffs + " SKU(s)");
    }
    if (lines.length) {
      body.appendChild(el("div", { className: "muted", text: lines.join(" · ") }));
    } else {
      body.appendChild(
        el("div", { className: "muted", text: "All tracked live fields match catalog." })
      );
    }
    if (lv.missing_parents.length) {
      body.appendChild(el("div", {
        className: "banner",
        style: "margin-top:.4rem",
        text: "Parent SKU(s) absent from live " + m.country + " snapshot: " +
          lv.missing_parents.join(", ")
      }));
    }
    det.appendChild(body);
    return det;
  }

  function renderMarket() {
    marketMount.textContent = "";
    if (!DATA.all_countries.length) return;
    var cc = state.activeCountry;
    var actIdxs = activeCatalogIndices();
    var presentIdxs = actIdxs.filter(function (i) { return !!DATA.catalogs[i]._byCountry[cc]; });

    if (!presentIdxs.length && state.activeCatalogIdx !== null) {
      var selCat = DATA.catalogs[state.activeCatalogIdx];
      var msg = selCat.name + " has no SKUs in " + cc + ".";
      var bnr = el("div", { className: "banner" }, el("span", { text: msg + " " }));
      if (isMulti) {
        bnr.appendChild(el("button", {
          type: "button",
          className: "btn",
          text: "Show all product lines in " + cc,
          onclick: function () { selectCatalog(null); }
        }));
      }
      marketMount.appendChild(bnr);
      shownCountEl.textContent = "Showing 0 of 0 SKUs (" + cc + ")";
      return;
    }

    var filtering = !!(state.query || state.issuesOnly || state.liveFilter || state.triageFilter);
    var totalFamsInView = 0;
    var totalSkusInView = 0;
    presentIdxs.forEach(function (i) {
      var m = DATA.catalogs[i]._byCountry[cc];
      totalFamsInView += m.families.length;
      totalSkusInView += m.total_skus;
    });
    var autoOpenFams = filtering || totalFamsInView <= 2;

    var shown = 0;
    var renderedSections = 0;

    presentIdxs.forEach(function (catIdx) {
      var cat = DATA.catalogs[catIdx];
      var m = cat._byCountry[cc];
      var secBlocks = [];
      var secShown = 0;

      m.families.forEach(function (fam) {
        var built = buildFamilyBlock(fam, catIdx, autoOpenFams, filtering);
        if (built.block) { secShown += built.shown; secBlocks.push(built.block); }
      });

      if (m.standalones.length) {
        var visStand = m.standalones.filter(function (s) { return skuMatchesFilter(s, catIdx); });
        if (!filtering || visStand.length) {
          secShown += visStand.length;
          var standIssues = m.standalones.filter(function (r) { return r.has_issue; }).length;
          var sIssPill = standIssues > 0
            ? pill(plural(standIssues, "SKU", "SKUs") + " with issues", "pill-warn")
            : pill("Clean", "pill-ok");
          var sDet = el("details", { className: "family", open: "" },
            el("summary", null,
              el("span", { text: "Standalone SKUs" }),
              pill(plural(m.standalones.length, "SKU", "SKUs"), "pill-info"),
              sIssPill
            )
          );
          var stb = el("tbody", null, visStand.map(function (s) { return buildSkuRow(s); }));
          var stbl = el("table", { className: "sku-table" }, skuTableHead(), stb);
          sDet.appendChild(el("div", { className: "table-wrapper" }, stbl));
          secBlocks.push(sDet);
        }
      }

      var hasTriageHere = state.triageFilter && state.triageFilter.catalogIdx === catIdx;
      if (filtering && !secBlocks.length && !hasTriageHere) return;

      shown += secShown;
      renderedSections += 1;

      if (isMulti && state.activeCatalogIdx === null) {
        marketMount.appendChild(el("h3", { className: "cat-heading" },
          el("span", { text: cat.name }),
          pill(plural(m.total_skus, "SKU", "SKUs"), "pill-muted"),
          m.template_name ? pill(m.template_name, "pill-muted") : null
        ));
      }
      if (m.unscoped_val.length) {
        var uBanner = el(
          "div",
          { className: "banner" },
          el("strong", { text: "Batch validation issues: " })
        );
        m.unscoped_val.forEach(function (i) {
          var uMsg = "[" + i.sev.toUpperCase() + ":" + i.code + "] " + i.attr + ": " + i.msg;
          uBanner.appendChild(el("div", { text: uMsg }));
        });
        marketMount.appendChild(uBanner);
      }
      if (m.live) marketMount.appendChild(buildLivePanel(m));
      if (m.report) marketMount.appendChild(buildReportPanel(m, catIdx));
      secBlocks.forEach(function (b) { marketMount.appendChild(b); });
    });

    if (!renderedSections) {
      var emptyDiv = el(
        "div",
        { className: "banner" },
        el("span", { text: "No SKUs match the current filter. " })
      );
      if (isMulti && state.activeCatalogIdx !== null) {
        var otherMatches = 0;
        DATA.catalogs.forEach(function (c, i) {
          if (i !== state.activeCatalogIdx) otherMatches += countMatchesInMarket(c, cc);
        });
        if (otherMatches > 0) {
          emptyDiv.appendChild(el("span", {
            text: plural(otherMatches, "match", "matches") + " in other product lines. "
          }));
          emptyDiv.appendChild(el("button", {
            type: "button",
            className: "btn",
            text: "Show all lines",
            onclick: function () { selectCatalog(null); }
          }));
        }
      }
      marketMount.appendChild(emptyDiv);
    }
    shownCountEl.textContent = "Showing " + shown + " of " + totalSkusInView + " SKUs (" + cc + ")";
  }

  function renderAll() {
    renderBrandOverview();
    renderOverview();
    renderGaps();
    renderChips();
    renderMarket();
  }

  initControls();
  renderAll();
})();
"""


def _header_meta_and_unmatched(board: BoardReview, generated_at: str) -> tuple[str, str]:
    if len(board.catalogs) == 1:
        rev = board.catalogs[0]
        bits = [
            f"Action: {rev.record_action}",
            f"Profile: {rev.profile_name or 'none'}",
            f"Generated: {generated_at}",
        ]
        if rev.exclude_prefixes:
            bits.append("Excluded prefixes: " + ", ".join(rev.exclude_prefixes))
        unmatched = list(rev.unmatched_inputs)
    else:
        bits = [
            f"{len(board.catalogs)} product lines",
            f"{len(board.all_countries)} markets",
            f"{board.total_sku_market_rows} SKU-market rows",
            f"Generated: {generated_at}",
        ]
        unmatched = [
            f"[{c.catalog_name}] {note}" for c in board.catalogs for note in c.unmatched_inputs
        ]
    meta_html = "".join(f"<span>{html.escape(b)}</span>" for b in bits)
    unmatched_html = ""
    if unmatched:
        items = "".join(f"<div>{html.escape(u)}</div>" for u in unmatched)
        unmatched_html = f'<div class="banner"><strong>Unmatched inputs:</strong>{items}</div>'
    return meta_html, unmatched_html


def render_board_html(board: BoardReview) -> str:
    """Render a `BoardReview` (1 or more catalogs) into a single offline HTML document."""
    payload = _build_board_payload(board)
    prefix = "Catalog Board" if len(board.catalogs) > 1 else "Catalog Review"
    title = html.escape(f"{prefix} — {board.board_name}", quote=True)
    meta_html, unmatched_html = _header_meta_and_unmatched(board, payload["generated_at"])
    json_blob = _safe_json_for_script(payload)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="light dark">\n'
        f"<title>{title}</title>\n"
        f"<style>{_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        "<header>\n"
        f"<h1>{title}</h1>\n"
        f'<div class="meta">{meta_html}</div>\n'
        f"{unmatched_html}\n"
        "</header>\n"
        '<noscript><div class="banner">'
        "Enable JavaScript in Chrome or Edge to view the interactive catalog review tables."
        "</div></noscript>\n"
        '<main id="app"></main>\n'
        f'<script id="review-data" type="application/json">{json_blob}</script>\n'
        f"<script>{_JS}</script>\n"
        "</body>\n"
        "</html>\n"
    )


def render_review_html(review: CatalogReview) -> str:
    """Render a single `CatalogReview` into a standalone offline HTML document."""
    return render_board_html(BoardReview(board_name=review.catalog_name, catalogs=(review,)))
