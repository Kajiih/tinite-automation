"""Canonical marketplace-independent Amazon catalog domain model."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NoReturn

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from amazon_catalog.profile import CatalogProfile

ScalarValue = str | int | float | bool
AttributeValue = ScalarValue | None

# Offer attributes that must never appear on non-buyable parent rows.
PARENT_FORBIDDEN_OFFER_PREFIXES: tuple[str, ...] = (
    "condition_type#",
    "condition_note#",
    "purchasable_offer",
    "list_price#",
    "fulfillment_availability#",
)

# Per-row identity attributes that must come from items/templates, never from reusable profiles.
RESERVED_PROFILE_KEYS: frozenset[str] = frozenset({
    "contribution_sku#1.value",
    "product_type#1.value",
    "::record_action",
    "parentage_level#1.value",
    "child_parent_sku_relationship#1.parent_sku",
    "child_parent_sku_relationship#1.child_relationship_type",
    "amzn1.volt.ca.product_id_value",
})

# Canonical feedType=256 keys representing marketplace-localized copy, IDs, pricing, or nodes.
LOCALIZED_KEYS: frozenset[str] = frozenset({
    "amzn1.volt.ca.product_id_type",
    "amzn1.volt.ca.product_id_value",
    "item_name#1.value",
    "title_differentiation#1.value",
    "model_name#1.value",
    "product_description#1.value",
    "bullet_point#1.value",
    "bullet_point#2.value",
    "bullet_point#3.value",
    "bullet_point#4.value",
    "bullet_point#5.value",
    "generic_keyword#1.value",
    "generic_keyword#2.value",
    "generic_keyword#3.value",
    "generic_keyword#4.value",
    "generic_keyword#5.value",
    "material#1.value",
    "color#1.value",
    "size#1.value",
    "unit_count#1.type.value",
    "recommended_browse_nodes#1.value",
    "recommended_browse_nodes#2.value",
    "recommended_browse_nodes#3.value",
    "recommended_browse_nodes#4.value",
    "recommended_browse_nodes#5.value",
    "purchasable_offer[audience=ALL]#1.our_price#1.schedule#1.value_with_tax",
    "list_price#1.value_with_tax",
    "product_tax_code#1.value",
    "compliance_media[content_type=user_manual]#1.source_location",
})

# Currency- and marketplace-scoped prefixes that must never be stored in item.shared.
MARKETPLACE_SCOPED_PREFIXES: tuple[str, ...] = (
    "purchasable_offer",
    "list_price#",
)


def is_marketplace_scoped_key(canonical_key: str) -> bool:
    """Return True if a canonical key belongs in marketplaces[cc] rather than item.shared."""
    return canonical_key in LOCALIZED_KEYS or canonical_key.startswith(MARKETPLACE_SCOPED_PREFIXES)


# Attributes that carry `[language_tag=...]` in feedType=256 Row 5 yet remain brand-wide constants.
SHARED_DESPITE_LANGUAGE_TAG: frozenset[str] = frozenset({
    "brand#1.value",
    "manufacturer#1.value",
})


def _catalog_error(msg: str) -> NoReturn:
    raise ValueError(msg)


def _reject_json_constant(token: str) -> NoReturn:
    _catalog_error(f"Non-standard JSON constant {token!r} is not allowed.")


def _validate_catalog_attrs(
    raw: dict[object, object],
    *,
    sku: str,
) -> dict[str, AttributeValue]:
    out: dict[str, AttributeValue] = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            _catalog_error(f"Catalog item {sku!r}: attribute key {k!r} must be a string.")
        if v is None or isinstance(v, (str, bool, int)):
            out[k] = v
        elif isinstance(v, float):
            if not math.isfinite(v):
                _catalog_error(f"Catalog item {sku!r}: {k} must be a finite number.")
            out[k] = v
        else:
            _catalog_error(
                f"Catalog item {sku!r}: {k} must be a scalar or null, got {type(v).__name__}."
            )
    return out


def _apply_overlay(
    target: dict[str, ScalarValue],
    overlay: Mapping[str, AttributeValue],
) -> None:
    for key, val in overlay.items():
        if val is None:
            target.pop(key, None)
        else:
            target[key] = val


@dataclass
class ProductItem:
    """Single SKU (standalone, parent, or child) with shared facts + per-marketplace overrides."""

    sku: str
    product_type: str
    shared: dict[str, AttributeValue] = field(default_factory=dict)
    marketplaces: dict[str, dict[str, AttributeValue]] = field(default_factory=dict)

    def resolved_attributes(
        self,
        country: str,
        *,
        record_action: str,
        profile: CatalogProfile | None = None,
    ) -> dict[str, ScalarValue]:
        """Resolve profile layers + shared + marketplace overrides into concrete scalar values."""
        cc = country.upper()
        mkt_attrs = self.marketplaces.get(cc, {})
        raw_parentage = (
            mkt_attrs["parentage_level#1.value"]
            if "parentage_level#1.value" in mkt_attrs
            else self.shared.get("parentage_level#1.value")
        )
        is_parent = raw_parentage is not None and str(raw_parentage).strip().lower() == "parent"

        merged: dict[str, ScalarValue] = {}
        if profile is not None:
            for layer in profile.layers:
                _apply_overlay(merged, layer.shared)
                if not is_parent:
                    _apply_overlay(merged, layer.offer_shared)
                _apply_overlay(merged, layer.marketplaces.get(cc, {}))

        _apply_overlay(merged, self.shared)
        _apply_overlay(merged, mkt_attrs)

        merged["contribution_sku#1.value"] = self.sku
        merged["product_type#1.value"] = self.product_type
        merged["::record_action"] = record_action
        return merged


@dataclass
class Catalog:
    """Collection of canonical product items forming one logical product line."""

    schema_version: int = 1
    name: str = ""
    items: list[ProductItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a clean JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "name": self.name,
            "items": [
                {
                    "sku": item.sku,
                    "product_type": item.product_type,
                    "shared": dict(sorted(item.shared.items())),
                    "marketplaces": {
                        mkt: dict(sorted(attrs.items()))
                        for mkt, attrs in sorted(item.marketplaces.items())
                    },
                }
                for item in self.items
            ],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Catalog:
        """Deserialize from a dictionary produced by `to_dict`."""
        raw_items = data.get("items", [])
        if not isinstance(raw_items, list):
            _catalog_error("Catalog 'items' must be a list.")
        items: list[ProductItem] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                _catalog_error("Each catalog item must be a JSON object.")
            raw_shared = raw.get("shared", {})
            if not isinstance(raw_shared, dict):
                _catalog_error(f"Catalog item {raw.get('sku')!r}: 'shared' must be a JSON object.")
            raw_mkts = raw.get("marketplaces", {})
            if not isinstance(raw_mkts, dict):
                _catalog_error(
                    f"Catalog item {raw.get('sku')!r}: 'marketplaces' must be a JSON object."
                )
            mkts: dict[str, dict[str, AttributeValue]] = {}
            for mkt_key, attrs in raw_mkts.items():
                if not isinstance(attrs, dict):
                    _catalog_error(
                        f"Catalog item {raw.get('sku')!r}: marketplaces.{mkt_key} "
                        "must be a JSON object."
                    )
                norm_cc = str(mkt_key).strip().upper()
                if norm_cc in mkts:
                    _catalog_error(
                        f"Catalog item {raw.get('sku')!r}: duplicate marketplace key {norm_cc!r}."
                    )
                mkts[norm_cc] = _validate_catalog_attrs(attrs, sku=str(raw.get("sku", "")))
            items.append(
                ProductItem(
                    sku=str(raw["sku"]),
                    product_type=str(raw["product_type"]),
                    shared=_validate_catalog_attrs(raw_shared, sku=str(raw.get("sku", ""))),
                    marketplaces=mkts,
                )
            )
        return cls(
            schema_version=int(data.get("schema_version", 1)),
            name=str(data.get("name", "")),
            items=items,
        )

    def merge_from(self, other: Catalog) -> list[str]:
        """Merge items and marketplace overrides from `other` into `self` without data loss.

        When a `shared` attribute differs for an existing SKU, the existing `shared` value
        is preserved and the incoming country's differing value is stored as a marketplace
        override so neither marketplace loses data.

        Returns:
            Human-readable divergence notes for shared keys that differed across marketplaces.
        """
        by_sku = {item.sku: item for item in self.items}
        divergences: list[str] = []
        for incoming in other.items:
            existing = by_sku.get(incoming.sku)
            if existing is None:
                cloned = ProductItem(
                    sku=incoming.sku,
                    product_type=incoming.product_type,
                    shared=dict(incoming.shared),
                    marketplaces={m: dict(a) for m, a in incoming.marketplaces.items()},
                )
                self.items.append(cloned)
                by_sku[cloned.sku] = cloned
                continue

            inc_countries = sorted(incoming.marketplaces.keys())
            for k, val in incoming.shared.items():
                if k not in existing.shared:
                    existing.shared[k] = val
                elif existing.shared[k] != val:
                    for ctry in inc_countries:
                        existing.marketplaces.setdefault(ctry, {})[k] = val
                    divergences.append(
                        f"{incoming.sku} {k}: kept shared={existing.shared[k]!r}, "
                        f"recorded {inc_countries}={val!r}"
                    )

            for mkt, attrs in incoming.marketplaces.items():
                existing.marketplaces.setdefault(mkt, {}).update(attrs)
        return divergences

    def save_json(self, path: Path) -> None:
        """Write canonical catalog as readable UTF-8 JSON."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    @classmethod
    def load_json(cls, path: Path) -> Catalog:
        """Load canonical catalog from a UTF-8 JSON file."""
        try:
            raw_text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            msg = f"Cannot read catalog {path}: {exc}"
            raise ValueError(msg) from exc
        try:
            data = json.loads(raw_text, parse_constant=_reject_json_constant)
        except json.JSONDecodeError as exc:
            msg = f"Invalid JSON in catalog {path.name}: {exc}"
            raise ValueError(msg) from exc
        if not isinstance(data, dict):
            _catalog_error(f"Catalog {path.name} must contain a top-level JSON object.")
        return cls.from_dict(data)
