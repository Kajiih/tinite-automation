"""CLI for amazon-catalog (`inspect`, `import`, `diff`, `compile`, `report`, `review`, `board`)."""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from amazon_catalog.board import build_board_from_manifest
from amazon_catalog.catalog import Catalog
from amazon_catalog.compiler import compile_to_template, diff_catalog_vs_template
from amazon_catalog.importer import import_workbook
from amazon_catalog.live import (
    merge_live_snapshots,
    parse_all_listings_report,
    parse_clr,
)
from amazon_catalog.profile import load_profile
from amazon_catalog.report import parse_processing_summary
from amazon_catalog.review import build_catalog_review
from amazon_catalog.review_html import render_board_html, render_review_html
from amazon_catalog.schema import load_template_schema

if TYPE_CHECKING:
    from amazon_catalog.live import LiveMarketSnapshot
    from amazon_catalog.profile import CatalogProfile
    from amazon_catalog.report import FindingGroup, ProcessingReport, SkuSubmissionStatus
    from amazon_catalog.review import MarketReview

_COUNTRY_ARG_RE = re.compile(r"^[A-Z]{2}$")

_MAX_SAMPLE_SKUS = 3
_MAX_SAMPLE_ATTRS = 3
_MAX_SAMPLE_MSG_CHARS = 160


def _cmd_inspect(args: argparse.Namespace) -> int:
    schema = load_template_schema(Path(args.template))
    aliased = sum(1 for c in schema.columns_by_index.values() if c.aliases.canonical_to_localized)
    mkt_id = schema.marketplace_id or "n/a"
    lang = schema.language_tag or "n/a"
    print(f"File:        {schema.path.name}")
    print(f"Format:      {schema.fmt} (sheet={schema.sheet_name!r}, data_row={schema.data_row})")
    print(f"Marketplace: {schema.country} ({mkt_id}, lang={lang})")
    print(f"ProductType: {', '.join(schema.product_types) or 'n/a'}")
    print(f"Timestamp:   {schema.timestamp or 'n/a'}")
    print(f"Columns:     {len(schema.columns_by_index)} (aliased={aliased})")
    print(f"OOXML:       has_vba={schema.has_vba}, macro_ct={schema.is_macro_content_type}")
    return 0


def _cmd_import(args: argparse.Namespace) -> int:
    res = import_workbook(Path(args.source), country=args.country, catalog_name=args.name or "")
    out = Path(args.output)
    if args.into:
        base_path = Path(args.into)
        base = Catalog.load_json(base_path) if base_path.exists() else Catalog(name=args.name or "")
        divergences = base.merge_from(res.catalog)
        base.save_json(out)
        print(
            f"Merged {len(res.catalog.items)} SKU(s) from {res.source_schema.fmt} -> {out} "
            f"(total={len(base.items)})"
        )
        for note in divergences:
            print(f"  [SHARED_DIVERGENCE] {note}")
    else:
        res.catalog.save_json(out)
        print(f"Imported {len(res.catalog.items)} SKU(s) from {res.source_schema.fmt} -> {out}")
    if res.unmapped_columns:
        cols = ", ".join(res.unmapped_columns)
        print(f"Unmapped legacy columns ({len(res.unmapped_columns)}): {cols}")
    return 0


def _load_optional_profile(raw: str | None) -> CatalogProfile | None:
    if raw is None:
        return None
    if not raw.strip():
        msg = "--profile path cannot be empty."
        raise ValueError(msg)
    return load_profile(Path(raw))


def _parse_exclude_prefixes(raw_prefixes: list[str] | None) -> tuple[str, ...]:
    if raw_prefixes is None or not raw_prefixes:
        return ()
    cleaned: list[str] = []
    for raw in raw_prefixes:
        val = raw.strip()
        if not val:
            msg = "--exclude-prefix cannot be empty."
            raise ValueError(msg)
        cleaned.append(val)
    return tuple(cleaned)


