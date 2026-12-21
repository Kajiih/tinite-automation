# `amazon-catalog`

Pure-Python canonical catalog compiler, pre-upload validator, and Processing Summary parser for Amazon Seller Central EU `feedType=256` (`.xlsm`) and legacy `fptcustom`/`pscustom` (`.xlsx`) inventory templates. Run `uv run amazon-catalog --help` for the CLI surface.

## Amazon `feedType=256` `.xlsm` Template Format

Rather than hardcoding marketplace or category rules, `amazon-catalog` reads the five machine-readable schema layers embedded inside every fresh Seller Central `.xlsm` template:

| OOXML Location | Embedded Specification | Owner |
| :--- | :--- | :--- |
| Data sheet Row 1 (`settings=...`) | URL-encoded template metadata (`primaryMarketplaceId`, `contentLanguageTag`, `labelRow`, `attributeRow`, `dataRow`, base64 `ptds`) and base64 JSON `attributeSettings` mapping localized display strings ↔ canonical codes. | [`schema.py`](src/amazon_catalog/schema.py) |
| Data sheet Row 4 & Row 5 | Localized labels (Row 4) and qualified attribute paths (Row 5, e.g. `apparel_size[marketplace_id=...]#1.size`, `[language_tag=...]`); stripping qualifiers yields stable canonical keys. | [`schema.py`](src/amazon_catalog/schema.py) |
| `Definitions` sheet (localized) | Unconditional vs. conditional requirement labels per attribute. | [`schema.py`](src/amazon_catalog/schema.py) |
| `xl/workbook.xml` `<definedNames>` + `<conditionalFormatting>` + hidden `Conditions List` | Per-column conditional rules: `for_maxf*` marks forbidden combinations (`maxItems: 0`, Amazon `90248`), `req_tog*` marks required companion fields (`minItems: 1`, Amazon `99022`), and multi-product-type templates nest per-branch `PTListN` guards (`IF(PTList0, ..., IF(PTList1, ..., 0))`). | [`rules.py`](src/amazon_catalog/rules.py) |
| `<dataValidations>` + hidden `Dropdown Lists` | Context-dependent `INDIRECT`/`VLOOKUP` enum cascades (Amazon `90004205`). Amazon sets `showErrorMessage="1"` on closed strict enums (`apparel_size#1.size`, `variation_theme#1.name`, EPR `granular_material`) and omits it on open suggestion dropdowns (`brand`, `material`, `style`, `recommended_browse_nodes`, `care_instructions`). | [`ooxml.py`](src/amazon_catalog/ooxml.py), [`rules.py`](src/amazon_catalog/rules.py) |

### Surgical Compilation Invariant

[`ooxml.py`](src/amazon_catalog/ooxml.py) copies every ZIP entry (`[Content_Types].xml`, VBA project, styles, hidden sheets, `<conditionalFormatting>`, `<dataValidations>`, and header rows `1..data_row-1`) byte-for-byte from the untouched source template and replaces only `<row r=">=data_row">` inside `<sheetData>`. String identifiers (such as 13-digit EANs) are written as `inlineStr` to prevent Excel scientific-notation corruption.
