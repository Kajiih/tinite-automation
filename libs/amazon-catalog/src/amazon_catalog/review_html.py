"""Offline self-contained HTML renderer for `CatalogReview` snapshots (pure stdlib)."""

from __future__ import annotations

import html
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from amazon_catalog.validator import MAX_BACKEND_KEYWORD_BYTES, MAX_HIGHLIGHT, MAX_TITLE_MODULAR

if TYPE_CHECKING:
    from amazon_catalog.review import CatalogReview, MarketReview, ReviewSku, VariationFamily

_JSON_SCRIPT_ESCAPES = str.maketrans({
    "<": "\\u003c",
    ">": "\\u003e",
    "&": "\\u0026",
    "\u2028": "\\u2028",
    "\u2029": "\\u2029",
})


def _safe_json_for_script(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return raw.translate(_JSON_SCRIPT_ESCAPES)


def _serialize_sku(sku: ReviewSku) -> dict[str, Any]:
    size_text, size_excl = sku.size_display
    id_type, id_val = sku.product_id
    return {
        "sku": sku.sku,
        "role": sku.role,
        "color": sku.color,
        "size": size_text,
        "size_excl": size_excl,
        "title": sku.title,
        "highlight": sku.highlight,
        "id_type": id_type,
        "id_val": id_val,
        "bullets": list(sku.bullets),
        "description": sku.description,
        "manual_url": sku.manual_url,
        "kw_bytes": sku.backend_keywords_bytes,
        "outcome": sku.upload_outcome,
        "unexplained_err": sku.has_unexplained_report_error,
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


def _serialize_family(fam: VariationFamily) -> dict[str, Any]:
    return {
        "parent_sku": fam.parent_sku,
        "missing_parent": fam.is_missing_parent,
        "theme": fam.variation_theme,
        "parent": _serialize_sku(fam.parent) if fam.parent is not None else None,
        "children": [_serialize_sku(c) for c in fam.children],
    }


def _serialize_market(m: MarketReview) -> dict[str, Any]:
    rep = m.report
    rep_data: dict[str, Any] | None = None
    if rep is not None:
        groups = rep.grouped_findings
        rep_data = {
            "file": rep.path.name,
            "timestamp": rep.timestamp,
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
        "families": [_serialize_family(f) for f in m.families],
        "standalones": [_serialize_sku(s) for s in m.standalones],
    }


def _build_payload(review: CatalogReview) -> dict[str, Any]:
    return {
        "catalog_name": review.catalog_name,
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "record_action": review.record_action,
        "profile_name": review.profile_name,
        "exclude_prefixes": list(review.exclude_prefixes),
        "unmatched_inputs": list(review.unmatched_inputs),
        "limits": {
            "title_modular": MAX_TITLE_MODULAR,
            "highlight": MAX_HIGHLIGHT,
            "backend_keywords_bytes": MAX_BACKEND_KEYWORD_BYTES,
        },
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
.chips { display: flex; flex-wrap: wrap; gap: .35rem; }
.chip, .btn {
  border: 1px solid var(--border); background: var(--surface-alt); color: var(--text);
  padding: .3rem .65rem; border-radius: 6px; cursor: pointer; font-size: .85rem;
}
.chip[aria-pressed="true"] {
  background: var(--accent); color: #fff; border-color: var(--accent);
}
input[type="search"] {
  padding: .32rem .6rem; border-radius: 6px; border: 1px solid var(--border);
  background: var(--bg); color: var(--text); min-width: 220px; font-size: .88rem;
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
.triage-panel {
  margin: .6rem 0 .85rem; padding: .65rem .8rem; border: 1px solid var(--border);
  border-radius: 8px; background: var(--surface);
}
.triage-item {
  display: flex; flex-wrap: wrap; align-items: baseline; gap: .4rem;
  padding: .25rem .35rem; border-radius: 4px; cursor: pointer;
}
.triage-item:hover { background: var(--surface-alt); }
.triage-item.active-filter { outline: 1px solid var(--accent); background: var(--info-bg); }
.muted { color: var(--muted); }
.zero-cell { background: var(--err-bg); color: var(--err-fg); font-weight: 600; }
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

  function pill(text, cls) {
    return el("span", { className: "pill " + cls, text: text });
  }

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

  function skuTableHead() {
    var cols = ["SKU", "Color · Size", "Title & Highlight", "ID", "Status & Findings"];
    return el(
      "thead",
      null,
      el("tr", null, cols.map(function (h) { return el("th", { scope: "col", text: h }); }))
    );
  }

  var state = {
    marketIdx: 0,
    query: "",
    issuesOnly: false,
    skuFilterSet: null,
    skuFilterLabel: ""
  };
  for (var mi = 0; mi < DATA.markets.length; mi++) {
    if (DATA.markets[mi].has_issue) { state.marketIdx = mi; break; }
  }

  var overviewMount = el("section", { "aria-label": "Market overview" });
  var gapsMount = el("section", { "aria-label": "Cross-market coverage gaps" });
  var controlsMount = el("div");
  var marketMount = el("section", { "aria-label": "Market catalog inspector" });

  root.appendChild(overviewMount);
  root.appendChild(gapsMount);
  root.appendChild(controlsMount);
  root.appendChild(marketMount);

  function renderOverview() {
    overviewMount.textContent = "";
    if (!DATA.markets.length) {
      overviewMount.appendChild(
        el("div", { className: "banner", text: "Catalog contains no items." })
      );
      return;
    }
    var anyRep = DATA.markets.some(function (m) { return !!m.report; });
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

    var tbody = el("tbody");
    DATA.markets.forEach(function (m, idx) {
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
        className: "clickable-row" + (idx === state.marketIdx ? " active-market" : ""),
        onclick: function () {
          state.marketIdx = idx;
          state.skuFilterSet = null;
          state.skuFilterLabel = "";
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
        if (!m.report) {
          rtd.appendChild(el("span", { className: "muted", text: "No report" }));
        } else {
          var r = m.report;
          var hasUnexp = !!(r.unexplained_skus.length || r.has_unexplained_summary);
          if (r.failed > 0) {
            rtd.appendChild(pill(plural(r.failed, "failed SKU", "failed SKUs"), "pill-err"));
          } else if (!hasUnexp && r.blocking === 0) {
            rtd.appendChild(pill("0 failed SKUs", "pill-ok"));
          }
          if (r.blocking > 0) {
            rtd.appendChild(
              pill(plural(r.blocking, "blocking group", "blocking groups"), "pill-err")
            );
          }
          if (hasUnexp) rtd.appendChild(pill("Unexplained error", "pill-err"));
          if (r.unknown_statuses.length) rtd.appendChild(pill("Unknown status", "pill-warn"));
          if (r.actionable > 0) {
            rtd.appendChild(
              pill(plural(r.actionable, "actionable group", "actionable groups"), "pill-warn")
            );
          }
          if (r.pending > 0) {
            rtd.appendChild(
              pill(plural(r.pending, "pending group", "pending groups"), "pill-info")
            );
          }
          if (r.untouched > 0) {
            rtd.appendChild(
              pill(plural(r.untouched, "untouched group", "untouched groups"), "pill-muted")
            );
          }
        }
        tr.appendChild(rtd);
      }
      tbody.appendChild(tr);
    });

    overviewMount.appendChild(el("h2", { id: "overview-cap", text: "Market Overview" }));
    var headRow = el("tr", null, headers.map(function (h) {
      return el("th", { scope: "col", text: h });
    }));
    overviewMount.appendChild(
      el("div", {
        className: "table-wrapper",
        tabindex: "0",
        role: "region",
        "aria-labelledby": "overview-cap"
      }, el("table", null, el("thead", null, headRow), tbody))
    );
  }

  function renderGaps() {
    gapsMount.textContent = "";
    if (!DATA.coverage_gaps.length) return;
    var ccs = DATA.markets
      .filter(function (m) { return m.sellable > 0; })
      .map(function (m) { return m.country; });
    var truncNote = DATA.coverage_gaps.length > 40 ? ", showing top 40 by spread" : "";
    var titleText = "Cross-Market Attribute Coverage Gaps (" +
      DATA.coverage_gaps.length + " attributes vary across markets" + truncNote + ")";
    var gapOpen = DATA.coverage_gaps.length <= 15 ? "" : null;
    var det = el("details", { className: "family", open: gapOpen },
      el("summary", null, el("span", { text: titleText }), pill("Sellable SKU fill %", "pill-info"))
    );
    var tbody = el("tbody");
    DATA.coverage_gaps.slice(0, 40).forEach(function (g) {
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
    det.appendChild(
      el("div", {
        className: "table-wrapper",
        tabindex: "0",
        role: "region",
        "aria-label": "Coverage gaps"
      }, el("table", null, el("thead", null, el("tr", null, gapHeads)), tbody))
    );
    gapsMount.appendChild(det);
  }

  function skuMatchesFilter(s) {
    if (state.skuFilterSet && !state.skuFilterSet[s.sku]) return false;
    if (state.issuesOnly && !s.has_issue) return false;
    if (state.query) {
      var q = state.query;
      var hay = [s.sku, s.title, s.highlight, s.color, s.size, s.id_val].join(" ").toLowerCase();
      var codeHit =
        s.val_issues.some(function (i) { return i.code.toLowerCase().indexOf(q) !== -1; }) ||
        s.rep_findings.some(function (f) { return f.code.toLowerCase().indexOf(q) !== -1; });
      if (hay.indexOf(q) === -1 && !codeHit) return false;
    }
    return true;
  }

  function dispPillClass(disp) {
    if (disp === "blocking") return "pill-err";
    if (disp === "actionable") return "pill-warn";
    if (disp === "pending") return "pill-info";
    return "pill-muted";
  }

  function buildDetailRow(s) {
    var grid = el("div", { className: "detail-grid" });

    var copyBox = el("div", { className: "detail-box" }, el("h4", { text: "Copy & Compliance" }));
    if (s.bullets.length) {
      copyBox.appendChild(
        el("div", { className: "muted", text: "Bullets (" + s.bullets.length + "):" })
      );
      var bItems = s.bullets.map(function (b) { return el("li", { text: b }); });
      copyBox.appendChild(el("ul", null, bItems));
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
          href: s.manual_url,
          target: "_blank",
          rel: "noopener",
          text: s.manual_url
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
        ul.appendChild(
          el("li", null, pill(lbl, dispPillClass(f.disp)), " " + f.attr + ": " + f.msg)
        );
      });
      issBox.appendChild(ul);
      grid.appendChild(issBox);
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

    return el("tr", { className: "detail-row" }, el("td", { colspan: "5" }, grid, allDet));
  }

  function buildSkuRow(s) {
    var roleBadge = s.role === "parent"
      ? pill("Parent", "pill-info")
      : (s.role === "child" ? pill("Child", "pill-muted") : pill("Standalone", "pill-muted"));
    var sizeCell = el("td");
    var cs = [s.color, s.size].filter(Boolean).join(" · ");
    sizeCell.appendChild(el("span", { text: cs || "-" }));
    if (s.size && s.size_excl) {
      sizeCell.appendChild(el("span", null, " ", pill("excluded", "pill-muted")));
    }

    var titleCell = el("td");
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
    var tPill = pill(tLen + "/" + DATA.limits.title_modular, tCls);
    titleCell.appendChild(
      el("div", null, el("span", { text: s.title || "(no title)" }), " ", tPill)
    );
    if (s.highlight) {
      var hCls = s.highlight.length > DATA.limits.highlight ? "pill-err" : "pill-muted";
      var hPill = pill(s.highlight.length + "/" + DATA.limits.highlight, hCls);
      titleCell.appendChild(
        el("div", { className: "hl-line" }, el("span", { text: s.highlight }), " ", hPill)
      );
    }

    var idText = s.id_val ? ((s.id_type ? s.id_type + ": " : "") + s.id_val) : (s.id_type || "-");
    var statusCell = el("td");
    if (s.outcome) {
      var oCls = s.outcome === "failed" || s.outcome === "unknown"
        ? "pill-err"
        : (s.outcome === "succeeded" ? "pill-ok" : "pill-info");
      statusCell.appendChild(pill(formatOutcome(s.outcome), oCls));
    }
    if (s.unexplained_err) {
      statusCell.appendChild(pill("Unexplained error", "pill-err"));
    }
    s.val_issues.forEach(function (i) {
      statusCell.appendChild(pill(i.code, i.sev === "error" ? "pill-err" : "pill-warn"));
    });
    var untouchedCount = 0;
    s.rep_findings.forEach(function (f) {
      if (f.disp === "untouched" || f.disp === "advisory") { untouchedCount += f.n; return; }
      statusCell.appendChild(pill(f.code + (f.n > 1 ? " x" + f.n : ""), dispPillClass(f.disp)));
    });
    if (untouchedCount > 0) {
      statusCell.appendChild(pill("+" + untouchedCount + " untouched/advisory", "pill-muted"));
    }

    var detailRow = null;
    var tr = el("tr", {
      className: "clickable-row",
      onclick: function () {
        if (window.getSelection && window.getSelection().toString()) return;
        if (detailRow) { detailRow.remove(); detailRow = null; }
        else { detailRow = buildDetailRow(s); tr.insertAdjacentElement("afterend", detailRow); }
      }
    },
      el("td", { className: "sku-col" }, roleBadge, " ", el("span", { text: s.sku })),
      sizeCell,
      titleCell,
      el("td", { className: "sku-col", text: idText }),
      statusCell
    );
    return tr;
  }

  function renderControls() {
    controlsMount.textContent = "";
    if (!DATA.markets.length) return;
    var chips = el("div", { className: "chips" }, DATA.markets.map(function (m, idx) {
      return el("button", {
        type: "button",
        className: "chip",
        "aria-pressed": idx === state.marketIdx ? "true" : "false",
        text: m.country + (m.has_issue ? " !" : ""),
        onclick: function () {
          state.marketIdx = idx;
          state.skuFilterSet = null;
          state.skuFilterLabel = "";
          renderAll();
        }
      });
    }));

    var search = el("input", {
      type: "search",
      placeholder: "Filter SKU, title, ID, error code...",
      value: state.query,
      oninput: function (ev) {
        state.query = ev.target.value.trim().toLowerCase();
        renderMarket();
      }
    });

    var issToggle = el("label", { className: "toggle" },
      el("input", {
        type: "checkbox",
        checked: state.issuesOnly ? "" : null,
        onchange: function (ev) { state.issuesOnly = ev.target.checked; renderMarket(); }
      }),
      el("span", { text: "Issues only" })
    );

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

    var countSpan = el("span", { className: "count-note", id: "shown-count" });
    controlsMount.appendChild(
      el("div", { className: "toolbar" }, chips, search, issToggle, toggleAllBtn, countSpan)
    );
  }

  function buildReportPanel(m) {
    var r = m.report;
    var tsNote = r.timestamp ? (" · " + r.timestamp) : "";
    var repTitle = "Post-Upload Report (" + r.file + tsNote + "): ";
    var tp = el("div", { className: "triage-panel" },
      el("div", null,
        el("strong", { text: repTitle }),
        pill("Processed: " + r.processed, "pill-muted"),
        pill("Succeeded: " + r.succeeded, "pill-ok"),
        pill("Other Errors: " + r.other_errors, r.other_errors > 0 ? "pill-info" : "pill-muted"),
        pill("Failed: " + r.failed, r.failed > 0 ? "pill-err" : "pill-ok")
      )
    );
    if (r.unknown_statuses.length) {
      tp.appendChild(el("div", {
        className: "banner",
        text: "Unrecognized submission status(es): " + r.unknown_statuses.join(", ")
      }));
    }
    if (r.unexplained_skus.length || r.has_unexplained_summary) {
      var uText = r.unexplained_skus.length
        ? ("Unexplained errored SKUs (" + r.unexplained_skus.length + "): " +
          r.unexplained_skus
            .map(function (x) { return x.sku + " [" + x.status + "]"; })
            .slice(0, 8)
            .join(", "))
        : "Summary counts report failed/other_errors without matching error findings.";
      tp.appendChild(el("div", { className: "banner", text: uText }));
    }
    if (r.report_only_skus.length) {
      var extraCount = r.report_only_skus.length - 10;
      var extra = extraCount > 0 ? (" +" + extraCount + " more") : "";
      tp.appendChild(el("div", {
        className: "muted",
        text: "In report only (not in catalog for " + m.country + "): " +
          r.report_only_skus.slice(0, 10).join(", ") + extra
      }));
    }
    if (state.skuFilterLabel) {
      tp.appendChild(el("div", { style: "margin-top:.35rem" },
        pill("Filtered to: " + state.skuFilterLabel, "pill-info"),
        el("button", {
          type: "button",
          className: "btn",
          text: "Clear group filter",
          onclick: function () {
            state.skuFilterSet = null;
            state.skuFilterLabel = "";
            renderMarket();
          }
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
      var counts = "(" + plural(g.skus.length, "SKU", "SKUs") + ", " +
        plural(g.raw_count, "row", "rows") + ")";
      var note = counts + " — " + g.msg.slice(0, 140);
      tp.appendChild(el("div", {
        className: "triage-item" + (state.skuFilterLabel === lbl ? " active-filter" : ""),
        onclick: function () {
          if (state.skuFilterLabel === lbl) {
            state.skuFilterSet = null;
            state.skuFilterLabel = "";
          } else {
            var sset = Object.create(null);
            g.skus.forEach(function (k) { sset[k] = true; });
            state.skuFilterSet = sset;
            state.skuFilterLabel = lbl;
          }
          renderMarket();
        }
      },
        pill(g.disp.toUpperCase() + " | " + g.prov, dispPillClass(g.disp)),
        el("strong", { text: g.code + " " + g.grp }),
        el("span", { className: "muted", text: note })
      ));
    });
    if (secondary.length) {
      var secTitle = "Untouched & Advisory groups (" + secondary.length + ")";
      var secDet = el(
        "details",
        { style: "margin-top:.4rem" },
        el("summary", { className: "muted", text: secTitle })
      );
      secondary.forEach(function (g) {
        var line = "[" + g.disp.toUpperCase() + "] " + g.code + " | " + g.grp +
          " (" + plural(g.skus.length, "SKU", "SKUs") + ", " +
          plural(g.raw_count, "row", "rows") + ")";
        secDet.appendChild(
          el("div", { className: "muted", style: "padding:.15rem .4rem", text: line })
        );
      });
      tp.appendChild(secDet);
    }
    return tp;
  }

  function renderMarket() {
    marketMount.textContent = "";
    if (!DATA.markets.length) return;
    var m = DATA.markets[state.marketIdx];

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

    if (m.report) marketMount.appendChild(buildReportPanel(m));

    var shown = 0;
    var filtering = !!(state.query || state.issuesOnly || state.skuFilterSet);
    var blocks = [];

    m.families.forEach(function (fam) {
      var rows = (fam.parent ? [fam.parent] : []).concat(fam.children);
      var visible = rows.filter(skuMatchesFilter);
      if (filtering && !visible.length) return;
      shown += visible.length;

      var issueSkus = rows.filter(function (r) { return r.has_issue; }).length;
      var issPill = issueSkus > 0
        ? pill(plural(issueSkus, "SKU", "SKUs") + " with issues", "pill-warn")
        : pill("Clean", "pill-ok");
      var isOpen = (filtering || m.families.length <= 2) ? "" : null;
      var det = el("details", { className: "family", open: isOpen },
        el("summary", null,
          el("span", { className: "sku-col", text: fam.parent_sku }),
          fam.missing_parent ? pill("MISSING PARENT", "pill-err") : null,
          fam.theme ? pill(fam.theme, "pill-muted") : null,
          pill(plural(fam.children.length, "child", "children"), "pill-info"),
          issPill
        )
      );
      var tb = el("tbody", null, visible.map(buildSkuRow));
      var tbl = el("table", { className: "sku-table" }, skuTableHead(), tb);
      det.appendChild(el("div", { className: "table-wrapper" }, tbl));
      blocks.push(det);
    });

    if (m.standalones.length) {
      var visStand = m.standalones.filter(skuMatchesFilter);
      if (!filtering || visStand.length) {
        shown += visStand.length;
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
        var stb = el("tbody", null, visStand.map(buildSkuRow));
        var stbl = el("table", { className: "sku-table" }, skuTableHead(), stb);
        sDet.appendChild(el("div", { className: "table-wrapper" }, stbl));
        blocks.push(sDet);
      }
    }

    if (!blocks.length) {
      marketMount.appendChild(
        el("div", { className: "banner", text: "No SKUs match the current filter." })
      );
    } else {
      blocks.forEach(function (b) { marketMount.appendChild(b); });
    }
    var cntEl = document.getElementById("shown-count");
    if (cntEl) {
      cntEl.textContent = "Showing " + shown + " of " + m.total_skus + " SKUs (" + m.country + ")";
    }
  }

  function renderAll() {
    renderOverview();
    renderControls();
    renderMarket();
  }

  renderGaps();
  renderAll();
})();
"""


def render_review_html(review: CatalogReview) -> str:
    """Render a `CatalogReview` snapshot into a single offline self-contained HTML document."""
    payload = _build_payload(review)
    title = html.escape(f"Catalog Review — {review.catalog_name}", quote=True)
    meta_bits = [
        f"Action: {review.record_action}",
        f"Profile: {review.profile_name or 'none'}",
        f"Generated: {payload['generated_at']}",
    ]
    if review.exclude_prefixes:
        meta_bits.append("Excluded prefixes: " + ", ".join(review.exclude_prefixes))
    meta_html = "".join(f"<span>{html.escape(b)}</span>" for b in meta_bits)

    unmatched_html = ""
    if review.unmatched_inputs:
        items = "".join(f"<div>{html.escape(u)}</div>" for u in review.unmatched_inputs)
        unmatched_html = f'<div class="banner"><strong>Unmatched inputs:</strong>{items}</div>'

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
