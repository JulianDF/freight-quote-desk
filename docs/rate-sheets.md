# Rate sheets: preparing a workbook

The quote desk prices from six rate sheet files. You keep your rates in an Excel workbook (`.xlsx`) and import it, on the Rate sheets screen or from the command line. The import validates every row, then writes the files the pricing engine reads. Each output row keeps the workbook name, sheet name and Excel row number, and the engine cites them: a cost line reads, for example, `FTL (rates.xlsx) · row 12`.

## How the engine finds the files

In the rate sheet folder (`<data folder>/rate_sheets`) the engine looks for files by name pattern, so names need no quarter or month:

| Sheet | Pattern | Without it |
| --- | --- | --- |
| Groupage | `road_groupage_tariff*.csv` | required: nothing can be priced |
| Surcharges and fees | `surcharges_and_fees*.csv` | required |
| Distances | `distance_table_km*.csv` | required |
| Full truck load | `road_ftl_rates*.csv` | no FTL rates. City countries also come from this sheet, so groupage requests then need the countries stated |
| Sea LCL | `sea_lcl_rates*.csv` | no LCL rates |
| Sea FCL | `sea_fcl_rates*.csv` (several files allowed and merged; a name containing `EXPIRED` only marks lanes that exist) | no FCL rates, and no LCL rates either, because port names and haulage come from the FCL sheet |

Two files matching one pattern (other than FCL) is an error that names both files. A missing optional sheet means a request for that service gets the usual no-rate handling (senior review). A missing required sheet, or two matches, is reported at start-up in the log, in `/api/status` (`rate_sheets`), as a banner on the desk and on the Rate sheets screen; the app keeps running so the sheets can be imported, and new requests are stored with the reason until then. The engine reloads the sheets when a file in the folder changes, so after an import new requests price from the new sheets in every worker. Requests already priced keep the draft the rep saw.

## Workbook layout

One sheet per rate sheet type. Sheet names are free; the importer recognises a sheet by its header row, which may sit anywhere in the first 30 rows (title lines above it are fine). Header names are matched ignoring case, spaces and punctuation, and a small synonym table is applied (for example `Valid until` or `Expiry` for `valid_to`, `Haulier` for `carrier`). A sheet that matches no type is ignored with a warning. Hidden sheets are ignored. Several sheets of the same type are merged (for example one FCL sheet per month).

Dates: real Excel dates, or text as `YYYY-MM-DD`, `DD.MM.YYYY` or `DD/MM/YYYY` (day first). Numbers: plain digits with a decimal point; no currency symbols or text. Rates must be zero or more. Validity is inclusive on both ends.

### 1. Groupage (road, per 100 kg) -> `road_groupage_tariff.csv`

| Column | Type | Meaning |
| --- | --- | --- |
| `distance_band_km` | text | `1-300`, `301-600`, or open-ended `1201+` |
| `minimum_charge_eur` | number, EUR | minimum freight for the band |
| `eur_per_100kg_0_300`, `_301_500`, `_501_1000`, `_1001_2500`, `_2501_5000`, `_5001_10000` | number, EUR per 100 kg | rate by chargeable weight (kg) |
| `valid_from`, `valid_to` | date | validity of the row |
| `network_countries` | text | two-letter country codes the tariff covers, separated by spaces; the engine reads the first row, so a blank cell on a later row takes the first row's value |

Key: `distance_band_km`.

### 2. Full truck load (road) -> `road_ftl_rates.csv`

`lane_id` (optional text), `origin_city`, `origin_country` (2 letters), `destination_city`, `destination_country`, `carrier`, `distance_km` (optional whole number), `rate_eur_excl_fuel` (EUR per truck), `transit_days` (optional whole number), `valid_from`, `valid_to`. The engine takes the cheapest valid carrier per lane. Key: origin, destination, carrier.

### 3. Sea FCL -> `sea_fcl_rates.csv`

`port_of_loading` and `port_of_discharge` (UN/LOCODE, for example `DEHAM`), `pol_name`, `pod_name`, `carrier`, `usd_20GP`, `usd_40GP`, `usd_40HC` (USD per container), `transit_days` (optional), `valid_from`, `valid_to`. Key: both ports and carrier. The engine finds FCL files by the pattern `sea_fcl_rates*.csv`; a file whose name contains `EXPIRED` is used only to recognise that a lane exists.

### 4. Sea LCL -> `sea_lcl_rates.csv`

`port_of_loading`, `port_of_discharge`, `consolidator`, `usd_per_wm` (USD per weight/measurement unit), `minimum_wm`, `transit_days` (optional), `valid_from`, `valid_to`. Key: both ports and consolidator. Port names for LCL lanes come from the FCL sheet, so every LCL port code must also appear there.

### 5. Surcharges and fees -> `surcharges_and_fees.csv`

`code`, `description` (optional), `applies_to`, `amount` (number), `unit`, `valid_from`, `valid_to`, optional `currency`. The unit must start with `percent`, `EUR` or `USD` (for example `percent of freight`, `EUR per container`, `USD per shipment`). If a `currency` column is present it must be a known ISO code and agree with the unit. Key: `code`.

