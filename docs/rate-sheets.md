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

Dates: real Excel dates, or text as `YYYY-MM-DD` (a time of day after it is ignored), `DD.MM.YYYY` or `DD/MM/YYYY` (day first). Anything else is an error, including text with trailing characters, a plain number in a date cell and a date that does not exist. Numbers: plain digits with a decimal point; no currency symbols or text. A rate must be more than zero, at least 0.001 and at most 1,000,000; only the three columns listed under "Validation" may be zero. Validity is inclusive on both ends.

Currency: every sheet that has validity dates (all but distances) may carry an optional `currency` column (synonyms `ccy`, `curr`, `cur`). The prices are always read in the sheet's own currency, EUR for the road sheets and USD for the sea sheets, so the column is a check, not a conversion: a row that says anything else is an error, and the column is not written to the output files. For surcharges the code must agree with the unit (see below).

Text cells: a text value that starts with `=`, `+`, `-`, `@`, a tab or a carriage return (a space first does not hide it) is an error, because a spreadsheet would read it as a formula when the output file is opened. A cell holding an Excel error value (`#REF!`, `#N/A`, `#VALUE!`, `#DIV/0!`, `#NAME?` and the like) is an error in any column.

### 1. Groupage (road, per 100 kg) -> `road_groupage_tariff.csv`

| Column | Type | Meaning |
| --- | --- | --- |
| `distance_band_km` | text | `1-300`, `301-600`, or open-ended `1201+` |
| `minimum_charge_eur` | number, EUR | minimum freight for the band |
| `eur_per_100kg_0_300`, `_301_500`, `_501_1000`, `_1001_2500`, `_2501_5000`, `_5001_10000` | number, EUR per 100 kg | rate by chargeable weight (kg) |
| `valid_from`, `valid_to` | date | validity of the row |
| `currency` | optional text | `EUR` |
| `network_countries` | text | two-letter country codes the tariff covers, separated by spaces; the engine reads the first row, so a blank cell on a later row takes the first row's value |

Key: `distance_band_km`. Bands are compared as numbers, not as text; see "Validation" for the overlap and gap rules.

### 2. Full truck load (road) -> `road_ftl_rates.csv`

`lane_id` (optional text), `origin_city`, `origin_country` (2 letters), `destination_city`, `destination_country`, `carrier`, `distance_km` (optional whole number), `rate_eur_excl_fuel` (EUR per truck), `transit_days` (optional whole number), `valid_from`, `valid_to`. The engine takes the cheapest valid carrier per lane. Key: origin, destination, carrier.

### 3. Sea FCL -> `sea_fcl_rates.csv`

`port_of_loading` and `port_of_discharge` (UN/LOCODE, for example `DEHAM`), `pol_name`, `pod_name`, `carrier`, `usd_20GP`, `usd_40GP`, `usd_40HC` (USD per container), `transit_days` (optional), `valid_from`, `valid_to`. Key: both ports and carrier. The engine finds FCL files by the pattern `sea_fcl_rates*.csv`; a file whose name contains `EXPIRED` is used only to recognise that a lane exists.

### 4. Sea LCL -> `sea_lcl_rates.csv`

`port_of_loading`, `port_of_discharge`, `consolidator`, `usd_per_wm` (USD per weight/measurement unit), `minimum_wm`, `transit_days` (optional), `valid_from`, `valid_to`. Key: both ports and consolidator. Port names for LCL lanes come from the FCL sheet, so every LCL port code must also appear there.

### 5. Surcharges and fees -> `surcharges_and_fees.csv`

`code`, `description` (optional), `applies_to`, `amount` (number), `unit`, `valid_from`, `valid_to`, optional `currency`. The unit must start with `percent`, `EUR` or `USD` (for example `percent of freight`, `EUR per container`, `USD per shipment`). If a `currency` column is present it must be a known ISO code and agree with the unit (`percent` units are exempt). Key: `code`.

The engine looks up these codes: `ADR_GROUPAGE`, `ADR_FTL`, `TAIL_LIFT`, `PRIVATE`, `THC_20GP`, `THC_40`, `DOC`, `CUSTOMS`, `ORIGIN_EXW`, `ORIGIN_EXW_LCL`, `ORIGIN_DOCS`, `HAZ_SEA_FCL`, `HAZ_SEA_LCL`, `CFS`, `HAULAGE_KM`, `HAULAGE_MIN`, and `EURUSD` (USD per EUR, required). The road fuel surcharge is the row with `applies_to` = `road` and a `percent` unit; use one row per month. Missing codes are warnings, except `EURUSD`, which is an error. `applies_to` is lower-cased on import, because the engine compares it exactly. A percent amount above 100 is an error.

