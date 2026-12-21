# `amazon-catalog`

Canonical catalog compiler, pre-upload validator, and Processing Summary parser for Amazon Seller Central EU `feedType=256` (`.xlsm`) and legacy `fptcustom`/`pscustom` (`.xlsx`) templates. Run `uv run amazon-catalog --help` for the CLI surface.

## Amazon `feedType=256` `.xlsm` Format Map (SSOT)

`amazon-catalog` treats each blank `.xlsm` template as its own schema, reading five embedded OOXML layers directly from the archive:

| OOXML Source | Embedded Schema Data | Parser |
| :--- | :--- | :--- |
| Data sheet Row 1 (`settings=...`) | Template metadata (`primaryMarketplaceId`, `contentLanguageTag`, header/data row indices, base64 `ptds`) and base64 JSON `attributeSettings` (localized ↔ canonical value aliases). | [`schema.py`](src/amazon_catalog/schema.py) |
| Data sheet label & attribute rows | Localized labels and qualified attribute paths (`[marketplace_id=...]`, `[language_tag=...]`, `[content_language=...]`). | [`schema.py`](src/amazon_catalog/schema.py) |
| `Definitions` sheet | Unconditional vs. conditional requirement labels per attribute. | [`schema.py`](src/amazon_catalog/schema.py) |
| `xl/workbook.xml` `<definedNames>` + `<conditionalFormatting>` + `Conditions List` | Per-column conditional rules: `for_maxf*` (forbidden combinations, `maxItems: 0`), `req_tog*` (required companion fields, `minItems: 1`), and per-branch `PTListN` product-type guards. | [`rules.py`](src/amazon_catalog/rules.py) |
| `<dataValidations>` + `Dropdown Lists` | Context-dependent `INDIRECT`/`VLOOKUP` enum cascades. Closed enums set `showErrorMessage="1"`; open suggestion lists omit it. | [`ooxml.py`](src/amazon_catalog/ooxml.py), [`rules.py`](src/amazon_catalog/rules.py) |

Compilation ([`ooxml.py`](src/amazon_catalog/ooxml.py)) copies all ZIP entries, VBA, styles, hidden sheets, validations, formatting, and header rows byte-for-byte, replacing only `<sheetData>` rows `>= data_row` (writing strings as `inlineStr` so numeric IDs cannot be corrupted).
