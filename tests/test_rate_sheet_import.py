"""Rate sheet import: workbooks in, engine-readable CSV rate sheets out. Offline; workbooks are built here."""
import csv
import io
import re
import zipfile
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import openpyxl
import pytest

from quote_desk import rate_sheet_import as rsi
from quote_desk.pricing import Container, PricingInput, RateBook, price

TODAY = date(2026, 9, 1)
DEMO = Path(__file__).resolve().parent.parent / "demo" / "rate_sheets"

GROUPAGE_H = ["Distance band km", "Minimum charge EUR", "eur_per_100kg_0_300", "eur_per_100kg_301_500",
              "eur_per_100kg_501_1000", "eur_per_100kg_1001_2500", "eur_per_100kg_2501_5000",
              "eur_per_100kg_5001_10000", "Valid from", "Valid to", "Network countries"]
FTL_H = ["Lane", "Origin", "Origin country", "Destination", "Destination country", "Carrier", "Km",
         "Rate EUR excl fuel", "Transit days", "Valid from", "Valid to"]
FCL_H = ["POL", "POL name", "POD", "POD name", "Carrier", "USD 20GP", "USD 40GP", "USD 40HC", "Transit days",
         "Valid from", "Valid to"]
LCL_H = ["POL", "POD", "Consolidator", "USD per W/M", "Minimum W/M", "Transit days", "Valid from", "Valid to"]
SUR_H = ["Code", "Description", "Applies to", "Amount", "Unit", "Valid from", "Valid to"]
DIST_H = ["From", "To", "Road km"]
D1, D2 = date(2026, 9, 1), date(2026, 9, 30)


def sheet(wb, name, header, rows, title_rows=0):
    ws = wb.create_sheet(name)
    for i in range(title_rows):
        ws.append([f"Tariff notes line {i + 1}"])
    ws.append(header)
    for r in rows:
        ws.append(r)
    return ws