### 6. Distances -> `distance_table_km.csv`

`from_city`, `to_city`, `road_km` (whole number). No validity dates. A pair listed in both directions is fine; the same pair with two different distances is an error.

### Tiny example (FTL sheet)

| Lane | Origin | Origin country | Destination | Destination country | Carrier | Km | Rate EUR excl fuel | Transit days | Valid from | Valid to |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| L1 | Northtown | DE | Eastvale | DE | Carrier One | 100 | 600 | 1 | 2026-09-01 | 2026-09-30 |

## Validation

Errors are collected per row with sheet, row and column, and nothing is written while any error exists:

- required columns present (missing columns are listed per sheet); a workbook with headers but no data rows is an error, because there is nothing to import
- numbers parse and are not negative; whole numbers where required, within a plausible range (`transit_days` 0 to 365, `distance_km` 0 to 50,000, `road_km` 1 to 50,000); two-letter country codes; valid distance bands (low end not above the high end, nothing above 100,000 km)
- zero and implausible rates: a rate of 0 is an error (the engine would price at zero) in every number column of the FTL, FCL and LCL sheets and in the groupage per-100 kg columns. Only `minimum_charge_eur`, `minimum_wm` and a surcharge `amount` (fuel and fees included) may be 0, and each such row gets a warning; a zero `EURUSD` is still an error through the range check below. A number above 1,000,000 or below 0.001 is an error
- dates parse (see "Workbook layout") and `valid_from` is not after `valid_to`
- no two rows with the same key (see each sheet) have overlapping validity; for the distance table, the same pair with two different distances is an error
- groupage distance bands: at any date on which two or more rows are valid, their bands must not overlap (for example `1-300` and `250-600`). A gap between bands is only a warning (shipments in the gap cannot be priced), as is a lowest band that starts above 1 km. With more than 2,000 groupage rows the band check is skipped with a warning
- currency codes are known (a list of 34 ISO codes), the engine prices only EUR and USD, and the code agrees with the sheet (road sheets EUR, sea sheets USD) or with the surcharge unit
- surcharge units state a currency or `percent`; a percent amount is at most 100; a `EURUSD` row exists and lies between 0.5 and 2.0 (USD per EUR); two road fuel rows with different codes are not valid at the same time, since the engine would take the first
- text cells that look like formulas, and Excel error values, are errors (see "Workbook layout")

Warnings do not block the import:

