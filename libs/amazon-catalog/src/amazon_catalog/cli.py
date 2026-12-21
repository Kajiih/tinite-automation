"""Command-line interface for amazon-catalog (`inspect`, `import`, `diff`, `compile`, `report`)."""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from amazon_catalog.catalog import Catalog
from amazon_catalog.compiler import compile_to_template, diff_catalog_vs_template
from amazon_catalog.importer import import_workbook
from amazon_catalog.profile import load_profile
from amazon_catalog.report import parse_processing_summary
from amazon_catalog.schema import load_template_schema

if TYPE_CHECKING:
    from amazon_catalog.profile import CatalogProfile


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


def _cmd_report(args: argparse.Namespace) -> int:
    rep = parse_processing_summary(Path(args.summary))
    if args.json:
        print(json.dumps(rep.to_dict(), indent=2, ensure_ascii=False))
        return 1 if rep.has_errors else 0

    print(f"Summary:   {rep.path.name} ({rep.country}, {rep.timestamp or 'n/a'})")
    print(
        f"Counts:    processed={rep.processed_count}, succeeded={rep.succeeded_count}, "
        f"other_errors={rep.succeeded_with_other_errors_count}, "
        f"failed={rep.failed_count}, warnings={rep.warnings_count}"
    )
    for st in rep.sku_statuses:
        if st.product_id_value:
            id_tag = f" [{st.product_id_type or 'ID'}={st.product_id_value}]"
        elif st.product_id_type:
            id_tag = f" [{st.product_id_type}]"
        else:
            id_tag = ""
        print(
            f"  SKU {st.sku}{id_tag}: status={st.status!r} "
            f"(errors={st.error_count}, suggestions={st.suggestion_count})"
        )
    if rep.findings:
        print(f"Findings ({len(rep.findings)}):")
        for f in rep.findings:
            print(f"  [{f.severity.upper()}:{f.code}] {f.sku} ({f.affected_field}): {f.message}")
    return 1 if rep.has_errors else 0


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `amazon-catalog`."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if isinstance(sys.stderr, io.TextIOWrapper):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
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
    p_diff.add_argument(
        "--action", default="partial_update", choices=("partial_update", "full_update")
    )
    p_diff.add_argument("--profile", help="Optional declarative product-line profile JSON.")
    p_diff.add_argument(
        "--exclude-prefix",
        action="append",
        default=[],
        help="Omit canonical keys with this prefix (repeatable, e.g. 'apparel_size#').",
    )
    p_diff.set_defaults(func=_cmd_diff)

    p_cmp = sub.add_parser("compile", help="Compile canonical JSON into a fresh .xlsm copy.")
    p_cmp.add_argument("catalog", help="Path to canonical catalog JSON.")
    p_cmp.add_argument("template", help="Path to fresh Amazon .xlsm template.")
    p_cmp.add_argument("-o", "--output", required=True, help="Output .xlsm path.")
    p_cmp.add_argument(
        "--action", default="partial_update", choices=("partial_update", "full_update")
    )
    p_cmp.add_argument("--profile", help="Optional declarative product-line profile JSON.")
    p_cmp.add_argument(
        "--exclude-prefix",
        action="append",
        default=[],
        help="Omit canonical keys with this prefix (repeatable, e.g. 'apparel_size#').",
    )
    p_cmp.add_argument("--force", action="store_true", help="Write even with validation errors.")
    p_cmp.set_defaults(func=_cmd_compile)

    p_rep = sub.add_parser("report", help="Parse an Amazon Seller Central Processing Summary.")
    p_rep.add_argument("summary", help="Path to Seller Central processing summary .xlsm/.xlsx.")
    p_rep.add_argument("--json", action="store_true", help="Output structured JSON.")
    p_rep.set_defaults(func=_cmd_report)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