def _cmd_diff(args: argparse.Namespace) -> int:
    cat = Catalog.load_json(Path(args.catalog))
    prof = _load_optional_profile(args.profile)
    rep = diff_catalog_vs_template(
        cat,
        Path(args.template),
        record_action=args.action,
        profile=prof,
        exclude_prefixes=_parse_exclude_prefixes(args.exclude_prefix),
    )
    print(f"Target: {rep.country} (template={rep.template_timestamp})")
    print(f"Mapped attributes:   {len(rep.mapped_attributes)}")
    print(f"Unmapped attributes: {len(rep.unmapped_catalog_attributes)}")
    if rep.skipped_items:
        print(f"Skipped items:       {rep.skipped_items} (not listed in {rep.country})")
    if rep.unmapped_catalog_attributes:
        print("  " + ", ".join(rep.unmapped_catalog_attributes))
    if rep.missing_required_attributes:
        print(f"Missing required template fields ({len(rep.missing_required_attributes)}):")
        for ckey, label, req in rep.missing_required_attributes[:20]:
            print(f"  - {ckey} ({label}) [{req}]")
    errors = [i for i in rep.issues if i.severity == "error"]
    warnings = [i for i in rep.issues if i.severity == "warning"]
    print(f"Validation: {len(errors)} error(s), {len(warnings)} warning(s)")
    for iss in rep.issues:
        print(f"  [{iss.severity.upper()}:{iss.code}] {iss.sku} ({iss.attribute}): {iss.message}")
    return 1 if errors else 0


def _cmd_compile(args: argparse.Namespace) -> int:
    cat = Catalog.load_json(Path(args.catalog))
    prof = _load_optional_profile(args.profile)
    res = compile_to_template(
        cat,
        Path(args.template),
        Path(args.output),
        record_action=args.action,
        allow_errors=args.force,
        profile=prof,
        exclude_prefixes=_parse_exclude_prefixes(args.exclude_prefix),
    )
    skip_note = f" (skipped {res.skipped_items} not in {res.country})" if res.skipped_items else ""
    print(f"Compiled {res.row_count} SKU(s) for {res.country}{skip_note} -> {res.output_path}")
    for iss in res.issues:
        print(f"  [{iss.severity.upper()}:{iss.code}] {iss.sku} ({iss.attribute}): {iss.message}")
    return 0


def _format_sku_id_tag(st: SkuSubmissionStatus) -> str:
    if st.product_id_value:
        return f" [{st.product_id_type or 'ID'}={st.product_id_value}]"
    if st.product_id_type:
        return f" [{st.product_id_type}]"
    return ""


def _format_group_line(grp: FindingGroup, *, market_tag: str = "") -> str:
    label = grp.attribute_group if grp.attribute_group is not None else "(unmapped)"
    sku_preview = ", ".join(grp.skus[:_MAX_SAMPLE_SKUS])
    if len(grp.skus) > _MAX_SAMPLE_SKUS:
        sku_preview += f", +{len(grp.skus) - _MAX_SAMPLE_SKUS} more"
    attr_note = ""
    if grp.attributes and (len(grp.attributes) > 1 or grp.attributes[0] != label):
        shown = ", ".join(grp.attributes[:_MAX_SAMPLE_ATTRS])
        if len(grp.attributes) > _MAX_SAMPLE_ATTRS:
            shown += f", +{len(grp.attributes) - _MAX_SAMPLE_ATTRS} more"
        attr_note = f" -> {shown}"
    msg = " ".join(grp.sample_message.split())
    if len(msg) > _MAX_SAMPLE_MSG_CHARS:
        msg = msg[: _MAX_SAMPLE_MSG_CHARS - 3].rstrip() + "..."
    prefix = f"[{market_tag}] " if market_tag else ""
    base = (
        f"  {prefix}[{grp.disposition.upper()} | {grp.provenance}] "
        f"{grp.code} | {label} ({len(grp.skus)} SKU(s), {grp.raw_count} row(s))"
        f"{attr_note} [{sku_preview}]"
    )
    return f"{base}: {msg}" if msg else base