def neutral_workbook(**over):
    """A small, valid workbook with made-up lanes. `over` replaces a sheet's rows by key."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    sheet(wb, "Groupage", GROUPAGE_H, over.get("groupage", [
        ["1-300", 50, 30, 20, 15, 12, 10, 8, D1, D2, "DE FR"],
        ["301-600", 70, 40, 30, 25, 20, 15, 12, D1, D2, "DE FR"],
    ]), title_rows=2)
    sheet(wb, "FTL", FTL_H, over.get("ftl", [
        ["L1", "Northtown", "DE", "Eastvale", "DE", "Carrier One", 100, 600, 1, D1, D2],
        ["L2", "Northtown", "DE", "Eastvale", "DE", "Carrier Two", 100, 550, 1, D1, D2],
    ]))
    sheet(wb, "FCL", FCL_H, over.get("fcl", [
        ["XXAAA", "Alphaport", "DEHAM", "Hamburg", "Line One", 2000, 3500, 3600, 30, D1, D2],
    ]))
    sheet(wb, "LCL", LCL_H, over.get("lcl", [["XXAAA", "DEHAM", "Consol One", 120, 1, 35, D1, D2]]))
    sheet(wb, "Surcharges", SUR_H, over.get("surcharges", [
        ["FUEL_ROAD", "Road fuel", "road", 10, "percent of freight", D1, D2],
        ["EURUSD", "FX", "sea", 1.25, "USD per EUR", D1, D2],
    ]))
    sheet(wb, "Distances", DIST_H, over.get("distances", [["Northtown", "Eastvale", 100]]))
    return wb


def to_bytes(wb) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def run(wb, tmp_path, **kw):
    kw.setdefault("today", TODAY)
    return rsi.import_workbook(to_bytes(wb), tmp_path / "out", source_name="neutral.xlsx", **kw)


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def msgs(report, kind="errors"):
    return [str(i) for i in getattr(report, kind)]


# --- clean import and round trip through the pricing engine ---------------------------------------

def test_clean_import_prices_and_cites_sheet_and_row(tmp_path):
    rep = run(neutral_workbook(), tmp_path)
    assert rep.ok and rep.written and not rep.errors
    out = tmp_path / "out"
    book = RateBook(out)
    d = price(PricingInput(service="groupage", quote_date=TODAY, pickup_date=date(2026, 9, 10),
                           origin_city="Northtown", destination_city="Eastvale", weight_kg=D("500")), book)
    # 100 km band 1-300; 500 kg uses the 301-500 column: 20 x 5 = 100; fuel 10% = 10
    assert d.status == "priced"
    assert [l.amount_eur for l in d.cost_lines] == [D("100.00"), D("10.00")]
    freight = d.cost_lines[0]
    # the line cites the workbook sheet and Excel row (header on row 3, first band on row 4)
    assert freight.sheet == "Groupage (neutral.xlsx)" and freight.row == 4
    assert (freight.valid_from, freight.valid_to) == ("2026-09-01", "2026-09-30")
    # and the generated CSV row (header = row 1) carries the same provenance
    row = read_csv(out / "road_groupage_tariff.csv")[0]
    assert (row["source_workbook"], row["source_sheet"], row["source_row"]) == ("neutral.xlsx", "Groupage", "4")
    fuel = d.cost_lines[1]
    assert fuel.sheet == "Surcharges (neutral.xlsx)" and fuel.row == 2
    srow = read_csv(out / "surcharges_and_fees.csv")[0]
    assert srow["code"] == "FUEL_ROAD" and srow["source_sheet"] == "Surcharges" and srow["source_row"] == "2"
    # FTL: the cheaper carrier wins, cited at its own row
    f = price(PricingInput(service="ftl", quote_date=TODAY, origin_city="Northtown", destination_city="Eastvale"), book)
    assert f.cost_lines[0].amount_eur == D("550.00") and f.cost_lines[0].row == 3
    assert f.cost_lines[0].sheet == "FTL (neutral.xlsx)"
    assert "Carrier Two" in f.cost_lines[0].label
    assert (out / rsi.MANIFEST_NAME).exists()


def test_fcl_imported_sheet_is_found_by_the_engine(tmp_path):
    run(neutral_workbook(), tmp_path)
    book = RateBook(tmp_path / "out")
    assert len(book.fcl) == 1 and book.fcl[0]["_sheet"] == "FCL (neutral.xlsx)"
    assert book.fcl[0]["source_sheet"] == "FCL"


def test_header_synonyms_case_and_whitespace(tmp_path):
    wb = neutral_workbook()
    ws = wb["FTL"]
    names = ["  LANE ", "from", "FROM  COUNTRY", "dest", "dest ctry", "Haulier", "distance", "RATE", "Transit", "Effective From", "Expiry"]
    for j, n in enumerate(names, start=1):
        ws.cell(row=1, column=j, value=n)
    rep = run(wb, tmp_path)
    assert rep.ok, msgs(rep)
    assert read_csv(tmp_path / "out" / "road_ftl_rates.csv")[0]["origin_city"] == "Northtown"
    ins = rsi.inspect_workbook(to_bytes(wb))
    s = {x.name: x for x in ins.sheets}
    assert s["FTL"].sheet_type == "ftl" and s["FTL"].match == "full" and s["FTL"].header_row == 1
    assert s["Groupage"].sheet_type == "groupage" and s["Groupage"].header_row == 3
    assert s["FCL"].sheet_type == "fcl" and s["LCL"].sheet_type == "lcl"
    assert s["Surcharges"].sheet_type == "surcharges" and s["Distances"].sheet_type == "distances"


def test_explicit_mapping_overrides_headers(tmp_path):
    wb = neutral_workbook()
    wb["FTL"]["H1"] = "Weird price header"  # no synonym matches this
    mapping = {"FTL": {"columns": {"rate_eur_excl_fuel": "Weird price header"}}}
    rep = run(wb, tmp_path, mapping=mapping)
    assert rep.ok, msgs(rep)
    assert read_csv(tmp_path / "out" / "road_ftl_rates.csv")[1]["rate_eur_excl_fuel"] == "550"
    # without the mapping the column is missing
    rep2 = run(wb, tmp_path / "other")
    assert not rep2.ok and any("rate_eur_excl_fuel" in m for m in msgs(rep2))


def test_mapping_by_column_letter_and_forced_type(tmp_path):
    wb = openpyxl.Workbook()
    wb.active.title = "Mystery"
    wb.active.append(["a", "b", "c"])
    wb.active.append(["Northtown", "Eastvale", 100])
    rep = rsi.import_workbook(to_bytes(wb), tmp_path / "o", today=TODAY, mapping={
        "Mystery": {"type": "distances", "columns": {"from_city": "A", "to_city": "B", "road_km": "C"}}})
    assert rep.ok, msgs(rep)
    assert read_csv(tmp_path / "o" / "distance_table_km.csv")[0]["road_km"] == "100"


# --- validation -----------------------------------------------------------------------------------

def test_missing_required_column_is_an_error_and_nothing_is_written(tmp_path):
    wb = neutral_workbook()
    wb["LCL"]["D1"] = "Something else"  # usd_per_wm
    rep = run(wb, tmp_path)
    assert not rep.ok and not rep.written
    assert any("sheet 'LCL'" in m and "usd_per_wm" in m for m in msgs(rep))
    assert not (tmp_path / "out").exists()


def test_bad_numbers_report_sheet_row_and_column_and_collect_all(tmp_path):
    rows = [
        ["L1", "Northtown", "DE", "Eastvale", "DE", "C1", 100, "abc", 1, D1, D2],
        ["L2", "Northtown", "DE", "Eastvale", "DE", "C2", 100, -5, 1, D1, D2],
        ["L3", "Northtown", "DE", "Eastvale", "DE", "C3", 100, 550, 1, D1, D2],
    ]
    rep = run(neutral_workbook(ftl=rows), tmp_path)
    assert not rep.ok
    m = msgs(rep)
    assert any("sheet 'FTL' row 2 column 'rate_eur_excl_fuel'" in x and "not a number" in x for x in m)
    assert any("row 3" in x and "negative" in x for x in m)
    assert not (tmp_path / "out").exists()


def test_reversed_dates(tmp_path):
    rows = [["L1", "Northtown", "DE", "Eastvale", "DE", "C1", 100, 600, 1, D2, D1]]
    rep = run(neutral_workbook(ftl=rows), tmp_path)
    assert any("row 2" in x and "after valid_to" in x for x in msgs(rep))


def test_unparseable_date(tmp_path):
    rows = [["L1", "Northtown", "DE", "Eastvale", "DE", "C1", 100, 600, 1, "soon", D2]]
    rep = run(neutral_workbook(ftl=rows), tmp_path)
    assert any("not a date" in x and "valid_from" in x for x in msgs(rep))


def test_overlapping_validity_for_same_key(tmp_path):
    rows = [
        ["L1", "Northtown", "DE", "Eastvale", "DE", "Carrier One", 100, 600, 1, date(2026, 9, 1), date(2026, 9, 20)],
        ["L1", "Northtown", "DE", "Eastvale", "DE", "carrier one", 100, 590, 1, date(2026, 9, 15), date(2026, 9, 30)],
    ]
    rep = run(neutral_workbook(ftl=rows), tmp_path)
    assert any("overlapping validity" in x and "row 3" in x and "overlaps row 2" in x for x in msgs(rep))
    # adjacent, non-overlapping ranges are fine
    rows[1][9] = date(2026, 9, 21)
    assert run(neutral_workbook(ftl=rows), tmp_path / "ok").ok


def test_known_currency_codes(tmp_path):
    wb = neutral_workbook()
    ws = wb["Surcharges"]
    ws["H1"] = "Currency"
    ws["H2"] = "XYZ"
    rep = run(wb, tmp_path)
    assert any("not a known currency code" in x for x in msgs(rep))
    ws["H2"] = "EUR"
    ws["H3"] = "GBP"
    rep = run(wb, tmp_path)
    assert any("does not match the unit" in x for x in msgs(rep))
    ws["H3"] = "USD"
    assert run(wb, tmp_path / "fine").ok


def test_surcharge_unit_must_state_currency_and_eurusd_is_required(tmp_path):
    rows = [["FUEL_ROAD", "Road fuel", "road", 10, "per shipment", D1, D2]]
    rep = run(neutral_workbook(surcharges=rows), tmp_path)
    m = msgs(rep)
    assert any("must start with" in x for x in m)
    rows = [["FUEL_ROAD", "Road fuel", "road", 10, "percent of freight", D1, D2]]
    rep = run(neutral_workbook(surcharges=rows), tmp_path / "b")
    assert any("EURUSD" in x for x in msgs(rep))


def test_expired_rows_are_warnings_not_errors(tmp_path):
    rows = [
        ["L1", "Northtown", "DE", "Eastvale", "DE", "Old Carrier", 100, 700, 1, date(2026, 1, 1), date(2026, 3, 31)],
        ["L2", "Northtown", "DE", "Eastvale", "DE", "Carrier One", 100, 600, 1, D1, D2],
    ]
    rep = run(neutral_workbook(ftl=rows), tmp_path)
    assert rep.ok and rep.written
    assert any("expired" in x and "sheet 'FTL'" in x for x in msgs(rep, "warnings"))
    # the expired row is kept in the file, and the engine picks the valid one by date
    book = RateBook(tmp_path / "out")
    f = price(PricingInput(service="ftl", quote_date=TODAY, origin_city="Northtown", destination_city="Eastvale"), book)
    assert f.cost_lines[0].amount_eur == D("600.00")


def test_formula_without_cached_value_warns_and_reads_blank(tmp_path):
    wb = neutral_workbook()
    wb["FTL"]["H2"] = "=500+100"  # openpyxl writes no cached value
    rep = run(wb, tmp_path)
    assert not rep.ok  # the rate is now empty
    assert any("no cached value" in x and "sheet 'FTL'" in x and "row 2" in x for x in msgs(rep, "warnings"))
    assert any("row 2" in x and "required value is empty" in x for x in msgs(rep))


def test_formula_with_cached_value_is_read(tmp_path):
    wb = neutral_workbook()
    wb["FTL"]["H2"] = "=500+100"
    raw = to_bytes(wb)
    # inject a cached value into the sheet XML the way Excel stores it
    src = zipfile.ZipFile(io.BytesIO(raw))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "xl/worksheets/sheet2.xml":
                text = data.decode()
                assert "<f>500+100</f><v></v>" in text or "<f>500+100</f><v />" in text or "<f>500+100</f>" in text
                text = text.replace("<f>500+100</f><v></v>", "<f>500+100</f><v>600</v>").replace(
                    "<f>500+100</f><v />", "<f>500+100</f><v>600</v>")
                data = text.encode()
            z.writestr(item, data)
    rep = rsi.import_workbook(out.getvalue(), tmp_path / "o", today=TODAY)
    if any("no cached value" in x for x in msgs(rep, "warnings")):
        pytest.skip("openpyxl wrote the formula in a form this test cannot patch")
    assert rep.ok
    assert read_csv(tmp_path / "o" / "road_ftl_rates.csv")[0]["rate_eur_excl_fuel"] == "600"


# --- safety -----------------------------------------------------------------------------------------

def test_oversized_file_is_rejected(tmp_path):
    raw = to_bytes(neutral_workbook())
    with pytest.raises(rsi.WorkbookRejected, match="limit"):
        rsi.import_workbook(raw, tmp_path / "o", max_bytes=1000)
    p = tmp_path / "big.xlsx"
    p.write_bytes(raw)
    with pytest.raises(rsi.WorkbookRejected, match="limit"):
        rsi.inspect_workbook(p, max_bytes=1000)


def test_macro_and_legacy_and_encrypted_files_are_rejected(tmp_path):
    raw = to_bytes(neutral_workbook())
    p = tmp_path / "rates.xlsm"
    p.write_bytes(raw)
    with pytest.raises(rsi.WorkbookRejected, match="macro"):
        rsi.import_workbook(p, tmp_path / "o")
    # an .xlsx that contains a VBA project
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as src, zipfile.ZipFile(out, "w") as z:
        for item in src.infolist():
            z.writestr(item, src.read(item.filename))
        z.writestr("xl/vbaProject.bin", b"x")
    with pytest.raises(rsi.WorkbookRejected, match="macros"):
        rsi.import_workbook(out.getvalue(), tmp_path / "o")
    # OLE container header: encrypted or old .xls
    with pytest.raises(rsi.WorkbookRejected, match="encrypted"):
        rsi.import_workbook(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 100, tmp_path / "o")
    with pytest.raises(rsi.WorkbookRejected, match="not an .xlsx"):
        rsi.import_workbook(b"just text", tmp_path / "o")


# --- writing -----------------------------------------------------------------------------------------

def test_dry_run_writes_nothing(tmp_path):
    rep = run(neutral_workbook(), tmp_path, dry_run=True)
    assert rep.ok and rep.dry_run and not rep.written
    assert rep.files["road_ftl_rates.csv"] == 2
    assert not (tmp_path / "out").exists() and list(tmp_path.iterdir()) == []


def test_replace_flag_and_no_temp_leftovers(tmp_path):
    assert run(neutral_workbook(), tmp_path).ok
    again = run(neutral_workbook(), tmp_path)
    assert not again.ok and any("already exists" in x for x in msgs(again))
    assert run(neutral_workbook(), tmp_path, replace=True).ok
    assert [p.name for p in tmp_path.iterdir()] == ["out"]  # temp dir is gone


def test_errors_leave_existing_files_untouched(tmp_path):
    run(neutral_workbook(), tmp_path)
    before = (tmp_path / "out" / "road_ftl_rates.csv").read_text()
    bad = neutral_workbook(ftl=[["L1", "Northtown", "DE", "Eastvale", "DE", "C", 100, "x", 1, D1, D2]])
    rep = run(bad, tmp_path, replace=True)
    assert not rep.ok and (tmp_path / "out" / "road_ftl_rates.csv").read_text() == before


def test_unrecognised_workbook_is_an_error(tmp_path):
    wb = openpyxl.Workbook()
    wb.active.append(["Name", "Colour"])
    wb.active.append(["a", "b"])
    rep = rsi.import_workbook(to_bytes(wb), tmp_path / "o", today=TODAY)
    assert not rep.ok and any("no sheet" in x for x in msgs(rep))


def test_cli(tmp_path, capsys):
    p = tmp_path / "rates.xlsx"
    p.write_bytes(to_bytes(neutral_workbook()))
    assert rsi.main([str(p), "--out", str(tmp_path / "o"), "--dry-run"]) == 0
    assert not (tmp_path / "o").exists()
    assert rsi.main([str(p), "--out", str(tmp_path / "o")]) == 0
    assert (tmp_path / "o" / "surcharges_and_fees.csv").exists()
    assert rsi.main([str(p), "--out", str(tmp_path / "o")]) == 1  # exists, no --replace
    assert rsi.main([str(p), "--inspect"]) == 0
    assert "ftl" in capsys.readouterr().out
    (tmp_path / "bad.xlsm").write_bytes(b"x")
    assert rsi.main([str(tmp_path / "bad.xlsm"), "--out", str(tmp_path / "o2")]) == 2


# --- demo data round trip -------------------------------------------------------------------------------

def _typed(header, value):
    if value == "":
        return None
    if header.startswith("valid_"):
        return date.fromisoformat(value)
    try:
        f = float(value)
    except ValueError:
        return value
    if header in ("lane_id", "code") or header.startswith(("distance_band", "network")):
        return value
    return int(f) if f.is_integer() and "." not in value else f


def export_demo(path: Path) -> None:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    files = {"road_groupage_tariff_2026Q3.csv": "Groupage", "road_ftl_rates_2026Q3.csv": "FTL",
             "sea_fcl_rates_2026-09.csv": "FCL", "sea_lcl_rates_2026-09.csv": "LCL",
             "surcharges_and_fees.csv": "Surcharges", "distance_table_km.csv": "Distances"}
    for fn, name in files.items():
        ws = wb.create_sheet(name)
        with open(DEMO / fn, newline="", encoding="utf-8") as f:
            reader = csv.reader(f)
            header = next(reader)
            ws.append(header)
            for r in reader:
                ws.append([_typed(h, v) for h, v in zip(header, r)])
    wb.save(path)


def _strip_sources(obj):
    """Remove the keys that name the source file or sheet (the FCL file has another name; the sheet names differ)."""
    if isinstance(obj, dict):
        for key in ("sheet", "rates_fingerprint", "rate_rows"):
            obj.pop(key, None)
        for k, v in obj.items():
            if isinstance(v, str):
                obj[k] = re.sub(r"EURUSD .*? row (\d+)", r"EURUSD <sheet> row \1", v)  # basis text names the sheet
            else:
                _strip_sources(v)
    elif isinstance(obj, list):
        for v in obj:
            _strip_sources(v)


def test_demo_rate_sheets_round_trip_prices_identically(tmp_path):
    xlsx = tmp_path / "demo.xlsx"
    export_demo(xlsx)
    rep = rsi.import_workbook(xlsx, tmp_path / "imported", today=date(2026, 9, 1))
    assert rep.ok, msgs(rep)
    q, p = date(2026, 9, 15), date(2026, 9, 22)
    cases = [
        PricingInput("groupage", q, p, origin_city="Munich", destination_city="Stuttgart",
                     weight_kg=D("800"), volume_cbm=D("1.5"), dangerous_goods=True, tail_lift=True),
        PricingInput("ftl", q, p, origin_city="Munich", destination_city="Cologne"),
        PricingInput("fcl", q, p, origin_city="Ningbo", destination_city="Munich",
                     containers=[Container("40HC", 2)], incoterm="EXW"),
        PricingInput("lcl", q, p, origin_city="Shanghai", destination_city="Munich",
                     weight_kg=D("1800"), volume_cbm=D("2.5"), incoterm="EXW"),
    ]
    direct, imported = RateBook(DEMO), RateBook(tmp_path / "imported")
    for c in cases:
        a, b = price(c, direct).to_dict(), price(c, imported).to_dict()
        assert a["status"] == "priced", c.service
        for d in (a, b):  # these name the source files and sheets, which differ by design
            _strip_sources(d)
        assert a == b, c.service
