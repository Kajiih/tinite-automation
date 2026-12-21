# `amazon-catalog`

Pure-Python canonical catalog compiler, pre-upload validator, and Processing Summary parser for Amazon Seller Central EU `feedType=256` (`.xlsm`) and legacy `fptcustom`/`pscustom` (`.xlsx`) inventory templates.

## Why It Exists

Amazon EU inventory spreadsheets embed localized display labels, per-marketplace attribute qualifiers, and conditional validation logic that change frequently across categories and marketplaces. Rather than hand-editing country spreadsheets or hardcoding marketplace heuristics, `amazon-catalog` treats each fresh blank `.xlsm` template as its own machine-readable schema and compiles a marketplace-agnostic canonical JSON catalog (optionally layered with declarative profiles) into the target template via byte-preserving OOXML patching.

## Amazon `feedType=256` `.xlsm` Template Anatomy

Every fresh Seller Central `feedType=256` workbook contains five machine-readable schema layers parsed directly from the ZIP archive (no Excel or `openpyxl` rewrite):

| OOXML Location | What Amazon Embeds | Consumed By |
| :--- | :--- | :--- |
| Data sheet Row 1 (`settings=...`) | URL-encoded metadata (`primaryMarketplaceId`, `contentLanguageTag`, `labelRow`, `attributeRow`, `dataRow`, base64 `ptds` product types) and base64 JSON `attributeSettings` mapping localized display strings ↔ canonical codes. | [`schema.py`](src/amazon_catalog/schema.py) |
| Data sheet Row 4 & Row 5 | Localized column labels (Row 4) and qualified attribute paths (Row 5, e.g. `apparel_size[marketplace_id=...]#1.size`, `[language_tag=...]`). Stripping marketplace/language qualifiers yields stable canonical keys. | [`schema.py`](src/amazon_catalog/schema.py) |
| `Definitions` sheet (localized) | Per-attribute requirement strings distinguishing unconditionally required fields from conditionally required or optional ones. | [`schema.py`](src/amazon_catalog/schema.py) |
| `xl/workbook.xml` `<definedNames>` + data sheet `<conditionalFormatting>` + hidden `Conditions List` sheet | Conditional schema formulas bound to columns via `sqref`: `for_maxf*` rules express when an attribute is **forbidden** (`maxItems: 0`, Amazon `90248`), and `req_tog*` rules express when a sibling attribute becomes **required** (`minItems: 1`, Amazon `99022`). Multi-product-type templates nest per-product-type guards (`IF(PTList0, rule0, IF(PTList1, rule1, 0))`). | [`rules.py`](src/amazon_catalog/rules.py), [`validator.py`](src/amazon_catalog/validator.py) |
| Data sheet `<dataValidations>` + hidden `Dropdown Lists` sheet | Context-dependent enum cascades (`INDIRECT(...)` concatenating product type + `VLOOKUP` tokens against `Dropdown Lists` A:B into named ranges). **Critical distinction:** Amazon sets `showErrorMessage="1"` on closed strict enums (e.g. `apparel_size#1.size`, `variation_theme#1.name`, `epr_product_packaging...granular_material` — Amazon `90004205`) and omits `showErrorMessage="1"` on open suggestion dropdowns (`brand`, `material`, `style`, `recommended_browse_nodes`, `care_instructions`). | [`ooxml.py`](src/amazon_catalog/ooxml.py), [`rules.py`](src/amazon_catalog/rules.py), [`validator.py`](src/amazon_catalog/validator.py) |

### Surgical Compilation Invariant

[`ooxml.py`](src/amazon_catalog/ooxml.py) copies every ZIP member (`[Content_Types].xml`, VBA project, styles, hidden sheets, `<conditionalFormatting>`, `<dataValidations>`, and header rows `1..data_row-1`) byte-for-byte from the untouched source template and replaces only `<row r=">=data_row">` inside `<sheetData>`. Strings such as 13-digit EANs are written as `inlineStr` so Excel scientific-notation corruption cannot occur.

## Module Map

- [`ooxml.py`](src/amazon_catalog/ooxml.py) — Single-pass OOXML XML reader and byte-preserving surgical row writer.
- [`schema.py`](src/amazon_catalog/schema.py) — Template format detection (`feedType256` / `fptcustom` / `pscustom`), Row-1 alias tables, and `TemplateSchema`.
- [`rules.py`](src/amazon_catalog/rules.py) — Excel boolean AST parser/evaluator for `for_maxf*`, `req_tog*`, per-branch `PTListN` guards, `Conditions List`, and strict `showErrorMessage="1"` `INDIRECT`/`VLOOKUP` dependent dropdowns.
- [`catalog.py`](src/amazon_catalog/catalog.py) & [`profile.py`](src/amazon_catalog/profile.py) — Canonical `Catalog` / `ProductItem` model (shared vs. marketplace-scoped attributes) and composable declarative `extends` profiles.
- [`validator.py`](src/amazon_catalog/validator.py) — Pre-upload safety invariants (FBA quantity protection, parent/variation rules, EAN/ASIN/URL/text hygiene, plus template-driven `CONDITIONAL_FORBIDDEN_FIELD`, `CONDITIONAL_REQUIRED_FIELD`, and `DEPENDENT_ENUM_VALUE`).
- [`compiler.py`](src/amazon_catalog/compiler.py) — Marketplace item filtering, `--exclude-prefix` omission (protecting SKU, product type, action, and variation keys), schema diffing, and surgical `.xlsm` compilation.
- [`importer.py`](src/amazon_catalog/importer.py) & [`report.py`](src/amazon_catalog/report.py) — Workbook-to-JSON importer (merging multi-country feeds) and Seller Central Processing Summary parser.
- [`cli.py`](src/amazon_catalog/cli.py) — `amazon-catalog` CLI (`inspect`, `import`, `diff`, `compile`, `report`).

## CLI Quick Reference

```bash
# Inspect template metadata, marketplace, and product types
uv run amazon-catalog inspect NL_UNDERPANTS_blank.xlsm

# Import existing filled workbooks into one canonical JSON catalog
uv run amazon-catalog import FR_filled.xlsm --country FR -o catalog.json
uv run amazon-catalog import DE_filled.xlsm --country DE --into catalog.json -o catalog.json

# Diff & validate against a fresh template (optionally excluding untouched groups on partial_update)
uv run amazon-catalog diff catalog.json NL_UNDERPANTS_blank.xlsm \
  --profile product-line.json \
  --action partial_update \
  --exclude-prefix apparel_size# --exclude-prefix shapewear_size#

# Compile into a fresh .xlsm copy (refuses on validation errors unless --force)
uv run amazon-catalog compile catalog.json NL_UNDERPANTS_blank.xlsm \
  --profile product-line.json \
  --action partial_update \
  --exclude-prefix apparel_size# --exclude-prefix shapewear_size# \
  -o NL_out.xlsm

# Parse a Seller Central Processing Summary report
uv run amazon-catalog report NL_out-processing-summary.xlsm --json
```

## Development

```bash
cd libs/amazon-catalog
uv run pytest
uv run ruff check src tests
uv run ty check src tests
```