- rows that expired before the import date (they are written; the engine only prices from rows valid on the shipment's date)
- formulas with no cached value (read as blank), and rate cells that are formulas (the value Excel last saved is imported, so recalculate and save the workbook first)
- column headers the importer does not recognise (those columns are ignored; check the spelling or use a mapping file)
- hidden rows and hidden columns on a visible sheet, which are imported like any other (listed so you can delete what is not meant to be priced)
- a rate more than 10 times above or below the median of its column (FTL rate, the three FCL prices, LCL rate; checked when a sheet type has at least 5 rows; up to 20 are listed), which usually means a missing or extra digit
- zero in `minimum_charge_eur`, `minimum_wm` or a surcharge amount; no road fuel row; missing optional surcharge codes; more than one `EURUSD` row (the engine converts with the first, whatever the dates); unrecognised or hidden sheets; the same city pair listed twice with the same distance; gaps between groupage bands

Safety: the file must be a plain `.xlsx`. Macro-enabled workbooks (`.xlsm`, or any file containing a VBA project), password-protected files and old `.xls` files are rejected with a message. Limits, all checked before or while reading, and each rejects the whole file:

| Item | Limit |
| --- | --- |
| Workbook file | 10 MiB by default (`--max-mb`, more than 0 and at most 1024) |
| Unpacked size of all parts | 100 MiB |
| One sheet's XML, unpacked | 40 MiB |
| Shared text table, unpacked | 20 MiB |
| Parts in the file | 2,000 |
| Sheets | 100 |
| Rows per sheet | 50,000 (empty rows after the last data row do not count) |
| Columns per sheet | 100 |
| Cells per sheet | 500,000 |

The declared size of a sheet is not trusted; only the cells actually present count. Formulas are read as the values Excel last saved; a formula with no stored value is read as blank and reported, so open and save the workbook in Excel first. External links are never followed.

## Output

The files above are written into the target folder, with three extra columns at the end of each row: `source_workbook`, `source_sheet`, `source_row` (the Excel row number). A `currency` column in the workbook is checked but not written. Only the sheet types found in the workbook are written; the others stay as they are. Without `--replace`, the import refuses when a file of the same type already exists (by pattern, so `road_ftl_rates_2026Q3.csv` counts for FTL). With `--replace`, files of the same type under another name are moved to the backup folder (below), so the engine finds exactly one per type (FCL files whose name contains `EXPIRED` are left in place).

How the files are put in place:

- The whole new set is written and flushed in a hidden staging folder inside the target folder, so it is on the same filesystem as the final files.
- An exclusive lock on the target folder (`.import.lock`) serialises imports. A second import waits up to 5 seconds, then stops with "another rate sheet import into this folder is running" and writes nothing. The lock uses `fcntl`, which exists on Linux and macOS only; where it is missing (Windows) imports are not serialised, so run one at a time.
- Before anything is replaced, every file that will be replaced, plus the previous `import_manifest.json`, is copied to `superseded/<time>/` in the target folder, even when the new file has the same name. Files of the same type under another name are moved there.
- The staged files and the new manifest are then swapped in with `os.replace`. If any step fails, every file already swapped is put back from the backup, and the staging folder is removed. The backups stay in `superseded/` and are not deleted by the importer, so you can also roll back by hand by copying the files back.

`import_manifest.json` has these keys: `source_workbook` (the workbook name), `imported_at` (local time, ISO 8601), `files` (output file name to row count), `provenance_columns` (the three extra column names), and, only when something was backed up, `backup` (for example `superseded/20260928-175421-123456`) and, only when files of the same type under another name were moved, `superseded` (their file names).

## Rate sheets screen

`GET /admin/rate-sheets`, linked from the desk header (same login; POSTs need the CSRF header).

- It lists the files the engine finds per sheet type, any problem, and the last import (from `import_manifest.json`).
- "Check workbook" posts the file to `POST /api/rate-sheets/check`: a dry run that returns the report (sheets found and their types, files that would be written, every error and warning with sheet, row and column). Nothing is written.
- "Import these rate sheets" is offered only after a check without errors, asks for confirmation and posts the same file to `POST /api/rate-sheets/import`, which validates again and imports into the active rate sheet folder with `replace`. With errors it answers 422 and writes nothing. A file the importer rejects (macros, encryption, a limit above, not an `.xlsx`) answers 400 with the reason. If another import into the folder is still running after the 5 second wait, it answers 409 with `busy` set and writes nothing; try again in a moment. Imports are in the audit log.
- Upload limit: 10 MiB for the workbook (plus a little for the form), enforced on the request body before the form is parsed (413 above it); the importer's own checks (macros, encryption, the limits above) apply as well. The check is a dry run and takes no lock.
- Demo mode: checking works, importing is refused (409). The demo prices from the bundled sheets in `demo/rate_sheets`, which are never written. To import, run outside demo mode with your own data folder (`QUOTE_DESK_DATA_DIR`; in Docker the `app-data` volume).

## Command line

```
python -m quote_desk.rate_sheet_import rates.xlsx --out data/rate_sheets            # validate and write
python -m quote_desk.rate_sheet_import rates.xlsx --out data/rate_sheets --dry-run  # validate only
python -m quote_desk.rate_sheet_import rates.xlsx --inspect                          # list sheets and matches
```

Options: `--replace` (overwrite existing files, after backing them up), `--mapping mapping.json`, `--max-mb N`, `--json`. `--out` is required unless `--inspect` is given. Exit code 0 means success, 1 means validation errors (including a workbook with headers but no data rows), 2 means the file was rejected or could not be read, the mapping file is unreadable or invalid, an argument is invalid (for example `--max-mb` outside 0 to 1024, or a missing `--out`), or another import holds the lock. The command prints every error and warning (the first 50 of each) and ends with a status line: `written to <folder>`, `dry run, nothing written` or the error count. `--inspect` always exits 0 when the file can be read.

A mapping file overrides detection per sheet name: `{"Prices Q4": {"type": "ftl", "header_row": 4, "columns": {"rate_eur_excl_fuel": "Base price"}}}`. `columns` maps a target column to a header text, a column letter or a column number; `"skip": true` ignores a sheet. The file is checked before anything is read: unknown keys, an unknown `type`, a `header_row` below 1 and values of the wrong kind are reported with the sheet name and exit 2.

From Python: `inspect_workbook(path_or_bytes)` returns a `WorkbookReport`; `import_workbook(path_or_bytes, target_dir, mapping=None, replace=False, dry_run=False)` returns an `ImportReport` with `ok`, `errors`, `warnings`, `files` and `written`. It raises `WorkbookRejected` for an unsafe or unreadable file, `ImportBusy` when the folder lock is held, and `ValueError` for an invalid mapping.