def _print_verbose_details(rep: ProcessingReport) -> None:
    print(f"SKU Statuses ({len(rep.sku_statuses)}):")
    for st in rep.sku_statuses:
        print(
            f"  SKU {st.sku}{_format_sku_id_tag(st)}: status={st.status!r} "
            f"(outcome={st.outcome}, errors={st.error_count}, "
            f"suggestions={st.suggestion_count})"
        )
    if rep.findings:
        print(f"Raw Findings ({len(rep.findings)}):")
        for f in rep.findings:
            print(f"  [{f.severity.upper()}:{f.code}] {f.sku} ({f.affected_field}): {f.message}")


def _print_single_report(rep: ProcessingReport, *, verbose: bool) -> None:
    print(f"Summary:   {rep.path.name} ({rep.country}, {rep.timestamp or 'n/a'})")
    print(
        f"Counts:    processed={rep.processed_count}, succeeded={rep.succeeded_count}, "
        f"other_errors={rep.succeeded_with_other_errors_count}, "
        f"failed={rep.failed_count}, warnings={rep.warnings_count}"
    )
    if rep.unknown_status_values:
        unknown = ", ".join(repr(s) for s in rep.unknown_status_values)
        print(f"Warning:   unrecognized ::submission_status value(s): {unknown}")

    groups = rep.grouped_findings
    if groups:
        disp_counts = {
            d: sum(1 for g in groups if g.disposition == d)
            for d in ("blocking", "actionable", "pending", "untouched", "advisory")
        }
        print(
            "Triage:    "
            + ", ".join(f"{k}={v}" for k, v in disp_counts.items())
            + " (groups)"
        )
        for grp in groups:
            print(_format_group_line(grp))

    unexplained = rep.unexplained_error_skus
    if unexplained:
        print(f"Unexplained errored SKUs ({len(unexplained)} with no error findings):")
        for st in unexplained:
            print(
                f"  [UNEXPLAINED] SKU {st.sku}{_format_sku_id_tag(st)}: "
                f"status={st.status!r} (errors={st.error_count}, suggestions={st.suggestion_count})"
            )
    if rep.has_unexplained_summary_errors:
        print(
            "  [UNEXPLAINED] Summary counts report failed/other_errors without matching "
            "error findings; inspect the workbook directly."
        )

    if verbose:
        _print_verbose_details(rep)


def _print_multi_report(reports: list[ProcessingReport]) -> bool:
    print(f"Batch Summary ({len(reports)} report(s)):")
    header = (
        f"  {'Market':6s} | {'Processed':>9s} | {'Succeeded':>9s} | {'Other Errors':>12s} | "
        f"{'Failed':>6s} | {'Blocking':>8s} | {'Actionable':>10s} | {'Pending':>7s} | "
        f"{'Untouched':>9s} | {'Advisory':>8s} | File"
    )
    print(header)
    actionable_lines: list[str] = []
    any_actionable = False
    for rep in reports:
        groups = rep.grouped_findings
        unexplained = rep.unexplained_error_skus
        has_unexplained_summary = rep.has_unexplained_summary_errors
        c = {
            d: sum(1 for g in groups if g.disposition == d)
            for d in ("blocking", "actionable", "pending", "untouched", "advisory")
        }
        print(
            f"  {rep.country:6s} | {rep.processed_count:9d} | {rep.succeeded_count:9d} | "
            f"{rep.succeeded_with_other_errors_count:12d} | {rep.failed_count:6d} | "
            f"{c['blocking']:8d} | {c['actionable']:10d} | {c['pending']:7d} | "
            f"{c['untouched']:9d} | {c['advisory']:8d} | {rep.path.name}"
        )
        if c["blocking"] or c["actionable"] or unexplained or has_unexplained_summary:
            any_actionable = True
        if rep.unknown_status_values:
            unknown = ", ".join(repr(s) for s in rep.unknown_status_values)
            actionable_lines.append(
                f"  [{rep.country}] [WARNING] unrecognized ::submission_status: {unknown}"
            )
        actionable_lines.extend(
            _format_group_line(grp, market_tag=rep.country)
            for grp in groups
            if grp.disposition in {"blocking", "actionable"}
        )
        actionable_lines.extend(
            f"  [{rep.country}] [UNEXPLAINED] SKU {st.sku}{_format_sku_id_tag(st)}: "
            f"status={st.status!r} (errors={st.error_count})"
            for st in unexplained
        )
        if has_unexplained_summary:
            actionable_lines.append(
                f"  [{rep.country}] [UNEXPLAINED] {rep.path.name}: "
                "summary counts report failed/other_errors without matching error findings."
            )

    if actionable_lines:
        print("\nBlocking / Actionable / Unexplained Findings:")
        for line in actionable_lines:
            print(line)
    return any_actionable


