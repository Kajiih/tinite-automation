"""Canonical marketplace-independent Amazon catalog domain model."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

ScalarValue = str | int | float | bool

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

# Attributes that carry `[language_tag=...]` in feedType=256 Row 5 yet remain brand-wide constants.
SHARED_DESPITE_LANGUAGE_TAG: frozenset[str] = frozenset({
    "brand#1.value",
    "manufacturer#1.value",
})


@dataclass
class ProductItem:
    """Single SKU (standalone, parent, or child) with shared facts + per-marketplace overrides."""

    sku: str
    product_type: str
    shared: dict[str, ScalarValue] = field(default_factory=dict)
    marketplaces: dict[str, dict[str, ScalarValue]] = field(default_factory=dict)

    def resolved_attributes(self, country: str, *, record_action: str) -> dict[str, ScalarValue]:
        """Merge shared attributes with marketplace overrides and record action."""
        merged: dict[str, ScalarValue] = {
            "contribution_sku#1.value": self.sku,
            "product_type#1.value": self.product_type,
            "::record_action": record_action,
        }
        merged.update(self.shared)
        merged.update(self.marketplaces.get(country.upper(), {}))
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
        items = [
            ProductItem(
                sku=str(raw["sku"]),
                product_type=str(raw["product_type"]),
                shared=dict(raw.get("shared", {})),
                marketplaces={
                    str(mkt).upper(): dict(attrs)
                    for mkt, attrs in raw.get("marketplaces", {}).items()
                },
            )
            for raw in data.get("items", [])
        ]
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
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))