The engine looks up these codes: `ADR_GROUPAGE`, `ADR_FTL`, `TAIL_LIFT`, `PRIVATE`, `THC_20GP`, `THC_40`, `DOC`, `CUSTOMS`, `ORIGIN_EXW`, `ORIGIN_EXW_LCL`, `ORIGIN_DOCS`, `HAZ_SEA_FCL`, `HAZ_SEA_LCL`, `CFS`, `HAULAGE_KM`, `HAULAGE_MIN`, and `EURUSD` (USD per EUR, required). The road fuel surcharge is the row with `applies_to` = `road` and a `percent` unit; use one row per month. Missing codes are warnings, except `EURUSD`, which is an error.

### 6. Distances -> `distance_table_km.csv`

`from_city`, `to_city`, `road_km` (whole number). No validity dates. A pair listed in both directions is fine; the same pair with two different distances is an error.

### Tiny example (FTL sheet)

| Lane | Origin | Origin country | Destination | Destination country | Carrier | Km | Rate EUR excl fuel | Transit days | Valid from | Valid to |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| L1 | Northtown | DE | Eastvale | DE | Carrier One | 100 | 600 | 1 | 2026-09-01 | 2026-09-30 |

## Validation

Errors are collected per row with sheet, row and column, and nothing is written while any error exists:

- required columns present (missing columns are listed per sheet)
- numbers parse and are not negative; whole numbers where required; two-letter country codes; valid distance bands
- dates parse and `valid_from` is not after `valid_to`
- no two rows with the same key (see each sheet) have overlapping validity
- currency codes are known, and agree with the unit or the sheet (road sheets EUR, sea sheets USD)
- surcharge units state a currency or `percent`; a `EURUSD` row exists

Warnings do not block the import: rows that expired before the import date (they are written; the engine only prices from rows valid on the shipment's date), formulas with no cached value, missing optional surcharge codes, unrecognised or hidden sheets, the same city pair listed twice with the same distance.

Safety: the file must be a plain `.xlsx`. Macro-enabled workbooks (`.xlsm`, or any file containing a VBA project), password-protected files and old `.xls` files are rejected with a message. The default size limit is 10 MiB (50,000 rows per sheet). Formulas are read as the values Excel last saved; a formula with no stored value is read as blank and reported, so open and save the workbook in Excel first. External links are never followed.

## Output

The files above are written into the target folder, with three extra columns at the end of each row: `source_workbook`, `source_sheet`, `source_row` (the Excel row number). A small `import_manifest.json` records the workbook name, time and row counts. Files are built in a temporary folder and moved into place. Only the sheet types found in the workbook are written; the others stay as they are. Without `--replace`, the import refuses when a file of the same type already exists (by pattern, so `road_ftl_rates_2026Q3.csv` counts for FTL). With `--replace`, files of the same type under another name are moved to `superseded/<time>/` in the folder, so the engine finds exactly one per type (FCL files whose name contains `EXPIRED` are left in place).

## Rate sheets screen

`GET /admin/rate-sheets`, linked from the desk header (same login; POSTs need the CSRF header).

- It lists the files the engine finds per sheet type, any problem, and the last import (from `import_manifest.json`).
- "Check workbook" posts the file to `POST /api/rate-sheets/check`: a dry run that returns the report (sheets found and their types, files that would be written, every error and warning with sheet, row and column). Nothing is written.
- "Import these rate sheets" is offered only after a check without errors, asks for confirmation and posts the same file to `POST /api/rate-sheets/import`, which validates again and imports into the active rate sheet folder with `replace`. With errors it answers 422 and writes nothing. Imports are in the audit log.
- Upload limit: 10 MiB for the workbook (plus a little for the form), enforced on the request body before the form is parsed (413 above it); the importer's own checks (macros, encryption, size) apply as well.
- Demo mode: checking works, importing is refused (409). The demo prices from the bundled sheets in `demo/rate_sheets`, which are never written. To import, run outside demo mode with your own data folder (`QUOTE_DESK_DATA_DIR`; in Docker the `app-data` volume).

## Command line

```
python -m quote_desk.rate_sheet_import rates.xlsx --out data/rate_sheets            # validate and write
python -m quote_desk.rate_sheet_import rates.xlsx --out data/rate_sheets --dry-run  # validate only
python -m quote_desk.rate_sheet_import rates.xlsx --inspect                          # list sheets and matches
```

Options: `--replace` (overwrite existing files), `--mapping mapping.json`, `--max-mb N`, `--json`. Exit code 0 means success, 1 means validation errors, 2 means the file was rejected or could not be read.

A mapping file overrides detection per sheet name: `{"Prices Q4": {"type": "ftl", "header_row": 4, "columns": {"rate_eur_excl_fuel": "Base price"}}}`. `columns` maps a target column to a header text or a column letter; `"skip": true` ignores a sheet.

From Python: `inspect_workbook(path_or_bytes)` returns a `WorkbookReport`; `import_workbook(path_or_bytes, target_dir, mapping=None, replace=False, dry_run=False)` returns an `ImportReport` with `ok`, `errors`, `warnings`, `files` and `written`.