def _cmd_report(args: argparse.Namespace) -> int:
    paths = [Path(p) for p in args.summaries]
    if args.json and len(paths) > 1:
        msg = "--json supports a single summary file at a time."
        raise ValueError(msg)
    if args.verbose and len(paths) > 1:
        msg = "--verbose supports a single summary file at a time."
        raise ValueError(msg)

    reports = [parse_processing_summary(p) for p in paths]
    if args.json:
        payload = reports[0].to_dict()
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 1 if payload["has_actionable_errors"] else 0

    if len(reports) == 1:
        _print_single_report(reports[0], verbose=bool(args.verbose))
        return 1 if reports[0].has_actionable_errors else 0
    return 1 if _print_multi_report(reports) else 0


def _parse_all_listings_arg(raw: str) -> tuple[str, Path]:
    if "=" not in raw:
        msg = (
            f"Invalid --all-listings argument {raw!r}: expected '<CC>=<path>' "
            "(e.g. 'FR=FR_ALL_LISTINGS.txt')."
        )
        raise ValueError(msg)
    cc_raw, path_raw = raw.split("=", 1)
    cc = cc_raw.strip().upper()
    if not _COUNTRY_ARG_RE.fullmatch(cc) or not path_raw.strip():
        msg = (
            f"Invalid --all-listings argument {raw!r}: expected 2-letter marketplace code "
            "and non-empty path '<CC>=<path>'."
        )
        raise ValueError(msg)
    return cc, Path(path_raw.strip())


def _load_cli_live_snapshots(
    clr_paths: list[str],
    all_listings_args: list[str],
) -> tuple[LiveMarketSnapshot, ...]:
    clr_by_cc: dict[str, LiveMarketSnapshot] = {}
    for raw in clr_paths:
        snap = parse_clr(Path(raw))
        if snap.country in clr_by_cc:
            msg = f"Duplicate --clr snapshot provided for marketplace {snap.country!r}."
            raise ValueError(msg)
        clr_by_cc[snap.country] = snap

    al_by_cc: dict[str, LiveMarketSnapshot] = {}
    for raw in all_listings_args:
        cc, path = _parse_all_listings_arg(raw)
        if cc in al_by_cc:
            msg = f"Duplicate --all-listings snapshot provided for marketplace {cc!r}."
            raise ValueError(msg)
        al_by_cc[cc] = parse_all_listings_report(path, country=cc)

    return tuple(
        merge_live_snapshots(clr_by_cc.get(cc), al_by_cc.get(cc))
        for cc in sorted(set(clr_by_cc) | set(al_by_cc))
    )


