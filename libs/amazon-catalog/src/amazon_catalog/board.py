"""Declarative multi-catalog brand board manifest loader and builder."""

from __future__ import annotations

import glob
import json
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, NoReturn

from amazon_catalog.catalog import Catalog
from amazon_catalog.profile import load_profile
from amazon_catalog.report import parse_processing_summary
from amazon_catalog.review import BoardReview, build_catalog_review
from amazon_catalog.schema import load_template_schema

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from amazon_catalog.profile import CatalogProfile
    from amazon_catalog.report import ProcessingReport
    from amazon_catalog.schema import TemplateSchema

ReportSelection = Literal["strict", "latest_per_country"]

_ALLOWED_TOP_KEYS = frozenset({"schema_version", "name", "catalogs"})
_ALLOWED_ENTRY_KEYS = frozenset({
    "label",
    "catalog",
    "profile",
    "action",
    "exclude_prefixes",
    "templates",
    "reports",
    "report_selection",
})
_VALID_ACTIONS = frozenset({"partial_update", "full_update"})
_VALID_REPORT_SELECTIONS = frozenset({"strict", "latest_per_country"})


def _board_error(msg: str) -> NoReturn:
    raise ValueError(msg)


def _reject_json_constant(token: str) -> NoReturn:
    _board_error(f"Non-standard JSON constant {token!r} is not allowed in board manifest.")


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for k, v in pairs:
        if k in out:
            _board_error(f"Duplicate JSON key {k!r} in board manifest.")
        out[k] = v
    return out


