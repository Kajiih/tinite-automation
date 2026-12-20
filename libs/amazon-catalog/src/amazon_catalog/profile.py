"""Declarative JSON profile inheritance (`seller -> brand -> product-line`) for amazon-catalog."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, NoReturn

from amazon_catalog.catalog import (
    PARENT_FORBIDDEN_OFFER_PREFIXES,
    RESERVED_PROFILE_KEYS,
)
from amazon_catalog.schema import MARKETPLACE_ID_TO_COUNTRY

if TYPE_CHECKING:
    from amazon_catalog.catalog import AttributeValue

_MAX_EXTENDS_HOPS = 5
_ALLOWED_TOP_KEYS = frozenset({
    "schema_version",
    "name",
    "extends",
    "product_types",
    "shared",
    "offer_shared",
    "marketplaces",
    "metadata",
})
_VALID_COUNTRIES = frozenset(MARKETPLACE_ID_TO_COUNTRY.values())


@dataclass(frozen=True)
class ProfileLayer:
    """Single validated declarative profile file in an `extends` chain."""

    name: str
    path: Path
    product_types: tuple[str, ...] = ()
    shared: dict[str, AttributeValue] = field(default_factory=dict)
    offer_shared: dict[str, AttributeValue] = field(default_factory=dict)
    marketplaces: dict[str, dict[str, AttributeValue]] = field(default_factory=dict)
    metadata: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class CatalogProfile:
    """Resolved ordered inheritance chain (`root -> ... -> leaf`) for catalog defaults."""

    path: Path
    name: str
    layers: tuple[ProfileLayer, ...]
    product_types: tuple[str, ...] = ()
    metadata: dict[str, object] = field(default_factory=dict)


def _profile_error(msg: str) -> NoReturn:
    raise ValueError(msg)


def _reject_json_constant(token: str) -> NoReturn:
    _profile_error(f"Non-standard JSON constant {token!r} is not allowed in profiles.")


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, val in pairs:
        if key in out:
            _profile_error(f"Duplicate JSON key {key!r} in profile.")
        out[key] = val
    return out


def _validate_attr_map(
    raw: object,
    *,
    section: str,
    profile_name: str,
    forbid_offer_prefixes: bool,
) -> dict[str, AttributeValue]:
    if not isinstance(raw, dict):
        _profile_error(f"Profile {profile_name!r}: {section!r} must be a JSON object.")
    out: dict[str, AttributeValue] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not key or key != key.strip():
            _profile_error(
                f"Profile {profile_name!r}: {section!r} keys must be trimmed non-empty strings."
            )
        if key in RESERVED_PROFILE_KEYS:
            _profile_error(
                f"Profile {profile_name!r}: reserved per-SKU attribute {key!r} is forbidden "
                f"in {section!r}."
            )
        if forbid_offer_prefixes and key.startswith(PARENT_FORBIDDEN_OFFER_PREFIXES):
            _profile_error(
                f"Profile {profile_name!r}: offer attribute {key!r} is forbidden in {section!r}; "
                "place sellable-only defaults in 'offer_shared'."
            )
        if val is None or isinstance(val, (str, bool, int)):
            out[key] = val
        elif isinstance(val, float):
            if not math.isfinite(val):
                _profile_error(f"Profile {profile_name!r}: {section}.{key} must be finite.")
            out[key] = val
        else:
            _profile_error(
                f"Profile {profile_name!r}: {section}.{key} must be a scalar or null, "
                f"got {type(val).__name__}."
            )
    return out


def _validate_marketplaces(
    raw: object,
    *,
    profile_name: str,
) -> dict[str, dict[str, AttributeValue]]:
    if not isinstance(raw, dict):
        _profile_error(f"Profile {profile_name!r}: 'marketplaces' must be a JSON object.")
    out: dict[str, dict[str, AttributeValue]] = {}
    for raw_cc, attrs in raw.items():
        if not isinstance(raw_cc, str) or not raw_cc.strip():
            _profile_error(f"Profile {profile_name!r}: marketplace keys must be country codes.")
        cc = raw_cc.strip().upper()
        if cc == "GB":
            _profile_error(f"Profile {profile_name!r}: invalid marketplace code 'GB'; use 'UK'.")
        if cc not in _VALID_COUNTRIES:
            valid = ", ".join(sorted(_VALID_COUNTRIES))
            _profile_error(
                f"Profile {profile_name!r}: unknown marketplace code {raw_cc!r} (valid: {valid})."
            )
        if cc in out:
            _profile_error(f"Profile {profile_name!r}: duplicate marketplace key {cc!r}.")
        out[cc] = _validate_attr_map(
            attrs,
            section=f"marketplaces.{cc}",
            profile_name=profile_name,
            forbid_offer_prefixes=True,
        )
    return out


def _validate_product_types(raw: object, *, profile_name: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        _profile_error(
            f"Profile {profile_name!r}: 'product_types' must be a non-empty list of strings."
        )
    pts: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            _profile_error(
                f"Profile {profile_name!r}: 'product_types' must be a list of non-empty strings."
            )
        pts.append(item.strip())
    return tuple(pts)


def _resolve_extends_path(
    current_path: Path,
    raw_extends: object,
    *,
    profile_name: str,
) -> Path | None:
    if raw_extends is None:
        return None
    if not isinstance(raw_extends, str) or not raw_extends or raw_extends != raw_extends.strip():
        _profile_error(
            f"Profile {profile_name!r}: 'extends' must be a trimmed non-empty relative path."
        )
    if "\\" in raw_extends:
        _profile_error(
            f"Profile {profile_name!r}: 'extends' ({raw_extends!r}) must use forward slashes "
            "for cross-platform portability."
        )
    if PurePosixPath(raw_extends).anchor or PureWindowsPath(raw_extends).anchor:
        _profile_error(f"Profile {profile_name!r}: 'extends' ({raw_extends!r}) must be relative.")
    return (current_path.parent / Path(raw_extends)).resolve()


def _parse_single_layer(path: Path) -> tuple[ProfileLayer, Path | None]:
    resolved = path.resolve()
    try:
        raw_text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"Cannot read profile {path}: {exc}"
        raise ValueError(msg) from exc
    try:
        data = json.loads(
            raw_text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except json.JSONDecodeError as exc:
        msg = f"Invalid JSON in profile {path.name}: {exc}"
        raise ValueError(msg) from exc
    if not isinstance(data, dict):
        _profile_error(f"Profile {path.name} must contain a top-level JSON object.")

    unknown = sorted(set(data.keys()) - _ALLOWED_TOP_KEYS)
    if unknown:
        _profile_error(f"Profile {path.name} has unknown top-level key(s): {', '.join(unknown)}.")

    schema_version = data.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        _profile_error(
            f"Profile {path.name}: 'schema_version' must be integer 1 (got {schema_version!r})."
        )

    raw_name = data.get("name", resolved.stem)
    if not isinstance(raw_name, str) or not raw_name.strip():
        _profile_error(f"Profile {path.name}: 'name' must be a non-empty string.")
    name = raw_name.strip()

    raw_meta = data.get("metadata")
    if raw_meta is not None and not isinstance(raw_meta, dict):
        _profile_error(f"Profile {name!r}: 'metadata' must be a JSON object.")

    parent_path = _resolve_extends_path(resolved, data.get("extends"), profile_name=name)
    layer = ProfileLayer(
        name=name,
        path=resolved,
        product_types=(
            _validate_product_types(data["product_types"], profile_name=name)
            if "product_types" in data
            else ()
        ),
        shared=(
            _validate_attr_map(
                data["shared"],
                section="shared",
                profile_name=name,
                forbid_offer_prefixes=True,
            )
            if "shared" in data
            else {}
        ),
        offer_shared=(
            _validate_attr_map(
                data["offer_shared"],
                section="offer_shared",
                profile_name=name,
                forbid_offer_prefixes=False,
            )
            if "offer_shared" in data
            else {}
        ),
        marketplaces=(
            _validate_marketplaces(data["marketplaces"], profile_name=name)
            if "marketplaces" in data
            else {}
        ),
        metadata=dict(raw_meta) if raw_meta is not None else {},
    )
    return layer, parent_path


def load_profile(path: Path) -> CatalogProfile:
    """Load and validate a declarative profile JSON and its relative `extends` chain."""
    leaf_to_root: list[ProfileLayer] = []
    seen: set[Path] = set()
    cur: Path | None = path.resolve()
    hops = 0

    while cur is not None:
        if cur in seen:
            msg = f"Profile extends cycle detected at {cur.name}."
            raise ValueError(msg)
        if hops > _MAX_EXTENDS_HOPS:
            msg = f"Profile extends chain exceeds maximum depth of {_MAX_EXTENDS_HOPS} hops."
            raise ValueError(msg)
        seen.add(cur)
        layer, parent = _parse_single_layer(cur)
        leaf_to_root.append(layer)
        cur = parent
        if cur is not None:
            hops += 1

    layers = tuple(reversed(leaf_to_root))
    leaf = layers[-1]
    effective_pts: tuple[str, ...] = ()
    for layer in reversed(layers):
        if layer.product_types:
            effective_pts = layer.product_types
            break
    return CatalogProfile(
        path=leaf.path,
        name=leaf.name,
        layers=layers,
        product_types=effective_pts,
        metadata=dict(leaf.metadata),
    )