def _format_market_live_line(m: MarketReview) -> str:
    lv = m.live_summary
    if lv is None:
        return ""
    bits = [f"matched={lv.matched_count}/{m.total_skus}"]
    if lv.hazard_count > 0:
        detail: list[str] = []
        if lv.product_type_diff_count:
            detail.append(f"pt={lv.product_type_diff_count}")
        if lv.parent_diff_count:
            detail.append(f"parent={lv.parent_diff_count}")
        if lv.asin_diff_count:
            detail.append(f"asin={lv.asin_diff_count}")
        if m.record_action == "partial_update" and lv.missing_count:
            detail.append(f"missing={lv.missing_count}")
        if lv.extra_children_count:
            detail.append(f"extra_kids={lv.extra_children_count}")
        bits.append(f"hazards={lv.hazard_count} ({', '.join(detail)})")
    else:
        bits.append("hazards=0")
    if lv.new_count > 0:
        bits.append(f"new={lv.new_count}")
    if lv.copy_diff_count > 0:
        bits.append(f"copy_diffs={lv.copy_diff_count}")
    return f"  [LIVE {m.country}] " + ", ".join(bits)


def _cmd_review(args: argparse.Namespace) -> int:
    cat = Catalog.load_json(Path(args.catalog))
    prof = _load_optional_profile(args.profile)
    schemas = [load_template_schema(Path(p)) for p in (args.template or ())]
    reports = [parse_processing_summary(Path(p)) for p in (args.report or ())]
    live_snaps = _load_cli_live_snapshots(args.clr or [], args.all_listings or [])
    rev = build_catalog_review(
        cat,
        profile=prof,
        record_action=args.action,
        exclude_prefixes=_parse_exclude_prefixes(args.exclude_prefix),
        schemas=schemas,
        reports=reports,
        live_snapshots=live_snaps,
    )
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_review_html(rev), encoding="utf-8")
    print(
        f"Wrote catalog review for {len(rev.markets)} market(s) "
        f"({sum(m.total_skus for m in rev.markets)} SKU-market rows) -> {out}"
    )
    for m in rev.markets:
        if m.live_sources is not None:
            print(_format_market_live_line(m))
    for note in rev.unmatched_inputs:
        print(f"  [UNMATCHED] {note}")
    return 0


def _cmd_board(args: argparse.Namespace) -> int:
    result = build_board_from_manifest(Path(args.manifest))
    board = result.board
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_board_html(board), encoding="utf-8")
    live_note = (
        f", live snapshots: {', '.join(result.live_countries)}" if result.live_countries else ""
    )
    print(
        f"Wrote catalog board ({len(board.catalogs)} product line(s), "
        f"{len(board.all_countries)} market(s), {board.total_sku_market_rows} SKU-market rows"
        f"{live_note}) -> {out_path}"
    )
    for cat in board.catalogs:
        rep_n = result.report_counts.get(cat.catalog_name, 0)
        live_summaries = [lv for m in cat.markets if (lv := m.live_summary) is not None]
        live_suffix = ""
        if live_summaries:
            haz = sum(lv.hazard_count for lv in live_summaries)
            cpy = sum(lv.copy_diff_count for lv in live_summaries)
            live_suffix = f", live({len(live_summaries)}): hazards={haz}, copy_diffs={cpy}"
        print(
            f"  - {cat.catalog_name}: {len(cat.markets)} market(s), "
            f"{sum(m.total_skus for m in cat.markets)} rows, {rep_n} report(s){live_suffix}"
        )
        for note in cat.unmatched_inputs:
            print(f"    [UNMATCHED] {note}")
    for warn in result.warnings:
        print(f"  [WARNING] {warn}")
    return 0