def _as_str_list(raw: object, *, field: str, ctx: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        _board_error(f"{ctx}: '{field}' must be a list of strings.")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            _board_error(f"{ctx}: every entry in '{field}' must be a non-empty string.")
        out.append(item.strip())
    return tuple(out)


@dataclass(frozen=True)
class BoardCatalogSpec:
    """One catalog entry declared inside a board manifest."""

    label: str
    catalog_path: Path
    profile_path: Path | None = None
    record_action: str = "partial_update"
    exclude_prefixes: tuple[str, ...] = ()
    template_patterns: tuple[str, ...] = ()
    report_patterns: tuple[str, ...] = ()
    report_selection: ReportSelection = "strict"


@dataclass(frozen=True)
class BoardSpec:
    """Parsed declarative board manifest."""

    name: str
    manifest_path: Path
    catalogs: tuple[BoardCatalogSpec, ...]


@dataclass(frozen=True)
class BoardBuildResult:
    """Loaded `BoardReview` plus per-catalog report counts and loader warnings."""

    board: BoardReview
    report_counts: Mapping[str, int]
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Freeze `report_counts` mapping."""
        object.__setattr__(self, "report_counts", MappingProxyType(dict(self.report_counts)))


def _parse_catalog_entry(
    raw: object,
    *,
    idx: int,
    base_dir: Path,
    manifest_name: str,
) -> BoardCatalogSpec:
    ctx = f"Board {manifest_name} catalog[{idx}]"
    if not isinstance(raw, dict):
        _board_error(f"{ctx} must be a JSON object.")
    unknown = sorted(set(raw.keys()) - _ALLOWED_ENTRY_KEYS)
    if unknown:
        _board_error(f"{ctx} has unknown key(s): {', '.join(unknown)}.")

    label = raw.get("label")
    if not isinstance(label, str) or not label.strip():
        _board_error(f"{ctx}: 'label' must be a non-empty string.")
    clean_label = label.strip()

    raw_cat = raw.get("catalog")
    if not isinstance(raw_cat, str) or not raw_cat.strip():
        _board_error(f"{ctx} ({clean_label!r}): 'catalog' must be a non-empty path string.")
    cat_path = base_dir / raw_cat.strip()

    raw_prof = raw.get("profile")
    prof_path: Path | None = None
    if raw_prof is not None:
        if not isinstance(raw_prof, str) or not raw_prof.strip():
            _board_error(f"{ctx} ({clean_label!r}): 'profile' must be a non-empty string or null.")
        prof_path = base_dir / Path(raw_prof.strip())

    action = raw.get("action", "partial_update")
    if not isinstance(action, str) or action not in _VALID_ACTIONS:
        _board_error(
            f"{ctx} ({clean_label!r}): 'action' must be one of {sorted(_VALID_ACTIONS)}."
        )

    sel = raw.get("report_selection", "strict")
    if not isinstance(sel, str) or sel not in _VALID_REPORT_SELECTIONS:
        _board_error(
            f"{ctx} ({clean_label!r}): 'report_selection' must be one of "
            f"{sorted(_VALID_REPORT_SELECTIONS)}."
        )
    report_selection: ReportSelection = (
        "latest_per_country" if sel == "latest_per_country" else "strict"
    )

    excl = (
        _as_str_list(raw["exclude_prefixes"], field="exclude_prefixes", ctx=ctx)
        if "exclude_prefixes" in raw
        else ()
    )
    tpls = (
        _as_str_list(raw["templates"], field="templates", ctx=ctx)
        if "templates" in raw
        else ()
    )
    reps = (
        _as_str_list(raw["reports"], field="reports", ctx=ctx)
        if "reports" in raw
        else ()
    )
    return BoardCatalogSpec(
        label=clean_label,
        catalog_path=cat_path,
        profile_path=prof_path,
        record_action=action,
        exclude_prefixes=excl,
        template_patterns=tpls,
        report_patterns=reps,
        report_selection=report_selection,
    )


def load_board_manifest(path: Path) -> BoardSpec:
    """Load and strictly validate a declarative JSON board manifest."""
    resolved = path.resolve()
    try:
        raw_text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"Cannot read board manifest {path}: {exc}"
        raise ValueError(msg) from exc
    try:
        data = json.loads(
            raw_text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except json.JSONDecodeError as exc:
        msg = f"Invalid JSON in board manifest {path.name}: {exc}"
        raise ValueError(msg) from exc
    if not isinstance(data, dict):
        _board_error(f"Board manifest {path.name} must contain a top-level JSON object.")

    unknown = sorted(set(data.keys()) - _ALLOWED_TOP_KEYS)
    if unknown:
        _board_error(
            f"Board manifest {path.name} has unknown top-level key(s): {', '.join(unknown)}."
        )

    schema_version = data.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        _board_error(
            f"Board manifest {path.name}: 'schema_version' must be integer 1 "
            f"(got {schema_version!r})."
        )

    raw_name = data.get("name", resolved.stem)
    if not isinstance(raw_name, str) or not raw_name.strip():
        _board_error(f"Board manifest {path.name}: 'name' must be a non-empty string.")

    raw_catalogs = data.get("catalogs")
    if not isinstance(raw_catalogs, list) or not raw_catalogs:
        _board_error(f"Board manifest {path.name}: 'catalogs' must be a non-empty list.")

    entries: list[BoardCatalogSpec] = []
    seen_labels: set[str] = set()
    for idx, entry_raw in enumerate(raw_catalogs):
        spec = _parse_catalog_entry(
            entry_raw,
            idx=idx,
            base_dir=resolved.parent,
            manifest_name=path.name,
        )
        if spec.label in seen_labels:
            _board_error(f"Board manifest {path.name}: duplicate catalog label {spec.label!r}.")
        seen_labels.add(spec.label)
        entries.append(spec)

    return BoardSpec(name=raw_name.strip(), manifest_path=resolved, catalogs=tuple(entries))


def _expand_patterns(
    base_dir: Path,
    patterns: Sequence[str],
    *,
    kind: str,
    label: str,
    allow_empty_glob: bool,
) -> tuple[Path, ...]:
    seen: dict[Path, Path] = {}
    for raw in patterns:
        literal = base_dir / raw
        if literal.is_file():
            seen.setdefault(literal.resolve(), literal)
            continue
        if glob.has_magic(raw):
            # Path.glob rejects absolute patterns; root_dir avoids glob-expanding base_dir brackets.
            if Path(raw).is_absolute():
                raw_matches = [Path(m) for m in glob.glob(raw, recursive=True)]  # ruff: ignore[glob]
            else:
                raw_matches = [
                    base_dir / m
                    for m in glob.glob(raw, root_dir=base_dir, recursive=True)  # ruff: ignore[glob]
                ]
            matches = [p for p in raw_matches if p.is_file() and not p.name.startswith("~$")]
            if not matches and not allow_empty_glob:
                _board_error(f"{label}: {kind} pattern {raw!r} matched 0 files.")
            for m_path in sorted(matches, key=lambda p: (p.name, str(p))):
                seen.setdefault(m_path.resolve(), m_path)
        else:
            _board_error(f"{label}: {kind} file not found: {literal}")
    return tuple(sorted(seen.values(), key=lambda p: (p.name, str(p.resolve()))))


def _select_reports(
    paths: Sequence[Path],
    *,
    selection: ReportSelection,
    label: str,
) -> tuple[ProcessingReport, ...]:
    parsed = [parse_processing_summary(p) for p in paths]
    if selection == "strict":
        return tuple(parsed)
    best_by_cc: dict[str, tuple[tuple[int, str, str], ProcessingReport]] = {}
    for rep in parsed:
        cc = rep.country.strip().upper()
        if not cc or cc == "UNKNOWN":
            _board_error(
                f"{label}: report {rep.path.name!r} has unknown marketplace country "
                f"({cc or 'UNKNOWN'})."
            )
        rank = (rep.path.stat().st_mtime_ns, rep.path.name, str(rep.path.resolve()))
        prev = best_by_cc.get(cc)
        if prev is None or rank > prev[0]:
            best_by_cc[cc] = (rank, rep)
    return tuple(best_by_cc[cc][1] for cc in sorted(best_by_cc))


def _load_cached_schemas(
    tpl_paths: Sequence[Path],
    template_cache: dict[Path, TemplateSchema],
) -> tuple[TemplateSchema, ...]:
    out: list[TemplateSchema] = []
    for tp in tpl_paths:
        tkey = tp.resolve()
        if tkey not in template_cache:
            template_cache[tkey] = load_template_schema(tkey)
        out.append(template_cache[tkey])
    return tuple(out)


def build_board_from_manifest(path: Path) -> BoardBuildResult:
    """Load a board manifest and build a composed `BoardReview` with template/profile caching."""
    spec = load_board_manifest(path)
    base_dir = spec.manifest_path.parent
    profile_cache: dict[Path, CatalogProfile] = {}
    template_cache: dict[Path, TemplateSchema] = {}
    report_owners: dict[Path, list[str]] = {}
    report_counts: dict[str, int] = {}
    reviews = []

    for entry in spec.catalogs:
        if not entry.catalog_path.is_file():
            _board_error(f"{entry.label}: catalog file not found: {entry.catalog_path}")
        cat = Catalog.load_json(entry.catalog_path)

        prof: CatalogProfile | None = None
        if entry.profile_path is not None:
            prof_key = entry.profile_path.resolve()
            if prof_key not in profile_cache:
                profile_cache[prof_key] = load_profile(prof_key)
            prof = profile_cache[prof_key]

        schemas = _load_cached_schemas(
            _expand_patterns(
                base_dir,
                entry.template_patterns,
                kind="template",
                label=entry.label,
                allow_empty_glob=False,
            ),
            template_cache,
        )
        reports = _select_reports(
            _expand_patterns(
                base_dir,
                entry.report_patterns,
                kind="report",
                label=entry.label,
                allow_empty_glob=True,
            ),
            selection=entry.report_selection,
            label=entry.label,
        )
        report_counts[entry.label] = len(reports)
        for rep in reports:
            report_owners.setdefault(rep.path.resolve(), []).append(entry.label)

        reviews.append(
            build_catalog_review(
                cat,
                catalog_name=entry.label,
                profile=prof,
                record_action=entry.record_action,
                exclude_prefixes=entry.exclude_prefixes,
                schemas=schemas,
                reports=reports,
            ),
        )

    warnings = tuple(
        f"Report {rp.name!r} was matched by multiple catalogs: {', '.join(owners)}."
        for rp, owners in sorted(report_owners.items(), key=lambda pair: pair[0].name)
        if len(owners) > 1
    )
    return BoardBuildResult(
        board=BoardReview(board_name=spec.name, catalogs=tuple(reviews)),
        report_counts=report_counts,
        warnings=warnings,
    )