def _add_catalog_resolution_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--action", default="partial_update", choices=("partial_update", "full_update")
    )
    p.add_argument("--profile", help="Optional declarative product-line profile JSON.")
    p.add_argument(
        "--exclude-prefix",
        action="append",
        default=[],
        help="Omit canonical keys with this prefix (repeatable, e.g. 'apparel_size#').",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="amazon-catalog",
        description="Canonical Amazon catalog compiler & validator.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ins = sub.add_parser("inspect", help="Inspect an Amazon .xlsm/.xlsx template schema.")
    p_ins.add_argument("template", help="Path to Amazon template file.")
    p_ins.set_defaults(func=_cmd_inspect)

    p_imp = sub.add_parser("import", help="Import an existing filled Amazon file into JSON.")
    p_imp.add_argument("source", help="Path to filled .xlsm or legacy .xlsx.")
    p_imp.add_argument("-o", "--output", required=True, help="Output canonical JSON path.")
    p_imp.add_argument("--country", help="Marketplace country code (for legacy fptcustom).")
    p_imp.add_argument("--name", help="Optional catalog name.")
    p_imp.add_argument("--into", help="Existing canonical JSON to merge into instead of replacing.")
    p_imp.set_defaults(func=_cmd_import)

    p_diff = sub.add_parser("diff", help="Diff & validate canonical JSON against a template.")
    p_diff.add_argument("catalog", help="Path to canonical catalog JSON.")
    p_diff.add_argument("template", help="Path to fresh Amazon .xlsm template.")
    _add_catalog_resolution_args(p_diff)
    p_diff.set_defaults(func=_cmd_diff)

    p_cmp = sub.add_parser("compile", help="Compile canonical JSON into a fresh .xlsm copy.")
    p_cmp.add_argument("catalog", help="Path to canonical catalog JSON.")
    p_cmp.add_argument("template", help="Path to fresh Amazon .xlsm template.")
    p_cmp.add_argument("-o", "--output", required=True, help="Output .xlsm path.")
    _add_catalog_resolution_args(p_cmp)
    p_cmp.add_argument("--force", action="store_true", help="Write even with validation errors.")
    p_cmp.set_defaults(func=_cmd_compile)

    p_rep = sub.add_parser("report", help="Parse one or more Amazon Processing Summaries.")
    p_rep.add_argument(
        "summaries",
        nargs="+",
        help="Path(s) to Seller Central processing summary .xlsm/.xlsx file(s).",
    )
    p_rep.add_argument(
        "--json",
        action="store_true",
        help="Output structured JSON (single summary file only).",
    )
    p_rep.add_argument(
        "--verbose",
        action="store_true",
        help="Include full per-SKU status rows and raw finding lines (single-file text mode).",
    )
    p_rep.set_defaults(func=_cmd_report)

    p_rev = sub.add_parser(
        "review",
        help="Generate a standalone offline HTML review report for a canonical catalog.",
    )
    p_rev.add_argument("catalog", help="Path to canonical catalog JSON.")
    p_rev.add_argument("-o", "--output", required=True, help="Output HTML file path.")
    _add_catalog_resolution_args(p_rev)
    p_rev.add_argument(
        "--template",
        action="extend",
        nargs="+",
        default=[],
        help="Optional Amazon .xlsm template(s) for schema validation (repeatable/glob).",
    )
    p_rev.add_argument(
        "--report",
        action="extend",
        nargs="+",
        default=[],
        help="Optional Amazon Processing Summary .xlsm file(s) to overlay post-upload triage.",
    )
    p_rev.add_argument(
        "--clr",
        action="extend",
        nargs="+",
        default=[],
        help="Optional Seller Central Category Listings Report .xlsm file(s) for live diff.",
    )
    p_rev.add_argument(
        "--all-listings",
        action="extend",
        nargs="+",
        default=[],
        help="Optional Seller Central All Listings .txt file(s) as '<CC>=<path>' (e.g. FR=...).",
    )
    p_rev.set_defaults(func=_cmd_review)

    p_brd = sub.add_parser(
        "board",
        help="Build a unified offline HTML brand board from a declarative JSON manifest.",
    )
    p_brd.add_argument("manifest", help="Path to board manifest JSON.")
    p_brd.add_argument("-o", "--output", required=True, help="Output HTML file path.")
    p_brd.set_defaults(func=_cmd_board)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `amazon-catalog`."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if isinstance(sys.stderr, io.TextIOWrapper):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = _build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
